"""SubLens 命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from . import __version__, asr, config, media, pipeline, translate


def _setup_console() -> None:
    """管道/重定向时强制 UTF-8，避免 Windows 中文乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _add_translate_args(parser: argparse.ArgumentParser) -> None:
    default_baidu_app_id, _ = config.load_baidu_credentials()
    parser.add_argument("--source-lang", "-sl", default="auto", help="源语言，默认 auto")
    parser.add_argument("--target-lang", "-tl", default="zh-CN", help="目标语言，默认 zh-CN")
    parser.add_argument(
        "--provider",
        choices=["google", "google-cloud", "baidu", "local", "local-auto", "deepseek"],
        default="google",
        help="翻译后端：google=免费 Web，google-cloud=官方 API（需 Key），"
        "baidu=百度通用文本翻译（需 AppID/密钥），local=本地 OpenAI 兼容模型，"
        "local-auto=按语言自动选用本地模型（英→Qwen3.8，其他→Hy-MT3），"
        "deepseek=DSH 本机 Magpie 网关上的 DeepSeek V4.1 Flash（不占显存）",
    )
    parser.add_argument(
        "--google-api-key",
        default=os.environ.get("GOOGLE_API_KEY")
        or os.environ.get("GOOGLE_TRANSLATE_API_KEY"),
        help="谷歌官方 API Key（也可用环境变量 GOOGLE_API_KEY）",
    )
    parser.add_argument(
        "--baidu-app-id",
        default=os.environ.get("BAIDU_TRANSLATE_APP_ID") or default_baidu_app_id or None,
        help="百度翻译开放平台 AppID（也可用环境变量 BAIDU_TRANSLATE_APP_ID；本机已内置默认）",
    )
    parser.add_argument(
        "--baidu-secret-key",
        default=None,
        help="百度翻译开放平台密钥（也可用环境变量 BAIDU_TRANSLATE_SECRET_KEY；"
        "本机已内置默认，不传时自动读取，也不在帮助里显示）",
    )
    parser.add_argument(
        "--baidu-monthly-limit",
        type=int,
        default=int(os.environ.get("SUBLENS_BAIDU_MONTHLY_LIMIT", "1000000")),
        help="百度翻译每月字符上限，默认 1000000；请求前本地预占，超出直接停止",
    )
    parser.add_argument("--workers", type=int, default=4, help="翻译并发数，默认 4")
    parser.add_argument(
        "--proxy",
        default=os.environ.get("SUBLENS_PROXY") or os.environ.get("HTTPS_PROXY"),
        help="HTTP(S) 代理，例如 http://127.0.0.1:7890；也可用 SUBLENS_PROXY/HTTPS_PROXY",
    )
    parser.add_argument(
        "--local-url",
        default=os.environ.get("SUBLENS_LOCAL_URL") or "http://127.0.0.1:1234/v1",
        help="本地模型 OpenAI 兼容接口地址（LM Studio 默认 127.0.0.1:1234/v1）",
    )
    parser.add_argument(
        "--local-model",
        default=os.environ.get("SUBLENS_LOCAL_MODEL"),
        help="本地模型名，需与服务端 /v1/models 返回的 id 一致",
    )
    parser.add_argument(
        "--local-batch", type=int, default=10, help="本地模型每批字幕条数，默认 10"
    )
    parser.add_argument(
        "--local-timeout", type=float, default=300.0, help="本地模型单次请求超时秒数"
    )
    parser.add_argument(
        "--local-api-key",
        default=os.environ.get("SUBLENS_LOCAL_API_KEY"),
        help="本地模型服务需要 Bearer Key 时填写（LM Studio 通常不需要）",
    )


def _resolve_baidu_credentials(args: argparse.Namespace) -> tuple[Optional[str], Optional[str]]:
    """解析百度凭据：显式参数 > 环境变量 > 本机固定凭据文件。"""
    default_app_id, default_secret = config.load_baidu_credentials()
    app_id = (
        getattr(args, "baidu_app_id", None)
        or os.environ.get("BAIDU_TRANSLATE_APP_ID")
        or default_app_id
        or ""
    ).strip()
    secret = (
        getattr(args, "baidu_secret_key", None)
        or os.environ.get("BAIDU_TRANSLATE_SECRET_KEY")
        or ""
    ).strip()
    if not secret and (not app_id or app_id == default_app_id):
        secret = default_secret
    return app_id or None, secret or None


