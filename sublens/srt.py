"""SRT 解析、时间轴处理与中文字幕排版。"""

from __future__ import annotations

import html
import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_PUNCT = "，。！？；：、,.!?;:…"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")
_TIMING_RE = re.compile(
    r"(?P<h>\d{1,3}):(?P<m>\d{2}):(?P<s>\d{2})[,.](\d{1,3})"
    r"\s*-->\s*"
    r"(?P<h2>\d{1,3}):(?P<m2>\d{2}):(?P<s2>\d{2})[,.](\d{1,3})"
)


@dataclass
class Cue:
    start: float
    end: float
    lines: list[str] = field(default_factory=list)
    index: int = 0

    def __post_init__(self) -> None:
        if self.end < self.start:
            self.end = self.start + 0.5

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def _to_seconds(h: str, m: str, s: str, ms: str) -> float:
    frac = int(ms.ljust(3, "0")[:3]) / 1000.0
    return int(h) * 3600 + int(m) * 60 + int(s) + frac


def format_timestamp(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total_ms = int(round(seconds * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_srt(text: str) -> list[Cue]:
    """解析 SRT 文本，容忍缺序号、CRLF、BOM、时间轴后的定位参数。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    blocks = re.split(r"\n{2,}", text.strip())
    cues: list[Cue] = []
    for block in blocks:
        lines = [ln.rstrip() for ln in block.split("\n")]
        timing_at: Optional[int] = None
        for i, line in enumerate(lines):
            if "-->" in line:
                timing_at = i
                break
        if timing_at is None:
            continue
        m = _TIMING_RE.search(lines[timing_at])
        if not m:
            continue
        start = _to_seconds(m.group("h"), m.group("m"), m.group("s"), m.group(4))
        end = _to_seconds(m.group("h2"), m.group("m2"), m.group("s2"), m.group(8))
        body = lines[timing_at + 1:]
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        if not body:
            continue
        cues.append(Cue(start=start, end=end, lines=body))
    cues.sort(key=lambda c: (c.start, c.end))
    for i, cue in enumerate(cues, 1):
        cue.index = i
    return cues


def read_text_auto(path: str | Path) -> str:
    """按 BOM/UTF-8/GB18030/CP1252 顺序猜测编码。"""
    data = Path(path).read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig")
    for enc in ("utf-8", "gb18030", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_srt_file(path: str | Path) -> list[Cue]:
    return parse_srt(read_text_auto(path))


def write_srt_file(path: str | Path, cues: Sequence[Cue], bom: bool = False) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[str] = []
    for i, cue in enumerate(cues, 1):
        text = "\n".join(line for line in cue.lines if line is not None)
        chunks.append(
            f"{i}\n{format_timestamp(cue.start)} --> {format_timestamp(cue.end)}\n{text}\n"
        )
    content = "\n".join(chunks)
    with open(out, "w", encoding="utf-8-sig" if bom else "utf-8", newline="\n") as fh:
        fh.write(content)
    return out


def strip_markup(text: str) -> tuple[str, bool]:
    """去掉 HTML/ASS 样式标签，返回 (纯文本, 是否斜体)。"""
    italic = bool(re.search(r"<i>|\{\\i1\}", text, re.I))
    plain = _HTML_TAG_RE.sub("", text)
    plain = _ASS_TAG_RE.sub("", plain)
    plain = html.unescape(plain)
    plain = plain.replace("\u200b", "").replace("\ufeff", "")
    return plain.strip(), italic


def normalize_chinese(text: str) -> str:
    """清理谷歌翻译结果里的空格、半角标点和省略号。"""
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"[ \t]+", " ", text).strip()
    text = re.sub(r"\.{3,}", "……", text)
    text = re.sub(r"…{3,}", "……", text)
    if _CJK_RE.search(text):
        # 中文语境下把紧跟汉字的半角标点换成全角
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s*,\s*", "，", text)
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s*!\s*", "！", text)
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s*\?\s*", "？", text)
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s*;\s*", "；", text)
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s*:\s*", "：", text)
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s+([，。！？；：、])", r"\1", text)
        # “20 分钟” -> “20分钟”
        text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=\d)", "", text)
        text = re.sub(r"(?<=\d)\s+(?=[\u4e00-\u9fff])", "", text)
        # 对白破折号统一成 "- "（不处理负数）
        text = re.sub(r"(?m)^[—–-]+\s*(?=[\u4e00-\u9fffA-Za-z…])", "- ", text)
        # “B-7、立即……”这类编号后的顿号应为逗号
        text = re.sub(r"(?<=[A-Za-z]-\d)、", "，", text)
    return text.strip()


def _tokens(text: str) -> list[str]:
    """按标点切分，标点跟随前文；保留英文单词间空格。"""
    pattern = rf"[^{_PUNCT}\s]+[\s{_PUNCT}]*"
    tokens = re.findall(pattern, text)
    if not tokens:
        tokens = [text]
    return tokens


def wrap_text(
    text: str, max_chars: int = 22, max_lines: int = 2, normalize: bool = True
) -> list[str]:
    """把一行译文折成适合字幕的若干行（中文按字宽，英文按词）。"""
    text = normalize_chinese(text) if normalize else re.sub(r"\s+", " ", text).strip()
    if not text:
        return [""]
    if not normalize:
        lines = textwrap.wrap(
            text, width=max_chars, break_long_words=False, break_on_hyphens=False
        ) or [text]
        if len(lines) > max_lines:
            lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1:])]
        return lines
    if "\n" in text:
        # 翻译结果自带换行：逐段处理，再合并
        parts: list[str] = []
        for part in text.split("\n"):
            part = part.strip()
            if part:
                parts.extend(
                    wrap_text(
                        part,
                        max_chars=max_chars,
                        max_lines=max_lines,
                        normalize=normalize,
                    )
                )
        return parts[:max_lines] if len(parts) > max_lines else parts

    lines: list[str] = []
    cur = ""
    for token in _tokens(text):
        if not token:
            continue
        if len(cur) + len(token) <= max_chars:
            cur += token
            continue
        if cur.strip():
            lines.append(cur.strip())
        while len(token) > max_chars:
            lines.append(token[:max_chars].strip())
            token = token[max_chars:]
        cur = token
    if cur.strip():
        lines.append(cur.strip())

    if not lines:
        lines = [text]
    if len(lines) > max_lines:
        head = lines[: max_lines - 1]
        tail = "".join(lines[max_lines - 1:]).strip()
        lines = head + [tail]
    return [ln for ln in lines if ln]


def layout_cue(units: Sequence[str], italic: bool = False) -> list[str]:
    """把一条字幕的若干语义单元（对白/双人对话）排成 1-3 行。"""
    clean = [normalize_chinese(u) for u in units if u and u.strip()]
    if not clean:
        return [""]
    if len(clean) == 1:
        # 短句保持两行；长句允许三行，避免把两行硬挤成超长行
        max_lines = 2 if len(clean[0]) <= 40 else 3
        lines = wrap_text(clean[0], max_chars=22, max_lines=max_lines)
    elif len(clean) == 2:
        lines = []
        for unit in clean:
            wrapped = wrap_text(unit, max_chars=30, max_lines=1)
            lines.extend(wrapped)
    else:
        lines = [normalize_chinese(u) for u in clean]
        if len(lines) > 3:
            lines = lines[:2] + [" ".join(lines[2:])]
    if italic:
        lines = [f"<i>{ln}</i>" for ln in lines]
    return lines


def layout_original(lines: Sequence[str], max_chars: int = 42, max_lines: int = 2) -> list[str]:
    """排版双语字幕里的原文（不转换标点）。"""
    clean: list[str] = []
    for line in lines:
        text, _ = strip_markup(line)
        if text:
            clean.append(text)
    if not clean:
        return []
    if len(clean) >= 2 and all(line.startswith("-") for line in clean):
        return [wrap_text(line, max_chars=max_chars, max_lines=1, normalize=False)[0] for line in clean]
    joined = " ".join(clean)
    return wrap_text(joined, max_chars=max_chars, max_lines=max_lines, normalize=False)


def fix_timings(cues: list[Cue], min_duration: float = 0.6) -> None:
    """修正零时长、重叠和倒序。"""
    for i, cue in enumerate(cues):
        if cue.end <= cue.start:
            cue.end = cue.start + min_duration
        if i + 1 < len(cues):
            nxt = cues[i + 1]
            if cue.end > nxt.start:
                cue.end = max(cue.start + 0.2, nxt.start - 0.01)


def merge_asr_segments(
    segments: Iterable[tuple[float, float, str]],
    max_gap: float = 0.7,
    max_duration: float = 8.0,
    max_chars: int = 90,
) -> list[Cue]:
    """把 Whisper 的碎片段合并成适合阅读的字幕条。"""
    cues: list[Cue] = []
    cur: Optional[Cue] = None
    for start, end, text in segments:
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        if cur is not None:
            gap = start - cur.end
            joined_len = len(cur.text) + 1 + len(text)
            if (
                gap <= max_gap
                and (end - cur.start) <= max_duration
                and joined_len <= max_chars
                and not re.search(r"[.!?。！？]$", cur.text)
            ):
                cur.lines = [cur.text + " " + text]
                cur.end = max(cur.end, end)
                continue
            cues.append(cur)
        cur = Cue(start=start, end=end, lines=[text])
    if cur is not None:
        cues.append(cur)
    fix_timings(cues)
    for i, cue in enumerate(cues, 1):
        cue.index = i
    return cues


def merge_short_fragments(
    cues: Sequence[Cue],
    max_short_chars: int = 4,
    max_gap: float = 0.05,
    max_duration: float = 13.0,
    max_chars: int = 90,
) -> list[Cue]:
    """把零间隔的短尾片段（如「凍」+「えた」）并回前一条字幕。

    Whisper 的词级时间戳偶尔会把一个词或短语的尾巴切成独立片段。
    只在两条字幕首尾相接、前一条未以句末标点结束、后一条很短且合并后
    时长不超过 13 秒时合并，避免把正常的短对话误并。
    """
    result: list[Cue] = []
    for cue in cues:
        raw = re.sub(r"\s+", "", cue.text)
        if result:
            prev = result[-1]
            prev_text = prev.text.strip()
            combined_len = len(re.sub(r"\s+", "", prev_text)) + len(raw)
            if (
                cue.start - prev.end <= max_gap
                and len(raw) <= max_short_chars
                and not re.search(r"[。！？!?…]\s*$", prev_text)
                and cue.end - prev.start <= max_duration
                and combined_len <= max_chars
            ):
                left = prev_text.rstrip()
                right = cue.text.lstrip()
                if (
                    left
                    and right
                    and re.search(r"[A-Za-z0-9]$", left)
                    and re.match(r"[A-Za-z0-9]", right)
                ):
                    joined = left + " " + right
                else:
                    joined = left + right
                result[-1] = Cue(
                    prev.start, max(prev.end, cue.end), [joined], index=len(result)
                )
                continue
        result.append(Cue(cue.start, cue.end, list(cue.lines), index=len(result) + 1))
    return result
