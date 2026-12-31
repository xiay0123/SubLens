"""翻译后端：谷歌 Web 接口、官方 Cloud API、百度翻译、OpenAI 兼容的本地模型。

免费接口无需 Key，支持批量（用 @@ 分隔符）和本地 SQLite 缓存；
官方接口需要 API Key，一次请求可提交多条文本。
本地模型通过 LM Studio / llama.cpp / Ollama / vLLM 的 OpenAI 兼容接口调用。
"""

from __future__ import annotations

import html
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Optional, Sequence

import requests

from . import config
from .baidu_quota import BaiduQuota, BaiduQuotaLimitError

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff\uff66-\uff9f]")
_SEP = "\n@@@\n"
_SEP_RE = re.compile(r"\s*@@@\s*")

ProgressFn = Callable[[int], None]


class TranslationError(RuntimeError):
    pass


class TranslationCache:
    """线程安全的 SQLite 翻译缓存（每个线程独立连接）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        conn = self._connect()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS translations (
                provider    TEXT NOT NULL,
                source_lang TEXT NOT NULL,
                target_lang TEXT NOT NULL,
                source_text TEXT NOT NULL,
                target_text TEXT NOT NULL,
                created_at  REAL NOT NULL,
                PRIMARY KEY (provider, source_lang, target_lang, source_text)
            )
            """
        )
        conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def get(self, provider: str, source_lang: str, target_lang: str, text: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT target_text FROM translations "
            "WHERE provider=? AND source_lang=? AND target_lang=? AND source_text=?",
            (provider, source_lang, target_lang, text),
        ).fetchone()
        return row[0] if row else None

    def put(
        self, provider: str, source_lang: str, target_lang: str, source: str, target: str
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO translations "
            "(provider, source_lang, target_lang, source_text, target_text, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (provider, source_lang, target_lang, source, target, time.time()),
        )
        self.conn.commit()

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0])


def _should_translate(
    text: str, target_lang: str, source_lang: Optional[str] = None
) -> bool:
    if not text or not text.strip():
        return False
    # 目标是中文时只跳过“已经是中文”的纯汉字行。日文常混用汉字，
    # 不能因为一段文字只含汉字（没有假名）就当成中文跳过。
    if target_lang.lower().startswith("zh"):
        source = (source_lang or "").strip().lower()
        if source.startswith(("ja", "jp")) or _KANA_RE.search(text):
            return True
        if _CJK_RE.search(text) and not re.search(r"[A-Za-z]", text):
            return False
    return bool(re.search(r"[^\W\d_]", text, re.UNICODE))


