"""极简 ``.env`` 加载器（仅用标准库，不引入 python-dotenv）。

设计要点：
- **加载顺序**：终端已存在的环境变量 > ``backend/.env`` > 仓库根 ``.env``。
  实现上先解析成字典（后者覆盖前者），最后统一用
  ``os.environ.setdefault`` 落盘——因此终端显式传入的值永远优先级最高，
  不会被 ``.env`` 覆盖。
- **解析规则**：逐行 ``KEY=VALUE``；跳过空行与 ``#`` 注释；去掉值首尾的
  成对引号（``"`` 或 ``'``）；``export KEY=VALUE`` 前缀一并容忍。
- **不打印任何值**：本模块只负责注入环境变量，绝不把 Key 写进日志。

仓库根路径由本文件位置推导：``backend/app/env.py`` → 上溯两级即仓库根。
"""

from __future__ import annotations

import os
from pathlib import Path

# 仓库根 = backend/app/env.py 的上两级。
_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_DIR = Path(__file__).resolve().parents[1]

# 加载的候选文件，按优先级从低到高排列（后加载的覆盖先加载的）。
_ENV_FILES = (_REPO_ROOT / ".env", _BACKEND_DIR / ".env")


def parse_env_file(text: str) -> dict[str, str]:
    """解析 ``.env`` 文本，返回键值字典（忽略空行、注释与非法行）。"""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        # 去掉成对引号；不配对的引号原样保留（避免误改内容）。
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        result[key] = value
    return result


def env_flag(key: str, default: bool) -> bool:
    """读取布尔型环境变量：``0/false/no/off`` 为假，``1/true/yes/on`` 为真。

    缺失或无法识别时回退 ``default``。开关类配置绝不能因为拼错就静默翻转
    行为，所以无法识别一律当"未配置"处理，而不是当"假"处理。

    这是全项目唯一的布尔环境变量解析器：``translator`` 与 ``main`` 都从这里取，
    免得每个 worker 各写一份口径不一致的副本。
    """
    raw = (os.environ.get(key) or "").strip().lower()
    if not raw:
        return default
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return default


def load_dotenv(*, files: tuple[Path, ...] = _ENV_FILES) -> dict[str, str]:
    """加载 ``.env`` 到 ``os.environ``，返回本次实际注入的键值。

    只注入终端尚未设置的变量（``setdefault``），因此终端显式配置永远胜出。
    """
    merged: dict[str, str] = {}
    for path in files:
        try:
            if not path.is_file():
                continue
            merged.update(parse_env_file(path.read_text(encoding="utf-8")))
        except OSError:
            # 读取失败不应阻断服务启动：终端环境变量仍可正常使用。
            continue

    injected: dict[str, str] = {}
    for key, value in merged.items():
        if key in os.environ:
            continue
        os.environ[key] = value
        injected[key] = value
    return injected
