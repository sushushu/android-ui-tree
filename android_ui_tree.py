#!/usr/bin/env python3
"""Android UIAutomator 层级：终端树 + 本地热刷新 HTML（可折叠 / 搜索 / 复制）。

不依赖 Appium。默认 adb dump 当前设备并启动热刷新服务。

原则：HTML 只展示 dump / adb 能确认的真实字段；
圆角、textSize、背景色等框架 paint 属性 uiautomator **不提供** → 不猜不编、不显示。
可选嵌入 screencap，仅作「区域长什么样」的裁切预览，不产出数字结论。

Usage:
    python3 android-ui-tree.py -s emulator-5554
    python3 android-ui-tree.py -s emulator-5554 --all
    python3 android-ui-tree.py -s emulator-5554 --no-screenshot
    python3 android-ui-tree.py -s emulator-5554 --once
    python3 android-ui-tree.py -s emulator-5554 --once --out /tmp/ui.html --no-open

    adb exec-out cat /data/local/tmp/window_dump.xml | python3 android-ui-tree.py --stdin --once
"""

from __future__ import annotations

import argparse
import base64
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import subprocess
import sys
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlsplit

IDENTITY_ATTRS = (
    "resource-id",
    "text",
    "content-desc",
    "hint",
)

STATE_ATTRS = (
    "clickable",
    "long-clickable",
    "scrollable",
    "checkable",
    "checked",
    "focusable",
    "focused",
    "selected",
    "enabled",
    "password",
)

DUMP_BOOL_ATTRS = STATE_ATTRS

CONTENT_LEAF_TYPES = (
    "Button",
    "CheckBox",
    "EditText",
    "ImageButton",
    "ImageView",
    "RadioButton",
    "SeekBar",
    "Spinner",
    "Switch",
    "TextView",
    "WebView",
)

REMOTE_DUMP = "/data/local/tmp/window_dump.xml"
DEFAULT_HTML_DIR = Path(__file__).resolve().parent / "ui-tree-html"
DUMP_RETRY_DELAYS = (0.5, 1.0, 2.0, 3.0)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-s", "--serial", default="", help="adb 设备序列号；默认用唯一 device")
    parser.add_argument("--stdin", action="store_true", help="只从标准输入读 XML，不调用 adb dump")
    parser.add_argument(
        "--all",
        action="store_true",
        help="保留匿名布局容器，不折叠（HTML/终端均生效）",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=0,
        help="限制终端树深度；0=不限制",
    )
    parser.add_argument("--no-bounds", action="store_true", help="终端输出省略 bounds")
    parser.add_argument("--raw", action="store_true", help="把原始 XML 打到 stderr")
    parser.add_argument(
        "--html",
        action="store_true",
        help="显式请求生成本地静态 HTML（默认已生成）",
    )
    parser.add_argument("--html-only", action="store_true", help="只生成 HTML，不打印终端树")
    parser.add_argument("--no-html", action="store_true", help="只打印终端树，不生成 HTML")
    parser.add_argument(
        "--hot", "--serve", dest="hot", action="store_true",
        help="兼容旧参数；默认已启用热刷新",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="一次性 dump：只生成静态 HTML，不启动热刷新服务",
    )
    parser.add_argument("--port", type=int, default=0, help="热刷新服务端口；0=自动选择")
    parser.add_argument("--live", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--out",
        default="",
        help="HTML 输出路径；默认 ui-tree-html/ui-tree-<时间>.html",
    )
    parser.add_argument("--no-open", action="store_true", help="生成 HTML 后不自动打开浏览器")
    parser.add_argument(
        "--no-screenshot",
        action="store_true",
        help="不嵌入截图预览（仍只展示 dump 真实字段）",
    )
    return parser.parse_args()


def adb_prefix(serial: str) -> list[str]:
    cmd = ["adb"]
    if serial:
        cmd += ["-s", serial]
    return cmd


def run_adb(serial: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        adb_prefix(serial) + list(args),
        check=check,
        text=True,
        capture_output=True,
    )