def cmd_run(args: argparse.Namespace) -> int:
    baidu_app_id, baidu_secret_key = _resolve_baidu_credentials(args)
    opts = pipeline.RunOptions(
        video=Path(args.video),
        mode=args.mode,
        source_lang=args.source_lang,
        target_lang=args.target_lang,
        audio_index=args.audio,
        subtitle_index=args.subtitle,
        model=args.model,
        device=args.device,
        compute_type=args.compute_type,
        workers=args.workers,
        provider=args.provider,
        api_key=args.google_api_key,
        baidu_app_id=baidu_app_id,
        baidu_secret_key=baidu_secret_key,
        baidu_monthly_limit=args.baidu_monthly_limit,
        proxy=args.proxy,
        local_url=args.local_url,
        local_model=args.local_model,
        local_batch=args.local_batch,
        local_timeout=args.local_timeout,
        local_api_key=args.local_api_key,
        bilingual=args.bilingual,
        mux=args.mux,
        reuse_existing_subs=getattr(args, "reuse_existing_subs", False),
        out_dir=Path(args.out) if args.out else None,
        force=args.force,
        refresh_asr=args.refresh_asr,
        keep_work=args.keep_work,
        save_source=args.save_source,
    )
    return pipeline.run(opts)


def cmd_translate(args: argparse.Namespace) -> int:
    baidu_app_id, baidu_secret_key = _resolve_baidu_credentials(args)
    return pipeline.translate_srt_file(
        input_srt=Path(args.input),
        output_srt=Path(args.output) if args.output else None,
        source_lang=None if args.source_lang == "auto" else args.source_lang,
        target_lang=args.target_lang,
        provider=args.provider,
        workers=args.workers,
        api_key=args.google_api_key,
        baidu_app_id=baidu_app_id,
        baidu_secret_key=baidu_secret_key,
        baidu_monthly_limit=args.baidu_monthly_limit,
        proxy=args.proxy,
        local_url=args.local_url,
        local_model=args.local_model,
        local_batch=args.local_batch,
        local_timeout=args.local_timeout,
        local_api_key=args.local_api_key,
        bilingual=args.bilingual,
    )


def cmd_probe(args: argparse.Namespace) -> int:
    info = media.probe(args.video)
    if args.json:
        payload = {
            "path": str(info.path),
            "format": info.format,
            "duration": info.duration,
            "size": info.size,
            "streams": [asdict(s) for s in info.streams],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"文件: {info.path}")
    print(f"容器: {info.format}")
    print(f"时长: {media.format_duration(info.duration)}")
    print(f"大小: {media.format_size(info.size)}")
    print("流:")
    for stream in info.streams:
        print(f"  {stream.describe()}")
    return 0


def cmd_mux(args: argparse.Namespace) -> int:
    video = Path(args.video)
    subtitle = Path(args.srt)
    if not video.exists():
        print(f"错误：找不到视频 {video}", file=sys.stderr)
        return 2
    if not subtitle.exists():
        print(f"错误：找不到字幕 {subtitle}", file=sys.stderr)
        return 2
    out = Path(args.output) if args.output else video.with_name(f"{video.stem}.zh.mkv")
    if out.resolve() == video.resolve():
        print("错误：输出文件不能与输入视频相同", file=sys.stderr)
        return 2
    if out.exists():
        if not args.force:
            print(f"输出已存在：{out}（加 --force 覆盖）", file=sys.stderr)
            return 2
        out.unlink()
    info = media.probe(video)
    print(f"正在封装：{video.name} + {subtitle.name} -> {out.name}")
    media.mux_subtitle(
        video, subtitle, out, info=info, language=args.language, title=args.title
    )
    print(f"完成：{out}")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from .web.server import serve

    return serve(
        host=args.host,
        port=args.port,
        roots=args.root or None,
        open_browser=not args.no_browser,
    )


