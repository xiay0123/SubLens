"""SubLens 网页版后端。

只依赖标准库：
- 扫描媒体目录，列出视频
- 探测单个视频的轨道
- 启动/排队/取消翻译任务（子进程）
- 解析 tqdm 输出，向前端提供进度、日志和输出文件
"""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from .. import __version__, config, media

STATIC_DIR = Path(__file__).resolve().parent / "static"

VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".vob", ".rmvb", ".rm",
}
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".vtt"}

SKIP_DIRS = {
    "@eadir", "#recycle", "$recycle.bin", "system volume information",
    "extras", "featurettes", "sample", "samples", "trailers", "trailer",
    "behind the scenes", "deleted scenes", "interviews", "scenes", "shorts",
    "bdmv", "certificate", "lost+found", "temp", "tmp", ".git", ".svn",
    "node_modules", "__pycache__",
}

# 扫描/批量选择的安全上限（不是 UI 显示条数）；大型媒体库可覆盖原来的 800 条截断。
MAX_SCAN = 20_000
MAX_BATCH_VIDEOS = MAX_SCAN
SCAN_TTL = 60
MAX_LOG_LINES = 500
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PROGRESS_RE = re.compile(
    r"(?P<desc>[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9 _-]*):\s*(?P<pct>\d+(?:\.\d+)?)%"
)
JOB_ID_RE = re.compile(r"^/api/jobs/([0-9a-f]{6,32})$")
CANCEL_RE = re.compile(r"^/api/jobs/([0-9a-f]{6,32})/cancel$")
BATCH_ID_RE = re.compile(r"^/api/batches/([0-9a-f]{6,32})$")
BATCH_CANCEL_RE = re.compile(r"^/api/batches/([0-9a-f]{6,32})/cancel$")
BATCH_RETRY_RE = re.compile(r"^/api/batches/([0-9a-f]{6,32})/retry$")
BATCH_APPEND_RE = re.compile(r"^/api/batches/([0-9a-f]{6,32})/append$")
SEASON_DIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|series\s*\d+|第\s*(?:\d+|[一二三四五六七八九十百零〇两]+)\s*季)$",
    re.I,
)

CREATE_FLAGS = 0
if os.name == "nt":
    CREATE_FLAGS = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP


def default_roots() -> list[Path]:
    env = os.environ.get("SUBLENS_MEDIA_ROOTS")
    if env:
        roots = [Path(part).expanduser() for part in env.split(os.pathsep) if part.strip()]
        if roots:
            return roots
    candidates = [
        Path(r"\\NAS\media\links\电影"),
        Path(r"\\NAS\media\links\电视剧"),
    ]
    existing = [p for p in candidates if p.exists()]
    return existing or [candidates[0]]


def _skip_dir(name: str) -> bool:
    low = name.lower()
    return name.startswith(".") or low in SKIP_DIRS


def _has_sidecar(folder: Path, stem: str, suffixes: tuple[str, ...]) -> bool:
    return any((folder / f"{stem}{suffix}").exists() for suffix in suffixes)


