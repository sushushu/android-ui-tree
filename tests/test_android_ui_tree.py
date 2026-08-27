"""纯函数单元测试：只覆盖不依赖 adb / 网络的逻辑。"""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET

import pytest

import android_ui_tree as uit


def make_node(**attrs: str) -> ET.Element:
    return ET.Element("node", attrs)


class TestParseBounds:
    def test_valid_bounds(self) -> None:
        result = uit.parse_bounds("[100,200][300,260]")
        assert result == {
            "left": 100,
            "top": 200,
            "right": 300,
            "bottom": 260,
            "width": 200,
            "height": 60,
            "cx": 200,
            "cy": 230,
        }

    def test_empty_bounds_returns_none(self) -> None:
        assert uit.parse_bounds("") is None

    def test_malformed_bounds_returns_none(self) -> None:
        assert uit.parse_bounds("not-bounds") is None
        assert uit.parse_bounds("[abc,def][1,2]") is None


class TestShortClass:
    def test_strips_package_prefix(self) -> None:
        assert uit.short_class("android.widget.TextView") == "TextView"

    def test_no_dot_returns_as_is(self) -> None:
        assert uit.short_class("TextView") == "TextView"

    def test_empty_returns_unknown(self) -> None:
        assert uit.short_class("") == "Unknown"


class TestHasIdentity:
    def test_true_when_resource_id_present(self) -> None:
        node = make_node(**{"resource-id": "com.app:id/btn"})
        assert uit.has_identity(node) is True

    def test_true_when_text_present(self) -> None:
        node = make_node(text="登录")
        assert uit.has_identity(node) is True

    def test_false_when_nothing_present(self) -> None:
        node = make_node(**{"class": "android.widget.FrameLayout"})
        assert uit.has_identity(node) is False


class TestIsInteractive:
    def test_true_when_clickable(self) -> None:
        node = make_node(clickable="true")
        assert uit.is_interactive(node) is True

    def test_false_when_all_false(self) -> None:
        node = make_node(clickable="false", scrollable="false")
        assert uit.is_interactive(node) is False


class TestIsContentLeaf:
    def test_true_for_leaf_textview(self) -> None:
        node = make_node(**{"class": "android.widget.TextView"})
        assert uit.is_content_leaf(node) is True

    def test_false_when_has_children(self) -> None:
        node = make_node(**{"class": "android.widget.TextView"})
        ET.SubElement(node, "node")
        assert uit.is_content_leaf(node) is False

    def test_false_for_non_content_class(self) -> None:
        node = make_node(**{"class": "android.widget.FrameLayout"})
        assert uit.is_content_leaf(node) is False


class TestShouldShow:
    def test_keep_all_always_true(self) -> None:
        node = make_node(**{"class": "android.widget.FrameLayout"})
        assert uit.should_show(node, keep_all=True) is True

    def test_plain_container_hidden_by_default(self) -> None:
        node = make_node(**{"class": "android.widget.FrameLayout"})
        assert uit.should_show(node, keep_all=False) is False

    def test_identity_node_shown(self) -> None:
        node = make_node(**{"class": "android.view.View", "text": "hi"})
        assert uit.should_show(node, keep_all=False) is True


class TestFlattenedChildren:
    def test_collapses_anonymous_containers(self) -> None:
        root = make_node(**{"class": "android.widget.FrameLayout"})
        wrapper = ET.SubElement(root, "node", {"class": "android.widget.LinearLayout"})
        leaf = ET.SubElement(
            wrapper, "node", {"class": "android.widget.TextView", "text": "hi"}
        )
        result = uit.flattened_children(root, keep_all=False)
        assert result == [leaf]

    def test_keep_all_preserves_structure(self) -> None:
        root = make_node(**{"class": "android.widget.FrameLayout"})
        wrapper = ET.SubElement(root, "node", {"class": "android.widget.LinearLayout"})
        result = uit.flattened_children(root, keep_all=True)
        assert result == [wrapper]


class TestFormatNode:
    def test_includes_identity_and_state_fields(self) -> None:
        node = make_node(**{
            "class": "android.widget.Button",
            "resource-id": "com.app:id/login",
            "text": "登录",
            "clickable": "true",
            "enabled": "true",
            "bounds": "[0,0][10,10]",
        })
        line = uit.format_node(node, include_bounds=True)
        assert "Button" in line
        assert 'id="com.app:id/login"' in line
        assert 'text="登录"' in line
        assert "clickable=true" in line
        assert "bounds=[0,0][10,10]" in line

    def test_excludes_bounds_when_disabled(self) -> None:
        node = make_node(**{"class": "android.widget.Button", "bounds": "[0,0][10,10]"})
        line = uit.format_node(node, include_bounds=False)
        assert "bounds" not in line


