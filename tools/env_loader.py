# _*_ coding : utf-8 _*_
"""把项目根的 ``.env`` 读进 ``os.environ`` — **只给入口程序用, 测试永不加载**.

为什么不直接在 ``config.py`` 里无条件 dotenv
单测会 `import api.server` / `import config`. 如果 ``.env`` 在 import 期被无条件
加载, 里面配的真实 API Key 会让整套用例真的拨出去 —— 又慢、又花钱、还 flaky
(外部服务抖动 → 随机失败). 所以这里**检测到 pytest 就直接返回**, 与 import
顺序无关, 免疫 ``conftest`` 与 test module 的加载次序.

用法 (只在入口程序最顶部调一次, 幂等):
    from tools.env_loader import load_env
    load_env()

支持的环境变量写法 (``.env`` 里):
    LC_LLM_API_KEY=sk-xxxx
    OPENAI_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"
    # 井号开头的整行注释会被忽略
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Dict, Optional, Union

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = _PROJECT_ROOT / ".env"

_loaded = False


def _parse_simple(text: str) -> Dict[str, str]:
    """没有 python-dotenv 时的极简解析: KEY=value / export KEY=value / 注释.

    只处理单行、无多行值的情况 —— 够覆盖 .env 的常规写法, 且零依赖.
    """
    out: Dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def load_env(path: Optional[Union[str, Path]] = None,
             override: bool = False) -> bool:
    """加载 ``.env``; 返回是否真的读到了文件.

    Args:
        path:     ``.env`` 路径, 默认项目根下的 ``.env``.
        override: 默认 False —— **已存在的环境变量优先**, 也就是命令行
                  ``export`` 的值能压过 ``.env`` 里的值 (CI/临时覆盖靠它).

    Note:
        在 pytest 进程里恒返回 False, 这是有意为之, 见模块 docstring.
    """
    global _loaded
    if _loaded:                      # 幂等: 入口可能被多次调用
        return False
    _loaded = True

    if "pytest" in sys.modules:      # 测试环境: 一律不加载
        return False

    env_path = Path(path) if path else DEFAULT_ENV_FILE
    if not env_path.is_file():
        return False

    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=override)
        return True
    except ImportError:
        pass

    for key, val in _parse_simple(env_path.read_text(encoding="utf-8")).items():
        if override or key not in os.environ:
            os.environ[key] = val
    return True
