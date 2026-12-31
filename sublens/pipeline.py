"""字幕生成流水线：探测 -> 提取/识别 -> 翻译 -> 输出 SRT。"""

from __future__ import annotations

import hashlib
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from tqdm import tqdm

from . import asr, asr_cache, config, glossary, media, model_router, sidecar, srt, translate


@dataclass
class RunOptions:
    video: Path
    mode: str = "auto"                  # auto / subs / asr
    source_lang: Optional[str] = None   # None/auto = 自动判断
    target_lang: str = "zh-CN"
    audio_index: Optional[int] = None
    subtitle_index: Optional[int] = None
    model: str = "large-v3"
    device: str = "auto"
    compute_type: str = "auto"
    workers: int = 4
    provider: str = "google"
    api_key: Optional[str] = None
    baidu_app_id: Optional[str] = None
    baidu_secret_key: Optional[str] = None
    baidu_monthly_limit: int = 1_000_000
    proxy: Optional[str] = None
    local_url: Optional[str] = None
    local_model: Optional[str] = None
    local_batch: int = 10
    local_timeout: float = 300.0
    local_api_key: Optional[str] = None
    bilingual: bool = False
    mux: bool = False
    reuse_existing_subs: bool = False
    out_dir: Optional[Path] = None
    force: bool = False
    refresh_asr: bool = False
    keep_work: bool = False
    save_source: bool = False


