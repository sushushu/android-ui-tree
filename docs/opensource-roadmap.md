# 开源准备清单与优先级

记录 `android-ui-tree` 开源前需要补充的内容和功能，按优先级排列。定位：轻量替代系统 tools，方便安卓新手看控件名字、层级，方便复制给 AI 修改。

## P0 · 阻断项（不做就不能发布）

- **清理敏感数据，禁止带入新仓库**
  `ui-tree-html/ui-tree-live-emulator-5554.html`、`ui-tree-html/ui-tree-live-66918166475552.html` 中含真实设备截图（base64）和真实包名 `com.fenzhidao.selfstudy.launcher`。当前是 untracked 状态、从未提交，纯属侥幸。开源时新建全新仓库（不带旧 git history），只迁移 `android-ui-tree.py` 和 `README.md`，不迁移 `ui-tree-html/`、`__pycache__/`。
- **独立仓库**
  把 `docs/android-ui-tree` 从内部私有仓库 `NiuTongXueDocs`（含合同 PDF、客户 PRD）中彻底拆出，新建干净的独立 Git 仓库。
- **`.gitignore`**
  ```
  __pycache__/
  *.pyc
  ui-tree-html/
  .DS_Store
  ```
- **`LICENSE`**
  加 MIT license，否则法律上没人敢用。

## P1 · 核心功能（决定这个工具能不能立住）

定位里最重要的四个字是"复制给 AI"，但现在的复制功能是为人设计的，不是为 AI 输入设计的。这四项是差异化卖点，优先级最高：

1. **"复制给 AI"专用按钮**
   现在能复制的是单个字段（id / text / bounds / dump JSON）。需要一键生成一段可直接粘给 AI 的极简上下文：节点自身 + 父级路径 + 同级兄弟，而不是原始 dump JSON。
2. **"复制整页精简结构"按钮**
   CLI 已经有 ASCII 树输出逻辑，但 HTML 页面上没有对应按钮。新手常见需求是把整个页面结构一次性丢给 AI，不应该还要打开终端。
3. **截图反向选中（点图找控件）**
   现在截图预览是"选中节点 → 裁出像素"的单向流程。应支持在完整截图上叠一层可点击的透明 bounds 蒙层，点击截图直接跳转、高亮对应树节点。这是新手看不懂树时最自然的操作路径。
4. **HTML 界面中英双语切换**
   不做两份模板、不加 `--lang` 参数。在 JS 里维护一个 `i18n = { zh: {...}, en: {...} }` 字典 + 一个"中/EN"切换按钮，写 `localStorage` 记住选择，同一份 HTML 运行时切换。

## P2 · 开源工程基础设施

- **`pyproject.toml`**，配置 entry point，支持 `pipx install` / `uvx android-ui-tree` 一行命令运行，不用 clone。这是"轻量"这个定位能不能兑现的关键。
- **README 双语**：`README.md`（中文，默认）+ `README.en.md`（英文），顶部互相加语言切换链接。
- **GitHub Actions CI**：跑 `py_compile` + `pytest`。文件里全是纯函数（`parse_bounds`、`short_class`、`is_content_leaf` 等），写单测成本低、收益高。
- **单元测试**：覆盖上述纯函数。
- **`CHANGELOG.md`**：记录版本变化，方便别人判断能不能升级。
- **首屏截图或 GIF**：README 没有图，没人愿意读到第二屏。
- **CLI 错误提示轻量双语**：中文为主，关键报错加一句英文，不用做完整 i18n。

## P3 · 增强功能（锦上添花，不阻塞发布）

- **自动轮询刷新**：可开关的定时 `/api/refresh`，默认关闭，避免拖垮设备。
- **多设备下拉切换**：`meta.serial` 已在 payload 里，加下拉框 + `/api/refresh?serial=xxx` 路由即可切换设备，不用重启服务。

## 明确不做（避免过度设计）

- 不加 UiSelector / Espresso 代码生成——服务对象是"新手 + AI"，不是自动化测试工程师，做了会让工具变得四不像。
- 不支持 iOS——工具名字就叫 Android UI Tree，只做好一件事。
- 不在截图上推算色值、字号、圆角——README 已明确"dump-only，不猜测"的原则，这是好品味，不能自己打自己脸。
