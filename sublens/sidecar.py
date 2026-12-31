"""已有中文字幕检测与外挂字幕原地封装。

自动流程里的“已有中文”既包括视频内的中文字幕轨，也包括同目录、
同片名（同 stem）的中文外挂字幕。优先复用这些资源，避免重复翻译。
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import media, srt

SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".vtt"}

_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f]")
_LATIN_RE = re.compile(r"[A-Za-z]")

_ZH_TITLE_RE = re.compile(
    r"中文|中字|汉语|漢語|漢|汉|中文|普通话|普通話|国语|國語|粤语|粵語|"
    r"简体|簡體|繁体|繁體|简英|繁英|chinese|mandarin|cantonese|"
    r"(?<![a-z])zh(?:[-_ ]?(?:cn|tw|hk|hans|hant|sg))?(?![a-z])",
    re.I,
)
_ZH_TOKENS = {
    "zh", "zho", "chi", "chs", "cht", "cmn", "yue", "chinese",
    "mandarin", "cantonese", "中文", "中字", "中文", "汉语", "漢語",
    "简体", "簡體", "繁体", "繁體", "简英", "繁英", "国语", "國語",
    "粤语", "粵語", "普通话", "普通話",
}
_EN_TOKENS = {"en", "eng", "english"}
_SIMPLIFIED_TOKENS = {"chs", "cn", "hans", "simplified", "简", "简体", "簡體", "简英"}
_TRADITIONAL_TOKENS = {"cht", "tw", "hk", "hant", "traditional", "繁", "繁体", "繁體", "繁英"}
_BILINGUAL_RE = re.compile(r"(?:zh[-_. ]?(?:en|eng)|(?:简|繁)英|bilingual|雙語|双语)", re.I)
_FORCED_RE = re.compile(r"(?:^|[._\-\s()（）\[\]])forced(?=$|[._\-\s()（）\[\]])|强制字幕|強制字幕", re.I)
_OTHER_LANG_TOKENS = {
    "en", "eng", "english", "ja", "jp", "jpn", "japanese", "ko", "kor", "korean",
    "fr", "fra", "fre", "french", "de", "deu", "ger", "german", "es", "spa",
    "spanish", "pt", "por", "portuguese", "it", "ita", "italian", "ru", "rus",
    "russian", "th", "tha", "thai", "vi", "vie", "vietnamese", "ar", "ara",
    "arabic", "id", "ind", "indonesian",
}


@dataclass(frozen=True)
class ExternalSubtitle:
    path: Path
    title: str
    score: int
    simplified: bool = False
    traditional: bool = False
    bilingual: bool = False


def looks_chinese_metadata(language: Optional[str], title: Optional[str]) -> bool:
    lang = (language or "").strip().lower()
    if lang.startswith("zh") or lang in (
        "chi", "zho", "cmn", "yue", "chs", "cht"
    ):
        return True
    return bool(title and _ZH_TITLE_RE.search(title))


def find_embedded_chinese_subtitle(info: media.MediaInfo) -> Optional[media.StreamInfo]:
    """找一条完整的（非 forced）内嵌中文字幕轨，优先文本字幕。"""
    candidates = [
        s for s in info.subtitle_streams
        if not s.forced and looks_chinese_metadata(s.language, s.title)
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda s: (
            0 if s.is_bitmap_subtitle else 1,
            bool(s.default),
            -s.index,
        ),
    )


def _tokens(rest: str) -> list[str]:
    return [
        p for p in re.split(r"[._\-\s()（）\[\]{}]+", rest.casefold()) if p
    ]


def _subtitle_text(path: Path) -> str:
    """取字幕正文，供无法从文件名判断语种时嗅探中文；ASS 只读 Dialogue。"""
    try:
        raw = srt.read_text_auto(path)
    except (OSError, UnicodeError):
        return ""
    if path.suffix.lower() in (".ass", ".ssa"):
        chunks: list[str] = []
        for line in raw.splitlines():
            if line.startswith(("Dialogue:", "Comment:")):
                parts = line.split(",", 9)
                if len(parts) == 10:
                    chunks.append(parts[9])
        raw = " ".join(chunks)
    else:
        lines: list[str] = []
        for line in raw.splitlines():
            text = line.strip()
            if (
                not text
                or text.isdigit()
                or "-->" in text
                or text.startswith(("WEBVTT", "NOTE", "STYLE", "REGION"))
            ):
                continue
            lines.append(text)
        raw = " ".join(lines)
    raw = re.sub(r"\{[^}]*\}", " ", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    return raw.replace("\\N", " ").replace("\\n", " ")


def _is_chinese_text(text: str) -> bool:
    han = len(_HAN_RE.findall(text))
    kana = len(_KANA_RE.findall(text))
    latin = len(_LATIN_RE.findall(text))
    if han < 10:
        return False
    if kana > max(2, int(han * 0.25)):
        return False
    # 允许中英双语；纯英文/韩文等 Han 很少，会被拦下。
    return han >= latin * 0.15


def _score_candidate(
    path: Path, simplified: bool, traditional: bool, bilingual: bool,
    rest: str, target_lang: str,
) -> int:
    target = (target_lang or "zh-CN").lower()
    prefers_traditional = any(tag in target for tag in ("tw", "hk", "hant", "mo"))
    score = 60
    if simplified:
        score += 8 if prefers_traditional else 30
    elif traditional:
        score += 30 if prefers_traditional else 8
    else:
        # 中文字幕没有标明简繁时，简体目标优先于繁体参考字幕。
        score += 0 if prefers_traditional else 22
    if not bilingual:
        score += 8
    if "default" in _tokens(rest):
        score += 4
    if path.suffix.lower() in (".ass", ".ssa"):
        score += 2
    if re.search(r"sdh|hearing|听障|聽障", rest, re.I):
        score -= 4
    return score


def external_title(simplified: bool, traditional: bool, bilingual: bool) -> str:
    if bilingual:
        if simplified:
            return "简英双语"
        if traditional:
            return "繁英双语"
        return "中英双语"
    if simplified:
        return "简体中文"
    if traditional:
        return "繁體中文"
    return "中文"


def find_external_chinese_subtitles(
    video: str | Path, target_lang: str = "zh-CN"
) -> list[ExternalSubtitle]:
    """找同目录、同 stem 的中文外挂字幕，按适合程度排序。"""
    video = Path(video)
    parent = video.parent
    stem = video.stem + "."
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return []
    results: list[ExternalSubtitle] = []
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        path = Path(entry.path)
        if path.suffix.lower() not in SUBTITLE_EXTS or not path.name.startswith(stem):
            continue
        if path.suffix.lower() == ".vtt":
            continue
        rest = path.name[len(stem):-len(path.suffix)]
        tokens = _tokens(rest)
        token_set = set(tokens)
        has_zh = bool(_ZH_TITLE_RE.search(rest)) or bool(token_set & _ZH_TOKENS)
        if not has_zh and token_set & _OTHER_LANG_TOKENS:
            continue
        if _FORCED_RE.search(rest):
            continue
        example = _subtitle_text(path)
        if not _is_chinese_text(example):
            continue
        simplified = bool(token_set & _SIMPLIFIED_TOKENS) or bool(
            re.search(r"(?i)(?:^|[._\-\s])zh(?=[._\-\s]*cn\b)|chinese\s*[\(（]\s*简", rest)
        )
        traditional = bool(token_set & _TRADITIONAL_TOKENS) or bool(
            re.search(r"(?i)(?:^|[._\-\s])zh(?=[._\-\s]*(?:tw|hk)\b)|chinese\s*[\(（]\s*繁", rest)
        )
        bilingual = bool(_BILINGUAL_RE.search(rest)) or (
            "zh" in token_set and bool(token_set & _EN_TOKENS)
        )
        score = _score_candidate(
            path, simplified, traditional, bilingual, rest, target_lang
        )
        results.append(
            ExternalSubtitle(
                path=path,
                title=external_title(simplified, traditional, bilingual),
                score=score,
                simplified=simplified,
                traditional=traditional,
                bilingual=bilingual,
            )
        )
    results.sort(key=lambda c: (-c.score, c.path.name.casefold()))
    return results


def best_external_chinese_subtitle(
    video: str | Path, target_lang: str = "zh-CN"
) -> Optional[ExternalSubtitle]:
    candidates = find_external_chinese_subtitles(video, target_lang)
    return candidates[0] if candidates else None


def _clear_readonly(path: Path) -> None:
    try:
        mode = path.stat().st_mode
        if not (mode & stat.S_IWRITE):
            os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


def _validate_replacement(
    before: media.MediaInfo, after: media.MediaInfo, video: Path
) -> None:
    if find_embedded_chinese_subtitle(after) is None:
        raise media.MediaError("封装后的文件没有找到中文字幕轨")
    if before.duration and after.duration and abs(before.duration - after.duration) > 1.0:
        raise media.MediaError(
            f"封装后时长不一致（{before.duration:.1f} → {after.duration:.1f}）"
        )
    before_av = [(s.kind, s.codec, s.language) for s in before.streams if s.kind in ("video", "audio")]
    after_av = [(s.kind, s.codec, s.language) for s in after.streams if s.kind in ("video", "audio")]
    if before_av != after_av:
        raise media.MediaError("封装后的视频/音频流与原片不一致")
    if len(after.streams) != len(before.streams) + 1:
        raise media.MediaError("封装后的轨道数量不符合预期")


def embed_external_subtitle_in_place(
    video: str | Path,
    candidate: ExternalSubtitle,
    info: Optional[media.MediaInfo] = None,
    *,
    progress=None,
) -> Path:
    """把外挂字幕作为默认中文字幕轨原地封装进视频。

    先写到同目录隐藏临时目录，验证后原子替换原片；原片只作为临时备份，
    成功即删除。外挂字幕本身不移动、不删除。失败时回滚原片。
    """
    video = Path(video)
    candidate_path = Path(candidate.path)
    if not video.is_file():
        raise media.MediaError(f"找不到视频 {video}")
    if not candidate_path.is_file():
        raise media.MediaError(f"找不到外挂字幕 {candidate_path}")
    if info is None:
        info = media.probe(video)
    staging = video.parent / ".sublens-tmp"
    staging.mkdir(exist_ok=True)
    temp = staging / f"{uuid.uuid4().hex}{video.suffix}"
    backup = video.with_name(video.name + ".sublens-original-backup")
    if backup.exists():
        raise media.MediaError(f"原片备份已存在，停止替换: {backup.name}")
    replaced = False
    try:
        media.mux_subtitle(
            video, candidate_path, temp, info=info, language="chi",
            title=candidate.title,
        )
        after = media.probe(temp)
        _validate_replacement(info, after, video)
        os.replace(video, backup)
        try:
            os.replace(temp, video)
            replaced = True
            # 验证最终文件名下的文件；失败则回滚。
            final_info = media.probe(video)
            _validate_replacement(info, final_info, video)
        except Exception:
            if replaced and video.exists():
                _clear_readonly(video)
                os.replace(video, temp)
                replaced = False
            if backup.exists():
                _clear_readonly(backup)
                os.replace(backup, video)
            raise
        _clear_readonly(backup)
        backup.unlink()
        backup = None
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        try:
            staging.rmdir()
        except OSError:
            pass
    return video
