"""媒体探测与 ffmpeg 封装：选轨、提取字幕/音频、封装字幕。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

import av

from . import config


class MediaError(RuntimeError):
    """媒体处理失败。"""


# ---------------------------------------------------------------------------
# 语言代码
# ---------------------------------------------------------------------------

# ISO 639-2/B、639-2/T -> ISO 639-1
_LANG_TO_1 = {
    "eng": "en", "en": "en",
    "chi": "zh", "zho": "zh", "zh": "zh", "cmn": "zh", "yue": "zh",
    "jpn": "ja", "ja": "ja",
    "kor": "ko", "ko": "ko",
    "fre": "fr", "fra": "fr", "fr": "fr",
    "ger": "de", "deu": "de", "de": "de",
    "spa": "es", "es": "es",
    "ita": "it", "it": "it",
    "rus": "ru", "ru": "ru",
    "por": "pt", "pt": "pt",
    "dan": "da", "da": "da",
    "fin": "fi", "fi": "fi",
    "nor": "no", "no": "no", "nob": "no", "nno": "no",
    "swe": "sv", "sv": "sv",
    "dut": "nl", "nld": "nl", "nl": "nl",
    "pol": "pl", "pl": "pl",
    "tur": "tr", "tr": "tr",
    "ara": "ar", "ar": "ar",
    "hin": "hi", "hi": "hi",
    "tha": "th", "th": "th",
    "vie": "vi", "vi": "vi",
    "ind": "id", "id": "id",
    "may": "ms", "msa": "ms", "ms": "ms",
    "ces": "cs", "cze": "cs", "cs": "cs",
    "hun": "hu", "hu": "hu",
    "gre": "el", "ell": "el", "el": "el",
    "heb": "he", "he": "he",
    "ukr": "uk", "uk": "uk",
    "ron": "ro", "rum": "ro", "ro": "ro",
    "bul": "bg", "bg": "bg",
    "hrv": "hr", "hr": "hr",
    "srp": "sr", "sr": "sr",
    "slk": "sk", "slo": "sk", "sk": "sk",
    "slv": "sl", "sl": "sl",
    "est": "et", "et": "et",
    "lav": "lv", "lv": "lv",
    "lit": "lt", "lt": "lt",
    "fas": "fa", "per": "fa", "fa": "fa",
    "urd": "ur", "ur": "ur",
    "ben": "bn", "bn": "bn",
    "tam": "ta", "ta": "ta",
    "tel": "te", "te": "te",
    "mal": "ml", "ml": "ml",
    "fil": "tl", "tgl": "tl", "tl": "tl",
    "cat": "ca", "ca": "ca",
    "eus": "eu", "baq": "eu", "eu": "eu",
    "glg": "gl", "gl": "gl",
    "isl": "is", "ice": "is", "is": "is",
    "gle": "ga", "ga": "ga",
    "cym": "cy", "wel": "cy", "cy": "cy",
    "srp_latn": "sr",
    "und": None, "unk": None, "zxx": None, "mis": None,
}

_LANG_NAMES_ZH = {
    "en": "英语", "zh": "中文", "ja": "日语", "ko": "韩语", "fr": "法语",
    "de": "德语", "es": "西班牙语", "it": "意大利语", "ru": "俄语",
    "pt": "葡萄牙语", "da": "丹麦语", "fi": "芬兰语", "no": "挪威语",
    "sv": "瑞典语", "nl": "荷兰语", "pl": "波兰语", "tr": "土耳其语",
    "ar": "阿拉伯语", "hi": "印地语", "th": "泰语", "vi": "越南语",
    "id": "印尼语", "ms": "马来语", "cs": "捷克语", "hu": "匈牙利语",
    "el": "希腊语", "he": "希伯来语", "uk": "乌克兰语", "ro": "罗马尼亚语",
    "bg": "保加利亚语", "hr": "克罗地亚语", "sr": "塞尔维亚语",
    "sk": "斯洛伐克语", "sl": "斯洛文尼亚语", "et": "爱沙尼亚语",
    "lv": "拉脱维亚语", "lt": "立陶宛语", "fa": "波斯语", "ur": "乌尔都语",
    "bn": "孟加拉语", "ta": "泰米尔语", "te": "泰卢固语", "ml": "马拉雅拉姆语",
    "tl": "菲律宾语", "ca": "加泰罗尼亚语", "eu": "巴斯克语",
    "gl": "加利西亚语", "is": "冰岛语", "ga": "爱尔兰语", "cy": "威尔士语",
}


def norm_lang(code: Optional[str]) -> Optional[str]:
    """把任意常见语言代码规范成 ISO 639-1（小写），未知返回 None。"""
    if not code:
        return None
    c = code.strip().lower().replace("_", "-")
    if not c:
        return None
    # zh-CN / zh-Hans / pt-BR 之类
    base = c.split("-")[0]
    if base in _LANG_TO_1:
        mapped = _LANG_TO_1[base]
        if mapped == "zh" and c in ("zh-tw", "zh-hk", "zh-hant"):
            return "zh-TW"
        return mapped
    return None


def lang_name(code: Optional[str]) -> str:
    c = norm_lang(code)
    if not c:
        return "未知"
    return _LANG_NAMES_ZH.get(c.split("-")[0], c)


# ---------------------------------------------------------------------------
# 流信息
# ---------------------------------------------------------------------------

TEXT_SUB_CODECS = {
    "subrip", "srt", "ass", "ssa", "webvtt", "vtt", "mov_text", "text",
    "microdvd", "jacosub", "sami", "realtext", "subviewer", "subviewer1",
    "vplayer", "pjs", "mpl2", "eia_608", "ttml",
}
BITMAP_SUB_CODECS = {
    "hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub", "dvb_subtitle",
    "dvbsub", "xsub", "dvb_teletext", "teletext",
}


@dataclass
class StreamInfo:
    index: int
    kind: str                      # video / audio / subtitle / attachment / data
    codec: str
    language: Optional[str] = None
    title: Optional[str] = None
    channels: Optional[int] = None
    layout: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[float] = None
    default: bool = False
    forced: bool = False
    duration: Optional[float] = None

    @property
    def lang(self) -> Optional[str]:
        return norm_lang(self.language)

    @property
    def is_text_subtitle(self) -> bool:
        return self.kind == "subtitle" and (
            self.codec in TEXT_SUB_CODECS or self.codec not in BITMAP_SUB_CODECS
        )

    @property
    def is_bitmap_subtitle(self) -> bool:
        return self.kind == "subtitle" and self.codec in BITMAP_SUB_CODECS

    def describe(self) -> str:
        parts = [f"#{self.index}", self.kind, self.codec or "?"]
        if self.kind == "video" and self.width and self.height:
            parts.append(f"{self.width}x{self.height}")
            if self.fps:
                parts.append(f"{self.fps:.3f}fps")
        if self.kind == "audio":
            parts.append(self.layout or (f"{self.channels}ch" if self.channels else "?"))
        parts.append(self.lang or self.language or "-")
        if self.title:
            parts.append(f'"{self.title}"')
        if self.default:
            parts.append("[默认]")
        if self.forced:
            parts.append("[强制]")
        if self.kind == "subtitle" and self.is_bitmap_subtitle:
            parts.append("[图形字幕]")
        return "  ".join(parts)


@dataclass
class MediaInfo:
    path: Path
    format: str
    duration: Optional[float]
    size: int
    streams: list[StreamInfo] = field(default_factory=list)

    @property
    def audio_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.kind == "audio"]

    @property
    def subtitle_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.kind == "subtitle"]

    @property
    def text_subtitle_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.is_text_subtitle]

    def stream(self, index: int) -> StreamInfo:
        for s in self.streams:
            if s.index == index:
                return s
        raise MediaError(f"找不到索引为 {index} 的流")


def probe(path: str | Path) -> MediaInfo:
    """用 PyAV 读取容器、时长和全部流信息。"""
    p = Path(path)
    if not p.exists():
        raise MediaError(f"文件不存在: {p}")
    try:
        container = av.open(str(p))
    except Exception as exc:  # av.error.* 等
        raise MediaError(f"无法打开媒体文件: {p} ({exc})") from exc

    try:
        fmt = container.format.name if container.format else "?"
        duration = container.duration / 1_000_000 if container.duration else None
        size = p.stat().st_size
        streams: list[StreamInfo] = []
        for s in container.streams:
            ctx = s.codec_context
            disp = int(getattr(s, "disposition", 0) or 0)
            lang = getattr(s, "language", None) or s.metadata.get("language")
            title = s.metadata.get("title")
            channels = getattr(ctx, "channels", None) if s.type == "audio" else None
            layout = None
            if s.type == "audio" and getattr(ctx, "layout", None) is not None:
                try:
                    layout = getattr(ctx.layout, "name", None) or str(ctx.layout)
                except Exception:
                    layout = None
            width = getattr(ctx, "width", None) if s.type == "video" else None
            height = getattr(ctx, "height", None) if s.type == "video" else None
            fps = None
            if s.type == "video":
                try:
                    fps = float(ctx.fps) if ctx.fps else None
                except Exception:
                    fps = None
            streams.append(
                StreamInfo(
                    index=s.index,
                    kind=s.type,
                    codec=getattr(ctx, "name", None) or "?",
                    language=lang,
                    title=title,
                    channels=channels,
                    layout=layout,
                    width=width,
                    height=height,
                    fps=fps,
                    default=bool(disp & 0x1),
                    forced=bool(disp & 0x40),
                    duration=(
                        s.duration * s.time_base
                        if getattr(s, "duration", None) and getattr(s, "time_base", None)
                        else None
                    ),
                )
            )
        return MediaInfo(path=p, format=fmt, duration=duration, size=size, streams=streams)
    finally:
        container.close()


def format_duration(seconds: Optional[float]) -> str:
    if not seconds:
        return "未知"
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_size(num: int) -> str:
    size = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num} B"


# ---------------------------------------------------------------------------
# 选轨
# ---------------------------------------------------------------------------

def _audio_score(s: StreamInfo, lang: Optional[str]) -> float:
    score = 0.0
    if lang and s.lang == lang:
        score += 100
    if s.default:
        score += 25
    if s.title and re.search(r"commentary|comment|评论|解说|导演", s.title, re.I):
        score -= 80
    score += min(s.channels or 2, 8)
    return score


def _subtitle_score(s: StreamInfo, lang: Optional[str]) -> float:
    score = 0.0
    if lang and s.lang == lang:
        score += 100
    if s.default:
        score += 10
    if s.forced:
        score -= 100
    if s.title and re.search(r"sdh|hearing|听障|评论|commentary", s.title, re.I):
        score -= 5
    return score


def select_audio(
    info: MediaInfo, lang: Optional[str] = None, index: Optional[int] = None
) -> StreamInfo:
    audios = info.audio_streams
    if not audios:
        raise MediaError("该文件没有音频轨，无法进行语音识别")
    if index is not None:
        stream = info.stream(index)
        if stream.kind != "audio":
            raise MediaError(f"流 #{index} 不是音频轨")
        return stream
    if lang:
        matches = [s for s in audios if s.lang == lang]
        if matches:
            return max(matches, key=lambda s: _audio_score(s, lang))
    return max(audios, key=lambda s: _audio_score(s, lang))


def select_subtitle(
    info: MediaInfo, lang: Optional[str] = None, index: Optional[int] = None
) -> Optional[StreamInfo]:
    """选择最适合翻译的文本字幕轨；找不到返回 None。"""
    subs = info.text_subtitle_streams
    if not subs:
        return None
    if index is not None:
        stream = info.stream(index)
        if stream.kind != "subtitle":
            raise MediaError(f"流 #{index} 不是字幕轨")
        if not stream.is_text_subtitle:
            raise MediaError(
                f"流 #{index} 是图形字幕（{stream.codec}），无法直接提取文字；"
                "请改用 --mode asr 语音识别"
            )
        return stream
    if lang:
        matches = [s for s in subs if s.lang == lang]
        if not matches:
            return None
        return max(matches, key=lambda s: _subtitle_score(s, lang))
    # 未指定语言：优先英语，其次默认轨，最后任意文本字幕
    english = [s for s in subs if s.lang == "en"]
    pool = english or subs
    return max(pool, key=lambda s: _subtitle_score(s, None))


# ---------------------------------------------------------------------------
# ffmpeg
# ---------------------------------------------------------------------------

def find_ffmpeg() -> str:
    """按优先级查找 ffmpeg：环境变量 -> 工具目录 -> PATH -> imageio-ffmpeg。"""
    candidates: list[str] = []
    env = os.environ.get("SUBLENS_FFMPEG")
    if env:
        candidates.append(env)
    candidates.extend(
        [
            str(config.TOOLS_DIR / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")),
            str(config.TOOLS_DIR / "ffmpeg" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")),
        ]
    )
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c))
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass
    raise MediaError(
        "找不到 ffmpeg。请把 ffmpeg.exe 放到 "
        f"{config.TOOLS_DIR}，或设置环境变量 SUBLENS_FFMPEG。"
    )


def ffmpeg_version() -> str:
    try:
        ff = find_ffmpeg()
        out = subprocess.run(
            [ff, "-hide_banner", "-version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20,
        )
        first = (out.stdout or "").splitlines()[0] if out.stdout else ""
        return first.strip()
    except Exception as exc:
        return f"不可用 ({exc})"


def _run_ffmpeg(
    args: Iterable[str],
    duration: Optional[float] = None,
    desc: Optional[str] = None,
) -> None:
    ff = find_ffmpeg()
    cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    if duration:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += [str(a) for a in args]

    if duration:
        try:
            from tqdm import tqdm
        except Exception:
            tqdm = None
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        bar = tqdm(total=100, unit="%", desc=desc or "ffmpeg", leave=False) if tqdm else None
        last = -1
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if line.startswith(("out_time_us=", "out_time_ms=")):
                    try:
                        us = int(line.split("=", 1)[1])
                        pct = int(min(100.0, us / 1_000_000.0 / duration * 100.0))
                        if bar is not None and pct > last:
                            bar.update(pct - last)
                            last = pct
                    except (ValueError, ZeroDivisionError):
                        pass
            proc.wait()
        finally:
            if bar is not None:
                if last < 100:
                    bar.update(max(0, 100 - max(last, 0)))
                bar.close()
        if proc.returncode != 0:
            err = (proc.stderr.read() if proc.stderr else "") or ""
            raise MediaError(f"ffmpeg 执行失败（{proc.returncode}）: {err.strip()[-2000:]}")
        return

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise MediaError(f"ffmpeg 执行失败（{result.returncode}）: {(result.stderr or '').strip()[-2000:]}")


def extract_subtitle(
    video: str | Path,
    stream_index: int,
    out_path: str | Path,
    duration: Optional[float] = None,
) -> Path:
    """把内嵌文本字幕轨提取为 UTF-8 SRT。"""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    _run_ffmpeg(
        ["-i", str(video), "-map", f"0:{stream_index}", "-c:s", "srt", str(out)],
        duration=duration,
        desc="提取字幕",
    )
    if not out.exists() or out.stat().st_size == 0:
        raise MediaError(f"字幕轨 #{stream_index} 提取结果为空")
    return out


def extract_audio(
    video: str | Path,
    stream_index: int,
    out_wav: str | Path,
    duration: Optional[float] = None,
    sample_rate: int = 16000,
) -> Path:
    """提取指定音轨为 16kHz 单声道 16bit PCM WAV（Whisper 输入）。"""
    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    _run_ffmpeg(
        [
            "-i", str(video),
            "-map", f"0:{stream_index}",
            "-vn", "-sn", "-dn",
            "-ac", "1", "-ar", str(sample_rate),
            "-c:a", "pcm_s16le",
            str(out),
        ],
        duration=duration,
        desc="提取音轨",
    )
    if not out.exists() or out.stat().st_size <= 44:
        raise MediaError(f"音轨 #{stream_index} 提取结果为空")
    return out


def mux_subtitle(
    video: str | Path,
    subtitle: str | Path,
    out_path: str | Path,
    info: Optional[MediaInfo] = None,
    language: str = "chi",
    title: str = "简体中文",
) -> Path:
    """把 SRT 作为新字幕轨封装进 MKV/MP4（视频音频直接复制，不重新编码）。"""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        if out.resolve() == Path(video).resolve():
            raise MediaError("输出文件不能与输入视频相同")
    except OSError:
        pass
    if out.exists():
        raise MediaError(f"输出文件已存在: {out}")
    if info is None:
        info = probe(video)
    sub_count = len(info.subtitle_streams)
    suffix = out.suffix.lower()
    if suffix in (".mkv", ".mka"):
        # MKV 能原生保留 ASS/SSA 样式，避免把外挂特效字幕降级成纯文本。
        sub_codec = "ass" if Path(subtitle).suffix.lower() in (".ass", ".ssa") else "srt"
    elif suffix in (".mp4", ".m4v", ".mov"):
        sub_codec = "mov_text"
    else:
        raise MediaError("封装字幕仅支持 .mkv / .mp4 输出")

    old_dispositions: list[str] = []
    for i, existing in enumerate(info.subtitle_streams):
        # 新加入的中文字幕设为默认；原字幕轨保留 forced 但清掉 default。
        old_dispositions.extend(
            [f"-disposition:s:{i}", "forced" if existing.forced else "0"]
        )
    args = [
        "-i", str(video),
        "-i", str(subtitle),
        "-map", "0:v?",
        "-map", "0:a?",
        "-map", "0:s?",
        "-map", "0:t?",
        "-map", "1:0",
        *old_dispositions,
        "-c", "copy",
        "-c:s", "copy",
        f"-c:s:{sub_count}", sub_codec,
        f"-metadata:s:s:{sub_count}", f"language={language}",
        f"-metadata:s:s:{sub_count}", f"title={title}",
        f"-disposition:s:{sub_count}", "default",
        "-map_metadata", "0",
        "-map_chapters", "0",
        str(out),
    ]
    _run_ffmpeg(args, duration=info.duration, desc="封装字幕")
    return out