def cmd_doctor(args: argparse.Namespace) -> int:
    print(f"SubLens {__version__}")
    print(f"Python : {sys.version.split()[0]}  ({sys.executable})")
    print(f"ffmpeg : {media.ffmpeg_version()}")
    try:
        import av

        print(f"PyAV   : {av.__version__}")
    except Exception as exc:
        print(f"PyAV   : 不可用 ({exc})")
    try:
        import faster_whisper

        print(f"Whisper: faster-whisper {faster_whisper.__version__}")
    except Exception as exc:
        print(f"Whisper: 不可用 ({exc})")
    print(f"CUDA   : {'可用' if asr.cuda_usable() else '不可用'}  {asr.gpu_name()}")
    try:
        resp = __import__("requests").get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "en",
                "tl": "zh-CN",
                "dt": "t",
                "q": "hello",
            },
            timeout=15,
        )
        ok = resp.status_code == 200 and "你好" in resp.text
        if ok:
            print("谷歌翻译: 可访问")
        elif resp.status_code == 429:
            print("谷歌翻译: 可访问（当前被限流，程序会自动退避重试）")
        else:
            print(f"谷歌翻译: 异常 HTTP {resp.status_code}")
    except Exception as exc:
        print(f"谷歌翻译: 不可访问 ({exc})")
    print(f"工具目录: {config.TOOLS_DIR}")
    print(f"模型目录: {config.MODELS_DIR}")
    print(f"缓存目录: {config.CACHE_DIR}")
    try:
        cache = translate.TranslationCache(config.CACHE_DIR / "translations.sqlite3")
        print(f"翻译缓存: {cache.count()} 条")
    except Exception as exc:
        print(f"翻译缓存: 不可用 ({exc})")
    print(f"large-v3 模型: {'已下载' if asr.model_exists('large-v3') else '未下载（首次识别时自动下载）'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sublens",
        description="SubLens - 自动识别音轨/字幕轨并翻译成中文的字幕工具",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"SubLens {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser(
        "run", help="完整流程：探测 -> 提取/识别 -> 翻译 -> 输出 SRT",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    run.add_argument("video", help="视频文件路径（支持 MKV/MP4/AVI 等）")
    run.add_argument(
        "--mode", choices=["auto", "subs", "asr"], default="auto",
        help="auto=有文本字幕就翻译字幕，否则语音识别",
    )
    run.add_argument("--audio", type=int, help="指定音轨索引（默认自动选择）")
    run.add_argument("--subtitle", type=int, help="指定字幕轨索引（默认自动选择）")
    run.add_argument("--model", default="large-v3", help="Whisper 模型名或本地模型路径")
    run.add_argument(
        "--device", choices=["auto", "cuda", "cpu"], default="auto", help="Whisper 推理设备"
    )
    run.add_argument(
        "--compute-type", default="auto",
        help="Whisper 计算精度，auto/float16/int8/int8_float16",
    )
    run.add_argument("--bilingual", action="store_true", help="同时输出中英双语 SRT")
    run.add_argument("--mux", action="store_true", help="把中文字幕封装进新的 MKV（复制音视频）")
    run.add_argument(
        "--reuse-existing-subs",
        action="store_true",
        help="优先使用已有中文字幕：有内嵌中文则跳过；否则原地封装外挂中文；都没有才翻译（--force 时不生效）",
    )
    run.add_argument("--out", help="输出目录（默认与视频同目录）")
    run.add_argument(
        "--force", action="store_true",
        help="覆盖已有输出并重新翻译；默认复用已缓存的语音识别结果",
    )
    run.add_argument(
        "--refresh-asr", action="store_true",
        help="忽略语音识别缓存，重新运行 Whisper（需与 --force 一起使用才能覆盖已有输出）",
    )
    run.add_argument("--keep-work", action="store_true", help="保留提取的音频/字幕中间文件")
    run.add_argument("--save-source", action="store_true", help="把提取/识别的源字幕另存一份")
    _add_translate_args(run)
    run.set_defaults(func=cmd_run)

    probe = sub.add_parser(
        "probe", help="只查看视频的轨道信息",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    probe.add_argument("video", help="视频文件路径")
    probe.add_argument("--json", action="store_true", help="输出 JSON")
    probe.set_defaults(func=cmd_probe)

    tr = sub.add_parser(
        "translate", help="翻译已有的 SRT 字幕文件",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    tr.add_argument("input", help="输入 SRT 文件")
    tr.add_argument("-o", "--output", help="输出 SRT 文件")
    tr.add_argument("--bilingual", action="store_true", help="同时输出中英双语 SRT")
    _add_translate_args(tr)
    tr.set_defaults(func=cmd_translate)

    mux = sub.add_parser(
        "mux", help="把 SRT 封装进 MKV/MP4",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    mux.add_argument("video", help="视频文件")
    mux.add_argument("srt", help="字幕文件")
    mux.add_argument("-o", "--output", help="输出文件（默认 <视频名>.zh.mkv）")
    mux.add_argument("--language", default="chi", help="字幕语言代码")
    mux.add_argument("--title", default="简体中文", help="字幕轨标题")
    mux.add_argument("--force", action="store_true", help="覆盖输出")
    mux.set_defaults(func=cmd_mux)

    doctor = sub.add_parser("doctor", help="检查运行环境")
    doctor.set_defaults(func=cmd_doctor)

    web = sub.add_parser(
        "web", help="启动网页版（扫描媒体、选片、翻译、实时进度）"
    )
    web.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    web.add_argument("--port", type=int, default=8765, help="端口，默认 8765")
    web.add_argument(
        "--root",
        action="append",
        help="媒体目录，可多次指定；默认使用 \\\\NAS\\media\\links\\电影",
    )
    web.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    web.set_defaults(func=cmd_web)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130
    except (media.MediaError, asr.ASRError, translate.TranslationError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
