"""按作品名匹配术语表，用于字幕术语统一和 Whisper 专名提示。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

_SEASON_RE = re.compile(r"^(?:season\s*\d+|s\d+|第\s*[0-9一二三四五六七八九十]+\s*季)$", re.I)
_YEAR_RE = re.compile(r"\s*[（(](?:19|20)\d{2}[）)]\s*")
_EPISODE_RE = re.compile(r"\s+[-–—]\s*S\d+E\d+.*$", re.I)


def series_title_for_video(video: str | Path) -> str:
    """从番剧目录/文件名推断作品名，用作术语表键。"""
    path = Path(video)
    parent = path.parent
    name = parent.name
    if _SEASON_RE.match(name) and parent.parent.name:
        name = parent.parent.name
    elif not _YEAR_RE.search(name):
        # 电影根目录这样的泛目录名不能当作品名，优先用文件名。
        name = _EPISODE_RE.sub("", path.stem)
    name = _YEAR_RE.sub("", name).strip()
    name = re.sub(r"\s+", " ", name)
    return name[:100]


def _glossary_path() -> Optional[Path]:
    env = (os.environ.get("SUBLENS_GLOSSARY") or "").strip()
    if env:
        return Path(env).expanduser()
    candidates = [
        Path(r"F:\AI\glossary.json"),
        Path.home() / ".sublens" / "glossary.json",
    ]
    return next((path for path in candidates if path.is_file()), None)


def _load_glossary() -> dict[str, Any]:
    path = _glossary_path()
    if not path:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def get_video_glossary(video: str | Path) -> dict[str, str]:
    """返回给翻译 prompt 的上下文和给 Whisper 的 initial_prompt。"""
    title = series_title_for_video(video)
    entry = _load_glossary().get(title)
    if not isinstance(entry, dict):
        entry = {}
    work = entry.get("work") if isinstance(entry.get("work"), str) else ""
    terms = entry.get("terms") if isinstance(entry.get("terms"), dict) else {}
    prompt = entry.get("whisper_prompt") if isinstance(entry.get("whisper_prompt"), str) else ""
    if title:
        context = f"作品背景：《{title}》"
        if work and work != title:
            context += f"（{work}）"
        context += (
            "。请使用该作品通行的简体中文译名，保持角色名、地名、组织名和"
            "专有名词前后一致。"
        )
    else:
        context = "请使用通行的简体中文译名，保持角色名和专有名词前后一致。"
    if terms:
        pairs = "；".join(
            f"{source}→{target}"
            for source, target in terms.items()
            if str(source).strip() and str(target).strip()
        )
        if pairs:
            context += "\n固定译名（原文出现以下词时必须采用右侧中文）：" + pairs + "。"
    return {"title": title, "context": context, "whisper_prompt": prompt.strip()}
