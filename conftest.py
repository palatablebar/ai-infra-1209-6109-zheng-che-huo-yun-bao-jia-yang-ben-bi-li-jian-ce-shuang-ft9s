"""Pytest 引导：将 src/ 加入 sys.path，使仓库在未安装包、未设置 PYTHONPATH 时
也能直接 `pytest` 收集 tests/ 下的用例（与 RUNNING.md 的 PYTHONPATH=src 约定等价）。

unittest 发现流程不读取本文件；其官方运行方式仍为
`PYTHONPATH=src python3 -m unittest discover -s tests`。
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