class TestNormalizeActivityComponent:
    def test_relative_activity_name(self) -> None:
        pkg, act_full, component = uit._normalize_activity_component(
            "com.example.app", ".MainActivity"
        )
        assert pkg == "com.example.app"
        assert act_full == "com.example.app.MainActivity"
        assert component == "com.example.app/.MainActivity"

    def test_fully_qualified_activity_name(self) -> None:
        pkg, act_full, component = uit._normalize_activity_component(
            "com.example.app", "com.example.app.ui.MainActivity"
        )
        assert act_full == "com.example.app.ui.MainActivity"
        assert component == "com.example.app/com.example.app.ui.MainActivity"


class TestParseActivityFromDumpsysText:
    def test_extracts_from_current_focus_line(self) -> None:
        text = (
            "  mCurrentFocus=Window{abc u0 com.example.app/com.example.app.MainActivity}"
        )
        parsed = uit._parse_activity_from_dumpsys_text(text)
        assert parsed is not None
        assert parsed["package"] == "com.example.app"
        assert parsed["activity"] == "com.example.app.MainActivity"
        assert parsed["activityShort"] == "MainActivity"

    def test_returns_none_for_empty_text(self) -> None:
        assert uit._parse_activity_from_dumpsys_text("") is None

    def test_returns_none_when_no_pattern_matches(self) -> None:
        assert uit._parse_activity_from_dumpsys_text("no useful data here") is None


class TestBuildNodeDictZOrder:
    def test_depth_and_sibling_order_from_flattened_structure(self) -> None:
        root = make_node(**{"class": "android.widget.FrameLayout", "bounds": "[0,0][100,100]"})
        first = ET.SubElement(
            root, "node", {"class": "android.widget.TextView", "text": "a", "bounds": "[0,0][10,10]"}
        )
        second = ET.SubElement(
            root, "node", {"class": "android.widget.TextView", "text": "b", "bounds": "[0,0][10,10]"}
        )
        counter = [0]
        tree = uit.build_node_dict(root, keep_all=False, counter=counter, depth=0, sibling_index=0, sibling_count=1)
        assert tree["depth"] == 0
        assert tree["siblingIndex"] == 0
        assert tree["siblingCount"] == 1
        assert len(tree["children"]) == 2
        assert tree["children"][0]["depth"] == 1
        assert tree["children"][0]["siblingIndex"] == 0
        assert tree["children"][0]["siblingCount"] == 2
        assert tree["children"][1]["siblingIndex"] == 1
        assert tree["children"][1]["siblingCount"] == 2


class TestCountNodes:
    def test_counts_self_and_descendants(self) -> None:
        tree = {"id": 1, "children": [{"id": 2, "children": []}, {"id": 3, "children": []}]}
        assert uit.count_nodes(tree) == 3


class TestDumpUiXml:
    def test_uses_valid_xml_when_dump_reports_idle_failure(self, monkeypatch, capsys) -> None:
        valid_xml = (
            "<hierarchy rotation=\"0\"><node class=\"android.widget.TextView\" "
            "text=\"登录\" /></hierarchy>"
        )
        calls: list[tuple[str, ...]] = []

        def fake_run_adb(serial: str, *args: str, check: bool = True):
            calls.append(args)
            if args[:3] == ("shell", "rm", "-f"):
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[:3] == ("shell", "uiautomator", "dump"):
                return subprocess.CompletedProcess(
                    args, 137, "", "ERROR: could not get idle state."
                )
            return subprocess.CompletedProcess(args, 0, valid_xml, "")

        monkeypatch.setattr(uit, "run_adb", fake_run_adb)
        xml_text, serial = uit.dump_ui_xml("test-device")

        assert xml_text == valid_xml
        assert serial == "test-device"
        assert calls[0] == ("shell", "rm", "-f", uit.REMOTE_DUMP)
        assert "继续使用" in capsys.readouterr().err

    def test_rejects_invalid_xml_after_dump_failure(self, monkeypatch) -> None:
        def fake_run_adb(serial: str, *args: str, check: bool = True):
            if args[:3] == ("shell", "rm", "-f"):
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[:3] == ("shell", "uiautomator", "dump"):
                return subprocess.CompletedProcess(args, 1, "", "permission denied")
            return subprocess.CompletedProcess(args, 0, "not xml", "")

        monkeypatch.setattr(uit, "run_adb", fake_run_adb)
        with pytest.raises(SystemExit) as error:
            uit.dump_ui_xml("test-device")

        assert error.value.code == 1

    def test_accepts_successful_dump_when_cleanup_fails(self, monkeypatch) -> None:
        valid_xml = "<hierarchy rotation=\"0\"><node /></hierarchy>"

        def fake_run_adb(serial: str, *args: str, check: bool = True):
            if args[:3] == ("shell", "rm", "-f"):
                return subprocess.CompletedProcess(args, 1, "", "permission denied")
            if args[:3] == ("shell", "uiautomator", "dump"):
                return subprocess.CompletedProcess(
                    args, 0, "UI hierchary dumped to: " + uit.REMOTE_DUMP, ""
                )
            return subprocess.CompletedProcess(args, 0, valid_xml, "")

        monkeypatch.setattr(uit, "run_adb", fake_run_adb)
        xml_text, serial = uit.dump_ui_xml("test-device")

        assert xml_text == valid_xml
        assert serial == "test-device"