def _clean(text: str) -> str:
    text = html.unescape(text or "")
    text = _SEP_RE.sub("", text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def _is_identity(source: str, target: str) -> bool:
    """谷歌偶尔会原样返回英文（限流/反爬），不能当成成功结果缓存。"""
    source = (source or "").strip()
    target = (target or "").strip()
    return bool(source) and source == target and len(source) > 8 and " " in source


class GoogleWebTranslator:
    """谷歌翻译免费 Web 接口（translate.googleapis.com，无需 Key）。"""

    provider = "google"
    ENDPOINT = "https://translate.googleapis.com/translate_a/single"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )

    def __init__(
        self,
        source_lang: str = "auto",
        target_lang: str = "zh-CN",
        cache: Optional[TranslationCache] = None,
        workers: int = 4,
        timeout: float = 30.0,
        retries: int = 5,
        delay: float = 0.05,
        min_interval: float = 0.2,
        batch_lines: int = 16,
        batch_chars: int = 1200,
        proxy: Optional[str] = None,
    ):
        self.source_lang = source_lang or "auto"
        self.target_lang = target_lang or "zh-CN"
        self.cache = cache
        self.workers = max(1, workers)
        self.timeout = timeout
        self.retries = max(1, retries)
        self.delay = max(0.0, delay)
        self.min_interval = max(0.0, min_interval)
        self.batch_lines = max(1, batch_lines)
        self.batch_chars = max(200, batch_chars)
        self.proxy = (proxy or "").strip() or None
        self._sem = threading.BoundedSemaphore(self.workers)
        self._local = threading.local()
        self._rate_lock = threading.Lock()
        self._next_request = 0.0
        self._warned_429 = False
        self._warned_network = False
        self._network_failures = 0
        self._fatal_error: Optional[TranslationError] = None
        self._failure_lock = threading.Lock()
        self.errors: list[str] = []
        self.failed = 0
        self.cache_hits = 0

    def _throttle(self) -> None:
        """全局匀速限流，避免短时间并发请求触发 429。"""
        with self._rate_lock:
            now = time.monotonic()
            wait = max(0.0, self._next_request - now)
            self._next_request = max(now, self._next_request) + self.min_interval
        if wait > 0:
            time.sleep(wait)

    # -- HTTP -------------------------------------------------------------
    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": self.USER_AGENT,
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                }
            )
            if self.proxy:
                session.proxies.update({"http": self.proxy, "https": self.proxy})
            self._local.session = session
        return session

    @staticmethod
    def _join_response(data: object) -> str:
        try:
            segments = data[0] or []  # type: ignore[index]
        except (TypeError, IndexError, KeyError) as exc:
            raise TranslationError(f"谷歌返回格式异常: {data!r}") from exc
        parts: list[str] = []
        for seg in segments:
            if isinstance(seg, (list, tuple)) and seg and isinstance(seg[0], str):
                parts.append(seg[0])
        return "".join(parts)

    def preflight(self) -> None:
        """翻译前快速检查谷歌是否可达，避免 1556 条字幕在连接超时里空转。"""
        params = {
            "client": "gtx",
            "sl": "en",
            "tl": "zh-CN",
            "dt": "t",
            "q": "hello",
        }
        try:
            resp = self._session().post(
                self.ENDPOINT, data=params, timeout=(6.0, 12.0), allow_redirects=False
            )
            self._check_google_block(resp)
            resp.raise_for_status()
            self._join_response(resp.json())
        except TranslationError:
            raise
        except Exception as exc:  # noqa: BLE001
            hint = (
                "无法连接谷歌翻译，请检查网络/代理。"
                "如使用代理，可在网页“代理”里填写，或设置 HTTPS_PROXY，"
                "或运行命令时加 --proxy http://127.0.0.1:7890。"
            )
            raise TranslationError(f"{hint}（{exc}）") from exc

    @staticmethod
    def _check_google_block(resp: requests.Response) -> None:
        """识别 Google 的 Sorry/429 反爬响应，给出准确提示而不是误报断网。"""
        location = resp.headers.get("Location", "") or ""
        if resp.status_code == 429 or "/sorry" in location:
            raise TranslationError(
                "谷歌免费翻译接口触发了限流或人机验证（HTTP 429 / Sorry 页面）。"
                "代理开启时也可能是当前出口 IP 被谷歌限制：请切换代理节点、降低并发或稍后重试；"
                "也可以改用本地模型或 Google Cloud API。"
            )
        if 300 <= resp.status_code < 400:
            raise TranslationError(f"谷歌返回了意外重定向（HTTP {resp.status_code}）")

    def _request(self, text: str) -> str:
        params = {
            "client": "gtx",
            "sl": self.source_lang,
            "tl": self.target_lang,
            "dt": "t",
            "q": text,
        }
        last_error: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                self._throttle()
                if self.delay:
                    time.sleep(self.delay + random.uniform(0, 0.05))
                with self._sem:
                    resp = self._session().post(
                        self.ENDPOINT,
                        data=params,
                        timeout=(min(8.0, self.timeout), self.timeout),
                        allow_redirects=False,
                    )
                self._check_google_block(resp)
                if resp.status_code >= 500:
                    raise TranslationError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                out = self._join_response(resp.json())
                if not out.strip():
                    raise TranslationError("谷歌返回空结果")
                with self._failure_lock:
                    self._network_failures = 0
                return out
            except Exception as exc:  # noqa: BLE001 - 网络/解析都可能失败
                last_error = exc
                if isinstance(exc, requests.exceptions.RequestException):
                    with self._failure_lock:
                        self._network_failures += 1
                        failures = self._network_failures
                    if not self._warned_network:
                        print(
                            "  ! 谷歌翻译连接失败，正在重试；"
                            "请检查网络/代理（如代理已开，确认端口正确）",
                            file=sys.stderr,
                        )
                        self._warned_network = True
                    if failures >= 4:
                        self._fatal_error = TranslationError(
                            "网络连接持续失败，已停止翻译以避免长时间空转。"
                            "请检查代理/VPN 后重试；已完成的翻译会缓存。"
                        )
                        raise self._fatal_error from exc
                if attempt < self.retries - 1:
                    if "429" in str(exc):
                        wait = min(10 * (attempt + 1), 45) + random.uniform(0, 2)
                        if not self._warned_429:
                            print(
                                "  ! 谷歌翻译接口限流（HTTP 429），正在自动等待重试...",
                                file=sys.stderr,
                            )
                            self._warned_429 = True
                    else:
                        wait = min(2 ** attempt, 20) + random.uniform(0, 0.8)
                    time.sleep(wait)
        raise TranslationError(f"谷歌翻译请求失败: {last_error}")

    # -- 批量 -------------------------------------------------------------
    def _translate_block(self, texts: Sequence[str]) -> list[Optional[str]]:
        if self._fatal_error is not None:
            raise self._fatal_error
        if len(texts) == 1:
            try:
                out = _clean(self._request(texts[0]))
                if _is_identity(texts[0], out):
                    raise TranslationError("谷歌返回了原文（可能被限流）")
                return [out]
            except TranslationError as exc:
                self.errors.append(str(exc))
                return [None]

        joined = _SEP.join(texts)
        try:
            raw = self._request(joined)
            parts = _SEP_RE.split(raw.strip())
            if len(parts) == len(texts):
                cleaned = [_clean(p) for p in parts]
                if all(cleaned) and not any(
                    _is_identity(src, dst) for src, dst in zip(texts, cleaned)
                ):
                    return cleaned
        except TranslationError as exc:
            self.errors.append(str(exc))

        # 分隔符被谷歌吞掉/行数不一致/返回原文：逐条兜底
        results: list[Optional[str]] = []
        for text in texts:
            try:
                out = _clean(self._request(text))
                if _is_identity(text, out):
                    raise TranslationError("谷歌返回了原文（可能被限流）")
                results.append(out)
            except TranslationError as exc:
                self.errors.append(str(exc))
                results.append(None)
        return results

    def _make_blocks(
        self, items: list[tuple[int, str]]
    ) -> list[list[tuple[int, str]]]:
        blocks: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        chars = 0
        for item in items:
            length = len(item[1]) + len(_SEP)
            if current and (
                len(current) >= self.batch_lines or chars + length > self.batch_chars
            ):
                blocks.append(current)
                current = []
                chars = 0
            current.append(item)
            chars += length
        if current:
            blocks.append(current)
        return blocks

    def translate_lines(
        self, lines: Sequence[str], progress: Optional[ProgressFn] = None
    ) -> list[str]:
        results = list(lines)
        todo: list[tuple[int, str]] = []
        for i, text in enumerate(lines):
            if not _should_translate(text, self.target_lang, self.source_lang):
                continue
            cached = (
                self.cache.get(self.provider, self.source_lang, self.target_lang, text)
                if self.cache
                else None
            )
            if cached and not _is_identity(text, cached):
                results[i] = cached
                self.cache_hits += 1
                if progress:
                    progress(1)
            else:
                todo.append((i, text))

        blocks = self._make_blocks(todo)
        if not blocks:
            return results

        # 先做一次 6 秒连接检查：网络/代理不通时立刻报错，避免上千条字幕空转
        self.preflight()

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {
                pool.submit(self._translate_block, [t for _, t in block]): block
                for block in blocks
            }
            for future in as_completed(futures):
                if self._fatal_error is not None:
                    for pending in futures:
                        pending.cancel()
                    raise self._fatal_error
                block = futures[future]
                try:
                    outs = future.result()
                except Exception as exc:  # noqa: BLE001
                    if self._fatal_error is not None:
                        raise self._fatal_error
                    self.errors.append(str(exc))
                    outs = [None] * len(block)
                for (index, source), target in zip(block, outs):
                    if target is None:
                        self.failed += 1
                    else:
                        results[index] = target
                        if self.cache:
                            self.cache.put(
                                self.provider,
                                self.source_lang,
                                self.target_lang,
                                source,
                                target,
                            )
                    if progress:
                        progress(1)
        return results

    def translate_text(self, text: str) -> str:
        if not _should_translate(text, self.target_lang, self.source_lang):
            return text
        cached = (
            self.cache.get(self.provider, self.source_lang, self.target_lang, text)
            if self.cache
            else None
        )
        if cached and not _is_identity(text, cached):
            self.cache_hits += 1
            return cached
        out = _clean(self._request(text))
        if _is_identity(text, out):
            raise TranslationError("谷歌返回了原文（可能被限流）")
        if self.cache and out:
            self.cache.put(
                self.provider, self.source_lang, self.target_lang, text, out
            )
        return out