def _fmt_time(seconds: float) -> str:
    seconds = int(max(0, seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def _optional_index(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        index = int(value)
    except (TypeError, ValueError):
        return None
    return index if 0 <= index <= 99 else None


def _parse_job_options(data: dict[str, Any]) -> dict[str, Any]:
    """校验并规范单个任务与批量任务共用的翻译选项。"""
    mode = str(data.get("mode", "auto"))
    if mode not in ("auto", "subs", "asr"):
        raise ValueError("mode 必须是 auto / subs / asr")
    try:
        workers = max(1, min(8, int(data.get("workers", 4))))
    except (TypeError, ValueError):
        workers = 4
    target_lang = str(data.get("target_lang", "zh-CN"))
    if target_lang not in ("zh-CN", "zh-TW"):
        target_lang = "zh-CN"
    model = str(data.get("model", "large-v3"))[:80]
    provider = str(data.get("provider", "google")).strip().lower()
    if provider not in ("google", "google-cloud", "baidu", "local", "local-auto", "deepseek"):
        raise ValueError("provider 必须是 google / google-cloud / baidu / local / local-auto / deepseek")
    if provider in ("local", "baidu", "local-auto", "deepseek"):
        workers = 1
    try:
        local_batch = max(1, min(30, int(data.get("local_batch", 10))))
    except (TypeError, ValueError):
        local_batch = 10
    try:
        local_timeout = max(30.0, min(1800.0, float(data.get("local_timeout", 300.0))))
    except (TypeError, ValueError):
        local_timeout = 300.0
    try:
        baidu_monthly_limit = max(
            1, min(1_000_000, int(data.get("baidu_monthly_limit", 1_000_000)))
        )
    except (TypeError, ValueError):
        baidu_monthly_limit = 1_000_000
    raw_baidu_app_id = str(data.get("baidu_app_id", "") or "").strip()[:100]
    raw_baidu_secret_key = str(data.get("baidu_secret_key", "") or "").strip()[:300]
    default_app_id, default_secret_key = config.load_baidu_credentials()
    if raw_baidu_app_id or raw_baidu_secret_key:
        baidu_app_id = raw_baidu_app_id or (
            default_app_id if raw_baidu_secret_key else None
        )
        baidu_secret_key = raw_baidu_secret_key or (
            default_secret_key
            if raw_baidu_app_id and raw_baidu_app_id == default_app_id
            else None
        )
    else:
        baidu_app_id = default_app_id or None
        baidu_secret_key = default_secret_key or None
    if provider == "baidu" and (not baidu_app_id or not baidu_secret_key):
        raise ValueError("使用百度翻译需要填写 AppID 和密钥")
    return {
        "mode": mode,
        "workers": workers,
        "model": model,
        "target_lang": target_lang,
        "bilingual": bool(data.get("bilingual", True)),
        "mux": bool(data.get("mux", False)),
        "reuse_existing_subs": bool(data.get("reuse_existing_subs", False)),
        "force": bool(data.get("force", False)),
        "refresh_asr": bool(data.get("refresh_asr", False)),
        "subtitle": _optional_index(data.get("subtitle")),
        "audio": _optional_index(data.get("audio")),
        "proxy": str(data.get("proxy", "") or "").strip()[:300] or None,
        "provider": provider,
        "local_url": str(data.get("local_url", "") or "").strip()[:300] or None,
        "local_model": str(data.get("local_model", "") or "").strip()[:200] or None,
        "local_batch": local_batch,
        "local_timeout": local_timeout,
        "local_api_key": str(data.get("local_api_key", "") or "").strip()[:300] or None,
        "api_key": str(data.get("api_key") or data.get("google_api_key") or "").strip()[:300] or None,
        "baidu_app_id": baidu_app_id,
        "baidu_secret_key": baidu_secret_key,
        "baidu_monthly_limit": baidu_monthly_limit,
    }


def _movie_group(folder_path: str) -> tuple[str, str]:
    """把 ``番名/Season 1`` 这类季目录归到同一个番剧分组。"""
    normalized = str(folder_path).replace("/", "\\").rstrip("\\")
    if "\\" not in normalized:
        return normalized, normalized
    parent, name = normalized.rsplit("\\", 1)
    name = name.strip()
    if SEASON_DIR_RE.match(name) and parent.strip("\\"):
        series_name = parent.rstrip("\\").rsplit("\\", 1)[-1].strip()
        if series_name:
            return parent.rstrip("\\"), series_name
    return normalized, name


def _list_local_drives() -> list[str]:
    if os.name != "nt":
        return ["/"]
    drives: list[str] = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{letter}:\\"
        try:
            if os.path.isdir(candidate):
                drives.append(candidate)
        except OSError:
            continue
    return drives


def _browse_dirs(path: Path) -> dict[str, Any]:
    """列出目录的下一层子目录，供网页版目录树懒加载使用。"""
    dirs: list[dict[str, str]] = []
    with os.scandir(path) as entries:
        for entry in entries:
            name = entry.name
            if _skip_dir(name) or name.startswith("$"):
                continue
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            dirs.append({"name": name, "path": entry.path})
    dirs.sort(key=lambda item: _natural_key(item["name"]))
    parent: Optional[str] = None
    try:
        candidate = path.parent
        if candidate != path:
            parent = str(candidate)
    except OSError:
        parent = None
    return {"path": str(path), "parent": parent, "dirs": dirs}


def _list_sidecar_subtitles(video: Path) -> list[dict[str, Any]]:
    """列出同目录外挂字幕；与视频同名的排在前面并自动推荐。"""
    stem = video.stem.casefold()
    items: list[dict[str, Any]] = []
    try:
        entries = list(os.scandir(video.parent))
    except OSError:
        return items
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        sub_path = Path(entry.path)
        suffix = sub_path.suffix.lower()
        if suffix not in SUBTITLE_EXTS:
            continue
        sub_stem = sub_path.stem.casefold()
        matched = sub_stem == stem or any(
            sub_stem.startswith(stem + sep) for sep in (".", "_", "-", " ")
        )
        try:
            size = entry.stat().st_size
        except OSError:
            size = 0
        if size <= 0:
            continue
        rest = sub_stem[len(stem):] if matched and sub_stem.startswith(stem) else ""
        if not matched:
            priority = 5
        elif any(tag in rest for tag in ("繁", "cht", "zh-tw", "zh-hant", "zh-hk")):
            priority = 2
        elif any(tag in rest for tag in ("zh", "chs", "chi", "简", "zh-hans", "zh-cn", "chinese")):
            priority = 0
        elif any(tag in rest for tag in ("en", "eng", "english", "ja", "jpn", "japanese", "日", "英")):
            priority = 3
        else:
            priority = 1
        items.append(
            {
                "name": sub_path.name,
                "path": str(sub_path),
                "ext": suffix.lstrip("."),
                "size": size,
                "size_text": media.format_size(size),
                "match": matched,
                "_priority": priority,
            }
        )
    items.sort(
        key=lambda item: (item["_priority"], _natural_key(item["name"]))
    )
    for item in items:
        item.pop("_priority", None)
    return items


def _model_service_root() -> str:
    url = (os.environ.get("SUBLENS_LOCAL_URL") or "http://127.0.0.1:1234/v1").strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    return url


def _local_json(url: str, timeout: float = 1.5) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"User-Agent": "SubLens-monitor"})
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _gpu_status() -> dict[str, Any]:
    if os.name != "nt":
        return {"available": False}
    fields = (
        "name,memory.used,memory.total,utilization.gpu,utilization.memory,"
        "temperature.gpu,power.draw,power.limit,fan.speed,"
        "clocks.current.graphics,clocks.current.memory"
    )
    try:
        proc = subprocess.run(
            ["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=CREATE_FLAGS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "error": str(exc)}
    if proc.returncode != 0:
        return {"available": False, "error": (proc.stderr or "").strip()[-300:]}
    rows = [row.strip() for row in (proc.stdout or "").splitlines() if row.strip()]
    if not rows:
        return {"available": False}
    values = [part.strip() for part in rows[0].split(",")]
    float_keys = (
        "vram_used_mb",
        "vram_total_mb",
        "gpu_util",
        "mem_util",
        "temp_c",
        "power_w",
        "power_limit_w",
        "fan_percent",
        "clock_graphics_mhz",
        "clock_memory_mhz",
    )
    result: dict[str, Any] = {"available": True, "name": values[0] if values else "GPU"}
    for index, key in enumerate(float_keys, start=1):
        raw = values[index].replace("N/A", "").strip() if index < len(values) else ""
        try:
            result[key] = float(raw)
        except ValueError:
            result[key] = None
    return result


_TIMING_PROMPT_RE = re.compile(
    r"task\s+(\d+)\s*\|\s*prompt eval time\s*=\s*([\d.]+)\s*ms\s*/\s*(\d+)\s*tokens.*?([\d.]+)\s*tokens per second"
)
_TIMING_GEN_RE = re.compile(
    r"task\s+(\d+)\s*\|\s*eval time\s*=\s*([\d.]+)\s*ms\s*/\s*(\d+)\s*tokens.*?([\d.]+)\s*tokens per second"
)
_TIMING_TOTAL_RE = re.compile(
    r"task\s+(\d+)\s*\|\s*total time\s*=\s*([\d.]+)\s*ms\s*/\s*(\d+)\s*tokens"
)


def _parse_llama_timing_text(text: str) -> dict[str, Any]:
    tasks: dict[str, dict[str, float]] = {}
    order: list[str] = []

    def task(tid: str) -> dict[str, float]:
        if tid not in tasks:
            tasks[tid] = {}
            order.append(tid)
        return tasks[tid]

    for line in text.splitlines():
        if "print_timing" not in line:
            continue
        match = _TIMING_PROMPT_RE.search(line)
        if match:
            item = task(match.group(1))
            item["prompt_ms"] = float(match.group(2))
            item["prompt_tokens"] = int(match.group(3))
            item["prompt_tps"] = float(match.group(4))
            continue
        match = _TIMING_GEN_RE.search(line)
        if match:
            item = task(match.group(1))
            item["gen_ms"] = float(match.group(2))
            item["gen_tokens"] = int(match.group(3))
            item["gen_tps"] = float(match.group(4))
            continue
        match = _TIMING_TOTAL_RE.search(line)
        if match:
            item = task(match.group(1))
            item["total_ms"] = float(match.group(2))
            item["total_tokens"] = int(match.group(3))

    completed: list[dict[str, Any]] = []
    for tid in order:
        item = tasks[tid]
        if not {"prompt_ms", "prompt_tokens", "gen_ms", "gen_tokens", "gen_tps"} <= item.keys():
            continue
        first_step_ms = item["gen_ms"] / item["gen_tokens"] if item["gen_tokens"] else 0.0
        completed.append(
            {
                "task_id": int(tid),
                "prompt_tokens": int(item["prompt_tokens"]),
                "prompt_ms": round(item["prompt_ms"], 2),
                "prompt_tps": round(item["prompt_tps"], 1),
                "gen_tokens": int(item["gen_tokens"]),
                "gen_ms": round(item["gen_ms"], 2),
                "gen_tps": round(item["gen_tps"], 1),
                "total_ms": round(item.get("total_ms", item["prompt_ms"] + item["gen_ms"]), 2),
                "ttft_ms": round(item["prompt_ms"] + first_step_ms, 2),
            }
        )
    recent = completed[-20:]
    latest = completed[-1] if completed else None
    average = None
    if recent:
        prompt_tokens = sum(item["prompt_tokens"] for item in recent)
        prompt_ms = sum(item["prompt_ms"] for item in recent)
        gen_tokens = sum(item["gen_tokens"] for item in recent)
        gen_ms = sum(item["gen_ms"] for item in recent)
        average = {
            "requests": len(recent),
            "prompt_tps": round(prompt_tokens / (prompt_ms / 1000), 1) if prompt_ms else None,
            "gen_tps": round(gen_tokens / (gen_ms / 1000), 1) if gen_ms else None,
            "ttft_ms": round(sum(item["ttft_ms"] for item in recent) / len(recent), 1),
        }
    return {"available": bool(completed), "latest": latest, "average": average, "recent": recent[-8:]}


def _llama_log_timing() -> dict[str, Any]:
    raw_path = os.environ.get("SUBLENS_LLAMA_LOG") or r"F:\AI\logs\llama-server.err.log"
    path = Path(raw_path)
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 2_000_000))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return {"available": False, "latest": None, "average": None, "recent": []}
    return _parse_llama_timing_text(text)


def _collect_model_status() -> dict[str, Any]:
    base = _model_service_root()
    payload: dict[str, Any] = {
        "online": False,
        "checked_at": time.time(),
        "url": base + "/v1",
        "gpu": _gpu_status(),
        "timing": _llama_log_timing(),
    }
    try:
        models = _local_json(base + "/v1/models", timeout=1.5)
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"模型服务未响应: {exc}"
        return payload
    data = models.get("data") if isinstance(models, dict) else None
    first = data[0] if isinstance(data, list) and data else {}
    meta = first.get("meta") if isinstance(first.get("meta"), dict) else {}
    props: dict[str, Any] = {}
    slots: list[dict[str, Any]] = []
    try:
        candidate = _local_json(base + "/props", timeout=1.5)
        if isinstance(candidate, dict):
            props = candidate
    except Exception:  # noqa: BLE001
        pass
    try:
        candidate = _local_json(base + "/slots", timeout=1.5)
        if isinstance(candidate, list):
            slots = [item for item in candidate if isinstance(item, dict)]
    except Exception:  # noqa: BLE001
        pass
    slot = slots[0] if slots else None
    settings = props.get("default_generation_settings") if isinstance(props.get("default_generation_settings"), dict) else {}
    payload.update(
        {
            "online": True,
            "model": {
                "id": first.get("id") or props.get("model_alias") or "",
                "quant": meta.get("ftype") or props.get("model_ftype") or "",
                "ctx": meta.get("n_ctx") or settings.get("n_ctx") or (slot or {}).get("n_ctx"),
                "slots": props.get("total_slots") or len(slots) or 1,
                "busy": any(bool(item.get("is_processing")) for item in slots),
                "size_bytes": meta.get("size"),
                "params": meta.get("n_params"),
                "build": str(props.get("build_info") or ""),
            },
            "slot": (
                {
                    "id": slot.get("id"),
                    "ctx": slot.get("n_ctx"),
                    "busy": bool(slot.get("is_processing")),
                    "task": slot.get("id_task"),
                    "prompt_tokens": slot.get("n_prompt_tokens"),
                    "prompt_processed": slot.get("n_prompt_tokens_processed"),
                    "prompt_cached": slot.get("n_prompt_tokens_cache"),
                }
                if slot
                else None
            ),
        }
    )
    return payload


class ModelControl:
    """本地模型启动/停止操作的串行状态。"""

    def __init__(self) -> None:
        self._gate = threading.Lock()
        self._state_lock = threading.Lock()
        self._state: dict[str, Any] = {
            "busy": False,
            "action": None,
            "message": "",
            "error": None,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._state)

    def try_begin(self, action: str) -> bool:
        if not self._gate.acquire(blocking=False):
            return False
        with self._state_lock:
            self._state = {
                "busy": True,
                "action": action,
                "message": "正在启动本地模型…" if action == "start" else "正在关闭本地模型…",
                "error": None,
            }
        return True

    def finish(self, action: str, message: str, error: Optional[str] = None) -> None:
        with self._state_lock:
            self._state = {
                "busy": False,
                "action": None,
                "message": message,
                "error": error,
            }
        self._gate.release()


def _model_service_port() -> int:
    try:
        return int(urlparse(_model_service_root()).port or 1234)
    except (TypeError, ValueError):
        return 1234


def _model_script_path(action: str) -> Path:
    env_key = "SUBLENS_MODEL_START_SCRIPT" if action == "start" else "SUBLENS_MODEL_STOP_SCRIPT"
    raw = os.environ.get(env_key) or (
        r"F:\AI\scripts\start-model.ps1"
        if action == "start"
        else r"F:\AI\scripts\stop-model.ps1"
    )
    return Path(raw)


def _decode_windows_output(data: bytes) -> str:
    if not data:
        return ""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    elif b"\x00" in data[:80]:
        encodings = ("utf-16-le", "utf-8", "gb18030")
    else:
        encodings = ("utf-8", "gb18030", "mbcs")
    for encoding in encodings:
        try:
            return data.decode(encoding).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace").strip()


def _run_model_script(action: str) -> str:
    script = _model_script_path(action)
    if not script.is_file():
        raise RuntimeError(f"找不到本地模型{ '启动' if action == 'start' else '关闭' }脚本: {script}")
    cmd = [
        "powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
    ]
    if action == "start":
        cmd.extend(["-Port", str(_model_service_port())])
    # 不能把 stdout/stderr 接到 PIPE：llama-server 会继承句柄，
    # 即使 PowerShell 已退出，communicate() 也会一直等到模型进程结束。
    fd, log_name = tempfile.mkstemp(prefix="sublens-model-control-", suffix=".log")
    log_path = Path(log_name)
    output = ""
    try:
        with os.fdopen(fd, "wb") as log:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_FLAGS,
            )
            try:
                returncode = proc.wait(timeout=150 if action == "start" else 30)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.wait(timeout=5)
                raise RuntimeError(
                    "本地模型启动脚本超时" if action == "start" else "本地模型关闭脚本超时"
                ) from exc
        try:
            output = _decode_windows_output(log_path.read_bytes())
        except OSError:
            output = ""
    except OSError as exc:
        raise RuntimeError(f"无法执行本地模型脚本: {exc}") from exc
    finally:
        try:
            log_path.unlink()
        except OSError:
            pass
    if returncode != 0:
        detail = output[-800:] if output else f"退出码 {returncode}"
        raise RuntimeError(
            f"本地模型{'启动' if action == 'start' else '关闭'}失败: {detail}"
        )
    return output


