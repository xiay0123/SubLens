"""按源语言自动选择并切换本地翻译模型。

24GB 显存无法同时容纳两个大模型，因此这里用“单模型、按需切换”：
英语 → Qwen3.8-27B；日语及其他语言 → Hy-MT3-30B-A3B（多语种兜底）。
模型通过 llama.cpp 的本地 HTTP 接口加载，切换发生在翻译之前。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urlparse

from . import media

AI_ROOT = Path(os.environ.get("SUBLENS_AI_ROOT") or r"F:\AI")
MODEL_ROOT = AI_ROOT / "models"
LOG_DIR = AI_ROOT / "logs"
LLAMA_SERVER = Path(
    os.environ.get("SUBLENS_LLAMA_SERVER")
    or (AI_ROOT / "runtime" / "llama.cpp" / "llama-server.exe")
)
STOP_SCRIPT = AI_ROOT / "scripts" / "stop-model.ps1"
MODEL_PID_FILE = LOG_DIR / "llama-server.pid"
MODEL_OUT_LOG = LOG_DIR / "llama-server.out.log"
MODEL_ERR_LOG = LOG_DIR / "llama-server.err.log"

_CREATE_FLAGS = 0
if os.name == "nt":
    _CREATE_FLAGS = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP


class AutoModelError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelProfile:
    key: str
    label: str
    alias: str
    path: Path
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModelRoute:
    language: Optional[str]
    profile: ModelProfile
    changed: bool = False


def language_label(lang: Optional[str]) -> str:
    base = (lang or "").strip().lower().replace("_", "-").split("-", 1)[0]
    return {"en": "英语", "ja": "日语", "zh": "中文", "ko": "韩语"}.get(base, lang or "未知")


def _profile_for(key: str) -> ModelProfile:
    if key == "qwen3.8-27b":
        return ModelProfile(
            key=key,
            label="Qwen3.8-27B",
            alias="qwen3.8-27b",
            path=MODEL_ROOT / "Qwen3.8-27B" / "Qwen3.8-27B-UD-Q4_K_M.gguf",
            extra_args=("--metrics", "--reasoning", "off"),
        )
    return ModelProfile(
        key="hy-mt3-30b-a3b",
        label="Hy-MT3-30B-A3B",
        alias="hy-mt3-30b-a3b",
        path=MODEL_ROOT / "Hy-MT3-30B-A3B" / "Hy-MT3-30B-A3B-Q4_K_M.gguf",
        extra_args=("--metrics",),
    )


def route_for_language(lang: Optional[str]) -> ModelProfile:
    """英语走 Qwen；日语及其他语言走 Hy-MT3（多语种兜底）。"""
    base = (lang or "").strip().lower().replace("_", "-").split("-", 1)[0]
    key = "qwen3.8-27b" if base in ("en", "eng", "english") else "hy-mt3-30b-a3b"
    profile = _profile_for(key)
    if not profile.path.is_file():
        # 目标模型缺失时退回多语种 Hy-MT3，避免任务直接失败。
        return _profile_for("hy-mt3-30b-a3b")
    return profile


def detect_language_from_text(text: str) -> Optional[str]:
    """从字幕文本判断源语言，主要服务没有语言标签的轨道或 ASR 文本。"""
    sample = (text or "")[:20000]
    kana = len(re.findall(r"[\u3040-\u30ff\u31f0-\u31ff]", sample))
    hangul = len(re.findall(r"[\uac00-\ud7af\u1100-\u11ff]", sample))
    latin = len(re.findall(r"[A-Za-z]", sample))
    han = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", sample))
    if kana >= 8 and kana > latin * 0.15:
        return "ja"
    if hangul >= 8:
        return "ko"
    if latin >= 20 and latin > max(han * 0.25, 1):
        return "en"
    if han >= 8:
        return "zh"
    return None


def resolve_source_language(
    source_lang: Optional[str], texts: Sequence[str]
) -> Optional[str]:
    raw = (source_lang or "").strip().lower()
    if raw and raw not in ("auto", "unknown"):
        normalized = media.norm_lang(raw) or raw
        return normalized
    return detect_language_from_text(" ".join(texts[:80]))


def _local_base_url() -> str:
    base = (os.environ.get("SUBLENS_LOCAL_URL") or "http://127.0.0.1:1234/v1").rstrip("/")
    return base


def local_base_url() -> str:
    return _local_base_url()


def _local_port() -> int:
    try:
        return int(urlparse(_local_base_url()).port or 1234)
    except (TypeError, ValueError):
        return 1234


def _local_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _model_ids(timeout: float = 2.0) -> list[str]:
    try:
        req = urllib.request.Request(
            _local_base_url() + "/models", headers={"User-Agent": "SubLens-router"}
        )
        with _local_opener().open(req, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        rows = data.get("data") if isinstance(data, dict) else None
        return [str(row.get("id", "")) for row in rows if isinstance(row, dict)]
    except Exception:  # noqa: BLE001
        return []


def _health_ok(timeout: float = 2.0) -> bool:
    root = _local_base_url()
    if root.endswith("/v1"):
        root = root[:-3]
    try:
        with _local_opener().open(root + "/health", timeout=timeout) as response:
            return response.status == 200
    except Exception:  # noqa: BLE001
        return False


def _tail(path: Path, limit: int = 600) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            return handle.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _stop_current_model() -> None:
    if not STOP_SCRIPT.is_file():
        raise AutoModelError(f"找不到模型关闭脚本: {STOP_SCRIPT}")
    try:
        subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(STOP_SCRIPT),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            creationflags=_CREATE_FLAGS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AutoModelError(f"关闭旧模型失败: {exc}") from exc
    deadline = time.time() + 10
    while time.time() < deadline and _model_ids(timeout=1.0):
        time.sleep(0.4)
    if _model_ids(timeout=1.0):
        raise AutoModelError("旧本地模型仍占用本地模型端口，无法切换")


def _start_model(profile: ModelProfile) -> None:
    if not LLAMA_SERVER.is_file():
        raise AutoModelError(f"找不到 llama-server: {LLAMA_SERVER}")
    if not profile.path.is_file():
        raise AutoModelError(f"找不到模型文件: {profile.path}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    port = _local_port()
    cmd = [
        str(LLAMA_SERVER),
        "--model", str(profile.path),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--alias", profile.alias,
        "--ctx-size", "8192",
        "--gpu-layers", "all",
        "--flash-attn", "on",
        "--parallel", "1",
        *profile.extra_args,
    ]
    try:
        with MODEL_OUT_LOG.open("wb") as out_log, MODEL_ERR_LOG.open("wb") as err_log:
            proc = subprocess.Popen(
                cmd,
                cwd=str(LLAMA_SERVER.parent),
                stdin=subprocess.DEVNULL,
                stdout=out_log,
                stderr=err_log,
                creationflags=_CREATE_FLAGS,
            )
    except OSError as exc:
        raise AutoModelError(f"启动 {profile.label} 失败: {exc}") from exc
    try:
        MODEL_PID_FILE.write_text(str(proc.pid), encoding="ascii")
    except OSError:
        pass
    deadline = time.time() + 150
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AutoModelError(
                f"{profile.label} 启动后退出（退出码 {proc.returncode}）: "
                f"{_tail(MODEL_ERR_LOG)}"
            )
        if _health_ok(timeout=1.5) and profile.alias in _model_ids(timeout=1.5):
            return
        time.sleep(0.8)
    try:
        proc.kill()
    except OSError:
        pass
    raise AutoModelError(
        f"等待 {profile.label} 启动超时: {_tail(MODEL_ERR_LOG) or '没有日志'}"
    )


def ensure_model(profile: ModelProfile) -> bool:
    """确保指定模型在本地端口运行；返回是否发生了模型切换。"""
    current = _model_ids(timeout=3.0)
    if profile.alias in current:
        return False
    if current or _health_ok(timeout=1.5):
        _stop_current_model()
    _start_model(profile)
    return True


def prepare_route(
    source_lang: Optional[str], texts: Sequence[str]
) -> tuple[Optional[str], ModelRoute]:
    """检测语言并确保对应模型已启动。失败抛 AutoModelError。"""
    language = resolve_source_language(source_lang, texts)
    profile = route_for_language(language)
    changed = ensure_model(profile)
    return language, ModelRoute(language=language, profile=profile, changed=changed)