class GoogleCloudTranslator:
    """谷歌官方 Cloud Translation v2（需要 API Key，有免费额度）。"""

    provider = "google-cloud"
    ENDPOINT = "https://translation.googleapis.com/language/translate/v2"

    def __init__(
        self,
        api_key: str,
        source_lang: str = "auto",
        target_lang: str = "zh-CN",
        cache: Optional[TranslationCache] = None,
        workers: int = 2,
        timeout: float = 60.0,
        retries: int = 4,
        proxy: Optional[str] = None,
    ):
        if not api_key:
            raise TranslationError("使用 google-cloud 需要 --google-api-key")
        self.api_key = api_key
        self.source_lang = source_lang or "auto"
        self.target_lang = target_lang or "zh-CN"
        self.cache = cache
        self.workers = max(1, workers)
        self.timeout = timeout
        self.retries = max(1, retries)
        self.proxy = (proxy or "").strip() or None
        self._session = requests.Session()
        if self.proxy:
            self._session.proxies.update({"http": self.proxy, "https": self.proxy})
        self.errors: list[str] = []
        self.failed = 0
        self.cache_hits = 0

    def _request_batch(self, texts: Sequence[str]) -> list[str]:
        payload: dict[str, object] = {
            "q": list(texts),
            "target": self.target_lang,
            "format": "text",
        }
        if self.source_lang and self.source_lang != "auto":
            payload["source"] = self.source_lang
        last_error: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                resp = self._session.post(
                    self.ENDPOINT,
                    params={"key": self.api_key},
                    json=payload,
                    timeout=self.timeout,
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise TranslationError(f"HTTP {resp.status_code}")
                if resp.status_code >= 400:
                    try:
                        message = resp.json()["error"]["message"]
                    except Exception:
                        message = resp.text[:300]
                    raise TranslationError(f"谷歌 API 错误: {message}")
                data = resp.json()
                items = data["data"]["translations"]
                return [_clean(html.unescape(it["translatedText"])) for it in items]
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < self.retries - 1:
                    time.sleep(min(2 ** attempt, 15) + random.uniform(0, 0.5))
        raise TranslationError(f"谷歌 API 请求失败: {last_error}")

    def translate_lines(
        self, lines: Sequence[str], progress: Optional[ProgressFn] = None
    ) -> list[str]:
        results = list(lines)
        todo: list[tuple[int, str]] = []
        for i, text in enumerate(lines):
            if not _should_translate(text, self.target_lang, self.source_lang):
                continue
            cached = (
                self.cache.get(self.provider, self.source_lang, self.target_lang, text)
                if self.cache
                else None
            )
            if cached and not _is_identity(text, cached):
                results[i] = cached
                self.cache_hits += 1
                if progress:
                    progress(1)
            else:
                todo.append((i, text))

        for offset in range(0, len(todo), 100):
            chunk = todo[offset: offset + 100]
            try:
                outs = self._request_batch([t for _, t in chunk])
            except TranslationError as exc:
                self.errors.append(str(exc))
                outs = []
            for (index, source), target in zip(chunk, outs):
                if not target:
                    self.failed += 1
                else:
                    results[index] = target
                    if self.cache:
                        self.cache.put(
                            self.provider,
                            self.source_lang,
                            self.target_lang,
                            source,
                            target,
                        )
                if progress:
                    progress(1)
            if len(outs) < len(chunk):
                for _ in range(len(chunk) - len(outs)):
                    if progress:
                        progress(1)
        return results

    def translate_text(self, text: str) -> str:
        if not _should_translate(text, self.target_lang, self.source_lang):
            return text
        return self._request_batch([text])[0]


class BaiduQuotaExceeded(TranslationError):
    """百度翻译本月字符额度不足；在发送请求前抛出。"""


class _BaiduRetryable(TranslationError):
    pass


def _baidu_language_code(lang: str, default: str) -> str:
    raw = (lang or "").strip().lower().replace("_", "-")
    if not raw or raw == "auto":
        return default
    if raw.startswith("zh"):
        return "cht" if any(tag in raw for tag in ("tw", "hk", "hant", "mo")) else "zh"
    mapping = {
        "ja": "jp", "jp": "jp", "jpn": "jp", "japanese": "jp",
        "en": "en", "eng": "en", "english": "en",
        "ko": "kor", "kor": "kor", "korean": "kor",
        "fr": "fra", "fra": "fra", "de": "de", "deu": "de",
        "es": "spa", "spa": "spa", "ru": "ru", "rus": "ru",
        "pt": "pt", "por": "pt", "it": "it", "ita": "it",
        "th": "th", "tha": "th", "vi": "vie", "vie": "vie",
    }
    return mapping.get(raw, raw)


class BaiduTranslator:
    """百度翻译开放平台通用文本翻译 API。

    使用 AppID + 密钥签名调用；内置持久化月度字符账本，请求发送前
    原子预占 ``len(q)``。达到上限时抛出 ``BaiduQuotaExceeded``，
    不会再把请求发给百度。
    """

    provider = "baidu"
    ENDPOINT = "https://fanyi-api.baidu.com/api/trans/vip/translate"
    MAX_QUERY_CHARS = 2000
    MAX_QUERY_BYTES = 6000

    def __init__(
        self,
        app_id: str,
        secret_key: str,
        source_lang: str = "auto",
        target_lang: str = "zh-CN",
        cache: Optional[TranslationCache] = None,
        timeout: float = 60.0,
        retries: int = 4,
        proxy: Optional[str] = None,
        monthly_limit: Optional[int] = None,
        quota_path: Optional[str | Path] = None,
        min_interval: float = 1.05,
    ):
        if not app_id or not secret_key:
            raise TranslationError("使用 baidu 需要百度翻译 AppID 和密钥")
        self.app_id = str(app_id).strip()
        self.secret_key = str(secret_key).strip()
        self.source_lang = source_lang or "auto"
        self.target_lang = target_lang or "zh-CN"
        self.source_code = _baidu_language_code(self.source_lang, "auto")
        self.target_code = _baidu_language_code(self.target_lang, "zh")
        self.cache = cache
        self.timeout = timeout
        self.retries = max(1, retries)
        self.proxy = (proxy or "").strip() or None
        self.monthly_limit = (
            int(monthly_limit)
            if monthly_limit is not None
            else int(os.environ.get("SUBLENS_BAIDU_MONTHLY_LIMIT", "1000000"))
        )
        self.quota = BaiduQuota(
            quota_path or (config.CACHE_DIR / "baidu_quota.sqlite3")
        )
        self.min_interval = max(0.0, float(min_interval))
        self._last_request = 0.0
        self._pace_lock = threading.Lock()
        self._session = requests.Session()
        if self.proxy:
            self._session.proxies.update({"http": self.proxy, "https": self.proxy})
        self.errors: list[str] = []
        self.failed = 0
        self.cache_hits = 0

    def snapshot(self) -> dict[str, int | str]:
        return self.quota.snapshot(self.app_id, self.monthly_limit)

    def _reserve(self, q: str) -> None:
        try:
            self.quota.reserve(self.app_id, len(q), self.monthly_limit)
        except BaiduQuotaLimitError as exc:
            raise BaiduQuotaExceeded(str(exc)) from exc

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        with self._pace_lock:
            wait = self.min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    @staticmethod
    def _api_error(code: str, message: str) -> TranslationError:
        if code in ("52001", "52002", "54003", "54005"):
            return _BaiduRetryable(f"百度翻译临时错误（{code}）：{message}")
        if code == "54004":
            return BaiduQuotaExceeded(
                f"百度翻译账户余额/额度不足（54004：{message}）。请检查开放平台余额，"
                "本工具不会超出本地设置的上限。"
            )
        if code == "52003":
            return TranslationError(
                "百度翻译未授权（52003）：请检查 AppID 是否正确、服务是否已开通、"
                "是否完成所需认证。"
            )
        if code == "54001":
            return TranslationError("百度翻译签名错误（54001）：请检查密钥是否正确。")
        if code in ("58000", "58003"):
            return TranslationError(
                f"百度翻译 IP 校验失败（{code}）：请检查开发者信息里的服务器 IP 白名单。"
            )
        if code == "58001":
            return TranslationError(f"百度翻译不支持该语言方向（58001：{message}）。")
        if code == "58002":
            return TranslationError("百度翻译服务当前已关闭（58002）：请到开放平台开启服务。")
        if code == "20003":
            return TranslationError(f"百度翻译内容安全风险（20003）：{message}")
        return TranslationError(f"百度翻译 API 错误（{code}）：{message}")

    def _request_batch(self, texts: Sequence[str]) -> list[str]:
        if not texts:
            return []
        q = "\n".join(texts)
        if len(q) > self.MAX_QUERY_CHARS or len(q.encode("utf-8")) > self.MAX_QUERY_BYTES:
            raise TranslationError("百度翻译单次请求超过 2000 字符 / 6000 字节，内部切批失败")
        last_error: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                # 每次真实网络尝试都先预占额度；失败也不退回，宁可保守。
                self._reserve(q)
                self._pace()
                salt = f"{random.randrange(10**9, 10**10)}"
                sign = hashlib.md5(
                    f"{self.app_id}{q}{salt}{self.secret_key}".encode("utf-8")
                ).hexdigest()
                resp = self._session.post(
                    self.ENDPOINT,
                    data={
                        "q": q,
                        "from": self.source_code,
                        "to": self.target_code,
                        "appid": self.app_id,
                        "salt": salt,
                        "sign": sign,
                    },
                    timeout=self.timeout,
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise _BaiduRetryable(f"HTTP {resp.status_code}")
                if resp.status_code >= 400:
                    raise TranslationError(f"百度翻译 HTTP {resp.status_code}")
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise _BaiduRetryable("百度翻译返回了非 JSON 响应") from exc
                if data.get("error_code"):
                    raise self._api_error(
                        str(data.get("error_code")), str(data.get("error_msg") or "")
                    )
                items = data.get("trans_result")
                if not isinstance(items, list) or len(items) != len(texts):
                    if len(texts) > 1:
                        middle = len(texts) // 2
                        return self._request_batch(texts[:middle]) + self._request_batch(
                            texts[middle:]
                        )
                    raise TranslationError("百度翻译返回的译文条数不匹配")
                return [_clean(str(item.get("dst") or "")) for item in items]
            except _BaiduRetryable as exc:
                last_error = exc
                if attempt < self.retries - 1:
                    time.sleep(min(2**attempt, 8) + random.uniform(0, 0.3))
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.retries - 1:
                    time.sleep(min(2**attempt, 8) + random.uniform(0, 0.3))
        raise TranslationError(f"百度翻译请求失败：{last_error}")

    def _chunks(self, todo: Sequence[tuple[int, str]]):
        batch: list[tuple[int, str]] = []
        prepared: list[str] = []
        chars = 0
        raw_bytes = 0
        for index, text in todo:
            clean_text = re.sub(r"\s*\r?\n\s*", " ", text).strip()
            length = len(clean_text)
            byte_len = len(clean_text.encode("utf-8"))
            if length > self.MAX_QUERY_CHARS or byte_len > self.MAX_QUERY_BYTES:
                raise TranslationError(
                    f"百度翻译单条文本过长（{length} 字符 / {byte_len} 字节），"
                    "请先手动拆分该条字幕"
                )
            extra_chars = length + (1 if prepared else 0)
            extra_bytes = byte_len + (1 if prepared else 0)
            if prepared and (
                chars + extra_chars > self.MAX_QUERY_CHARS
                or raw_bytes + extra_bytes > self.MAX_QUERY_BYTES
            ):
                yield batch, prepared
                batch, prepared, chars, raw_bytes = [], [], 0, 0
                extra_chars, extra_bytes = length, byte_len
            batch.append((index, text))
            prepared.append(clean_text)
            chars += extra_chars
            raw_bytes += extra_bytes
        if prepared:
            yield batch, prepared

    def translate_lines(
        self, lines: Sequence[str], progress: Optional[ProgressFn] = None
    ) -> list[str]:
        results = list(lines)
        todo: list[tuple[int, str]] = []
        for index, text in enumerate(lines):
            if not _should_translate(text, self.target_lang, self.source_lang):
                continue
            cached = (
                self.cache.get(self.provider, self.source_lang, self.target_lang, text)
                if self.cache
                else None
            )
            if cached and not _is_identity(text, cached):
                results[index] = cached
                self.cache_hits += 1
                if progress:
                    progress(1)
            else:
                todo.append((index, text))
        for batch, prepared in self._chunks(todo):
            try:
                outputs = self._request_batch(prepared)
            except BaiduQuotaExceeded:
                raise
            except TranslationError as exc:
                self.errors.append(str(exc))
                raise
            for (index, source), target in zip(batch, outputs):
                if not target:
                    self.failed += 1
                else:
                    results[index] = target
                    if self.cache:
                        self.cache.put(
                            self.provider,
                            self.source_lang,
                            self.target_lang,
                            source,
                            target,
                        )
                if progress:
                    progress(1)
        return results

    def translate_text(self, text: str) -> str:
        return self.translate_lines([text])[0]


class LocalModelConnectionError(TranslationError):
    """本地模型服务不可达 / 返回服务端错误。"""


class LocalModelResponseError(TranslationError):
    """本地模型有响应，但输出条数不符、保留了原文或不是合法 JSON。"""


class LocalModelTranslator:
    """OpenAI 兼容的本地模型翻译后端。

    适用于 LM Studio、llama.cpp server、Ollama(/v1)、vLLM 等。
    采用“字幕数组 → 等长 JSON 字符串数组”的批量协议，条数不对会自动
    对半拆批重试，单条仍失败则保留原文，不把错位结果写进字幕。
    """

    provider = "local"
    SYSTEM_PROMPT = (
        "你是专业的影视字幕翻译。输入是连续的影视台词，请结合前后文理解对话，"
        "把用户给出的字幕逐条翻译成自然、准确、口语化的中文。\n"
        "要求：\n"
        "1. 忠实原意、语气和人物关系，不要漏译、不要合并条目、不要增加解释。\n"
        "2. 译文要完整，不要为了简短而摘要或删减信息。排版会自动换行，"
        "通常控制在三行以内即可。\n"
        "3. 人名、地名和专有名词使用通行的简体中文译名或自然音译，"
        "不要保留英文或日文假名；只有确实没有通行中文译名的缩写可以保留原文，"
        "同一部作品内的译名必须前后一致。\n"
        "4. 保留台词开头的对话破折号 \"- \"；不要添加编号或引号。\n"
        "5. 只输出一个 JSON 字符串数组，与输入数组等长；不要输出思考过程、"
        "markdown 代码块或任何额外文字。\n"
        "示例：输入 [\"Hello.\",\"Where are you going?\"] "
        "→ 输出 [\"你好。\",\"你要去哪里？\"]"
    )

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:1234/v1",
        model: str = "",
        source_lang: str = "auto",
        target_lang: str = "zh-CN",
        cache: Optional[TranslationCache] = None,
        timeout: float = 300.0,
        batch_lines: int = 10,
        batch_chars: int = 1200,
        temperature: float = 0.2,
        max_tokens: int = 1600,
        retries: int = 2,
        api_key: Optional[str] = None,
        context: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ):
        self.base_url = (base_url or "http://127.0.0.1:1234/v1").rstrip("/")
        self.model = (model or "").strip()
        if not self.model:
            raise TranslationError(
                "使用本地模型需要指定模型名（--local-model 或网页里的“本地模型名”）；"
                "名字要和服务端 /v1/models 返回的 id 一致。"
            )
        self.source_lang = source_lang or "auto"
        self.target_lang = target_lang or "zh-CN"
        self.cache = cache
        # 本地模型默认单并发，避免多次请求同时挤爆 24GB 显存
        self.workers = 1
        self.timeout = timeout
        self.batch_lines = max(1, batch_lines)
        self.batch_chars = max(300, batch_chars)
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.retries = max(1, retries)
        self.api_key = (api_key or "").strip() or None
        self.context = (context or "").strip()
        self.reasoning_effort = (reasoning_effort or "").strip() or None
        # 缓存按模型区分，避免 Qwen 与其它本地模型的译文混用
        self.provider = f"local:{self.model}"
        if self.context:
            # 术语表/作品背景改变后不能继续命中旧译文。
            context_hash = hashlib.sha1(self.context.encode("utf-8")).hexdigest()[:10]
            self.provider += f":ctx-{context_hash}"
        self._local = threading.local()
        self.errors: list[str] = []
        self.failed = 0
        self.cache_hits = 0

    # -- HTTP -------------------------------------------------------------
    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.headers.update({"Content-Type": "application/json"})
            if self.api_key:
                session.headers["Authorization"] = f"Bearer {self.api_key}"
            self._local.session = session
        return session

    def preflight(self) -> None:
        """确认本地服务已启动、OpenAI 兼容接口可达。"""
        try:
            resp = self._session().get(self.base_url + "/models", timeout=(5.0, 15.0))
            if resp.status_code >= 400:
                raise TranslationError(
                    f"HTTP {resp.status_code}: {(resp.text or '')[:200]}"
                )
            try:
                data = resp.json()
                models = data.get("data") if isinstance(data, dict) else data
                if isinstance(models, list) and models:
                    ids = [
                        str(item.get("id", ""))
                        for item in models
                        if isinstance(item, dict)
                    ]
                    if ids and self.model not in ids:
                        print(
                            f"  ! 本地服务模型列表中未找到 {self.model!r}，"
                            f"可用: {', '.join(ids[:8])}",
                            file=sys.stderr,
                        )
            except Exception:
                pass
        except TranslationError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TranslationError(
                f"无法连接本地模型服务 {self.base_url}：{exc}。"
                "请确认 LM Studio / llama.cpp / Ollama 已启动并开启 OpenAI 兼容服务，"
                "地址通常以 /v1 结尾。"
            ) from exc

    def _max_tokens_for(self, texts: Sequence[str]) -> int:
        total_chars = sum(len(t) for t in texts)
        return max(400, min(self.max_tokens, total_chars * 3 + 200))

    def _user_prompt(self, texts: Sequence[str], strict: bool = False) -> str:
        target = "繁体中文" if self.target_lang.lower().endswith("tw") else "简体中文"
        prompt = (
            f"请把下面 JSON 数组中的 {len(texts)} 条字幕逐条翻译成{target}，"
            "返回一个等长的 JSON 字符串数组。\n"
            "不要 markdown、不要编号、不要解释、不要合并条目。\n"
            "输入：\n" + json.dumps(list(texts), ensure_ascii=False)
        )
        if strict:
            prompt += (
                "\n上一次输出条数不符或保留了英文原文。"
                "这次必须逐条翻译成中文并返回等长 JSON 数组；"
                "即使没有通行中文译名，也要音译成人名或术语，不要保留英文原文。"
            )
        return prompt

    def _chat_once(self, texts: Sequence[str], strict: bool = False) -> str:
        system_prompt = self.SYSTEM_PROMPT
        if self.context:
            system_prompt += "\n\n" + self.context
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": self._user_prompt(texts, strict)},
            ],
            "temperature": self.temperature,
            "top_p": 0.9,
            "max_tokens": self._max_tokens_for(texts),
            "stream": False,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        last_error: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                resp = self._session().post(
                    self.base_url + "/chat/completions",
                    json=payload,
                    timeout=(10.0, self.timeout),
                )
            except requests.exceptions.RequestException as exc:
                last_error = exc
                if attempt < self.retries - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise LocalModelConnectionError(
                    f"本地模型请求失败：{exc}"
                ) from exc

            if resp.status_code in (400, 413, 422):
                # 常见于上下文超长/模板问题：让上层拆小批次重试
                raise LocalModelResponseError(
                    f"本地模型拒绝请求 HTTP {resp.status_code}: "
                    f"{(resp.text or '')[:300]}"
                )
            if resp.status_code >= 400:
                message = f"本地模型 HTTP {resp.status_code}: {(resp.text or '')[:300]}"
                if resp.status_code >= 500 and attempt < self.retries - 1:
                    last_error = TranslationError(message)
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise LocalModelConnectionError(message)
            try:
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < self.retries - 1:
                    time.sleep(1.0)
                    continue
                raise LocalModelResponseError(
                    f"本地模型返回格式异常：{(resp.text or '')[:300]}"
                ) from exc
            if not isinstance(content, str) or not content.strip():
                raise LocalModelResponseError("本地模型返回了空内容")
            return content
        raise LocalModelConnectionError(f"本地模型请求失败：{last_error}")

    # -- 解析/校验 --------------------------------------------------------
    @staticmethod
    def _parse_json_array(content: str, n: int) -> Optional[list[str]]:
        raw = (content or "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
        raw = re.sub(r"\s*```$", "", raw)
        candidates = [raw]
        arr = re.search(r"\[[\s\S]*\]", raw)
        if arr:
            candidates.append(arr.group(0))
        obj = re.search(r"\{[\s\S]*\}", raw)
        if obj:
            candidates.append(obj.group(0))
        for candidate in candidates:
            try:
                # llama.cpp / Hy-MT3 有时会在 JSON 字符串里输出真实换行；
                # 严格模式会误判为坏 JSON，导致整条译文丢弃。
                parsed = json.loads(candidate, strict=False)
            except Exception:
                continue
            items: Optional[list] = None
            if isinstance(parsed, list):
                items = parsed
            elif isinstance(parsed, dict):
                for key in ("translations", "lines", "results", "data", "items"):
                    if isinstance(parsed.get(key), list):
                        items = parsed[key]
                        break
            if items is None or len(items) != n:
                continue
            output: list[str] = []
            for item in items:
                if isinstance(item, str):
                    output.append(item)
                elif isinstance(item, dict):
                    value = (
                        item.get("text")
                        or item.get("translation")
                        or item.get("target")
                        or item.get("translated")
                    )
                    if not isinstance(value, str):
                        output = []
                        break
                    output.append(value)
                else:
                    output = []
                    break
            if len(output) == n:
                return [_clean(x) for x in output]
        return None

    @staticmethod
    def _parse_numbered(content: str, n: int) -> Optional[list[str]]:
        numbered: dict[int, str] = {}
        for line in (content or "").splitlines():
            line = line.strip()
            if not line:
                continue
            match = re.match(r"^\s*(?:\[)?(\d+)(?:\])?\s*[.:：、)\-]\s*(.+)$", line)
            if match:
                numbered[int(match.group(1))] = _clean(match.group(2))
        if all(i in numbered for i in range(n)):
            return [numbered[i] for i in range(n)]
        if all(i in numbered for i in range(1, n + 1)):
            return [numbered[i] for i in range(1, n + 1)]
        return None

    def _parse_response(self, content: str, n: int) -> list[str]:
        output = self._parse_json_array(content, n)
        if output is None:
            output = self._parse_numbered(content, n)
        if output is None and n == 1:
            raw = (content or "").strip().strip('"').strip("'").strip()
            if raw and not raw.startswith(("{", "[")):
                output = [_clean(raw)]
        if output is None:
            raise LocalModelResponseError(
                f"无法解析本地模型输出（期望 {n} 条）: {(content or '')[:240]!r}"
            )
        if any(not item.strip() for item in output):
            raise LocalModelResponseError("本地模型返回了空译文")
        return output

    def _chat(self, texts: Sequence[str], strict: bool = False) -> list[str]:
        raw = self._chat_once(texts, strict=strict)
        output = self._parse_response(raw, len(texts))
        if any(_is_identity(src, dst) for src, dst in zip(texts, output)):
            raise LocalModelResponseError("本地模型保留了英文原文")
        return output

    def _translate_block(self, texts: Sequence[str]) -> list[Optional[str]]:
        if len(texts) == 1:
            for attempt in range(2):
                try:
                    return self._chat(texts, strict=attempt > 0)
                except LocalModelResponseError as exc:
                    self.errors.append(str(exc))
            return [None]
        try:
            return self._chat(texts)
        except LocalModelResponseError:
            # 条数不符/上下文过长：对半拆批，避免错位写进字幕
            mid = len(texts) // 2
            return self._translate_block(texts[:mid]) + self._translate_block(texts[mid:])

    def _make_blocks(
        self, items: list[tuple[int, str]]
    ) -> list[list[tuple[int, str]]]:
        blocks: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        chars = 0
        for item in items:
            length = len(item[1]) + 8
            if current and (
                len(current) >= self.batch_lines or chars + length > self.batch_chars
            ):
                blocks.append(current)
                current = []
                chars = 0
            current.append(item)
            chars += length
        if current:
            blocks.append(current)
        return blocks

    def translate_lines(
        self, lines: Sequence[str], progress: Optional[ProgressFn] = None
    ) -> list[str]:
        results = list(lines)
        todo: list[tuple[int, str]] = []
        for i, text in enumerate(lines):
            if not _should_translate(text, self.target_lang, self.source_lang):
                continue
            cached = (
                self.cache.get(self.provider, self.source_lang, self.target_lang, text)
                if self.cache
                else None
            )
            if cached and not _is_identity(text, cached):
                results[i] = cached
                self.cache_hits += 1
                if progress:
                    progress(1)
            else:
                todo.append((i, text))
        if not todo:
            return results

        self.preflight()
        for block in self._make_blocks(todo):
            try:
                outputs = self._translate_block([t for _, t in block])
            except LocalModelConnectionError as exc:
                self.errors.append(str(exc))
                raise TranslationError(f"本地模型服务异常：{exc}") from exc
            for (index, source), target in zip(block, outputs):
                if target is None:
                    self.failed += 1
                else:
                    results[index] = target
                    if self.cache:
                        self.cache.put(
                            self.provider,
                            self.source_lang,
                            self.target_lang,
                            source,
                            target,
                        )
                if progress:
                    progress(1)
        return results

    def translate_text(self, text: str) -> str:
        if not _should_translate(text, self.target_lang, self.source_lang):
            return text
        cached = (
            self.cache.get(self.provider, self.source_lang, self.target_lang, text)
            if self.cache
            else None
        )
        if cached and not _is_identity(text, cached):
            self.cache_hits += 1
            return cached
        self.preflight()
        output = self._translate_block([text])[0]
        if output is None:
            raise TranslationError("本地模型无法正确翻译该条字幕")
        if self.cache:
            self.cache.put(
                self.provider, self.source_lang, self.target_lang, text, output
            )
        return output


class DeepSeekGatewayTranslator(LocalModelTranslator):
    """通过 DSH 使用的本机 Magpie 网关调用 DeepSeek V4.1 Flash。

    网关默认地址 http://127.0.0.1:3425/v1（可用 SUBLENS_DEEPSEEK_URL 覆盖），
    模型 id 为 opencode-go/deepseek-v4.1-flash（可用 SUBLENS_DEEPSEEK_MODEL 覆盖）。
    翻译时关闭思考，避免 reasoning token 占用时间并影响字幕 JSON 输出。
    """

    DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
    DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"

    def __init__(
        self,
        source_lang: str = "auto",
        target_lang: str = "zh-CN",
        cache: Optional[TranslationCache] = None,
        timeout: float = 300.0,
        batch_lines: int = 10,
        context: Optional[str] = None,
    ):
        base_url = (os.environ.get("SUBLENS_DEEPSEEK_URL") or self.DEFAULT_BASE_URL).strip()
        model = (os.environ.get("SUBLENS_DEEPSEEK_MODEL") or self.DEFAULT_MODEL).strip()
        api_key = (
            os.environ.get("SUBLENS_DEEPSEEK_API_KEY")
            or os.environ.get("MAGPIE_GATEWAY_KEY")
        )
        super().__init__(
            base_url=base_url,
            model=model,
            source_lang=source_lang,
            target_lang=target_lang,
            cache=cache,
            timeout=timeout,
            batch_lines=batch_lines,
            api_key=api_key,
            context=context,
            reasoning_effort="none",
        )
        self.provider = f"deepseek:{self.model}"
        if self.context:
            context_hash = hashlib.sha1(self.context.encode("utf-8")).hexdigest()[:10]
            self.provider += f":ctx-{context_hash}"


def create_translator(
    provider: str = "google",
    source_lang: str = "auto",
    target_lang: str = "zh-CN",
    cache_path: Optional[str | Path] = None,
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
) -> (
    GoogleWebTranslator
    | GoogleCloudTranslator
    | BaiduTranslator
    | LocalModelTranslator
    | DeepSeekGatewayTranslator
):
    cache = TranslationCache(cache_path) if cache_path else None
    provider = (provider or "google").lower()
    if provider in ("google", "web", "free", "gtx"):
        return GoogleWebTranslator(
            source_lang=source_lang,
            target_lang=target_lang,
            cache=cache,
            workers=workers,
            proxy=proxy,
        )
    if provider in ("google-cloud", "cloud", "official", "api"):
        return GoogleCloudTranslator(
            api_key=api_key or "",
            source_lang=source_lang,
            target_lang=target_lang,
            cache=cache,
            workers=workers,
            proxy=proxy,
        )
    if provider in ("baidu", "baidu-translate", "baidu_translate"):
        return BaiduTranslator(
            app_id=baidu_app_id or "",
            secret_key=baidu_secret_key or "",
            source_lang=source_lang,
            target_lang=target_lang,
            cache=cache,
            proxy=proxy,
            monthly_limit=baidu_monthly_limit,
        )
    if provider in ("deepseek", "deepseek-gateway", "dsh-deepseek"):
        return DeepSeekGatewayTranslator(
            source_lang=source_lang,
            target_lang=target_lang,
            cache=cache,
            timeout=local_timeout,
            batch_lines=local_batch,
            context=context,
        )
    if provider in ("local", "llm", "ollama", "lmstudio", "lm-studio", "openai", "vllm"):
        return LocalModelTranslator(
            base_url=local_url or "http://127.0.0.1:1234/v1",
            model=local_model or "",
            source_lang=source_lang,
            target_lang=target_lang,
            cache=cache,
            timeout=local_timeout,
            batch_lines=local_batch,
            api_key=local_api_key,
            context=context,
        )
    raise TranslationError(
        f"未知翻译后端: {provider}（可选 google / google-cloud / baidu / local / local-auto / deepseek）"
    )