@dataclass
class TranslateStats:
    units: int = 0
    failed: int = 0
    cache_hits: int = 0
    elapsed: float = 0.0


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _elapsed(seconds: float) -> str:
    seconds = int(round(seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def _writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".sublens_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _job_dir(video: Path) -> Path:
    digest = hashlib.sha1(str(video.resolve()).encode("utf-8")).hexdigest()[:12]
    path = config.CACHE_DIR / "jobs" / digest
    path.mkdir(parents=True, exist_ok=True)
    return path


def _print_media(info: media.MediaInfo) -> None:
    print(f"文件   : {info.path}")
    print(f"容器   : {info.format}")
    print(f"时长   : {media.format_duration(info.duration)}")
    print(f"大小   : {media.format_size(info.size)}")
    print("流信息 :")
    for stream in info.streams:
        print(f"  {stream.describe()}")
    print()


def _infer_source_lang(
    info: media.MediaInfo,
    sub: Optional[media.StreamInfo],
    audio: Optional[media.StreamInfo],
) -> Optional[str]:
    if sub and sub.lang:
        return sub.lang
    if audio and audio.lang:
        return audio.lang
    return None


def _cue_units(cue: srt.Cue) -> tuple[list[str], bool]:
    """把一条字幕拆成语义单元；双人对话（两行都以 - 开头）分开翻译。"""
    plain: list[str] = []
    italic = False
    for line in cue.lines:
        text, is_italic = srt.strip_markup(line)
        italic = italic or is_italic
        if text:
            plain.append(text)
    if not plain:
        return [], italic
    if len(plain) >= 2 and all(line.startswith("-") for line in plain):
        return plain, italic
    return [" ".join(plain)], italic


def _apply_translations(
    cues: Sequence[srt.Cue],
    units: Sequence[tuple[int, int, str]],
    translated: Sequence[str],
) -> list[srt.Cue]:
    grouped: dict[int, list[str]] = {}
    for (cue_idx, _unit_idx, source), target in zip(units, translated):
        grouped.setdefault(cue_idx, []).append(target if target and target.strip() else source)

    result: list[srt.Cue] = []
    for idx, cue in enumerate(cues):
        values = grouped.get(idx)
        if not values or not any(v.strip() for v in values):
            result.append(srt.Cue(cue.start, cue.end, list(cue.lines)))
            continue
        _, italic = _cue_units(cue)
        lines = srt.layout_cue(values, italic=italic)
        result.append(srt.Cue(cue.start, cue.end, lines))
    srt.fix_timings(result)
    for i, cue in enumerate(result, 1):
        cue.index = i
    return result


def translate_cues(
    cues: Sequence[srt.Cue],
    source_lang: Optional[str],
    target_lang: str = "zh-CN",
    provider: str = "google",
    workers: int = 4,
    api_key: Optional[str] = None,
    baidu_app_id: Optional[str] = None,
    baidu_secret_key: Optional[str] = None,
    baidu_monthly_limit: int = 1_000_000,
    proxy: Optional[str] = None,
    local_url: Optional[str] = None,
    local_model: Optional[str] = None,
    local_batch: int = 10,
    local_timeout: float = 300.0,
    local_api_key: Optional[str] = None,
    context: Optional[str] = None,
    cache_path: Optional[Path] = None,
    desc: str = "翻译",
) -> tuple[list[srt.Cue], TranslateStats]:
    """翻译字幕条，返回中文条和统计。"""
    started = time.time()
    units: list[tuple[int, int, str]] = []
    for cue_idx, cue in enumerate(cues):
        parts, _ = _cue_units(cue)
        for unit_idx, text in enumerate(parts):
            units.append((cue_idx, unit_idx, text))

    stats = TranslateStats(units=len(units))
    if not units:
        return list(cues), stats

    if (provider or "").lower() == "local-auto":
        try:
            detected_lang, route = model_router.prepare_route(
                source_lang, [text for _, _, text in units]
            )
        except model_router.AutoModelError as exc:
            raise translate.TranslationError(str(exc)) from exc
        source_lang = detected_lang
        provider = "local"
        local_url = model_router.local_base_url()
        local_model = route.profile.alias
        action = "已切换" if route.changed else "已就绪"
        print(
            f"自动模型路由：源语言 {model_router.language_label(detected_lang)}"
            f" → {route.profile.label}（{action}）",
            flush=True,
        )

    is_local = (provider or "").lower() in (
        "local", "llm", "ollama", "lmstudio", "lm-studio", "openai", "vllm",
    )
    is_baidu = (provider or "").lower() in (
        "baidu", "baidu-translate", "baidu_translate",
    )
    is_deepseek = (provider or "").lower() in (
        "deepseek", "deepseek-gateway", "dsh-deepseek",
    )
    print(
        f"正在翻译 {len(units)} 段字幕（并发 {1 if is_local or is_baidu or is_deepseek else workers}"
        f"{'，本地模型单并发' if is_local else '，百度接口单并发限速' if is_baidu else '，DeepSeek 网关单并发' if is_deepseek else ''}）...",
        flush=True,
    )
    translator = translate.create_translator(
        provider=provider,
        source_lang=source_lang or "auto",
        target_lang=target_lang,
        cache_path=cache_path or (config.CACHE_DIR / "translations.sqlite3"),
        workers=workers,
        api_key=api_key,
        baidu_app_id=baidu_app_id,
        baidu_secret_key=baidu_secret_key,
        baidu_monthly_limit=baidu_monthly_limit,
        proxy=proxy,
        local_url=local_url,
        local_model=local_model,
        local_batch=local_batch,
        local_timeout=local_timeout,
        local_api_key=local_api_key,
        context=context,
    )
    bar = tqdm(total=len(units), desc=desc, unit="条", dynamic_ncols=True)
    try:
        translated = translator.translate_lines(
            [text for _, _, text in units], progress=lambda n: bar.update(n)
        )
    finally:
        bar.close()

    stats.failed = int(getattr(translator, "failed", 0))
    stats.cache_hits = int(getattr(translator, "cache_hits", 0))
    stats.elapsed = time.time() - started
    print(
        f"翻译完成：{len(units) - stats.failed}/{len(units)} 段成功，"
        f"缓存命中 {stats.cache_hits}，用时 {_elapsed(stats.elapsed)}",
        flush=True,
    )
    if stats.failed:
        print(
            f"  ! 有 {stats.failed} 条翻译失败，已保留原文；"
            "可重新运行（成功结果已缓存）",
            file=sys.stderr,
        )
    return _apply_translations(cues, units, translated), stats


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run(opts: RunOptions) -> int:
    config.ensure_dirs()
    video = Path(opts.video).expanduser()
    if not video.exists():
        print(f"错误：找不到视频文件 {video}", file=sys.stderr)
        return 2

    print("=" * 70)
    print("SubLens 字幕翻译")
    print("=" * 70)
    info = media.probe(video)
    _print_media(info)

    # 先用现成字幕：内嵌中文→跳过；只有外挂中文→原地封装；都没有才进入翻译。
    if opts.reuse_existing_subs and not opts.force:
        embedded = sidecar.find_embedded_chinese_subtitle(info)
        if embedded is not None:
            print(f"已有内嵌中文字幕：{embedded.describe()}")
            print("输出已存在：已有内嵌中文字幕，跳过翻译", flush=True)
            return 0
        external = sidecar.best_external_chinese_subtitle(video, opts.target_lang)
        if external is not None:
            print(
                f"未找到内嵌中文字幕，发现外挂中文字幕："
                f"{external.path.name}（{external.title}）",
                flush=True,
            )
            print(f"正在原地封装外挂中文字幕：{external.path.name} ...", flush=True)
            sidecar.embed_external_subtitle_in_place(video, external, info=info)
            print(
                f"已原地封装外挂中文字幕：{external.path.name} → {external.title}（已设为默认）",
                flush=True,
            )
            print(f"封装完成：{video}", flush=True)
            return 0
        print("未找到内嵌或外挂中文字幕，将进入翻译。", flush=True)

    explicit_lang = (
        media.norm_lang(opts.source_lang)
        if opts.source_lang and opts.source_lang.lower() != "auto"
        else None
    )
    sub = media.select_subtitle(info, explicit_lang, opts.subtitle_index)
    audio = (
        media.select_audio(info, explicit_lang, opts.audio_index)
        if info.audio_streams
        else None
    )
    source_lang = explicit_lang or _infer_source_lang(info, sub, audio)
    glossary_info = glossary.get_video_glossary(video)

    mode = opts.mode.lower()
    if mode == "auto":
        mode = "subs" if sub is not None else "asr"
    if mode == "subs" and sub is None:
        langs = ", ".join(sorted({s.lang or s.language or "?" for s in info.text_subtitle_streams})) or "无"
        print(
            f"错误：没有找到可用的文本字幕轨（可用语言：{langs}）。"
            "可以改用 --mode asr 进行语音识别。",
            file=sys.stderr,
        )
        return 2
    if mode == "asr" and audio is None:
        print("错误：该文件没有音频轨，无法进行语音识别。", file=sys.stderr)
        return 2

    if mode == "subs" and sub is not None:
        print(f"字幕轨 : #{sub.index}  {media.lang_name(sub.lang)}  ({sub.codec})")
    if mode == "asr" and audio is not None:
        print(f"音轨   : #{audio.index}  {media.lang_name(audio.lang)}  ({audio.layout or audio.channels})")
    print(f"源语言 : {media.lang_name(source_lang) if source_lang else '自动检测'}")
    print(f"目标语言: {opts.target_lang}")
    print(f"模式   : {'内嵌字幕翻译' if mode == 'subs' else 'Whisper 语音识别 + 翻译'}")
    print()

    # 输出目录：优先视频同目录，不可写则回退到项目 output/
    out_dir = Path(opts.out_dir).expanduser() if opts.out_dir else video.parent
    if not _writable_dir(out_dir):
        out_dir = config.OUTPUT_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        print(f"  ! 视频目录不可写，输出改到 {out_dir}", file=sys.stderr)

    stem = video.stem
    zh_path = out_dir / f"{stem}.zh.srt"
    bi_path = out_dir / f"{stem}.zh-en.srt" if opts.bilingual else None
    if zh_path.exists() and not opts.force:
        print(f"输出已存在：{zh_path}")
        print("如需覆盖请加 --force。")
        return 0

    work = _job_dir(video)
    source_srt = work / ("source.srt" if mode == "subs" else "asr.srt")
    started = time.time()

    # 1) 取得源字幕
    if mode == "subs":
        assert sub is not None
        if opts.force or not source_srt.exists() or source_srt.stat().st_size == 0:
            print(f"正在从字幕轨 #{sub.index} 提取字幕 ...")
            media.extract_subtitle(video, sub.index, source_srt, info.duration)
        cues = srt.parse_srt_file(source_srt)
        print(f"已读取 {len(cues)} 条字幕")
    else:
        assert audio is not None
        initial_prompt = (
            glossary_info["whisper_prompt"]
            if str(source_lang or "").lower().startswith(("ja", "jp"))
            else None
        )
        cache_key = asr_cache.make_key(
            video,
            model=opts.model,
            language=source_lang,
            initial_prompt=initial_prompt,
            audio_index=audio.index,
            device=opts.device,
            compute_type=opts.compute_type,
            algorithm_version=asr.ASR_ALGORITHM_VERSION,
        )
        cache_file = asr_cache.cache_path(cache_key)
        cached_segments = (
            None if opts.refresh_asr else asr_cache.load(cache_file, cache_key)
        )
        if (
            not opts.force
            and not opts.refresh_asr
            and source_srt.exists()
            and source_srt.stat().st_size > 0
        ):
            cues = srt.parse_srt_file(source_srt)
            print(f"复用上次语音识别结果：{len(cues)} 条")
        elif cached_segments is not None:
            cues = srt.merge_asr_segments(cached_segments, max_gap=0.25)
            cues = srt.merge_short_fragments(cues)
            srt.write_srt_file(source_srt, cues)
            print(f"复用语音识别缓存：{len(cues)} 条（跳过音轨提取和 Whisper）")
        else:
            wav = work / "audio.wav"
            if opts.force or opts.refresh_asr or not wav.exists() or wav.stat().st_size <= 44:
                print(f"正在提取音轨 #{audio.index}（16kHz 单声道）...")
                media.extract_audio(video, audio.index, wav, info.duration)
            print(f"正在加载 Whisper 模型 {opts.model}（首次使用会自动下载）...")
            bar = tqdm(
                total=int(info.duration) if info.duration else None,
                desc="语音识别",
                unit="s",
                dynamic_ncols=True,
            )
            last = [0.0]

            def on_progress(current: float, total: float) -> None:
                limit = float(bar.total) if bar.total else total
                current = min(current, limit)
                delta = current - last[0]
                if delta > 0:
                    bar.update(delta)
                    last[0] = current

            try:
                segments = asr.transcribe_wav(
                    wav,
                    model_name=opts.model,
                    device=opts.device,
                    compute_type=opts.compute_type,
                    language=source_lang,
                    initial_prompt=initial_prompt,
                    progress=on_progress,
                )
            finally:
                bar.close()
            cues = srt.merge_asr_segments(segments, max_gap=0.25)
            cues = srt.merge_short_fragments(cues)
            srt.write_srt_file(source_srt, cues)
            try:
                asr_cache.save(
                    cache_file,
                    cache_key,
                    segments,
                    {
                        "video": str(video),
                        "model": opts.model,
                        "language": source_lang,
                        "created_at": time.time(),
                    },
                )
            except OSError as exc:
                print(f"  ! 无法保存语音识别缓存：{exc}", file=sys.stderr)
            if not opts.keep_work:
                wav.unlink(missing_ok=True)
            print(f"识别完成：{len(cues)} 条字幕")
    if not cues:
        print("错误：没有得到任何字幕内容。", file=sys.stderr)
        return 1

    if opts.save_source:
        src_out = out_dir / f"{stem}.{source_lang or 'source'}.srt"
        shutil.copyfile(source_srt, src_out)
        print(f"源字幕已保存：{src_out}")

    # 2) 翻译
    print()
    zh_cues, stats = translate_cues(
        cues,
        source_lang=source_lang,
        target_lang=opts.target_lang,
        provider=opts.provider,
        workers=opts.workers,
        api_key=opts.api_key,
        baidu_app_id=opts.baidu_app_id,
        baidu_secret_key=opts.baidu_secret_key,
        baidu_monthly_limit=opts.baidu_monthly_limit,
        proxy=opts.proxy,
        local_url=opts.local_url,
        local_model=opts.local_model,
        local_batch=opts.local_batch,
        local_timeout=opts.local_timeout,
        local_api_key=opts.local_api_key,
        context=glossary_info["context"],
        cache_path=config.CACHE_DIR / "translations.sqlite3",
    )

    # 3) 输出
    srt.write_srt_file(zh_path, zh_cues)
    print(f"\n中文  : {zh_path}")

    if bi_path is not None:
        bi_cues: list[srt.Cue] = []
        for zh, src in zip(zh_cues, cues):
            original = srt.layout_original(src.lines)
            bi_cues.append(srt.Cue(zh.start, zh.end, list(zh.lines) + original))
        srt.write_srt_file(bi_path, bi_cues)
        print(f"双语  : {bi_path}")

    # 4) 可选封装
    if opts.mux:
        mux_path = out_dir / f"{stem}.zh.mkv"
        if mux_path.exists() and not opts.force:
            print(f"封装文件已存在：{mux_path}")
        else:
            if mux_path.exists():
                mux_path.unlink()
            subtitle = bi_path or zh_path
            title = "简英双语" if opts.bilingual else "简体中文"
            print(f"\n正在封装字幕到 {mux_path.name}（视频/音频直接复制，不重编码）...")
            media.mux_subtitle(
                video, subtitle, mux_path, info=info, language="chi", title=title
            )
            print(f"封装完成：{mux_path}")

    elapsed = time.time() - started
    print("\n" + "-" * 70)
    print(
        f"完成：{len(zh_cues)} 条字幕，翻译 {stats.units} 段，"
        f"缓存命中 {stats.cache_hits}，失败 {stats.failed}，用时 {_elapsed(elapsed)}"
    )
    if not opts.keep_work:
        shutil.rmtree(work, ignore_errors=True)
    return 0


# ---------------------------------------------------------------------------
# 仅翻译现有 SRT
# ---------------------------------------------------------------------------

def translate_srt_file(
    input_srt: Path,
    output_srt: Optional[Path] = None,
    source_lang: Optional[str] = None,
    target_lang: str = "zh-CN",
    provider: str = "google",
    workers: int = 4,
    api_key: Optional[str] = None,
    baidu_app_id: Optional[str] = None,
    baidu_secret_key: Optional[str] = None,
    baidu_monthly_limit: int = 1_000_000,
    proxy: Optional[str] = None,
    local_url: Optional[str] = None,
    local_model: Optional[str] = None,
    local_batch: int = 10,
    local_timeout: float = 300.0,
    local_api_key: Optional[str] = None,
    bilingual: bool = False,
) -> int:
    config.ensure_dirs()
    input_srt = Path(input_srt).expanduser()
    if not input_srt.exists():
        print(f"错误：找不到字幕文件 {input_srt}", file=sys.stderr)
        return 2
    cues = srt.parse_srt_file(input_srt)
    if not cues:
        print("错误：字幕文件为空或格式无法解析。", file=sys.stderr)
        return 1
    print(f"读取 {len(cues)} 条字幕：{input_srt}")

    zh_cues, stats = translate_cues(
        cues,
        source_lang=source_lang,
        target_lang=target_lang,
        provider=provider,
        workers=workers,
        api_key=api_key,
        baidu_app_id=baidu_app_id,
        baidu_secret_key=baidu_secret_key,
        baidu_monthly_limit=baidu_monthly_limit,
        proxy=proxy,
        local_url=local_url,
        local_model=local_model,
        local_batch=local_batch,
        local_timeout=local_timeout,
        local_api_key=local_api_key,
    )
    if output_srt is None:
        output_srt = input_srt.with_name(f"{input_srt.stem}.zh.srt")
    srt.write_srt_file(output_srt, zh_cues)
    print(f"中文  : {output_srt}")
    if bilingual:
        bi_path = output_srt.with_name(f"{output_srt.stem}-en.srt")
        bi_cues = []
        for zh, src in zip(zh_cues, cues):
            original = srt.layout_original(src.lines)
            bi_cues.append(srt.Cue(zh.start, zh.end, list(zh.lines) + original))
        srt.write_srt_file(bi_path, bi_cues)
        print(f"双语  : {bi_path}")
    print(
        f"完成：翻译 {stats.units} 段，缓存命中 {stats.cache_hits}，"
        f"失败 {stats.failed}，用时 {_elapsed(stats.elapsed)}"
    )
    return 0