def run_adb_bytes(serial: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(adb_prefix(serial) + list(args), check=False, capture_output=True)


def clear_remote_dump(serial: str) -> bool:
    """Remove the previous dump so a failed dump cannot reuse stale XML."""
    result = run_adb(serial, "shell", "rm", "-f", REMOTE_DUMP, check=False)
    if result.returncode != 0:
        print(
            f"# 无法清理旧的 UI XML (serial={serial}, path={REMOTE_DUMP}, "
            f"rc={result.returncode})，不会使用失败后的残留文件。",
            file=sys.stderr,
        )
        return False
    return True


def read_remote_dump_xml(serial: str) -> str | None:
    """Read and validate the XML produced by uiautomator."""
    pull = run_adb(serial, "exec-out", "cat", REMOTE_DUMP, check=False)
    xml_text = pull.stdout or ""
    if not xml_text.strip().startswith("<"):
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    if root.tag != "hierarchy":
        return None
    return xml_text


def list_devices() -> list[str]:
    try:
        out = subprocess.run(
            ["adb", "devices"],
            check=True,
            text=True,
            capture_output=True,
        ).stdout
    except FileNotFoundError:
        print("找不到 adb，请先安装 platform-tools 并加入 PATH", file=sys.stderr)
        raise SystemExit(2)
    devices: list[str] = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def resolve_serial(serial: str) -> str:
    if serial:
        return serial
    devices = list_devices()
    if not devices:
        print("没有已连接的 adb device。请启动模拟器/插真机。", file=sys.stderr)
        raise SystemExit(2)
    if len(devices) > 1:
        print(
            "检测到多台设备，请用 -s 指定，例如：\n"
            "  python3 android-ui-tree.py -s emulator-5554\n"
            "当前设备：\n  " + "\n  ".join(devices),
            file=sys.stderr,
        )
        raise SystemExit(2)
    chosen = devices[0]
    print(
        f"# 未指定 -s，默认使用唯一已连接设备: {chosen}\n"
        f"# 换设备请: python3 android-ui-tree.py -s <serial>",
        file=sys.stderr,
    )
    return chosen


def dump_ui_xml(serial: str) -> tuple[str, str]:
    serial = resolve_serial(serial)
    # /sdcard 在部分设备上会报告 dumped，但实际不落文件；shell 临时目录可靠。
    dump_was_cleared = clear_remote_dump(serial)
    dump = None
    combined = ""
    max_attempts = len(DUMP_RETRY_DELAYS) + 1
    for attempt in range(max_attempts):
        dump = run_adb(serial, "shell", "uiautomator", "dump", REMOTE_DUMP, check=False)
        combined = (dump.stdout or "") + (dump.stderr or "")
        if dump.returncode == 0 and "dumped" in combined.lower():
            if attempt:
                print(f"# uiautomator dump 第 {attempt + 1} 次尝试成功", file=sys.stderr)
            break

        retryable = "could not get idle state" in combined.lower()
        if not retryable or attempt == max_attempts - 1:
            break

        delay = DUMP_RETRY_DELAYS[attempt]
        print(
            f"# UI 尚未 idle，第 {attempt + 1}/{max_attempts} 次失败；"
            f"{delay:g}s 后重试",
            file=sys.stderr,
        )
        time.sleep(delay)

    if dump is None:
        print(
            f"uiautomator dump 失败 (serial={serial})：没有获得执行结果",
            file=sys.stderr,
        )
        raise SystemExit(1)

    dump_ok = dump.returncode == 0 and "dumped" in combined.lower()
    xml_text = read_remote_dump_xml(serial)
    if xml_text is None or (not dump_ok and not dump_was_cleared):
        print(
            f"uiautomator dump 失败 (serial={serial}, attempts={attempt + 1}, "
            f"rc={dump.returncode})，且没有获得可解析的 UI XML。\n"
            f"dump 输出: {combined}\n",
            file=sys.stderr,
        )
        raise SystemExit(1)

    if not dump_ok:
        print(
            f"# uiautomator dump 返回异常 (serial={serial}, attempts={attempt + 1}, "
            f"rc={dump.returncode})，但已获得可解析的 UI XML，继续使用。\n"
            f"# dump 输出: {combined.strip() or '(empty)'}",
            file=sys.stderr,
        )
    print(f"# device={serial}  nodes from uiautomator dump", file=sys.stderr)
    return xml_text, serial


def fix_png_bytes(raw: bytes) -> bytes | None:
    if not raw:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n") or raw.startswith(b"\x89PNG\n"):
        return raw
    fixed = raw.replace(b"\r\n", b"\n")
    if fixed.startswith(b"\x89PNG"):
        return fixed
    idx = raw.find(b"\x89PNG")
    if idx >= 0:
        return fix_png_bytes(raw[idx:])
    return None


def capture_screenshot(serial: str) -> bytes | None:
    """可选：用于裁切预览，不用于编造属性。"""
    serial = resolve_serial(serial)
    result = run_adb_bytes(serial, "exec-out", "screencap", "-p")
    png = fix_png_bytes(result.stdout or b"")
    if not png:
        print(
            f"# screenshot 失败 (serial={serial})，HTML 不展示预览图。"
            f" rc={result.returncode}",
            file=sys.stderr,
        )
        return None
    print(f"# screenshot {len(png)} bytes (preview only)", file=sys.stderr)
    return png


def parse_wm_metrics(serial: str) -> dict[str, Any]:
    """只取 density：这是旋转无关的真实信息。

    `wm size` 报的是物理原生方向分辨率，横屏时和 uiautomator bounds
    的坐标系（当前旋转后的逻辑尺寸）不一致，用它做截图缩放会整个错位。
    显示尺寸统一交给 root 节点的真实 bounds（见 main 里的 display_meta），
    保证坐标系单一来源、不需要按 rotation 做特殊换算。
    """
    meta: dict[str, Any] = {}
    try:
        dens = run_adb(serial, "shell", "wm", "density", check=False)
        text = dens.stdout or ""
        nums = re.findall(r"density:\s*(\d+)", text, flags=re.I)
        if nums:
            meta["densityDpi"] = int(nums[-1])
        else:
            loose = re.findall(r"\b(\d{2,4})\b", text)
            if loose:
                meta["densityDpi"] = int(loose[-1])
    except Exception:
        pass
    return meta


# 从 dumpsys 行中抠 package/activity：com.pkg/.MainActivity 或 com.pkg/com.pkg.MainActivity
_ACTIVITY_COMPONENT_RE = re.compile(
    r"(?P<pkg>[a-zA-Z0-9_.]+)/(?P<act>[a-zA-Z0-9_./$]+)"
)


def _normalize_activity_component(pkg: str, act: str) -> tuple[str, str, str]:
    """规范化 component。

    @returns (package, activityFullClass, component)
    """
    pkg = (pkg or "").strip()
    act = (act or "").strip().rstrip("}")
    # 去掉可能粘上的 token（如 t123 / })
    act = re.split(r"[\s}]", act, maxsplit=1)[0]
    if act.startswith("."):
        act_full = pkg + act
    elif "." in act:
        act_full = act
    else:
        act_full = f"{pkg}.{act}" if pkg else act
    component = f"{pkg}/{act}" if pkg else act_full
    return pkg, act_full, component


def _parse_activity_from_dumpsys_text(text: str) -> dict[str, str] | None:
    """从 dumpsys window/activity 文本解析当前焦点 Activity。"""
    if not text:
        return None

    # 在焦点相关行里找 package/activity；结构因 API 差异多，只抠 component 更稳
    line_patterns = (
        r"mCurrentFocus=.*?(?P<body>[a-zA-Z0-9_.]+/[a-zA-Z0-9_./$]+)",
        r"mFocusedApp=.*?(?P<body>[a-zA-Z0-9_.]+/[a-zA-Z0-9_./$]+)",
        r"topResumedActivity=.*?(?P<body>[a-zA-Z0-9_.]+/[a-zA-Z0-9_./$]+)",
        r"mResumedActivity[=:].*?(?P<body>[a-zA-Z0-9_.]+/[a-zA-Z0-9_./$]+)",
        r"ResumedActivity[=:].*?(?P<body>[a-zA-Z0-9_.]+/[a-zA-Z0-9_./$]+)",
    )
    for pat in line_patterns:
        m = re.search(pat, text)
        if not m:
            continue
        body = m.group("body")
        cm = _ACTIVITY_COMPONENT_RE.search(body)
        if not cm:
            continue
        pkg, act_full, component = _normalize_activity_component(
            cm.group("pkg"), cm.group("act")
        )
        if not pkg or not act_full:
            continue
        return {
            "package": pkg,
            "activity": act_full,
            "activityShort": short_class(act_full),
            "component": component,
            "page": act_full,
            "pageName": short_class(act_full),
        }
    return None


def get_current_page(serial: str) -> dict[str, str]:
    """读取当前前台页面名（Activity）。

    优先 dumpsys window（mCurrentFocus），失败再试 activity activities。
    """
    if not serial or serial == "stdin":
        return {}

    sources = (
        ("shell", "dumpsys", "window", "windows"),
        ("shell", "dumpsys", "window"),
        ("shell", "dumpsys", "activity", "activities"),
        ("shell", "dumpsys", "activity", "top"),
    )
    for args in sources:
        try:
            result = run_adb(serial, *args, check=False)
            text = (result.stdout or "") + (result.stderr or "")
            # dumpsys 可能很长，先截与焦点相关的行再扫，避免巨量文本
            focus_lines = "\n".join(
                line
                for line in text.splitlines()
                if re.search(
                    r"mCurrentFocus|mFocusedApp|mResumedActivity|topResumedActivity",
                    line,
                )
            )
            parsed = _parse_activity_from_dumpsys_text(focus_lines or text[:200_000])
            if parsed:
                return parsed
        except Exception:
            continue
    return {}


def short_class(value: str) -> str:
    return value.rsplit(".", 1)[-1] if value else "Unknown"


def quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def has_identity(node: ET.Element) -> bool:
    return any(node.attrib.get(key) for key in IDENTITY_ATTRS)


def is_interactive(node: ET.Element) -> bool:
    return any(node.attrib.get(key) == "true" for key in STATE_ATTRS)


def is_content_leaf(node: ET.Element) -> bool:
    if len(node):
        return False
    return short_class(node.attrib.get("class", "")).endswith(CONTENT_LEAF_TYPES)


def should_show(node: ET.Element, keep_all: bool) -> bool:
    return keep_all or has_identity(node) or is_interactive(node) or is_content_leaf(node)


def flattened_children(node: ET.Element, keep_all: bool) -> list[ET.Element]:
    result: list[ET.Element] = []
    for child in node:
        if keep_all or should_show(child, keep_all):
            result.append(child)
        else:
            result.extend(flattened_children(child, keep_all))
    return result


def format_node(node: ET.Element, include_bounds: bool) -> str:
    attrs = node.attrib
    parts = [short_class(attrs.get("class", ""))]
    if attrs.get("resource-id"):
        parts.append(f'id={quote(attrs["resource-id"])}')
    if attrs.get("text"):
        parts.append(f'text={quote(attrs["text"])}')
    if attrs.get("content-desc"):
        parts.append(f'desc={quote(attrs["content-desc"])}')
    if attrs.get("hint"):
        parts.append(f'hint={quote(attrs["hint"])}')
    if include_bounds and attrs.get("bounds"):
        parts.append(f'bounds={attrs["bounds"]}')
    for key in STATE_ATTRS:
        value = attrs.get(key)
        if value and (value == "true" or (value == "false" and key == "enabled")):
            parts.append(f"{key}={value}")
    return " ".join(parts)


def render_text(
    node: ET.Element,
    prefix: str,
    is_last: bool,
    depth: int,
    args: argparse.Namespace,
) -> Iterable[str]:
    connector = "└── " if is_last else "├── "
    yield f"{prefix}{connector}{format_node(node, not args.no_bounds)}"
    if args.max_depth and depth >= args.max_depth:
        return
    children = flattened_children(node, args.all)
    child_prefix = prefix + ("    " if is_last else "│   ")
    for index, child in enumerate(children):
        yield from render_text(
            child, child_prefix, index == len(children) - 1, depth + 1, args
        )


def parse_bounds(bounds: str) -> dict[str, int] | None:
    if not bounds or not bounds.startswith("["):
        return None
    try:
        a, b = bounds.split("][")
        l, t = a[1:].split(",")
        r, btm = b[:-1].split(",")
        left, top, right, bottom = int(l), int(t), int(r), int(btm)
        return {
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "width": right - left,
            "height": bottom - top,
            "cx": (left + right) // 2,
            "cy": (top + bottom) // 2,
        }
    except Exception:
        return None


def build_node_dict(
    node: ET.Element,
    keep_all: bool,
    counter: list[int],
    depth: int = 0,
    sibling_index: int = 0,
    sibling_count: int = 1,
) -> dict[str, Any]:
    """只放入 dump 里有、且我们确认的字段。

    depth / siblingIndex / siblingCount 是折叠后树结构里的真实位置，不是猜测：
    同一个父节点下，siblingIndex 越大通常越晚绘制、越可能盖在上层——但如果代码
    声明了 elevation / translationZ，实际堆叠顺序会不同，dump 里没有这个字段，
    UI 上会注明这一点，不冒充成确定结论。
    """
    counter[0] += 1
    nid = counter[0]
    attrs = node.attrib
    bounds_raw = attrs.get("bounds", "") or ""
    bounds = parse_bounds(bounds_raw)
    kids = flattened_children(node, keep_all)
    states: dict[str, bool] = {}
    for k in DUMP_BOOL_ATTRS:
        if attrs.get(k) in ("true", "false"):
            states[k] = attrs.get(k) == "true"
    rid = attrs.get("resource-id") or ""
    rid_short = rid.rsplit("/", 1)[-1] if rid else ""
    return {
        "id": nid,
        "class": short_class(attrs.get("class", "")),
        "classFull": attrs.get("class") or "",
        "resourceId": rid,
        "resourceIdShort": rid_short,
        "text": attrs.get("text") or "",
        "contentDesc": attrs.get("content-desc") or "",
        "hint": attrs.get("hint") or "",
        "bounds": bounds_raw,
        "boundsParsed": bounds,
        "package": attrs.get("package") or "",
        "index": attrs.get("index") or "",
        "depth": depth,
        "siblingIndex": sibling_index,
        "siblingCount": sibling_count,
        "states": states,
        "clickable": states.get("clickable", False),
        "children": [
            build_node_dict(c, keep_all, counter, depth + 1, i, len(kids))
            for i, c in enumerate(kids)
        ],
    }


def count_nodes(node: dict[str, Any]) -> int:
    return 1 + sum(count_nodes(c) for c in node.get("children") or [])


def load_xml(args: argparse.Namespace) -> tuple[str, str]:
    if args.stdin:
        data = sys.stdin.read()
        if not data.strip():
            print("stdin 为空", file=sys.stderr)
            raise SystemExit(1)
        return data, args.serial or "stdin"
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data, args.serial or "stdin"
    return dump_ui_xml(args.serial)


def resolve_hierarchy_root(root: ET.Element) -> ET.Element:
    if root.tag == "hierarchy":
        return root
    found = root.find("hierarchy")
    return found if found is not None else root


def default_html_path(serial: str) -> Path:
    DEFAULT_HTML_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in serial) or "device"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return DEFAULT_HTML_DIR / f"ui-tree-{safe}-{stamp}.html"


