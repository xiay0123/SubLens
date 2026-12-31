"""SubLens 全局配置与路径管理。"""

from __future__ import annotations

import os
import json
from pathlib import Path

APP_NAME = "SubLens"
VERSION = "1.0.0"

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _default_home() -> Path:
    """工具/模型/缓存的根目录。

    优先读取 SUBLENS_HOME 环境变量；Windows 下默认放到
    E:\\repository\\SubLens（用户指定），其他平台放到 ~/.sublens。
    """
    env = os.environ.get("SUBLENS_HOME")
    if env:
        return Path(env).expanduser()
    if os.name == "nt" and Path("E:/").exists():
        return Path("E:/repository/SubLens")
    return Path.home() / ".sublens"


HOME = _default_home()
TOOLS_DIR = Path(os.environ.get("SUBLENS_TOOLS", HOME / "tools"))
MODELS_DIR = Path(os.environ.get("SUBLENS_MODELS", HOME / "models"))
CACHE_DIR = Path(os.environ.get("SUBLENS_CACHE", HOME / "cache"))
OUTPUT_DIR = PROJECT_ROOT / "output"
BAIDU_CREDENTIALS_FILE = Path(
    os.environ.get("SUBLENS_BAIDU_CREDENTIALS") or r"F:\AI\baidu-translate.json"
)


def load_baidu_credentials() -> tuple[str, str]:
    """读取本机固定百度翻译凭据，返回 (AppID, 密钥)；不存在或无效时返回空串。"""
    try:
        data = json.loads(BAIDU_CREDENTIALS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    app_id = str(data.get("app_id") or data.get("appid") or "").strip()
    secret = str(data.get("secret_key") or data.get("secret") or "").strip()
    return app_id, secret


def ensure_dirs() -> None:
    """创建运行所需目录（幂等）。"""
    for path in (HOME, TOOLS_DIR, MODELS_DIR, CACHE_DIR):
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 例如只读盘或权限不足，真正用到时会再报错
            pass
