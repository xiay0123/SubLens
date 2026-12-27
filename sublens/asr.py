"""Whisper 语音识别（faster-whisper），自动选择 GPU/CPU。"""

from __future__ import annotations

import ctypes
import os
import sys
import wave
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from . import config

ProgressFn = Callable[[float, float], None]


class ASRError(RuntimeError):
    pass


def enable_cuda_dlls() -> None:
    """把 pip 安装的 nvidia-cublas/cudnn DLL 目录加入搜索路径。

    Windows 下 ctranslate2 需要 cublas64_12.dll / cudnn64_9.dll；
    如果系统没装 CUDA Toolkit，可以通过 pip 安装 nvidia-*-cu12 wheel。
    """
    if os.name != "nt":
        return
    try:
        import nvidia  # type: ignore
    except Exception:
        return
    paths = getattr(nvidia, "__path__", None)
    if not paths:
        return
    base = Path(list(paths)[0])
    for bin_dir in base.glob("*/bin"):
        if not bin_dir.is_dir():
            continue
        try:
            os.add_dll_directory(str(bin_dir))
        except (OSError, AttributeError):
            pass
        current = os.environ.get("PATH", "")
        if str(bin_dir) not in current.split(os.pathsep):
            os.environ["PATH"] = str(bin_dir) + os.pathsep + current


def cuda_usable() -> bool:
    """检测 CUDA 是否真的可用（设备 + cuBLAS/cuDNN 动态库）。"""
    enable_cuda_dlls()
    try:
        import ctranslate2  # type: ignore

        if ctranslate2.get_cuda_device_count() < 1:
            return False
    except Exception:
        return False
    if os.name == "nt":
        for dll in ("cublas64_12.dll", "cudnn64_9.dll"):
            try:
                ctypes.WinDLL(dll)
            except OSError:
                return False
    return True


def gpu_name() -> str:
    try:
        import ctranslate2  # type: ignore

        count = ctranslate2.get_cuda_device_count()
        if count > 0:
            return f"CUDA ({count} 个设备)"
    except Exception:
        pass
    return "不可用"


def load_wav_mono16k(path: str | Path) -> np.ndarray:
    """读取 16kHz 单声道 16bit WAV，返回 [-1, 1] 的 float32。"""
    p = Path(path)
    with wave.open(str(p), "rb") as fh:
        channels = fh.getnchannels()
        width = fh.getsampwidth()
        rate = fh.getframerate()
        frames = fh.getnframes()
        raw = fh.readframes(frames)
    if width != 2:
        raise ASRError(f"音频格式不是 16bit PCM（sampwidth={width}）")
    if channels != 1:
        raise ASRError(f"音频不是单声道（channels={channels}）")
    if rate != 16000:
        raise ASRError(f"音频采样率不是 16kHz（rate={rate}）")
    audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    return audio


def _is_cuda_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(
        key in message
        for key in ("cublas", "cudnn", "cuda", "gpu", "out of memory", "cuda_error")
    )


def _run(
    audio: np.ndarray,
    model_name: str,
    device: str,
    compute_type: str,
    language: Optional[str],
    progress: Optional[ProgressFn],
    total_duration: float,
) -> list[tuple[float, float, str]]:
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as exc:
        raise ASRError(
            "未安装 faster-whisper，请运行: pip install faster-whisper"
        ) from exc

    config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    cpu_threads = min(8, os.cpu_count() or 4)
    model = WhisperModel(
        model_name,
        device=device,
        compute_type=compute_type,
        download_root=str(config.MODELS_DIR),
        cpu_threads=cpu_threads,
    )
    segments, info = model.transcribe(
        audio,
        language=language,
        beam_size=5,
        best_of=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        condition_on_previous_text=True,
        word_timestamps=False,
    )
    duration = float(getattr(info, "duration", 0) or total_duration or 0)
    result: list[tuple[float, float, str]] = []
    for seg in segments:
        text = (seg.text or "").strip()
        if text:
            result.append((float(seg.start), float(seg.end), text))
        if progress and duration:
            progress(min(float(seg.end), duration), duration)
    if progress and duration:
        progress(duration, duration)
    return result


def transcribe_wav(
    wav_path: str | Path,
    model_name: str = "large-v3",
    device: str = "auto",
    compute_type: str = "auto",
    language: Optional[str] = None,
    progress: Optional[ProgressFn] = None,
) -> list[tuple[float, float, str]]:
    """识别 WAV，返回 (start, end, text) 列表；CUDA 失败自动回退 CPU。"""
    audio = load_wav_mono16k(wav_path)
    if audio.size == 0:
        raise ASRError("音频为空，无法识别")
    total_duration = audio.size / 16000.0

    if device == "auto":
        device = "cuda" if cuda_usable() else "cpu"
    if device == "cuda" and not cuda_usable():
        print("  ! CUDA 不可用，自动改用 CPU", file=sys.stderr)
        device = "cpu"
    if compute_type == "auto":
        compute_type = "float16" if device == "cuda" else "int8"

    try:
        return _run(
            audio, model_name, device, compute_type, language, progress, total_duration
        )
    except Exception as exc:  # noqa: BLE001
        if device == "cuda" and _is_cuda_error(exc):
            print(
                f"  ! GPU 推理失败（{exc}），自动回退 CPU/int8，速度会慢一些",
                file=sys.stderr,
            )
            return _run(
                audio, model_name, "cpu", "int8", language, progress, total_duration
            )
        raise ASRError(f"语音识别失败: {exc}") from exc


def model_exists(model_name: str) -> bool:
    """粗略判断模型是否已下载到本地模型目录。"""
    if not model_name or Path(model_name).exists():
        return True
    root = config.MODELS_DIR
    if not root.exists():
        return False
    needle = model_name.replace("\\", "/").split("/")[-1].lower()
    for path in root.rglob("model.bin"):
        if needle in str(path.parent).lower():
            return True
    return False