def live_html_path(serial: str) -> Path:
    DEFAULT_HTML_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in serial) or "device"
    return DEFAULT_HTML_DIR / f"ui-tree-live-{safe}.html"


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Android UI Tree · __SERIAL__</title>
  <style>
    :root {
      --bg: #0f1419;
      --panel: #1a222d;
      --panel2: #121820;
      --border: #2a3545;
      --text: #e7ecf3;
      --muted: #8b97a8;
      --accent: #3d8bfd;
      --green: #3dd68c;
      --orange: #f0a030;
      --pink: #e879a9;
      --chip: #243044;
      --hover: #243040;
      --sel: #1e3a5f;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", "PingFang SC",
        "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      height: 100vh;
      display: flex;
      flex-direction: column;
    }
    header {
      padding: 12px 16px;
      border-bottom: 1px solid var(--border);
      background: var(--panel);
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
    }
    header h1 { font-size: 15px; margin: 0; font-weight: 600; }
    header .meta {
      color: var(--muted);
      font-size: 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    }
    .toolbar {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      margin-left: auto;
    }
    input[type="search"] {
      min-width: 220px;
      padding: 7px 10px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--panel2);
      color: var(--text);
      font-size: 13px;
    }
    button {
      appearance: none;
      border: 1px solid var(--border);
      background: var(--chip);
      color: var(--text);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 12px;
      cursor: pointer;
    }
    button:hover { background: var(--hover); border-color: var(--accent); }
    select {
      appearance: none;
      border: 1px solid var(--border);
      background: var(--chip);
      color: var(--text);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 12px;
      max-width: 220px;
    }
    .hidden { display: none !important; }
    button.primary { background: #1a4a8a; border-color: var(--accent); }
    main {
      flex: 1;
      display: grid;
      grid-template-columns: minmax(0, 1.1fr) minmax(300px, 0.9fr);
      min-height: 0;
    }
    @media (max-width: 900px) {
      main { grid-template-columns: 1fr; grid-template-rows: 1fr 1fr; }
    }
    #tree {
      overflow: auto;
      padding: 10px 8px 40px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12.5px;
      line-height: 1.45;
      border-right: 1px solid var(--border);
    }
    #detail {
      overflow: auto;
      padding: 14px 16px 40px;
      background: var(--panel2);
    }
    details.node > summary {
      list-style: none;
      cursor: pointer;
      padding: 3px 6px;
      border-radius: 6px;
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: baseline;
    }
    details.node > summary::-webkit-details-marker { display: none; }
    details.node > summary::before {
      content: "▸";
      color: var(--muted);
      width: 1em;
      display: inline-block;
    }
    details.node[open] > summary::before { content: "▾"; }
    details.node.leaf > summary::before { content: "•"; color: #445; }
    details.node > summary:hover { background: var(--hover); }
    details.node.selected > summary { background: var(--sel); outline: 1px solid var(--accent); }
    details.node.hidden { display: none; }
    .cls { color: #9ecbff; font-weight: 600; }
    .id { color: var(--green); }
    .txt { color: var(--orange); }
    .desc { color: var(--pink); }
    .bnd { color: var(--muted); }
    .flag {
      font-size: 10px;
      padding: 1px 5px;
      border-radius: 999px;
      background: #2a384c;
      color: #b8c6d9;
    }
    .flag.clickable { background: #3a2a10; color: #f0c070; }
    .kids { margin-left: 14px; border-left: 1px solid #243040; padding-left: 4px; }
    #detail h2 { font-size: 14px; margin: 0 0 10px; }
    #detail .empty { color: var(--muted); font-size: 13px; }
    .field {
      margin-bottom: 10px;
      border: 1px solid var(--border);
      border-radius: 10px;
      background: var(--panel);
      overflow: hidden;
    }
    .field .lab {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 6px 10px;
      font-size: 11px;
      color: var(--muted);
      border-bottom: 1px solid var(--border);
      background: #151c26;
    }
    .field .lab button { padding: 3px 8px; font-size: 11px; }
    .field .val {
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 13px;
      word-break: break-all;
      white-space: pre-wrap;
      user-select: text;
    }
    .field .val.big { font-size: 14px; color: var(--green); }
    .field .val.soft { color: var(--muted); font-size: 12px; }
    .row-btns { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
    .note {
      font-size: 11px;
      color: var(--muted);
      line-height: 1.5;
      margin: 0 0 12px;
      padding: 8px 10px;
      border: 1px dashed var(--border);
      border-radius: 8px;
      background: #10161f;
    }
    .preview-stage {
      background:
        linear-gradient(45deg, #1a222c 25%, transparent 25%),
        linear-gradient(-45deg, #1a222c 25%, transparent 25%),
        linear-gradient(45deg, transparent 75%, #1a222c 75%),
        linear-gradient(-45deg, transparent 75%, #1a222c 75%);
      background-size: 16px 16px;
      background-position: 0 0, 0 8px, 8px -8px, -8px 0;
      background-color: #0c1016;
      border-radius: 8px;
      min-height: 64px;
      max-height: 220px;
      overflow: auto;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 12px;
    }
    .preview-stage canvas {
      max-width: 100%;
      box-shadow: 0 0 0 1px rgba(255,255,255,.08);
    }
    .overlay-modal {
      position: fixed;
      inset: 0;
      background: rgba(6, 9, 13, 0.82);
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 100;
      padding: 24px;
    }
    .overlay-modal.hidden { display: none; }
    .overlay-panel {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      max-width: 96vw;
      max-height: 92vh;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .overlay-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding: 10px 14px;
      border-bottom: 1px solid var(--border);
      font-size: 12px;
      color: var(--muted);
    }
    .overlay-stage {
      position: relative;
      overflow: auto;
      display: flex;
      align-items: flex-start;
      justify-content: center;
      padding: 12px;
    }
    .overlay-stage img { display: block; max-width: none; }
    .overlay-box {
      position: absolute;
      border: 1px solid rgba(61, 139, 253, 0.55);
      background: rgba(61, 139, 253, 0.06);
      cursor: pointer;
    }
    .overlay-box:hover {
      border-color: var(--green);
      background: rgba(61, 214, 140, 0.18);
      z-index: 5;
    }
    .overlap-note {
      margin: 0 14px 10px;
    }
    .overlap-list {
      width: min(680px, 90vw);
      max-height: 60vh;
      overflow: auto;
      padding: 0 14px 14px;
    }
    .overlap-list .empty {
      color: var(--muted);
      font-size: 13px;
      padding: 20px 4px;
      text-align: center;
    }
    .overlap-item {
      border: 1px solid var(--border);
      border-radius: 10px;
      background: var(--panel2);
      padding: 10px 12px;
      margin-bottom: 10px;
    }
    .overlap-item .pairline {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      line-height: 1.5;
      word-break: break-all;
    }
    .overlap-item .stat {
      color: var(--muted);
      font-size: 11px;
      margin-top: 6px;
    }
    .overlap-item .btns {
      display: flex;
      gap: 8px;
      margin-top: 8px;
    }
    #toast {
      position: fixed;
      bottom: 18px;
      left: 50%;
      transform: translateX(-50%);
      background: #1e3a2a;
      border: 1px solid var(--green);
      color: #d8ffe9;
      padding: 8px 14px;
      border-radius: 999px;
      font-size: 13px;
      opacity: 0;
      pointer-events: none;
      transition: opacity .2s;
      z-index: 50;
    }
    #toast.show { opacity: 1; }
    .github-corner {
      position: fixed;
      top: 12px;
      right: 14px;
      z-index: 60;
      color: var(--muted);
      opacity: 0.75;
      line-height: 0;
      transition: opacity .15s, color .15s;
    }
    .github-corner:hover { opacity: 1; color: var(--text); }
    .github-corner svg { width: 26px; height: 26px; display: block; }
  </style>
</head>
<body>
  <a
    class="github-corner"
    href="https://github.com/sushushu/android-ui-tree"
    target="_blank"
    rel="noopener noreferrer"
    title="GitHub: sushushu/android-ui-tree"
  >
    <svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38
        0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13
        -.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66
        .07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15
        -.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27
        .68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12
        .51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48
        0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z" />
    </svg>
  </a>
  <header>
    <div>
      <h1 id="pageTitle">Android UI Tree</h1>
      <div class="meta" id="metaLine"></div>
    </div>
    <div class="toolbar">
      <input type="search" id="q" data-i18n-ph="search" />
      <button type="button" id="btnExpand" data-i18n="expandAll">展开全部</button>
      <button type="button" id="btnCollapse" data-i18n="collapseAll">折叠全部</button>
      <button type="button" id="btnExpandLeaves" data-i18n="expandLeaves">展开有文案</button>
      <button type="button" id="btnScreenOverlay" data-i18n="screenOverlay">截图选择控件</button>
      <button type="button" id="btnOverlapCheck" data-i18n="overlapCheck">检测重叠控件</button>
      <select id="deviceSelect" class="hidden"></select>
      <button type="button" class="primary" id="btnRefresh" data-i18n="refresh">获取最新图层</button>
      <button type="button" class="primary" id="btnCopyPath" data-i18n="copyPath">复制节点路径</button>
      <button type="button" class="primary" id="btnCopyAI" data-i18n="copyAI">复制给 AI</button>
      <button type="button" class="primary" id="btnCopyTree" data-i18n="copyTree">复制整页精简结构</button>
      <button type="button" id="btnLang">EN</button>
    </div>
  </header>
  <main>
    <div id="tree"></div>
    <aside id="detail">
      <div class="empty" data-i18n="emptyHint">点击左侧节点。仅展示 uiautomator dump 中的真实字段。</div>
    </aside>
  </main>
  <div id="overlayModal" class="overlay-modal hidden">
    <div class="overlay-panel">
      <div class="overlay-head">
        <span data-i18n="overlayTitle">点击截图上的区域可跳转并高亮对应节点</span>
        <button type="button" id="btnOverlayClose" data-i18n="close">关闭</button>
      </div>
      <div class="overlay-stage" id="overlayStage"></div>
    </div>
  </div>
  <div id="overlapModal" class="overlay-modal hidden">
    <div class="overlay-panel">
      <div class="overlay-head">
        <span data-i18n="overlapTitle">重叠的可点击控件</span>
        <button type="button" id="btnOverlapClose" data-i18n="close">关闭</button>
      </div>
      <p class="note overlap-note" data-i18n="overlapNote">
        仅按 dump 中的 bounds 计算几何重叠，已排除父子关系（嵌套控件重叠是正常的）。
        无法从 dump 判断谁真正盖住谁（需要 elevation，dump 没有这个字段），只报告重叠事实。
      </p>
      <div class="overlap-list" id="overlapList"></div>
    </div>
  </div>
  <div id="toast"></div>
  <script id="payload" type="application/json">__DATA_JSON__</script>
  <script id="screenshotB64" type="text/plain">__SCREENSHOT_B64__</script>
  <script>
    const DATA = JSON.parse(document.getElementById('payload').textContent);
    const SCREEN_B64 = (document.getElementById('screenshotB64').textContent || '').trim();
    const treeEl = document.getElementById('tree');
    const detailEl = document.getElementById('detail');
    const metaLine = document.getElementById('metaLine');
    const toastEl = document.getElementById('toast');
    const refreshBtn = document.getElementById('btnRefresh');
    const byId = new Map();
    let selectedId = null;
    let screenImg = null;
    let screenReady = null;

    const I18N = {
      zh: {
        search: '搜索 id / text / class / desc…',
        expandAll: '展开全部',
        collapseAll: '折叠全部',
        expandLeaves: '展开有文案',
        screenOverlay: '截图选择控件',
        overlapCheck: '检测重叠控件',
        overlapTitle: '重叠的可点击控件',
        overlapNote: '仅按 dump 中的 bounds 计算几何重叠，已排除父子关系（嵌套控件重叠是正常的）。无法从 dump 判断谁真正盖住谁（需要 elevation，dump 没有这个字段），只报告重叠事实。',
        overlapEmpty: '没有发现几何重叠的可点击控件',
        overlapCountTpl: '共 {n} 组重叠',
        overlapArea: '重叠面积',
        overlapRatio: '占较小控件面积比例',
        locate: '定位',
        refresh: '获取最新图层',
        refreshing: '获取中…',
        copyPath: '复制节点路径',
        copyAI: '复制给 AI',
        copyTree: '复制整页精简结构',
        close: '关闭',
        emptyHint: '点击左侧节点。仅展示 uiautomator dump 中的真实字段。',
        overlayTitle: '点击截图上的区域可跳转并高亮对应节点',
        pickNodeFirst: '先点一个节点',
        emptyClipboard: '空内容',
        copied: '已复制',
        copiedAI: '已复制 AI 上下文',
        copiedTree: '已复制页面结构',
        noScreenshot: '本次未嵌入截图，无法反向选中',
        note: '仅展示 uiautomator dump 中的字段。textSize / 颜色 / 圆角 / background 等 paint 属性 dump 不提供，故不显示、不猜测。字号/圆角请查工程 layout 或 Layout Inspector；截图区仅为可选视觉对照。',
        btnCopyId: '复制 id',
        btnCopyText: '复制 text',
        btnCopyBounds: '复制 bounds',
        btnCopyCenter: '复制中心点',
        btnCopyTap: '复制 adb tap',
        btnCopyJson: '复制 dump JSON',
        labId: 'resource-id',
        labText: 'text',
        labDesc: 'content-desc',
        labHint: 'hint',
        labClass: 'class',
        labPackage: 'package',
        labBounds: 'bounds',
        labSize: 'size / center（由 bounds 计算）',
        labTap: 'adb tap（由 bounds 中心生成）',
        labStates: 'states（dump 中为 true 的项）',
        labIndex: 'index',
        labDepth: '嵌套深度',
        labSiblingOrder: '同级绘制顺序（第几个 / 共几个）',
        zOrderNote: '按 dump 中的兄弟顺序推断：序号越大通常越晚绘制、越可能盖在上层。如果代码声明了 elevation / translationZ，实际堆叠顺序会不同——dump 里没有这个字段，这里不冒充结论。',
        previewLab: '截图裁切预览（像素对照，非布局属性）',
        previewHint: '按 dump bounds 裁切 screencap，无圆角/色值/字号结论。',
        copyBtn: '复制',
      },
      en: {
        search: 'search id / text / class / desc…',
        expandAll: 'Expand all',
        collapseAll: 'Collapse all',
        expandLeaves: 'Expand meaningful',
        screenOverlay: 'Pick on screenshot',
        overlapCheck: 'Check overlaps',
        overlapTitle: 'Overlapping clickable views',
        overlapNote: 'Computed purely from bounds in the dump; ancestor-descendant pairs are excluded (nested clickable views overlapping is normal). The dump has no elevation field, so which view is actually on top cannot be determined — this only reports the geometric overlap.',
        overlapEmpty: 'No geometric overlap found among clickable views',
        overlapCountTpl: '{n} overlapping pair(s)',
        overlapArea: 'overlap area',
        overlapRatio: 'ratio of smaller view area',
        locate: 'Locate',
        refresh: 'Refresh layout',
        refreshing: 'Refreshing…',
        copyPath: 'Copy node path',
        copyAI: 'Copy for AI',
        copyTree: 'Copy page outline',
        close: 'Close',
        emptyHint: 'Click a node on the left. Only real uiautomator dump fields are shown.',
        overlayTitle: 'Click a region on the screenshot to jump to and highlight its node',
        pickNodeFirst: 'Select a node first',
        emptyClipboard: 'Nothing to copy',
        copied: 'Copied',
        copiedAI: 'AI context copied',
        copiedTree: 'Page outline copied',
        noScreenshot: 'No screenshot embedded this time, cannot pick on image',
        note: 'Only fields present in the uiautomator dump are shown. Paint attributes such as textSize / color / corner radius / background are not provided by dump, so nothing is guessed. Check project layout or Layout Inspector for those; the screenshot area is an optional visual reference only.',
        btnCopyId: 'Copy id',
        btnCopyText: 'Copy text',
        btnCopyBounds: 'Copy bounds',
        btnCopyCenter: 'Copy center',
        btnCopyTap: 'Copy adb tap',
        btnCopyJson: 'Copy dump JSON',
        labId: 'resource-id',
        labText: 'text',
        labDesc: 'content-desc',
        labHint: 'hint',
        labClass: 'class',
        labPackage: 'package',
        labBounds: 'bounds',
        labSize: 'size / center (derived from bounds)',
        labTap: 'adb tap (derived from bounds center)',
        labStates: 'states (true fields in dump)',
        labIndex: 'index',
        labDepth: 'nesting depth',
        labSiblingOrder: 'sibling paint order (nth of total)',
        zOrderNote: 'Inferred from sibling order in the dump: a higher index is usually drawn later and may sit on top. If the code declares elevation / translationZ, actual stacking can differ — the dump has no such field, so this is not stated as a conclusion.',
        previewLab: 'Screenshot crop preview (pixel reference, not layout data)',
        previewHint: 'Cropped from screencap using dump bounds; no corner/color/font-size conclusion.',
        copyBtn: 'Copy',
      },
    };
    let LANG = localStorage.getItem('uiTreeLang') === 'en' ? 'en' : 'zh';
    function t(key) { return (I18N[LANG] && I18N[LANG][key]) ?? key; }

    function applyI18n() {
      document.documentElement.lang = LANG === 'en' ? 'en' : 'zh-CN';
      document.querySelectorAll('[data-i18n]').forEach(el => {
        el.textContent = t(el.getAttribute('data-i18n'));
      });
      document.querySelectorAll('[data-i18n-ph]').forEach(el => {
        el.placeholder = t(el.getAttribute('data-i18n-ph'));
      });
      document.getElementById('btnLang').textContent = LANG === 'en' ? '中' : 'EN';
      if (!refreshBtn.disabled) refreshBtn.textContent = t('refresh');
      if (selectedId != null) {
        const n = byId.get(selectedId);
        if (n) renderDetail(n);
      }
    }

    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({
        '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
      })[c]);
    }

    function toast(msg) {
      toastEl.textContent = msg;
      toastEl.classList.add('show');
      clearTimeout(toast._t);
      toast._t = setTimeout(() => toastEl.classList.remove('show'), 1400);
    }

    async function copyText(text, label) {
      const v = text == null ? '' : String(text);
      if (!v) { toast(t('emptyClipboard')); return; }
      const done = t('copied') + (label ? ' · ' + label : '');
      try {
        await navigator.clipboard.writeText(v);
        toast(done);
      } catch (e) {
        const ta = document.createElement('textarea');
        ta.value = v;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
        toast(done);
      }
    }

    function bindCopyButtons(root) {
      root.querySelectorAll('[data-copy]').forEach(btn => {
        btn.addEventListener('click', () =>
          copyText(btn.getAttribute('data-copy'), btn.getAttribute('data-label')));
      });
    }

    function loadScreenshot() {
      if (!SCREEN_B64) return Promise.resolve(null);
      if (screenReady) return screenReady;
      screenReady = new Promise((resolve) => {
        const img = new Image();
        img.onload = () => { screenImg = img; resolve(img); };
        img.onerror = () => { screenImg = null; resolve(null); };
        img.src = 'data:image/png;base64,' + SCREEN_B64;
      });
      return screenReady;
    }

    function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }

    function scaleXY() {
      if (!screenImg) return { sx: 1, sy: 1 };
      let rootW = Number(DATA.meta.displayWidth) || 0;
      let rootH = Number(DATA.meta.displayHeight) || 0;
      const roots = DATA.roots || [];
      if ((!rootW || !rootH) && roots[0] && roots[0].boundsParsed) {
        rootW = roots[0].boundsParsed.right || rootW;
        rootH = roots[0].boundsParsed.bottom || rootH;
      }
      if (!rootW || !rootH) return { sx: 1, sy: 1 };
      return {
        sx: screenImg.naturalWidth / rootW,
        sy: screenImg.naturalHeight / rootH,
      };
    }

    /** 仅裁切截图像素预览；不计算色值/圆角/字号 */
    function cropPreviewCanvas(bp) {
      if (!screenImg || !bp || bp.width <= 0 || bp.height <= 0) return null;
      const { sx, sy } = scaleXY();
      let x = Math.round(bp.left * sx);
      let y = Math.round(bp.top * sy);
      let w = Math.max(1, Math.round(bp.width * sx));
      let h = Math.max(1, Math.round(bp.height * sy));
      x = clamp(x, 0, screenImg.naturalWidth - 1);
      y = clamp(y, 0, screenImg.naturalHeight - 1);
      w = clamp(w, 1, screenImg.naturalWidth - x);
      h = clamp(h, 1, screenImg.naturalHeight - y);
      const src = document.createElement('canvas');
      src.width = w;
      src.height = h;
      src.getContext('2d').drawImage(screenImg, x, y, w, h, 0, 0, w, h);
      const maxShow = 360;
      const m = Math.max(w, h);
      let showW = w, showH = h;
      if (m > maxShow) {
        const k = maxShow / m;
        showW = Math.max(1, Math.round(w * k));
        showH = Math.max(1, Math.round(h * k));
      }
      const show = document.createElement('canvas');
      show.width = showW;
      show.height = showH;
      show.getContext('2d').drawImage(src, 0, 0, showW, showH);
      return show;
    }

    function nodeSearchBlob(n) {
      return [
        n.class, n.classFull, n.resourceId, n.resourceIdShort,
        n.text, n.contentDesc, n.hint, n.bounds, n.package
      ].join('\n').toLowerCase();
    }

    function flags(n) {
      const f = [];
      if (n.clickable) f.push('<span class="flag clickable">clickable</span>');
      if (n.states && n.states.scrollable) f.push('<span class="flag">scroll</span>');
      if (n.states && n.states.checked) f.push('<span class="flag">checked</span>');
      if (n.states && n.states.enabled === false) f.push('<span class="flag">disabled</span>');
      return f.join('');
    }

    function summaryHtml(n) {
      let s = `<span class="cls">${esc(n.class)}</span>`;
      if (n.resourceIdShort) s += ` <span class="id">#${esc(n.resourceIdShort)}</span>`;
      else if (n.resourceId) s += ` <span class="id">${esc(n.resourceId)}</span>`;
      if (n.text) s += ` <span class="txt">"${esc(n.text.length > 40 ? n.text.slice(0,40)+'…' : n.text)}"</span>`;
      if (n.contentDesc) s += ` <span class="desc">desc=${esc(n.contentDesc)}</span>`;
      if (n.bounds) s += ` <span class="bnd">${esc(n.bounds)}</span>`;
      s += ' ' + flags(n);
      return s;
    }

    function buildDetails(n) {
      byId.set(n.id, n);
      const hasKids = n.children && n.children.length;
      const d = document.createElement('details');
      d.className = 'node' + (hasKids ? '' : ' leaf');
      d.dataset.id = String(n.id);
      // 默认全部展开，便于扫层级
      d.open = !!hasKids;
      const sum = document.createElement('summary');
      sum.innerHTML = summaryHtml(n);
      sum.addEventListener('click', () => selectNode(n.id));
      d.appendChild(sum);
      if (hasKids) {
        const wrap = document.createElement('div');
        wrap.className = 'kids';
        n.children.forEach(c => wrap.appendChild(buildDetails(c)));
        d.appendChild(wrap);
      }
      return d;
    }

    function selectNode(id) {
      selectedId = id;
      treeEl.querySelectorAll('details.node.selected').forEach(el => el.classList.remove('selected'));
      const el = treeEl.querySelector(`details.node[data-id="${id}"]`);
      if (el) el.classList.add('selected');
      const n = byId.get(id);
      if (n) renderDetail(n);
    }

    /**
     * 有 dump 原文才展示字段；空串 / 缺省不渲染，避免假「—」冒充数据。
     * @param {string} label
     * @param {string|null|undefined} value
     * @param {string} [copyLabel]
     * @param {boolean} [big]
     */
    function fieldIfPresent(label, value, copyLabel, big) {
      if (value == null) return '';
      const v = String(value);
      if (v === '') return '';
      return `
        <div class="field">
          <div class="lab">
            <span>${esc(label)}</span>
            <button type="button" data-copy="${esc(v)}" data-label="${esc(copyLabel || label)}">${esc(t('copyBtn'))}</button>
          </div>
          <div class="val ${big ? 'big' : ''}">${esc(v)}</div>
        </div>`;
    }

    function trueStatesList(n) {
      const s = n.states || {};
      const on = Object.keys(s).filter(k => s[k] === true);
      // enabled=false 是显式假值，仍是 dump 真实字段
      if (s.enabled === false) on.push('enabled=false');
      return on.length ? on.join(', ') : '';
    }

    async function renderDetail(n) {
      const bp = n.boundsParsed;
      const tap = bp ? `${bp.cx} ${bp.cy}` : '';
      // adb tap 由真实 bounds 中心推导，属于确定性命令而非猜测属性
      const adbTap = bp
        ? (DATA.meta.serial
            ? `adb -s ${DATA.meta.serial} shell input tap ${bp.cx} ${bp.cy}`
            : `adb shell input tap ${bp.cx} ${bp.cy}`)
        : '';
      const states = trueStatesList(n);
      const sizeLine = bp
        ? `${bp.width} × ${bp.height} px · center ${bp.cx},${bp.cy}`
        : '';
      const siblingLine = Number.isInteger(n.siblingCount) && n.siblingCount > 0
        ? `${n.siblingIndex + 1} / ${n.siblingCount}`
        : '';

      const dumpJson = JSON.stringify({
        class: n.classFull || n.class,
        'resource-id': n.resourceId || undefined,
        text: n.text || undefined,
        'content-desc': n.contentDesc || undefined,
        hint: n.hint || undefined,
        package: n.package || undefined,
        bounds: n.bounds || undefined,
        index: n.index || undefined,
        states: n.states || undefined,
      }, null, 2);

      detailEl.innerHTML = `
        <h2>${esc(n.class)} <span style="color:var(--muted);font-weight:400">#${n.id}</span></h2>
        <p class="note">${esc(t('note'))}</p>
        <div id="previewMount"></div>
        <div class="row-btns">
          ${n.resourceId ? `<button type="button" class="primary" data-copy="${esc(n.resourceId)}" data-label="id">${esc(t('btnCopyId'))}</button>` : ''}
          ${n.text ? `<button type="button" class="primary" data-copy="${esc(n.text)}" data-label="text">${esc(t('btnCopyText'))}</button>` : ''}
          ${n.bounds ? `<button type="button" class="primary" data-copy="${esc(n.bounds)}" data-label="bounds">${esc(t('btnCopyBounds'))}</button>` : ''}
          ${tap ? `<button type="button" class="primary" data-copy="${esc(tap)}" data-label="center">${esc(t('btnCopyCenter'))}</button>` : ''}
          ${adbTap ? `<button type="button" class="primary" data-copy="${esc(adbTap)}" data-label="adb tap">${esc(t('btnCopyTap'))}</button>` : ''}
          <button type="button" data-copy="${esc(dumpJson)}" data-label="dump JSON">${esc(t('btnCopyJson'))}</button>
        </div>
        ${fieldIfPresent(t('labId'), n.resourceId, 'id', true)}
        ${fieldIfPresent(t('labText'), n.text, 'text', true)}
        ${fieldIfPresent(t('labDesc'), n.contentDesc, 'desc')}
        ${fieldIfPresent(t('labHint'), n.hint, 'hint')}
        ${fieldIfPresent(t('labClass'), n.classFull || n.class, 'class')}
        ${fieldIfPresent(t('labPackage'), n.package, 'package')}
        ${fieldIfPresent(t('labBounds'), n.bounds, 'bounds')}
        ${fieldIfPresent(t('labSize'), sizeLine, 'size')}
        ${fieldIfPresent(t('labTap'), adbTap, 'adb tap')}
        ${fieldIfPresent(t('labStates'), states, 'states')}
        ${fieldIfPresent(t('labIndex'), n.index, 'index')}
        ${fieldIfPresent(t('labDepth'), n.depth, 'depth')}
        ${siblingLine ? `
        <div class="field">
          <div class="lab">
            <span>${esc(t('labSiblingOrder'))}</span>
            <button type="button" data-copy="${esc(siblingLine)}" data-label="${esc(t('labSiblingOrder'))}">${esc(t('copyBtn'))}</button>
          </div>
          <div class="val">${esc(siblingLine)}</div>
          <div class="val soft" style="padding-top:0">${esc(t('zOrderNote'))}</div>
        </div>` : ''}
      `;
      bindCopyButtons(detailEl);

      const mount = detailEl.querySelector('#previewMount');
      if (mount && SCREEN_B64 && bp) {
        await loadScreenshot();
        const canvas = cropPreviewCanvas(bp);
        if (canvas) {
          mount.innerHTML = `
            <div class="field">
              <div class="lab"><span>${esc(t('previewLab'))}</span></div>
              <div class="val soft" style="padding-bottom:0">${esc(t('previewHint'))}</div>
              <div class="preview-stage" id="previewStage"></div>
            </div>`;
          mount.querySelector('#previewStage').appendChild(canvas);
        }
        // 无 canvas 则不挂空字段
      }
    }

    function walk(n, fn, parentPath = []) {
      const path = parentPath.concat([n]);
      fn(n, path);
      (n.children || []).forEach(c => walk(c, fn, path));
    }

    function nodePathString(path) {
      return path.map(n => {
        if (n.resourceIdShort) return n.class + '#' + n.resourceIdShort;
        if (n.text) return n.class + '("' + n.text.slice(0, 20) + '")';
        return n.class;
      }).join(' > ');
    }

    function setAllOpen(open) {
      treeEl.querySelectorAll('details.node').forEach(d => {
        if (!d.classList.contains('leaf')) d.open = open;
      });
    }

    function expandInteresting() {
      treeEl.querySelectorAll('details.node').forEach(d => {
        const n = byId.get(Number(d.dataset.id));
        if (!n) return;
        const interesting = n.clickable || n.text || n.resourceId || n.contentDesc;
        d.open = interesting || (n.children && n.children.some(c =>
          c.clickable || c.text || c.resourceId));
      });
    }

    function applyFilter(q) {
      const query = (q || '').trim().toLowerCase();
      if (!query) {
        treeEl.querySelectorAll('details.node').forEach(d => d.classList.remove('hidden'));
        return;
      }
      const matchIds = new Set();
      const ancestorIds = new Set();
      function mark(n, ancestors) {
        const hit = nodeSearchBlob(n).includes(query);
        if (hit) {
          matchIds.add(n.id);
          ancestors.forEach(a => ancestorIds.add(a));
        }
        (n.children || []).forEach(c => mark(c, ancestors.concat([n.id])));
      }
      DATA.roots.forEach(r => mark(r, []));
      treeEl.querySelectorAll('details.node').forEach(d => {
        const id = Number(d.dataset.id);
        const show = matchIds.has(id) || ancestorIds.has(id);
        d.classList.toggle('hidden', !show);
        if (show && ancestorIds.has(id)) d.open = true;
      });
    }

    metaLine.textContent = [
      'device=' + (DATA.meta.serial || '?'),
      DATA.meta.pageName
        ? ('page=' + DATA.meta.pageName + (DATA.meta.page ? ' (' + DATA.meta.page + ')' : ''))
        : (DATA.meta.page ? 'page=' + DATA.meta.page : ''),
      DATA.meta.package ? ('pkg=' + DATA.meta.package) : '',
      'nodes=' + DATA.meta.nodeCount,
      'rotation=' + (DATA.meta.rotation ?? '?'),
      DATA.meta.keepAll ? 'mode=all' : 'mode=compact',
      DATA.meta.hasScreenshot ? 'preview=screenshot' : 'preview=none',
      DATA.meta.densityDpi ? (DATA.meta.densityDpi + 'dpi') : '',
      'attrs=dump-only',
      DATA.meta.generatedAt || ''
    ].filter(Boolean).join(' · ');

    const deviceSelect = document.getElementById('deviceSelect');

    if (!DATA.meta.live) refreshBtn.style.display = 'none';

    async function loadDeviceList() {
      if (!DATA.meta.live) return;
      try {
        const response = await fetch('/api/devices');
        const result = await response.json();
        const devices = result.devices || [];
        if (devices.length < 2) return;
        deviceSelect.innerHTML = devices
          .map(d => `<option value="${esc(d)}">${esc(d)}</option>`)
          .join('');
        deviceSelect.value = result.current || DATA.meta.serial || '';
        deviceSelect.classList.remove('hidden');
      } catch (e) {
        // 拿不到设备列表就只保留单设备刷新，不阻塞页面
      }
    }

    async function switchDevice(serial) {
      deviceSelect.disabled = true;
      try {
        const response = await fetch('/api/refresh?serial=' + encodeURIComponent(serial), { method: 'POST' });
        const result = await response.json();
        if (!response.ok || !result.ok) {
          throw new Error(result.error || ('HTTP ' + response.status));
        }
        window.location.reload();
      } catch (error) {
        deviceSelect.disabled = false;
        toast((LANG === 'en' ? 'Switch device failed: ' : '切换设备失败：') + error.message);
      }
    }

    async function refreshLatest() {
      refreshBtn.disabled = true;
      refreshBtn.textContent = t('refreshing');
      try {
        const response = await fetch('/api/refresh', { method: 'POST' });
        const result = await response.json();
        if (!response.ok || !result.ok) {
          throw new Error(result.error || ('HTTP ' + response.status));
        }
        window.location.reload();
      } catch (error) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = t('refresh');
        toast((LANG === 'en' ? 'Refresh failed: ' : '刷新失败：') + error.message);
      }
    }

    /** 单行节点摘要，格式与终端 ASCII 树一致，供"复制给 AI"/"复制整页结构"复用。 */
    function formatNodeLine(n) {
      const parts = [n.class];
      if (n.resourceId) parts.push('id=' + JSON.stringify(n.resourceId));
      if (n.text) parts.push('text=' + JSON.stringify(n.text));
      if (n.contentDesc) parts.push('desc=' + JSON.stringify(n.contentDesc));
      if (n.hint) parts.push('hint=' + JSON.stringify(n.hint));
      if (n.bounds) parts.push('bounds=' + n.bounds);
      const s = n.states || {};
      Object.keys(s).forEach(k => {
        if (s[k] === true || (k === 'enabled' && s[k] === false)) parts.push(k + '=' + s[k]);
      });
      // 只有同级不止一个时才标注顺序，避免每行都刷屏；深度已经靠 ASCII 缩进体现，不重复标。
      if (Number.isInteger(n.siblingCount) && n.siblingCount > 1) {
        parts.push('z=' + (n.siblingIndex + 1) + '/' + n.siblingCount);
      }
      return parts.join(' ');
    }

    function renderTreeLines(nodes, prefix) {
      const lines = [];
      nodes.forEach((n, i) => {
        const isLast = i === nodes.length - 1;
        lines.push(prefix + (isLast ? '└── ' : '├── ') + formatNodeLine(n));
        const kids = n.children || [];
        if (kids.length) {
          lines.push(...renderTreeLines(kids, prefix + (isLast ? '    ' : '│   ')));
        }
      });
      return lines;
    }

    function buildPageOutlineText() {
      const header = [
        'UI hierarchy',
        DATA.meta.pageName ? 'page=' + DATA.meta.pageName : '',
        DATA.meta.package ? 'package=' + DATA.meta.package : '',
      ].filter(Boolean).join(' ');
      return [header, ...renderTreeLines(DATA.roots, '')].join('\n');
    }

    /** 目标节点 + 父级路径 + 同级兄弟，供直接粘给 AI，而不是原始 dump JSON。 */
    function buildAIContext(id) {
      let path = null;
      DATA.roots.forEach(r => walk(r, (n, p) => { if (n.id === id) path = p; }));
      if (!path) return '';
      const target = path[path.length - 1];
      const parent = path.length >= 2 ? path[path.length - 2] : null;
      const siblings = parent ? (parent.children || []) : DATA.roots;
      const isEn = LANG === 'en';
      const lines = [];
      lines.push(isEn ? '# Android UI node context' : '# Android UI 节点上下文');
      const metaBits = [
        DATA.meta.pageName ? 'page=' + DATA.meta.pageName : '',
        DATA.meta.package ? 'package=' + DATA.meta.package : '',
      ].filter(Boolean).join(' ');
      if (metaBits) lines.push(metaBits);
      lines.push('');
      lines.push(isEn ? 'Target node:' : '目标节点:');
      lines.push('  ' + formatNodeLine(target));
      if (Number.isInteger(target.siblingCount) && target.siblingCount > 0) {
        lines.push(
          '  ' + (isEn ? 'depth=' : '嵌套深度=') + target.depth
          + ', ' + (isEn ? 'sibling paint order=' : '同级绘制顺序=')
          + (target.siblingIndex + 1) + '/' + target.siblingCount
          + (isEn
            ? ' (higher = usually drawn later/on top; real stacking may differ if elevation/translationZ is set, dump cannot confirm)'
            : '（数值越大通常越晚绘制/越可能在上层；如果代码声明了 elevation/translationZ，实际堆叠可能不同，dump 无法确认）')
        );
      }
      lines.push('');
      lines.push(isEn ? 'Ancestor path (root -> target):' : '父级路径（根 → 目标）:');
      path.forEach((n, i) => {
        lines.push('  '.repeat(i + 1) + formatNodeLine(n) + (i === path.length - 1 ? '  <== target' : ''));
      });
      lines.push('');
      lines.push(isEn ? 'Siblings (same parent):' : '同级兄弟（同一父节点下）:');
      siblings.forEach(n => {
        lines.push('  - ' + formatNodeLine(n) + (n.id === target.id ? '  <== target' : ''));
      });
      return lines.join('\n');
    }

    const overlayModal = document.getElementById('overlayModal');
    const overlayStage = document.getElementById('overlayStage');

    async function showOverlay() {
      if (!SCREEN_B64) { toast(t('noScreenshot')); return; }
      const img = await loadScreenshot();
      if (!img) { toast(t('noScreenshot')); return; }
      overlayModal.classList.remove('hidden');
      overlayStage.innerHTML = '';
      const shown = document.createElement('img');
      shown.src = img.src;
      overlayStage.appendChild(shown);
      shown.onload = () => requestAnimationFrame(() => placeOverlayBoxes(shown));
      if (shown.complete) requestAnimationFrame(() => placeOverlayBoxes(shown));
    }

    function placeOverlayBoxes(imgEl) {
      let rootW = Number(DATA.meta.displayWidth) || 0;
      let rootH = Number(DATA.meta.displayHeight) || 0;
      if ((!rootW || !rootH) && DATA.roots[0] && DATA.roots[0].boundsParsed) {
        rootW = DATA.roots[0].boundsParsed.right || rootW;
        rootH = DATA.roots[0].boundsParsed.bottom || rootH;
      }
      const rect = imgEl.getBoundingClientRect();
      if (!rootW || !rootH || !rect.width || !rect.height) return;
      const scaleX = rect.width / rootW;
      const scaleY = rect.height / rootH;
      const nodes = Array.from(byId.values())
        .filter(n => n.boundsParsed && n.boundsParsed.width > 0 && n.boundsParsed.height > 0)
        .sort((a, b) => (b.boundsParsed.width * b.boundsParsed.height) - (a.boundsParsed.width * a.boundsParsed.height));
      nodes.forEach(n => {
        const bp = n.boundsParsed;
        const box = document.createElement('div');
        box.className = 'overlay-box';
        box.style.left = Math.round(bp.left * scaleX) + 'px';
        box.style.top = Math.round(bp.top * scaleY) + 'px';
        box.style.width = Math.max(2, Math.round(bp.width * scaleX)) + 'px';
        box.style.height = Math.max(2, Math.round(bp.height * scaleY)) + 'px';
        box.title = formatNodeLine(n);
        box.addEventListener('click', (ev) => {
          ev.stopPropagation();
          hideOverlay();
          selectNode(n.id);
          const el = treeEl.querySelector(`details.node[data-id="${n.id}"]`);
          if (el) el.scrollIntoView({ block: 'center' });
        });
        overlayStage.appendChild(box);
      });
    }

    function hideOverlay() {
      overlayModal.classList.add('hidden');
      overlayStage.innerHTML = '';
    }

    let ancestorSets = null;
    function buildAncestorSets() {
      const sets = new Map();
      function walkSets(node, ancestors) {
        sets.set(node.id, new Set(ancestors));
        const withSelf = ancestors.concat([node.id]);
        (node.children || []).forEach(c => walkSets(c, withSelf));
      }
      DATA.roots.forEach(r => walkSets(r, []));
      return sets;
    }

    function isAncestorRelated(aId, bId) {
      if (!ancestorSets) ancestorSets = buildAncestorSets();
      const aAncestors = ancestorSets.get(aId);
      const bAncestors = ancestorSets.get(bId);
      return (aAncestors && aAncestors.has(bId)) || (bAncestors && bAncestors.has(aId));
    }

    function rectIntersectArea(a, b) {
      const left = Math.max(a.left, b.left);
      const top = Math.max(a.top, b.top);
      const right = Math.min(a.right, b.right);
      const bottom = Math.min(a.bottom, b.bottom);
      if (right <= left || bottom <= top) return 0;
      return (right - left) * (bottom - top);
    }

    /**
     * 只用 dump 里的 bounds 做几何相交计算，排除父子关系（嵌套是正常结构）。
     * 不推断谁盖住谁——dump 没有 elevation，那是猜测，不是事实。
     */
    function findClickableOverlaps() {
      const nodes = Array.from(byId.values()).filter(n =>
        n.clickable && n.boundsParsed && n.boundsParsed.width > 0 && n.boundsParsed.height > 0);
      const results = [];
      for (let i = 0; i < nodes.length; i++) {
        for (let j = i + 1; j < nodes.length; j++) {
          const a = nodes[i], b = nodes[j];
          if (isAncestorRelated(a.id, b.id)) continue;
          const area = rectIntersectArea(a.boundsParsed, b.boundsParsed);
          if (area <= 0) continue;
          const minArea = Math.min(
            a.boundsParsed.width * a.boundsParsed.height,
            b.boundsParsed.width * b.boundsParsed.height
          );
          const ratio = minArea > 0 ? area / minArea : 0;
          if (ratio < 0.05) continue; // 忽略仅边缘蹭到的极小重叠，减少噪音
          results.push({ a, b, area, ratio });
        }
      }
      results.sort((x, y) => y.ratio - x.ratio);
      return results;
    }

    function overlapNodeLabel(n) {
      if (n.resourceIdShort) return n.class + ' #' + n.resourceIdShort;
      if (n.text) return n.class + ' "' + (n.text.length > 24 ? n.text.slice(0, 24) + '…' : n.text) + '"';
      return n.class + ' #' + n.id;
    }

    function jumpToNode(id) {
      selectNode(id);
      const el = treeEl.querySelector(`details.node[data-id="${id}"]`);
      if (el) el.scrollIntoView({ block: 'center' });
    }

    const overlapModal = document.getElementById('overlapModal');
    const overlapListEl = document.getElementById('overlapList');

    function showOverlapCheck() {
      const results = findClickableOverlaps();
      overlapModal.classList.remove('hidden');
      if (!results.length) {
        overlapListEl.innerHTML = `<div class="empty">${esc(t('overlapEmpty'))}</div>`;
        return;
      }
      overlapListEl.innerHTML = results.map((r, i) => `
        <div class="overlap-item" data-index="${i}">
          <div class="pairline">A: ${esc(overlapNodeLabel(r.a))} · ${esc(r.a.bounds)}</div>
          <div class="pairline">B: ${esc(overlapNodeLabel(r.b))} · ${esc(r.b.bounds)}</div>
          <div class="stat">${esc(t('overlapArea'))} ${Math.round(r.area)} px² · ${esc(t('overlapRatio'))} ${(r.ratio * 100).toFixed(0)}%</div>
          <div class="btns">
            <button type="button" class="primary" data-jump="${r.a.id}">${esc(t('locate'))} A</button>
            <button type="button" class="primary" data-jump="${r.b.id}">${esc(t('locate'))} B</button>
          </div>
        </div>`).join('');
      overlapListEl.querySelectorAll('[data-jump]').forEach(btn => {
        btn.addEventListener('click', () => {
          hideOverlapCheck();
          jumpToNode(Number(btn.getAttribute('data-jump')));
        });
      });
    }

    function hideOverlapCheck() {
      overlapModal.classList.add('hidden');
    }

    (function fillTitle() {
      const short = DATA.meta.pageName || '';
      const full = DATA.meta.page || '';
      const h1 = document.getElementById('pageTitle');
      if (h1 && (short || full)) {
        h1.textContent = 'Android UI Tree · ' + (short || full);
      }
      if (short || full) {
        document.title = 'Android UI Tree · ' + (short || full)
          + ' · ' + (DATA.meta.serial || '');
      }
    })();

    DATA.roots.forEach(r => treeEl.appendChild(buildDetails(r)));
    loadScreenshot();
    applyI18n();
    loadDeviceList();

    document.getElementById('q').addEventListener('input', e => applyFilter(e.target.value));
    refreshBtn.addEventListener('click', refreshLatest);
    document.getElementById('btnExpand').addEventListener('click', () => setAllOpen(true));
    document.getElementById('btnCollapse').addEventListener('click', () => setAllOpen(false));
    document.getElementById('btnExpandLeaves').addEventListener('click', expandInteresting);
    document.getElementById('btnCopyPath').addEventListener('click', () => {
      if (selectedId == null) { toast(t('pickNodeFirst')); return; }
      let found = null;
      DATA.roots.forEach(r => walk(r, (n, path) => { if (n.id === selectedId) found = path; }));
      if (found) copyText(nodePathString(found), t('copyPath'));
    });
    document.getElementById('btnCopyAI').addEventListener('click', () => {
      if (selectedId == null) { toast(t('pickNodeFirst')); return; }
      const ctx = buildAIContext(selectedId);
      if (ctx) copyText(ctx, t('copiedAI'));
    });
    document.getElementById('btnCopyTree').addEventListener('click', () => {
      copyText(buildPageOutlineText(), t('copiedTree'));
    });
    document.getElementById('btnScreenOverlay').addEventListener('click', showOverlay);
    document.getElementById('btnOverlayClose').addEventListener('click', hideOverlay);
    overlayModal.addEventListener('click', e => { if (e.target === overlayModal) hideOverlay(); });
    document.getElementById('btnOverlapCheck').addEventListener('click', showOverlapCheck);
    document.getElementById('btnOverlapClose').addEventListener('click', hideOverlapCheck);
    overlapModal.addEventListener('click', e => { if (e.target === overlapModal) hideOverlapCheck(); });
    document.addEventListener('keydown', e => {
      if (e.key !== 'Escape') return;
      if (!overlayModal.classList.contains('hidden')) hideOverlay();
      if (!overlapModal.classList.contains('hidden')) hideOverlapCheck();
    });
    deviceSelect.addEventListener('change', () => switchDevice(deviceSelect.value));
    document.getElementById('btnLang').addEventListener('click', () => {
      LANG = LANG === 'en' ? 'zh' : 'en';
      localStorage.setItem('uiTreeLang', LANG);
      applyI18n();
    });

    let first = null;
    DATA.roots.forEach(r => walk(r, n => {
      if (!first && (n.resourceId || n.text || n.clickable)) first = n;
    }));
    if (first) selectNode(first.id);
  </script>
</body>
</html>
"""


def write_html(
    out_path: Path,
    forest: list[dict[str, Any]],
    *,
    serial: str,
    rotation: str | None,
    keep_all: bool,
    meta: dict[str, Any],
    screenshot_png: bytes | None = None,
    live: bool = False,
) -> None:
    page_title = meta.get("pageName") or meta.get("page") or serial
    payload = {
        "meta": {
            "serial": serial,
            "rotation": rotation,
            "keepAll": keep_all,
            "generatedAt": datetime.now().isoformat(timespec="seconds"),
            "nodeCount": sum(count_nodes(n) for n in forest),
            "hasScreenshot": bool(screenshot_png),
            "live": live,
            "attrPolicy": "dump-only",
            **meta,
        },
        "roots": forest,
    }
    data_json = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    b64 = base64.b64encode(screenshot_png).decode("ascii") if screenshot_png else ""
    page = (
        HTML_TEMPLATE.replace("__SERIAL__", html.escape(str(page_title)))
        .replace("__DATA_JSON__", data_json)
        .replace("__SCREENSHOT_B64__", b64)
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page, encoding="utf-8")


def hot_snapshot_command(args: argparse.Namespace, serial: str, out: Path) -> list[str]:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "-s",
        serial,
        "--out",
        str(out),
        "--no-open",
        "--live",
    ]
    if args.all:
        command.append("--all")
    if args.html_only:
        command.append("--html-only")
    if args.max_depth:
        command.extend(["--max-depth", str(args.max_depth)])
    if args.no_bounds:
        command.append("--no-bounds")
    if args.no_screenshot:
        command.append("--no-screenshot")
    return command


def want_hot(args: argparse.Namespace) -> bool:
    """默认热刷新；--once / --live / --stdin / --no-html / 管道输入 走一次性路径。"""
    if args.once or args.live or args.stdin or args.no_html:
        return False
    if not sys.stdin.isatty():
        return False
    return True


def serve_hot(args: argparse.Namespace) -> int:
    if args.stdin or args.no_html:
        print("热刷新需要连接 adb 设备，并且必须生成 HTML", file=sys.stderr)
        return 2

    serial = resolve_serial(args.serial)
    out = Path(args.out) if args.out else live_html_path(serial)
    if not out.is_absolute():
        out = Path.cwd() / out
    out = out.resolve()
    refresh_lock = threading.Lock()
    current = {"serial": serial}

    def refresh(target_serial: str = "") -> tuple[bool, str]:
        use_serial = target_serial or current["serial"]
        command = hot_snapshot_command(args, use_serial, out)
        try:
            result = subprocess.run(
                command,
                check=False,
                text=True,
                capture_output=True,
                timeout=90,
            )
        except subprocess.TimeoutExpired:
            return False, "刷新超时（90 秒）"
        detail = (result.stderr or result.stdout or "").strip()
        if result.returncode != 0 or not out.is_file():
            return False, detail[-4000:] or f"子进程退出码 {result.returncode}"
        current["serial"] = use_serial
        return True, detail

    ok, detail = refresh()
    if not ok:
        print(f"热刷新初始 dump 失败：\n{detail}", file=sys.stderr)
        return 1

    class HotHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            split = urlsplit(self.path)
            if split.path in ("/", "/index.html"):
                try:
                    body = out.read_bytes()
                except OSError as exc:
                    self.send_bytes(500, str(exc).encode(), "text/plain; charset=utf-8")
                    return
                self.send_bytes(200, body, "text/html; charset=utf-8")
                return
            if split.path == "/api/devices":
                try:
                    devices = list_devices()
                except SystemExit:
                    devices = []
                payload = {"devices": devices, "current": current["serial"]}
                self.send_bytes(
                    200,
                    json.dumps(payload, ensure_ascii=False).encode(),
                    "application/json; charset=utf-8",
                )
                return
            self.send_bytes(404, b"Not found", "text/plain; charset=utf-8")

        def do_POST(self) -> None:
            split = urlsplit(self.path)
            if split.path != "/api/refresh":
                self.send_bytes(404, b"Not found", "text/plain; charset=utf-8")
                return
            target_serial = (parse_qs(split.query).get("serial") or [""])[0].strip()
            with refresh_lock:
                refreshed, message = refresh(target_serial)
            payload = {"ok": refreshed, "serial": current["serial"]}
            if not refreshed:
                payload["error"] = message
            self.send_bytes(
                200 if refreshed else 500,
                json.dumps(payload, ensure_ascii=False).encode(),
                "application/json; charset=utf-8",
            )

    server = ThreadingHTTPServer(("127.0.0.1", args.port), HotHandler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print(f"# device={serial}", file=sys.stderr)
    print(f"# 热刷新 HTML: {out}", file=sys.stderr)
    print(f"# 打开页面: {url}", file=sys.stderr)
    print("# 页面内点击“获取最新图层”；Ctrl-C 停止服务。", file=sys.stderr)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n# 热刷新服务已停止", file=sys.stderr)
    finally:
        server.server_close()
    return 0


def main() -> int:
    args = parse_args()
    if args.no_html and (args.html or args.html_only or args.out):
        print("--no-html 不能和 --html、--html-only 或 --out 同时使用", file=sys.stderr)
        return 2
    # 默认热刷新；--once / --live / --stdin / --no-html 才走一次性路径。
    want_html = not args.no_html
    if want_hot(args) or args.hot:
        if args.once:
            print("--once 与 --hot 不能同时使用", file=sys.stderr)
            return 2
        return serve_hot(args)

    try:
        xml_text, serial = load_xml(args)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"获取 UI 失败: {exc}", file=sys.stderr)
        return 1

    if args.raw:
        print(xml_text, file=sys.stderr)

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as error:
        print(f"无法解析 UIAutomator XML: {error}", file=sys.stderr)
        return 1

    root = resolve_hierarchy_root(root)
    rotation = root.attrib.get("rotation")
    children = flattened_children(root, args.all)

    page_info: dict[str, str] = {}
    if serial and serial != "stdin":
        try:
            page_info = get_current_page(serial)
        except Exception as exc:
            print(f"# page 解析跳过: {exc}", file=sys.stderr)
    # dump 节点上的 package 可作兜底
    if not page_info.get("package"):
        for child in children:
            pkg = child.attrib.get("package") or ""
            if pkg:
                page_info.setdefault("package", pkg)
                break

    if page_info:
        page_line = "# page={name}  component={comp}  package={pkg}".format(
            name=page_info.get("pageName") or page_info.get("page") or "?",
            comp=page_info.get("component") or page_info.get("page") or "?",
            pkg=page_info.get("package") or "?",
        )
        print(page_line, file=sys.stderr)

    if not args.html_only:
        header_parts = ["UI hierarchy"]
        if page_info.get("pageName") or page_info.get("page"):
            header_parts.append(
                f"page={page_info.get('pageName') or page_info.get('page')}"
            )
        if page_info.get("package"):
            header_parts.append(f"package={page_info['package']}")
        if rotation:
            header_parts.append(f"rotation={rotation}")
        print(" ".join(header_parts))
        for index, child in enumerate(children):
            for line in render_text(child, "", index == len(children) - 1, 1, args):
                print(line)

    if want_html:
        counter = [0]
        forest = [
            build_node_dict(c, args.all, counter, 0, i, len(children))
            for i, c in enumerate(children)
        ]
        out = Path(args.out) if args.out else default_html_path(serial)
        if not out.is_absolute():
            out = Path.cwd() / out

        screenshot: bytes | None = None
        display_meta: dict[str, Any] = dict(page_info)
        if not args.no_screenshot and serial and serial != "stdin":
            try:
                screenshot = capture_screenshot(serial)
                display_meta.update(parse_wm_metrics(serial))
            except SystemExit:
                raise
            except Exception as exc:
                print(f"# screenshot/metrics 跳过: {exc}", file=sys.stderr)

        if forest and forest[0].get("boundsParsed"):
            # root bounds 与截图同属「当前旋转后」的坐标系，优先于 wm size。
            bp = forest[0]["boundsParsed"]
            if bp.get("right"):
                display_meta["displayWidth"] = bp["right"]
            if bp.get("bottom"):
                display_meta["displayHeight"] = bp["bottom"]

        write_html(
            out,
            forest,
            serial=serial,
            rotation=rotation,
            keep_all=args.all,
            meta=display_meta,
            screenshot_png=screenshot,
            live=args.live,
        )
        abs_out = out.resolve()
        print(f"\n# HTML: {abs_out}", file=sys.stderr)
        print(f"# file://{abs_out}", file=sys.stderr)
        print("# 策略: dump-only（无字号/颜色/圆角猜测）", file=sys.stderr)
        if not args.no_open:
            webbrowser.open(abs_out.as_uri())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
