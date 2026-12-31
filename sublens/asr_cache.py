"""Whisper 识别结果的持久化缓存。

只保存经过词级时间戳重建和幻听过滤后的字幕段；翻译或封装可以复用，
但跳过音轨提取和 Whisper。任何影响识别的参数变化都会生成新的缓存键。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from . import config

CACHE_SCHEMA = 1


def make_key(
    video: Path,
    *,
    model: str,
    language: Optional[str],
    initial_prompt: Optional[str],
    audio_index: Optional[int],
    device: str = "auto",
    compute_type: str = "auto",
    algorithm_version: str = "",
) -> str:
    stat = Path(video).stat()
    payload = {
        "schema": CACHE_SCHEMA,
        "algorithm": algorithm_version,
        "path": str(Path(video).resolve()),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "model": model,
        "language": (language or "auto").lower(),
        "initial_prompt": initial_prompt or "",
        "audio_index": audio_index,
        "device": device or "auto",
        "compute_type": compute_type or "auto",
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def cache_path(cache_key: str, cache_dir: Optional[Path] = None) -> Path:
    root = Path(cache_dir) if cache_dir else config.CACHE_DIR / "asr"
    return root / cache_key[:2] / f"{cache_key}.json"


def save(
    path: str | Path,
    cache_key: str,
    segments: Sequence[tuple[float, float, str]],
    metadata: Optional[dict[str, Any]] = None,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": CACHE_SCHEMA,
        "key": cache_key,
        "created_at": time.time(),
        "metadata": metadata or {},
        "segments": [[float(start), float(end), str(text)] for start, end, text in segments],
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def load(path: str | Path, cache_key: Optional[str] = None) -> Optional[list[tuple[float, float, str]]]:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA:
        return None
    if cache_key is not None and data.get("key") != cache_key:
        return None
    rows = data.get("segments")
    if not isinstance(rows, list) or not rows:
        return None
    result: list[tuple[float, float, str]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            return None
        try:
            start, end = float(row[0]), float(row[1])
        except (TypeError, ValueError):
            return None
        text = str(row[2] or "").strip()
        if not text or end < start:
            return None
        result.append((start, end, text))
    return result
