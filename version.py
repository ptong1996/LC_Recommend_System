"""系统版本号 —— 单一事实来源 (single source of truth).

**改版本只改这一个文件**, 其它地方一律从这里取, 避免出现
"包根写 0.2.0、API 写 0.7.0" 这种对不上的情况:

    __init__.py      →  from version import __version__      (包对外版本)
    api/server.py    →  APP_VERSION = __version__            (FastAPI app.version)
    api/routes.py    →  GET /api/health 回显 __version__     (运行时自证)
    README.md        →  顶部版本行                            (文档)
"""
from __future__ import annotations

__version__ = "0.11.1"

# 版本代号 — 与 README 副标题、api/routes.py 模块注释保持一致
VERSION_NAME = "产品经理版"

# 对外展示用的一行 (CLI banner / 健康检查)
VERSION_LINE = f"v{__version__} ({VERSION_NAME})"