def _is_derived_video(path: Path) -> bool:
    """排除 SubLens 自己生成的 .zh.mkv / .mux.mkv 等结果文件，避免被当成新片源。"""
    if path.suffix.lower() not in VIDEO_EXTS:
        return False
    stem = path.stem.casefold()
    return stem.endswith((".zh", ".zh-cn", ".zh-en", ".mux"))


# ---------------------------------------------------------------------------
# 媒体扫描
# ---------------------------------------------------------------------------

class MovieScanner:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, list[dict[str, Any]], bool]] = {}
        self._lock = threading.Lock()

    def scan(self, root: Path, refresh: bool = False) -> tuple[list[dict[str, Any]], bool]:
        root = Path(root).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"目录不存在或不可访问: {root}")
        key = str(root)
        now = time.time()
        if not refresh:
            with self._lock:
                cached = self._cache.get(key)
            if cached and now - cached[0] < SCAN_TTL:
                return cached[1], cached[2]

        movies: list[dict[str, Any]] = []
        truncated = False
        root_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not _skip_dir(d))
            depth = len(Path(dirpath).parts) - root_depth
            if depth >= 6:
                dirnames[:] = []
            for filename in filenames:
                suffix = Path(filename).suffix.lower()
                if suffix not in VIDEO_EXTS:
                    continue
                low = filename.lower()
                if "sample" in low or "trailer" in low or "teaser" in low:
                    continue
                path = Path(dirpath) / filename
                if _is_derived_video(path):
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_size < 10 * 1024 * 1024:
                    continue
                stem = path.stem
                group_key, group_name = _movie_group(str(path.parent))
                has_zh = _has_sidecar(
                    path.parent,
                    stem,
                    (".zh.srt", ".zh-CN.srt", ".zh-Hans.srt", ".zh.ass", ".zh-CN.ass"),
                )
                has_bi = _has_sidecar(path.parent, stem, (".zh-en.srt", ".zh.en.srt"))
                movies.append(
                    {
                        "name": filename,
                        "title": stem,
                        "path": str(path),
                        "folder": path.parent.name,
                        "folder_path": str(path.parent),
                        "group_key": group_key,
                        "group_name": group_name,
                        "size": stat.st_size,
                        "size_text": media.format_size(stat.st_size),
                        "mtime": stat.st_mtime,
                        "has_zh": has_zh,
                        "has_bilingual": has_bi,
                    }
                )
                if len(movies) >= MAX_SCAN:
                    truncated = True
                    break
            if truncated:
                break

        movies.sort(key=lambda m: m["mtime"], reverse=True)
        with self._lock:
            self._cache[key] = (now, movies, truncated)
        return movies, truncated


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------

@dataclass
class Job:
    id: str
    video: str
    options: dict[str, Any]
    batch_id: Optional[str] = None
    status: str = "queued"          # queued / running / done / error / cancelled
    stage: str = "排队中"
    percent: float = 0.0
    log: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    started: Optional[float] = None
    ended: Optional[float] = None
    returncode: Optional[int] = None
    error: Optional[str] = None
    result_kind: Optional[str] = None
    cancel_requested: bool = False
    skipped: bool = False
    proc: Optional[subprocess.Popen[bytes]] = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            now = time.time()
            elapsed = (self.ended or now) - (self.started or self.created)
            return {
                "id": self.id,
                "video": self.video,
                "video_name": Path(self.video).name,
                "batch_id": self.batch_id,
                "options": {
            key: (
                "***"
                if key in ("api_key", "local_api_key", "baidu_secret_key") and value
                else value
            )
                    for key, value in self.options.items()
                },
                "status": self.status,
                "stage": self.stage,
                "percent": round(max(0.0, min(100.0, self.percent)), 1),
                "skipped": bool(self.skipped),
                "log": list(self.log[-MAX_LOG_LINES:]),
                "outputs": list(self.outputs),
                "created": self.created,
                "elapsed": round(elapsed, 1),
                "elapsed_text": _fmt_time(elapsed),
                "returncode": self.returncode,
                "error": self.error,
                "result_kind": self.result_kind,
            }


