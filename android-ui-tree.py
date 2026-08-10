#!/usr/bin/env python3
"""兼容入口：直接 `python3 android-ui-tree.py` 运行，无需先 pip install。

真正的实现在 android_ui_tree.py（下划线，可被当作 Python 模块 import，
供 pyproject.toml 的 console_scripts 入口和 pipx/uvx 安装使用）。
"""

from android_ui_tree import main

if __name__ == "__main__":
    raise SystemExit(main())
