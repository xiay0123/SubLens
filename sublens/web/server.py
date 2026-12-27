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
import threading
import time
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

SKIP_DIRS = {
    "@eadir", "#recycle", "$recycle.bin", "system volume information",
    "extras", "featurettes", "sample", "samples", "trailers", "trailer",
    "behind the scenes", "deleted scenes", "interviews", "scenes", "shorts",
    "bdmv", "certificate", "lost+found", "temp", "tmp", ".git", ".svn",
    "node_modules", "__pycache__",
}

MAX_SCAN = 800
SCAN_TTL = 60
MAX_LOG_LINES = 500
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PROGRESS_RE = re.compile(
    r"(?P<desc>[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9 _-]*):\s*(?P<pct>\d+(?:\.\d+)?)%"
)
JOB_ID_RE = re.compile(r"^/api/jobs/([0-9a-f]{6,32})$")
CANCEL_RE = re.compile(r"^/api/jobs/([0-9a-f]{6,32})/cancel$")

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
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_size < 10 * 1024 * 1024:
                    continue
                stem = path.stem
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
    cancel_requested: bool = False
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
                "options": dict(self.options),
                "status": self.status,
                "stage": self.stage,
                "percent": round(max(0.0, min(100.0, self.percent)), 1),
                "log": list(self.log[-MAX_LOG_LINES:]),
                "outputs": list(self.outputs),
                "created": self.created,
                "elapsed": round(elapsed, 1),
                "elapsed_text": _fmt_time(elapsed),
                "returncode": self.returncode,
                "error": self.error,
            }


class JobManager:
    """单 worker 队列，避免同时跑多个 Whisper/ffmpeg 压垮机器。"""

    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self._queue: queue.Queue[Optional[str]] = queue.Queue()
        self._lock = threading.Lock()
        self._stop = False
        self._worker = threading.Thread(target=self._work, name="sublens-jobs", daemon=True)
        self._worker.start()

    def create(self, video: Path, options: dict[str, Any]) -> Job:
        job_id = uuid.uuid4().hex[:12]
        job = Job(id=job_id, video=str(video), options=options)
        with self._lock:
            self.jobs[job_id] = job
            self.order.append(job_id)
            self._prune()
        self._queue.put(job_id)
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self.jobs.get(job_id)

    def list(self) -> list[Job]:
        with self._lock:
            jobs = [self.jobs[jid] for jid in self.order if jid in self.jobs]
        return sorted(jobs, key=lambda j: j.created, reverse=True)[:30]

    def _prune(self) -> None:
        if len(self.order) <= 60:
            return
        keep: list[str] = []
        for jid in reversed(self.order):
            job = self.jobs.get(jid)
            if job is None:
                continue
            if job.status in ("running", "queued") or len(keep) < 30:
                keep.append(jid)
            else:
                self.jobs.pop(jid, None)
        self.order = list(reversed(keep))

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
        for job in self.list():
            if job.status == "running" and job.proc is not None:
                self._terminate(job.proc)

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

    def _build_command(self, job: Job) -> list[str]:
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
        if opts.get("force"):
            cmd.append("--force")
        return cmd

    def _run(self, job: Job) -> None:
        with job.lock:
            job.status = "running"
            job.started = time.time()
            job.stage = "启动中"
            job.percent = 0.0
        cmd = self._build_command(job)
        self._append_log(job, "启动命令: " + " ".join(cmd))
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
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
        with job.lock:
            job.returncode = proc.returncode
            job.proc = None
            job.ended = time.time()
            if job.cancel_requested:
                job.status = "cancelled"
                job.stage = "已取消"
            elif proc.returncode == 0:
                job.status = "done"
                job.stage = "完成"
                job.percent = 100.0
            else:
                job.status = "error"
                job.stage = "失败"
                job.error = error_text or f"进程退出码 {proc.returncode}"
        if job.status == "done":
            self._append_log(job, "任务完成")
        elif job.status == "cancelled":
            self._append_log(job, "任务已取消")
        else:
            self._append_log(job, f"任务失败: {job.error}")

        outputs = self._detect_outputs(job.video)
        with job.lock:
            job.outputs = outputs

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
        elif "输出已存在" in line:
            with job.lock:
                job.stage = "已完成"
                job.percent = 100.0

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
            if path == "/api/movies":
                return self._api_movies(query)
            if path == "/api/probe":
                return self._api_probe(query)
            if path == "/api/download":
                return self._api_download(query)
            if path == "/api/jobs":
                jobs = [job.to_dict() for job in self.server.jobs.list()]  # type: ignore[attr-defined]
                return self._json(200, {"jobs": jobs})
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
        self._json(
            200,
            {
                "version": __version__,
                "default_root": roots[0] if roots else str(default_roots()[0]),
                "roots": roots,
                "home": str(config.HOME),
                "platform": sys.platform,
            },
        )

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
            if path == "/api/jobs":
                return self._api_create_job()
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
        mode = str(data.get("mode", "auto"))
        if mode not in ("auto", "subs", "asr"):
            return self._error(400, "mode 必须是 auto / subs / asr")
        try:
            workers = max(1, min(8, int(data.get("workers", 4))))
        except (TypeError, ValueError):
            workers = 4
        target_lang = str(data.get("target_lang", "zh-CN"))
        if target_lang not in ("zh-CN", "zh-TW"):
            target_lang = "zh-CN"
        model = str(data.get("model", "large-v3"))[:80]
        provider = str(data.get("provider", "google")).strip().lower()
        if provider not in ("google", "google-cloud", "local"):
            return self._error(400, "provider 必须是 google / google-cloud / local")
        if provider == "local":
            workers = 1
        try:
            local_batch = max(1, min(30, int(data.get("local_batch", 10))))
        except (TypeError, ValueError):
            local_batch = 10
        try:
            local_timeout = max(30.0, min(1800.0, float(data.get("local_timeout", 300.0))))
        except (TypeError, ValueError):
            local_timeout = 300.0
        options = {
            "mode": mode,
            "workers": workers,
            "model": model,
            "target_lang": target_lang,
            "bilingual": bool(data.get("bilingual", True)),
            "mux": bool(data.get("mux", False)),
            "force": bool(data.get("force", False)),
            "subtitle": _optional_index(data.get("subtitle")),
            "audio": _optional_index(data.get("audio")),
            "proxy": str(data.get("proxy", "")).strip()[:300] or None,
            "provider": provider,
            "local_url": str(data.get("local_url", "")).strip()[:300] or None,
            "local_model": str(data.get("local_model", "")).strip()[:200] or None,
            "local_batch": local_batch,
            "local_timeout": local_timeout,
            "local_api_key": str(data.get("local_api_key", "")).strip()[:300] or None,
        }
        job = self.server.jobs.create(video, options)  # type: ignore[attr-defined]
        self._json(201, {"job": job.to_dict()})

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
