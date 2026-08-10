# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/) 格式。

## [Unreleased]

### Added

- 详情面板新增「嵌套深度」「同级绘制顺序」字段：由折叠后的真实树结构算出（不是猜测），
  同级顺序号越大通常越晚绘制、越可能盖在上层；明确标注 elevation / translationZ 会改变
  实际堆叠、dump 里没有这个字段、这里不冒充结论。「复制给 AI」/「复制整页精简结构」在
  同级数 > 1 时会附带 `z=第几个/共几个` 标记。
  （评估过 iOS LookIn 式的圆角/阴影/颜色能力：那需要往目标进程注入 debug agent 读
  View/Layer 真实对象，要求 app debuggable，工程量和"轻量 adb 工具"定位不匹配，
  且用截图去猜圆角/阴影本质是编造数据，与 dump-only 原则冲突，故不做。）
- 「检测重叠控件」按钮：按 dump bounds 做几何相交计算，找出彼此重叠的可点击控件，
  自动排除父子嵌套关系（避免把正常的嵌套结构误报成 bug），结果列表可一键跳转定位。
  同样不推断谁盖住谁——只报告几何重叠这一事实。
- HTML 页面右上角新增 GitHub 图标，固定链接到项目仓库。
- README 顶部补上首屏预览图（`docs/images/preview.png`）。

### Fixed

- 截图裁切预览坐标错位：横竖屏旋转后 `wm size` 报的是物理原生方向分辨率，和
  uiautomator bounds 所在的「当前旋转后」坐标系不一致，导致裁切位置整体错位
  （例如点返回按钮却裁出无关背景）。现在统一以 UI 树 root 节点的真实 bounds
  作为显示尺寸的唯一来源，不再依赖 `wm size`。

### Added

- HTML 页面新增设备下拉框（多台 adb 设备时显示）：热刷新模式下可直接切换设备，
  不用重启服务；后端 `/api/refresh` 支持 `?serial=` 切换目标设备，
  新增 `/api/devices` 返回当前在线设备列表。

- HTML 页面新增「复制给 AI」按钮：一键生成目标节点 + 父级路径 + 同级兄弟的精简上下文，替代原始 dump JSON。
- HTML 页面新增「复制整页精简结构」按钮：在浏览器内直接复制与终端一致的 ASCII 树。
- 截图反向选中：在完整截图上叠加透明 bounds 蒙层，点击截图区域可跳转并高亮对应树节点。
- HTML 页面中英双语切换（右上角按钮），选择通过 `localStorage` 记住。
- `pyproject.toml`：支持 `pip install -e .` / `pipx install` / `uvx android-ui-tree` 安装为 `android-ui-tree` 命令。
- 单元测试覆盖纯函数（`parse_bounds`、`short_class`、`is_content_leaf` 等）与 GitHub Actions CI。
- `LICENSE`（MIT）与 `.gitignore`。

### Changed

- 核心实现从 `android-ui-tree.py` 迁移到可 import 的 `android_ui_tree.py`；`android-ui-tree.py` 保留为兼容入口，
  `python3 android-ui-tree.py -s <serial>` 用法不变。

## [0.1.0] - 初始版本

- adb dump 转终端树。
- 本地热刷新 HTML：可搜索、可折叠、支持复制 id / text / bounds / 中心点 / adb tap / dump JSON。
- 截图裁切预览（按 bounds 裁切 screencap，不猜测颜色/圆角/字号）。
