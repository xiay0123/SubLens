"""翻译后端：谷歌 Web 接口、官方 Cloud API、OpenAI 兼容的本地模型。

免费接口无需 Key，支持批量（用 @@ 分隔符）和本地 SQLite 缓存；
官方接口需要 API Key，一次请求可提交多条文本。
本地模型通过 LM Studio / llama.cpp / Ollama / vLLM 的 OpenAI 兼容接口调用。
"""

from __future__ import annotations

import html
import json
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

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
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


def _should_translate(text: str, target_lang: str) -> bool:
    if not text or not text.strip():
        return False
    # 目标就是中文且原文全是汉字：无需翻译
    if target_lang.lower().startswith("zh") and _CJK_RE.search(text) and not re.search(
        r"[A-Za-z]", text
    ):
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
                self.ENDPOINT, data=params, timeout=(6.0, 12.0)
            )
            if resp.status_code == 429:
                return  # 可达但被限流，交给正式请求的重试逻辑
            resp.raise_for_status()
            self._join_response(resp.json())
        except Exception as exc:  # noqa: BLE001
            hint = (
                "无法连接谷歌翻译，请检查网络/代理。"
                "如使用代理，可在网页“代理”里填写，或设置 HTTPS_PROXY，"
                "或运行命令时加 --proxy http://127.0.0.1:7890。"
            )
            raise TranslationError(f"{hint}（{exc}）") from exc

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
                    )
                if resp.status_code == 429:
                    raise TranslationError("HTTP 429（请求过于频繁）")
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
            if not _should_translate(text, self.target_lang):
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
        if not _should_translate(text, self.target_lang):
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
                resp = requests.post(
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
            if not _should_translate(text, self.target_lang):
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
        if not _should_translate(text, self.target_lang):
            return text
        return self._request_batch([text])[0]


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
        "你是专业的影视字幕翻译。把用户给出的字幕逐条翻译成自然、口语化的中文。\n"
        "要求：\n"
        "1. 忠实原意、语气和人物关系，不要漏译、不要合并条目、不要增加解释。\n"
        "2. 译文简洁，适合字幕阅读，一般每条不超过 22 个汉字。\n"
        "3. 人名、公司名、缩写保留原文；已经有通用中文译名的专有名词可以使用。\n"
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
        # 缓存按模型区分，避免 Qwen 与其它本地模型的译文混用
        self.provider = f"local:{self.model}"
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
                "只有人名、缩写可以保留英文。"
            )
        return prompt

    def _chat_once(self, texts: Sequence[str], strict: bool = False) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": self._user_prompt(texts, strict)},
            ],
            "temperature": self.temperature,
            "top_p": 0.9,
            "max_tokens": self._max_tokens_for(texts),
            "stream": False,
        }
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
                parsed = json.loads(candidate)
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
            if not _should_translate(text, self.target_lang):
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
        if not _should_translate(text, self.target_lang):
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


def create_translator(
    provider: str = "google",
    source_lang: str = "auto",
    target_lang: str = "zh-CN",
    cache_path: Optional[str | Path] = None,
    workers: int = 4,
    api_key: Optional[str] = None,
    proxy: Optional[str] = None,
    local_url: Optional[str] = None,
    local_model: Optional[str] = None,
    local_batch: int = 10,
    local_timeout: float = 300.0,
    local_api_key: Optional[str] = None,
) -> GoogleWebTranslator | GoogleCloudTranslator | LocalModelTranslator:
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
        )
    raise TranslationError(
        f"未知翻译后端: {provider}（可选 google / google-cloud / local）"
    )