@dataclass
class Batch:
    """一组按顺序执行的字幕翻译任务，用于整部番剧批量处理。"""

    id: str
    name: str
    options: dict[str, Any] = field(default_factory=dict)
    job_ids: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    created: float = field(default_factory=time.time)


def _natural_key(text: str) -> list[Any]:
    """让 E02 排在 E10 前面。"""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def _default_batch_name(videos: list[Path]) -> str:
    parents = {str(v.parent) for v in videos}
    if len(parents) == 1:
        return videos[0].parent.name or "批量翻译"
    return f"批量翻译（{len(videos)} 集）"


class JobManager:
    """单 worker 队列，避免同时跑多个 Whisper/ffmpeg 压垮机器。"""

    MAX_RETAINED_BATCHES = 20
    MAX_RETAINED_SINGLE_JOBS = 30

    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self.batches: dict[str, Batch] = {}
        self.batch_order: list[str] = []
        self._queue: queue.Queue[Optional[str]] = queue.Queue()
        self._lock = threading.RLock()
        self._stop = False
        self._worker = threading.Thread(target=self._work, name="sublens-jobs", daemon=True)
        self._worker.start()

    def _new_job(self, video: Path, options: dict[str, Any], batch_id: Optional[str] = None) -> Job:
        job_id = uuid.uuid4().hex[:12]
        job = Job(id=job_id, video=str(video), options=options, batch_id=batch_id, stage="排队中")
        self.jobs[job_id] = job
        self.order.append(job_id)
        return job

    def create(self, video: Path, options: dict[str, Any]) -> Job:
        with self._lock:
            job = self._new_job(video, options)
            self._prune()
        self._queue.put(job.id)
        return job

    def create_batch(
        self, videos: list[Path], options: dict[str, Any], name: str = ""
    ) -> Batch:
        ordered = sorted(videos, key=lambda v: (_natural_key(v.name), str(v.parent).lower()))
        batch = Batch(
            id=uuid.uuid4().hex[:12],
            name=name.strip()[:120] or _default_batch_name(ordered),
            options=dict(options),
        )
        with self._lock:
            self.batches[batch.id] = batch
            self.batch_order.append(batch.id)
            for video in ordered:
                job = self._new_job(video, dict(options), batch_id=batch.id)
                batch.job_ids.append(job.id)
                batch.videos.append(job.video)
            self._prune()
        for job_id in batch.job_ids:
            self._queue.put(job_id)
        return batch

    def append_to_batch(
        self, batch_id: str, videos: list[Path]
    ) -> Optional[tuple[dict[str, Any], list[str], list[str]]]:
        """向未结束的批次尾部追加视频；返回批次视图、新增任务 id 和重复路径。"""
        with self._lock:
            batch = self.batches.get(batch_id)
            if batch is None:
                return None
            existing_jobs = [
                self.jobs[jid] for jid in batch.job_ids if jid in self.jobs
            ]
            view = self._batch_payload(batch, existing_jobs)
            if view["status"] not in ("queued", "running"):
                raise ValueError("该批次已经结束，不能追加；请创建新的批量任务")
            existing_paths = {str(Path(job.video).resolve()) for job in existing_jobs}
            fresh: list[Path] = []
            duplicates: list[str] = []
            for video in videos:
                key = str(Path(video).resolve())
                if key in existing_paths:
                    duplicates.append(str(video))
                    continue
                existing_paths.add(key)
                fresh.append(Path(video))
            if len(existing_jobs) + len(fresh) > MAX_BATCH_VIDEOS:
                raise ValueError(f"追加后超过单批最多 {MAX_BATCH_VIDEOS} 个视频")
            ordered = sorted(
                fresh, key=lambda v: (_natural_key(v.name), str(v.parent).lower())
            )
            added_ids: list[str] = []
            for video in ordered:
                job = self._new_job(video, dict(batch.options), batch_id=batch.id)
                batch.job_ids.append(job.id)
                batch.videos.append(job.video)
                added_ids.append(job.id)
            self._prune()
        for job_id in added_ids:
            self._queue.put(job_id)
        return self.batch_view(batch_id), added_ids, duplicates

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self.jobs.get(job_id)

    def list(self) -> list[Job]:
        with self._lock:
            jobs = [self.jobs[jid] for jid in self.order if jid in self.jobs]
        return sorted(jobs, key=lambda j: j.created, reverse=True)[:30]

    def active_jobs(self) -> list[Job]:
        with self._lock:
            jobs = list(self.jobs.values())
        return [
            job for job in jobs
            if self._job_status(job) in ("running", "queued")
        ]

    @staticmethod
    def _job_status(job: Job) -> str:
        with job.lock:
            return job.status

    def _job_terminal(self, job: Optional[Job]) -> bool:
        if job is None:
            return True
        return self._job_status(job) not in ("running", "queued")

    def _prune(self) -> None:
        """保留最近的单集任务与批次，避免长番剧的批量任务被旧规则裁掉。"""
        while len(self.batch_order) > self.MAX_RETAINED_BATCHES:
            victim_id: Optional[str] = None
            for bid in self.batch_order:
                batch = self.batches.get(bid)
                if batch is None or all(
                    self._job_terminal(self.jobs.get(jid)) for jid in batch.job_ids
                ):
                    victim_id = bid
                    break
            if victim_id is None:
                break
            victim = self.batches.pop(victim_id, None)
            self.batch_order.remove(victim_id)
            if victim is not None:
                for jid in victim.job_ids:
                    self.jobs.pop(jid, None)

        keep: list[str] = []
        recent_single = 0
        for jid in reversed(self.order):
            job = self.jobs.get(jid)
            if job is None:
                continue
            status = self._job_status(job)
            if job.batch_id is not None and job.batch_id in self.batches:
                keep.append(jid)
            elif status in ("running", "queued"):
                keep.append(jid)
            elif recent_single < self.MAX_RETAINED_SINGLE_JOBS:
                keep.append(jid)
                recent_single += 1
            else:
                self.jobs.pop(jid, None)
        self.order = list(reversed(keep))

    def _batch_payload(
        self, batch: Batch, jobs: list[Job], include_items: bool = True
    ) -> dict[str, Any]:
        counts = {
            "total": len(jobs),
            "queued": 0,
            "running": 0,
            "done": 0,
            "error": 0,
            "cancelled": 0,
            "skipped": 0,
        }
        items: list[dict[str, Any]] = []
        progress_units = 0.0
        ended: list[float] = []
        for job in jobs:
            with job.lock:
                status = job.status
                skipped = bool(job.skipped)
                percent = round(max(0.0, min(100.0, float(job.percent))), 1)
                if job.ended is not None:
                    ended.append(job.ended)
                if include_items:
                    now = time.time()
                    group_key, group_name = _movie_group(str(Path(job.video).parent))
                    items.append(
                        {
                            "id": job.id,
                            "video": job.video,
                            "video_name": Path(job.video).name,
                            "group_key": group_key,
                            "group_name": group_name,
                            "status": status,
                            "stage": job.stage,
                            "percent": percent,
                            "skipped": skipped,
                            "error": job.error,
                            "outputs": list(job.outputs),
                            "elapsed": round((job.ended or now) - (job.started or job.created), 1),
                        }
                    )
            if status in counts:
                counts[status] += 1
            if skipped:
                counts["skipped"] += 1
            if status in ("done", "error", "cancelled"):
                progress_units += 1.0
            elif status == "running":
                progress_units += max(0.0, min(100.0, float(percent))) / 100.0

        total = counts["total"]
        finished = counts["done"] + counts["error"] + counts["cancelled"]
        if counts["running"] or (counts["queued"] and finished):
            status = "running"
        elif counts["queued"]:
            status = "queued"
        elif counts["error"] and not counts["done"] and not counts["cancelled"]:
            status = "error"
        elif counts["cancelled"] and not counts["done"] and not counts["error"]:
            status = "cancelled"
        elif counts["error"] or counts["cancelled"]:
            status = "partial"
        else:
            status = "done"
        terminal = status in ("done", "partial", "error", "cancelled")
        end_time = max(ended) if terminal and ended else time.time()
        elapsed = max(0.0, end_time - batch.created)
        payload: dict[str, Any] = {
            "id": batch.id,
            "name": batch.name,
            "created": batch.created,
            "status": status,
            "percent": round(100.0 * progress_units / total, 1) if total else 0.0,
            "elapsed": round(elapsed, 1),
            "elapsed_text": _fmt_time(elapsed),
            "counts": counts,
        }
        if include_items:
            payload["items"] = items
        return payload

    def batch_view(self, batch_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            batch = self.batches.get(batch_id)
            if batch is None:
                return None
            jobs = [self.jobs[jid] for jid in batch.job_ids if jid in self.jobs]
            return self._batch_payload(batch, jobs)

    def list_batches(self) -> list[dict[str, Any]]:
        with self._lock:
            result: list[dict[str, Any]] = []
            for bid in reversed(self.batch_order):
                batch = self.batches.get(bid)
                if batch is None:
                    continue
                jobs = [self.jobs[jid] for jid in batch.job_ids if jid in self.jobs]
                result.append(self._batch_payload(batch, jobs, include_items=False))
            return result

    def cancel_batch(self, batch_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            batch = self.batches.get(batch_id)
            if batch is None:
                return None
            job_ids = list(batch.job_ids)
        for jid in job_ids:
            self.cancel(jid)
        return self.batch_view(batch_id)

    def retry_batch(self, batch_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            batch = self.batches.get(batch_id)
            if batch is None:
                return None
            failed: list[Path] = []
            for jid in batch.job_ids:
                job = self.jobs.get(jid)
                if job is None:
                    continue
                with job.lock:
                    if job.status == "error":
                        failed.append(Path(job.video))
            if not failed:
                return None
            retry_name = (batch.name + " · 重试")[:120]
            options = dict(batch.options)
        retry = self.create_batch(failed, options, name=retry_name)
        return self.batch_view(retry.id)

    def cancel(self, job_id: str) -> Optional[Job]:
        job = self.get(job_id)
        if job is None:
            return None
        job.cancel_requested = True
        if job.status == "queued":
            job.status = "cancelled"
            job.stage = "已取消"
            job.ended = time.time()
            return job
        if job.status == "running":
            job.stage = "正在取消"
            proc = job.proc
            if proc is not None and proc.poll() is None:
                self._terminate(proc)
        return job

    @staticmethod
    def _terminate(proc: subprocess.Popen[bytes]) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=15,
                )
                return
            except Exception:
                pass
        try:
            proc.terminate()
        except Exception:
            pass

    def shutdown(self) -> None:
        self._stop = True
        self._queue.put(None)
        with self._lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            with job.lock:
                running = job.status == "running" and job.proc is not None
                proc = job.proc
            if running and proc is not None:
                self._terminate(proc)

    # -- worker ---------------------------------------------------------
    def _work(self) -> None:
        while not self._stop:
            job_id = self._queue.get()
            if job_id is None:
                break
            job = self.get(job_id)
            if job is None:
                continue
            if job.cancel_requested:
                with job.lock:
                    job.status = "cancelled"
                    job.stage = "已取消"
                    job.ended = time.time()
                continue
            try:
                self._run(job)
            except Exception as exc:  # noqa: BLE001
                with job.lock:
                    job.status = "error"
                    job.stage = "失败"
                    job.error = str(exc)
                    job.ended = time.time()
                self._append_log(job, f"任务异常: {exc}")

    @staticmethod
    def _build_command(job: Job) -> list[str]:
        opts = job.options
        cmd = [
            sys.executable,
            "-m",
            "sublens",
            "run",
            job.video,
            "--mode",
            str(opts.get("mode", "auto")),
            "--workers",
            str(int(opts.get("workers", 4))),
            "--target-lang",
            str(opts.get("target_lang", "zh-CN")),
        ]
        provider = str(opts.get("provider", "google"))
        cmd.extend(["--provider", provider])
        if opts.get("model"):
            cmd.extend(["--model", str(opts["model"])])
        if opts.get("subtitle") is not None:
            cmd.extend(["--subtitle", str(int(opts["subtitle"]))])
        if opts.get("audio") is not None:
            cmd.extend(["--audio", str(int(opts["audio"]))])
        if opts.get("proxy"):
            cmd.extend(["--proxy", str(opts["proxy"])])
        if provider == "local":
            cmd.extend(["--local-url", str(opts.get("local_url") or "http://127.0.0.1:1234/v1")])
            if opts.get("local_model"):
                cmd.extend(["--local-model", str(opts["local_model"])])
            cmd.extend(["--local-batch", str(int(opts.get("local_batch") or 10))])
            if opts.get("local_timeout"):
                cmd.extend(["--local-timeout", str(float(opts["local_timeout"]))])
            if opts.get("local_api_key"):
                cmd.extend(["--local-api-key", str(opts["local_api_key"])])
        if opts.get("bilingual"):
            cmd.append("--bilingual")
        if opts.get("mux"):
            cmd.append("--mux")
        if opts.get("reuse_existing_subs"):
            cmd.append("--reuse-existing-subs")
        if opts.get("force"):
            cmd.append("--force")
        if opts.get("refresh_asr"):
            cmd.append("--refresh-asr")
        return cmd

    def _run(self, job: Job) -> None:
        with job.lock:
            job.status = "running"
            job.started = time.time()
            job.stage = "启动中"
            job.percent = 0.0
        cmd = self._build_command(job)
        self._append_log(job, "启动命令: " + " ".join(cmd))
        env = self._build_env(job)
        cwd = config.PROJECT_ROOT if (config.PROJECT_ROOT / "sublens").is_dir() else Path.cwd()
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                env=env,
                creationflags=CREATE_FLAGS,
            )
        except Exception as exc:  # noqa: BLE001
            with job.lock:
                job.status = "error"
                job.stage = "启动失败"
                job.error = str(exc)
                job.ended = time.time()
            self._append_log(job, f"启动失败: {exc}")
            return

        with job.lock:
            job.proc = proc
        reader = threading.Thread(
            target=self._read_output, args=(job, proc), name=f"job-{job.id}", daemon=True
        )
        reader.start()
        proc.wait()
        reader.join(timeout=10)

        error_text = self._last_error(job)
        outputs = self._detect_outputs(job.video)
        if job.result_kind == "embedded_external" and job.video not in outputs:
            outputs.insert(0, job.video)
        with job.lock:
            job.returncode = proc.returncode
            job.proc = None
            job.ended = time.time()
            job.outputs = outputs
            if job.cancel_requested:
                job.status = "cancelled"
                job.stage = "已取消"
            elif proc.returncode == 0:
                job.status = "done"
                if job.result_kind == "embedded_external":
                    job.stage = "完成（已封装外挂字幕）"
                elif job.skipped:
                    job.stage = "已跳过（已有中文字幕）"
                else:
                    job.stage = "完成"
                job.percent = 100.0
            else:
                job.status = "error"
                job.stage = "失败"
                job.error = error_text or f"进程退出码 {proc.returncode}"
        with job.lock:
            final_status = job.status
            final_error = job.error
            was_skipped = job.skipped
            was_embedded = job.result_kind == "embedded_external"
        if final_status == "done":
            self._append_log(
                job,
                "任务完成（已有中文字幕，已跳过）" if was_skipped
                else "任务完成（已封装外挂中文字幕）" if was_embedded
                else "任务完成",
            )
        elif final_status == "cancelled":
            self._append_log(job, "任务已取消")
        else:
            self._append_log(job, f"任务失败: {final_error}")

    @staticmethod
    def _build_env(job: Job) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        options = job.options
        if options.get("provider") == "google-cloud" and options.get("api_key"):
            # 不把 API Key 放进命令行/日志，由子进程的 --google-api-key 环境默认值读取。
            env["GOOGLE_API_KEY"] = str(options["api_key"])
        if options.get("provider") == "baidu":
            # 百度 AppID 与密钥也只经环境变量传给子进程，不出现在命令行/日志里。
            if options.get("baidu_app_id"):
                env["BAIDU_TRANSLATE_APP_ID"] = str(options["baidu_app_id"])
            if options.get("baidu_secret_key"):
                env["BAIDU_TRANSLATE_SECRET_KEY"] = str(options["baidu_secret_key"])
            env["SUBLENS_BAIDU_MONTHLY_LIMIT"] = str(
                int(options.get("baidu_monthly_limit") or 1_000_000)
            )
        return env

    @staticmethod
    def _last_error(job: Job) -> Optional[str]:
        with job.lock:
            for line in reversed(job.log):
                if "错误" in line or "Error" in line or "Traceback" in line:
                    return line.split("] ", 1)[-1]
        return None

    def _read_output(self, job: Job, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stdout
        if stream is None:
            return
        pending = b""
        while True:
            try:
                chunk = stream.read(4096)
            except Exception:
                break
            if not chunk:
                break
            pending += chunk
            parts = re.split(rb"[\r\n]", pending)
            pending = parts.pop()
            for raw in parts:
                self._handle_line(job, raw.decode("utf-8", "replace"))
        if pending:
            self._handle_line(job, pending.decode("utf-8", "replace"))

    def _handle_line(self, job: Job, raw: str) -> None:
        line = ANSI_RE.sub("", raw).strip()
        if not line:
            return
        match = PROGRESS_RE.search(line)
        if match and "%" in line:
            stage = match.group("desc").strip()
            try:
                percent = float(match.group("pct"))
            except ValueError:
                percent = 0.0
            percent = max(0.0, min(100.0, percent))
            with job.lock:
                job.stage = stage
                job.percent = percent
            return

        if "正在加载 Whisper" in line:
            with job.lock:
                job.stage = "加载模型"
        elif "正在从字幕轨" in line:
            with job.lock:
                job.stage = "提取字幕"
        elif "正在提取音轨" in line:
            with job.lock:
                job.stage = "提取音轨"
        elif "已读取" in line:
            with job.lock:
                job.stage = "准备翻译"
        elif "正在翻译" in line:
            with job.lock:
                job.stage = "翻译"
                job.percent = 0.0
        elif "翻译完成" in line:
            with job.lock:
                job.stage = "写入字幕"
        elif "正在封装" in line:
            with job.lock:
                job.stage = "封装字幕"
        elif "已原地封装外挂中文字幕" in line:
            with job.lock:
                job.stage = "已封装外挂字幕"
                job.percent = 100.0
                job.result_kind = "embedded_external"
        elif "输出已存在" in line:
            with job.lock:
                job.stage = "跳过（已有字幕）"
                job.percent = 100.0
                job.skipped = True

        for prefix in ("中文  :", "双语  :", "源字幕已保存：", "封装完成："):
            if line.startswith(prefix):
                output = line[len(prefix):].strip()
                with job.lock:
                    if output and output not in job.outputs:
                        job.outputs.append(output)
                break
        self._append_log(job, line)

    @staticmethod
    def _append_log(job: Job, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with job.lock:
            job.log.append(f"[{stamp}] {line}")
            if len(job.log) > MAX_LOG_LINES:
                del job.log[: len(job.log) - MAX_LOG_LINES]

    @staticmethod
    def _detect_outputs(video: str) -> list[str]:
        path = Path(video)
        stem = path.stem
        names = [
            f"{stem}.zh.srt",
            f"{stem}.zh-en.srt",
            f"{stem}.zh.mkv",
            f"{stem}.zh-CN.srt",
        ]
        outputs: list[str] = []
        for name in names:
            candidate = path.with_name(name)
            if candidate.exists():
                outputs.append(str(candidate))
        return outputs


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class SubLensHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 上 SO_REUSEADDR 会让两个进程同时绑定同一端口，必须关闭
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: tuple[str, int], roots: list[Path]):
        super().__init__(address, Handler)
        self.roots: list[Path] = []
        self.roots_lock = threading.Lock()
        for root in roots:
            self.add_root(root)
        self.scanner = MovieScanner()
        self.jobs = JobManager()
        self.mux_lock = threading.Lock()
        self.model_status_lock = threading.Lock()
        self.model_status_cache: Optional[dict[str, Any]] = None
        self.model_status_at = 0.0
        self.model_control = ModelControl()

    def add_root(self, root: Path) -> None:
        try:
            resolved = Path(root).expanduser().resolve()
        except OSError:
            return
        with self.roots_lock:
            if resolved not in self.roots:
                self.roots.append(resolved)

    def is_allowed(self, path: Path) -> bool:
        try:
            target = Path(path).expanduser().resolve()
        except OSError:
            return False
        with self.roots_lock:
            roots = list(self.roots)
        for root in roots:
            try:
                if target == root or target.is_relative_to(root):
                    return True
            except (ValueError, OSError):
                continue
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = f"SubLens/{__version__}"
    protocol_version = "HTTP/1.1"

    # -- 基础 -----------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            self.close_connection = True

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _read_body(self) -> bytes:
        cached = getattr(self, "_body_cache", None)
        if cached is not None:
            return cached
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 0 or length > 1_000_000:
            raise ValueError("请求体过大")
        data = self.rfile.read(length) if length > 0 else b""
        self._body_cache = data
        return data

    def _read_json(self) -> dict[str, Any]:
        data = self._read_body()
        if not data:
            raise ValueError("请求体为空")
        payload = json.loads(data.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return payload

    def _serve_file(self, path: Path) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            self._error(404, "文件不存在")
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(path.suffix.lower()) or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _allowed(self, path: Path) -> bool:
        return self.server.is_allowed(path)  # type: ignore[attr-defined]

    # -- GET ------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            if path in ("/", "/index.html"):
                return self._serve_file(STATIC_DIR / "index.html")
            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                target = (STATIC_DIR / rel).resolve()
                if not target.is_relative_to(STATIC_DIR.resolve()):
                    return self._error(404, "文件不存在")
                return self._serve_file(target)
            if path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/api/config":
                return self._api_config()
            if path == "/api/model-status":
                return self._api_model_status()
            if path == "/api/dirs":
                return self._api_dirs(query)
            if path == "/api/movies":
                return self._api_movies(query)
            if path == "/api/probe":
                return self._api_probe(query)
            if path == "/api/download":
                return self._api_download(query)
            if path == "/api/jobs":
                jobs = [job.to_dict() for job in self.server.jobs.list()]  # type: ignore[attr-defined]
                return self._json(200, {"jobs": jobs})
            if path == "/api/batches":
                return self._json(
                    200, {"batches": self.server.jobs.list_batches()}  # type: ignore[attr-defined]
                )
            match = BATCH_ID_RE.match(path)
            if match:
                batch = self.server.jobs.batch_view(match.group(1))  # type: ignore[attr-defined]
                if batch is None:
                    return self._error(404, "批量任务不存在")
                return self._json(200, {"batch": batch})
            match = JOB_ID_RE.match(path)
            if match:
                job = self.server.jobs.get(match.group(1))  # type: ignore[attr-defined]
                if job is None:
                    return self._error(404, "任务不存在")
                return self._json(200, {"job": job.to_dict()})
            return self._error(404, "接口不存在")
        except Exception as exc:  # noqa: BLE001
            return self._error(500, f"服务器错误: {exc}")

    def _api_config(self) -> None:
        server: SubLensHTTPServer = self.server  # type: ignore[assignment]
        with server.roots_lock:
            roots = [str(p) for p in server.roots]
        try:
            local_batch_default = max(
                1, min(30, int(os.environ.get("SUBLENS_LOCAL_BATCH", "10")))
            )
        except ValueError:
            local_batch_default = 10
        baidu_app_id_default, baidu_default_secret = config.load_baidu_credentials()
        self._json(
            200,
            {
                "version": __version__,
                "default_root": roots[0] if roots else str(default_roots()[0]),
                "roots": roots,
                "home": str(config.HOME),
                "platform": sys.platform,
                "google_cloud_supported": True,
                "baidu_supported": True,
                "baidu_monthly_limit_default": 1_000_000,
                "baidu_app_id_default": baidu_app_id_default,
                "baidu_credentials_configured": bool(
                    baidu_app_id_default and baidu_default_secret
                ),
                "reuse_existing_subs_supported": True,
                "local_auto_supported": True,
                "deepseek_supported": True,
                "deepseek_url_default": os.environ.get(
                    "SUBLENS_DEEPSEEK_URL", "http://127.0.0.1:3425/v1"
                ),
                "deepseek_model_default": os.environ.get(
                    "SUBLENS_DEEPSEEK_MODEL", "opencode-go/deepseek-v4.1-flash"
                ),
                "model_control_supported": True,
                "mux_supported": True,
                "refresh_asr_supported": True,
                "append_batch_supported": True,
                "local_url_default": os.environ.get("SUBLENS_LOCAL_URL")
                or "http://127.0.0.1:1234/v1",
                "local_model_default": os.environ.get("SUBLENS_LOCAL_MODEL") or "",
                "local_batch_default": local_batch_default,
            },
        )

    def _api_model_status(self) -> None:
        server: SubLensHTTPServer = self.server  # type: ignore[assignment]
        now = time.time()
        with server.model_status_lock:
            if server.model_status_cache is None or now - server.model_status_at >= 1.0:
                server.model_status_cache = _collect_model_status()
                server.model_status_at = now
            payload = dict(server.model_status_cache)
        payload["control"] = server.model_control.snapshot()
        payload["active_jobs"] = len(server.jobs.active_jobs())
        self._json(200, payload)

    def _api_model_action(self, action: str) -> None:
        server: SubLensHTTPServer = self.server  # type: ignore[assignment]
        control = server.model_control
        label = "启动" if action == "start" else "关闭"
        if not control.try_begin(action):
            return self._error(409, "本地模型正在执行另一个启动/关闭操作，请稍候")
        success = False
        message = ""
        detail = ""
        try:
            active = server.jobs.active_jobs()
            if active:
                message = (
                    f"还有 {len(active)} 个任务正在运行或排队，"
                    f"请等待完成或取消后再{label}本地模型"
                )
                return self._error(409, message)
            online = bool(_collect_model_status().get("online"))
            if action == "start" and online:
                success = True
                message = "本地模型已经在运行"
                self._json(
                    200,
                    {"ok": True, "online": True, "changed": False, "message": message},
                )
                return
            if action == "stop" and not online:
                success = True
                message = "本地模型已经关闭"
                self._json(
                    200,
                    {"ok": True, "online": False, "changed": False, "message": message},
                )
                return
            detail = _run_model_script(action)
            expected_online = action == "start"
            deadline = time.time() + (20.0 if action == "start" else 8.0)
            while time.time() < deadline:
                if bool(_collect_model_status().get("online")) == expected_online:
                    break
                time.sleep(0.5)
            else:
                if action == "start":
                    raise RuntimeError(
                        "启动脚本已结束，但模型服务仍不可用；"
                        "请查看 F:\\AI\\logs\\llama-server.err.log"
                    )
                raise RuntimeError("关闭脚本已结束，但模型服务仍在响应；请稍后重试")
            with server.model_status_lock:
                server.model_status_cache = None
                server.model_status_at = 0.0
            success = True
            message = "本地模型已启动" if action == "start" else "本地模型已关闭"
            result: dict[str, Any] = {
                "ok": True,
                "online": expected_online,
                "changed": True,
                "message": message,
            }
            if detail:
                result["detail"] = detail[-800:]
            self._json(200, result)
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            self._error(500, message)
        finally:
            control.finish(action, message, None if success else message or None)

    def _api_dirs(self, query: dict[str, list[str]]) -> None:
        server: SubLensHTTPServer = self.server  # type: ignore[assignment]
        path_text = (query.get("path") or [""])[0].strip()
        if not path_text:
            with server.roots_lock:
                roots = [str(p) for p in server.roots]
            return self._json(200, {"roots": roots, "drives": _list_local_drives()})
        path = Path(path_text).expanduser()
        if not path.exists():
            return self._error(404, f"目录不存在或不可访问: {path}")
        if not path.is_dir():
            return self._error(400, f"不是目录: {path}")
        try:
            payload = _browse_dirs(path)
        except OSError as exc:
            return self._error(403, f"无法读取目录: {exc}")
        self._json(200, payload)

    def _api_movies(self, query: dict[str, list[str]]) -> None:
        server: SubLensHTTPServer = self.server  # type: ignore[assignment]
        root_text = (query.get("root") or [""])[0].strip()
        if not root_text:
            with server.roots_lock:
                root_text = str(server.roots[0]) if server.roots else str(default_roots()[0])
        refresh = (query.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
        root = Path(root_text).expanduser()
        if not root.is_dir():
            return self._error(400, f"目录不存在或不可访问: {root}")
        server.add_root(root)
        movies, truncated = server.scanner.scan(root, refresh=refresh)
        self._json(
            200,
            {
                "root": str(root),
                "count": len(movies),
                "limit": MAX_SCAN,
                "truncated": truncated,
                "movies": movies,
            },
        )

    def _api_probe(self, query: dict[str, list[str]]) -> None:
        path_text = (query.get("path") or [""])[0]
        if not path_text:
            return self._error(400, "缺少 path 参数")
        path = Path(path_text)
        if not path.is_file():
            return self._error(404, "视频不存在")
        if not self._allowed(path):
            return self._error(403, "路径不在已扫描的媒体目录内")
        try:
            info = media.probe(path)
        except media.MediaError as exc:
            return self._error(400, str(exc))
        streams = []
        for stream in info.streams:
            streams.append(
                {
                    "index": stream.index,
                    "kind": stream.kind,
                    "codec": stream.codec,
                    "language": stream.language,
                    "lang": stream.lang,
                    "lang_name": media.lang_name(stream.lang),
                    "title": stream.title,
                    "channels": stream.channels,
                    "layout": stream.layout,
                    "width": stream.width,
                    "height": stream.height,
                    "default": stream.default,
                    "forced": stream.forced,
                    "text": stream.is_text_subtitle,
                    "describe": stream.describe(),
                }
            )
        self._json(
            200,
            {
                "path": str(info.path),
                "format": info.format,
                "duration": info.duration,
                "duration_text": media.format_duration(info.duration),
                "size": info.size,
                "size_text": media.format_size(info.size),
                "streams": streams,
                "sidecar_subtitles": _list_sidecar_subtitles(path),
                "mux_output_name": f"{path.stem}.mux.mkv",
            },
        )

    def _api_download(self, query: dict[str, list[str]]) -> None:
        path_text = (query.get("path") or [""])[0]
        path = Path(path_text)
        if path.suffix.lower() not in (".srt", ".ass", ".ssa", ".vtt"):
            return self._error(403, "只允许下载字幕文件")
        if not path.is_file() or not self._allowed(path):
            return self._error(404, "字幕不存在")
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{quote(path.name)}",
        )
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- POST -----------------------------------------------------------
    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        self._body_cache = None
        try:
            # 先消费请求体，避免 keep-alive 下未读的 body 污染下一个请求
            self._read_body()
            if path == "/api/mux":
                return self._api_mux()
            if path == "/api/jobs":
                return self._api_create_job()
            if path == "/api/batches":
                return self._api_create_batch()
            if path == "/api/model/start":
                return self._api_model_action("start")
            if path == "/api/model/stop":
                return self._api_model_action("stop")
            match = BATCH_APPEND_RE.match(path)
            if match:
                return self._api_append_batch(match.group(1))
            match = BATCH_CANCEL_RE.match(path)
            if match:
                batch = self.server.jobs.cancel_batch(match.group(1))  # type: ignore[attr-defined]
                if batch is None:
                    return self._error(404, "批量任务不存在")
                return self._json(200, {"batch": batch})
            match = BATCH_RETRY_RE.match(path)
            if match:
                batch = self.server.jobs.retry_batch(match.group(1))  # type: ignore[attr-defined]
                if batch is None:
                    return self._error(409, "没有可重试的失败集")
                return self._json(201, {"batch": batch})
            match = CANCEL_RE.match(path)
            if match:
                job = self.server.jobs.cancel(match.group(1))  # type: ignore[attr-defined]
                if job is None:
                    return self._error(404, "任务不存在")
                return self._json(200, {"job": job.to_dict()})
            if path == "/api/reveal":
                return self._api_open_path(reveal=True)
            if path == "/api/open":
                return self._api_open_path(reveal=False)
            return self._error(404, "接口不存在")
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._error(500, f"服务器错误: {exc}")

    def _api_create_job(self) -> None:
        data = self._read_json()
        video = Path(str(data.get("video", "")))
        if not video.is_file():
            return self._error(400, "视频不存在")
        if video.suffix.lower() not in VIDEO_EXTS:
            return self._error(400, "不支持的视频格式")
        if not self._allowed(video):
            return self._error(403, "视频不在已扫描的媒体目录内")
        options = _parse_job_options(data)
        job = self.server.jobs.create(video, options)  # type: ignore[attr-defined]
        self._json(201, {"job": job.to_dict()})

    def _api_mux(self) -> None:
        data = self._read_json()
        video = Path(str(data.get("video", "")))
        subtitle = Path(str(data.get("subtitle", "")))
        if not video.is_file():
            return self._error(400, "视频不存在")
        if video.suffix.lower() not in VIDEO_EXTS:
            return self._error(400, "不支持的视频格式")
        if not self._allowed(video):
            return self._error(403, "视频不在已扫描的媒体目录内")
        if not subtitle.is_file():
            return self._error(400, "字幕文件不存在")
        if subtitle.suffix.lower() not in SUBTITLE_EXTS:
            return self._error(400, "字幕文件仅支持 .srt / .ass / .ssa / .vtt")
        if not self._allowed(subtitle):
            return self._error(403, "字幕文件不在已扫描的媒体目录内")
        force = bool(data.get("force", False))
        output_text = str(data.get("output") or "").strip()
        out = (
            Path(output_text).expanduser()
            if output_text
            else video.with_name(f"{video.stem}.mux.mkv")
        )
        try:
            if out.resolve() in (video.resolve(), subtitle.resolve()):
                return self._error(400, "输出文件不能覆盖原视频或字幕文件")
        except OSError:
            pass
        if out.suffix.lower() != ".mkv":
            return self._error(400, "只封装字幕请输出 .mkv 文件")
        if not self._allowed(out):
            return self._error(403, "输出目录不在已扫描的媒体目录内")
        title = str(data.get("title") or "外挂字幕").strip()[:80] or "外挂字幕"
        language = str(data.get("language") or "chi").strip()[:20] or "chi"

        with self.server.mux_lock:  # type: ignore[attr-defined]
            if out.exists() and not force:
                return self._error(
                    409,
                    f"输出文件已存在：{out.name}。请勾选“覆盖已有封装文件”后再试。",
                )
            if out.exists() and not out.is_file():
                return self._error(400, "输出路径不是普通文件")
            temp_out = out.with_name(f".{out.stem}.muxing{out.suffix}")
            try:
                info = media.probe(video)
                if temp_out.exists():
                    temp_out.unlink()
                media.mux_subtitle(
                    video,
                    subtitle,
                    temp_out,
                    info=info,
                    language=language,
                    title=title,
                )
                if not temp_out.is_file() or temp_out.stat().st_size == 0:
                    raise media.MediaError("封装结果为空")
                os.replace(temp_out, out)
            except media.MediaError as exc:
                return self._error(400, str(exc))
            except OSError as exc:
                return self._error(500, f"封装失败: {exc}")
            finally:
                if temp_out.exists():
                    temp_out.unlink(missing_ok=True)

        try:
            size = out.stat().st_size
        except OSError:
            size = 0
        self._json(
            200,
            {
                "ok": True,
                "output": str(out),
                "output_name": out.name,
                "output_size": size,
                "output_size_text": media.format_size(size),
                "subtitle": str(subtitle),
                "subtitle_name": subtitle.name,
            },
        )

    def _api_create_batch(self) -> None:
        data = self._read_json()
        raw_videos = data.get("videos")
        if not isinstance(raw_videos, list) or not raw_videos:
            return self._error(400, "请先选择至少一个视频")
        if len(raw_videos) > MAX_BATCH_VIDEOS:
            return self._error(400, f"一次最多翻译 {MAX_BATCH_VIDEOS} 个视频")
        videos: list[Path] = []
        seen: set[str] = set()
        for item in raw_videos:
            if not isinstance(item, str) or not item.strip():
                return self._error(400, "videos 必须是视频路径列表")
            video = Path(item)
            key = str(video.resolve())
            if key in seen:
                continue
            seen.add(key)
            if not video.is_file():
                return self._error(400, f"视频不存在: {video.name or video}")
            if video.suffix.lower() not in VIDEO_EXTS:
                return self._error(400, f"不支持的视频格式: {video.name}")
            if not self._allowed(video):
                return self._error(403, "视频不在已扫描的媒体目录内")
            videos.append(video)
        if not videos:
            return self._error(400, "请先选择至少一个视频")
        options = _parse_job_options(data)
        # 轨道索引因集而异，批量任务每集都使用自动选轨，避免串轨。
        options["subtitle"] = None
        options["audio"] = None
        name = str(data.get("name", "") or "").strip()[:120]
        batch = self.server.jobs.create_batch(videos, options, name=name)  # type: ignore[attr-defined]
        payload = self.server.jobs.batch_view(batch.id)  # type: ignore[attr-defined]
        self._json(201, {"batch": payload})

    def _api_append_batch(self, batch_id: str) -> None:
        data = self._read_json()
        raw_videos = data.get("videos")
        if not isinstance(raw_videos, list) or not raw_videos:
            return self._error(400, "请先选择至少一个要追加的视频")
        videos: list[Path] = []
        for item in raw_videos:
            if not isinstance(item, str) or not item.strip():
                return self._error(400, "videos 必须是视频路径列表")
            video = Path(item)
            if not video.is_file():
                return self._error(400, f"视频不存在: {video.name or video}")
            if video.suffix.lower() not in VIDEO_EXTS:
                return self._error(400, f"不支持的视频格式: {video.name}")
            if not self._allowed(video):
                return self._error(403, "视频不在已扫描的媒体目录内")
            videos.append(video)
        try:
            result = self.server.jobs.append_to_batch(batch_id, videos)  # type: ignore[attr-defined]
        except ValueError as exc:
            return self._error(409, str(exc))
        if result is None:
            return self._error(404, "批量任务不存在")
        view, added_ids, duplicates = result
        self._json(
            200,
            {
                "batch": view,
                "added": len(added_ids),
                "duplicates": len(duplicates),
            },
        )

    def _api_open_path(self, reveal: bool) -> None:
        data = self._read_json()
        path = Path(str(data.get("path", "")))
        if not path.exists():
            return self._error(404, "文件不存在")
        if not self._allowed(path):
            return self._error(403, "路径不在已扫描的媒体目录内")
        try:
            if os.name == "nt":
                if reveal:
                    if path.is_dir():
                        subprocess.Popen(["explorer", str(path)])
                    else:
                        subprocess.Popen(["explorer", "/select,", str(path)])
                else:
                    os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                if reveal:
                    subprocess.Popen(["open", "-R", str(path)])
                else:
                    subprocess.Popen(["open", str(path)])
            else:
                target = path.parent if reveal else path
                subprocess.Popen(["xdg-open", str(target)])
        except Exception as exc:  # noqa: BLE001
            return self._error(500, f"无法打开: {exc}")
        self._json(200, {"ok": True})


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    roots: Optional[list[str]] = None,
    open_browser: bool = True,
) -> int:
    config.ensure_dirs()
    root_paths = [Path(r) for r in roots] if roots else default_roots()
    try:
        httpd = SubLensHTTPServer((host, port), root_paths)
    except OSError as exc:
        print(f"无法启动网页服务: {exc}", file=sys.stderr)
        return 1

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{display_host}:{port}/"
    print("=" * 64)
    print("SubLens 网页版已启动")
    print(f"地址    : {url}")
    print(f"媒体目录: {', '.join(str(p) for p in root_paths)}")
    if host in ("0.0.0.0", "::"):
        print("警告    : 正在监听所有网卡，请只在可信局域网使用")
    print("按 Ctrl+C 停止")
    print("=" * 64, flush=True)

    if open_browser:
        threading.Timer(0.8, lambda: _open_browser(url)).start()
    try:
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n正在停止...")
    finally:
        httpd.jobs.shutdown()
        httpd.server_close()
    return 0


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        pass


if __name__ == "__main__":
    raise SystemExit(serve())
