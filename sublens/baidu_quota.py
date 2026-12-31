"""百度翻译开放平台的每月字符额度账本。

额度按自然月统计，并以请求中的 ``q`` 长度记账（百度按源语言字符数，
包含换行、空格和标点）。每次 HTTP 请求发出前先在 SQLite 中原子预占，
即使请求失败也不退回，宁可提前停译也不超过用户设定的上限。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Optional

DEFAULT_MONTHLY_LIMIT = 1_000_000


class BaiduQuotaLimitError(RuntimeError):
    """已达到本地设置的百度翻译每月字符上限。"""


def month_key(now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m", time.localtime(now))


class BaiduQuota:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage (
                    month TEXT NOT NULL,
                    app_id TEXT NOT NULL,
                    chars INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (month, app_id)
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.path), timeout=30)

    def used(self, app_id: str, month: Optional[str] = None) -> int:
        key = month or month_key()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT chars FROM usage WHERE month=? AND app_id=?", (key, app_id)
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def snapshot(
        self, app_id: str, limit: int, month: Optional[str] = None
    ) -> dict[str, int | str]:
        key = month or month_key()
        used = self.used(app_id, key)
        return {
            "month": key,
            "used": used,
            "limit": max(0, int(limit)),
            "remaining": max(0, int(limit) - used),
        }

    def reserve(
        self,
        app_id: str,
        chars: int,
        limit: int,
        month: Optional[str] = None,
    ) -> int:
        """原子预占字符额度，返回预占后的已用字符数；超额时抛异常。"""
        if chars <= 0:
            return self.used(app_id, month)
        limit = int(limit)
        key = month or month_key()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT chars FROM usage WHERE month=? AND app_id=?", (key, app_id)
            ).fetchone()
            used = int(row[0]) if row else 0
            if used + chars > limit:
                raise BaiduQuotaLimitError(
                    "百度翻译本月字符额度不足"
                    f"（{key}）：已用 {used:,} / 上限 {limit:,}，"
                    f"本次请求需 {chars:,} 字符。未发送请求，避免超出额度。"
                )
            new_used = used + chars
            conn.execute(
                "INSERT INTO usage (month, app_id, chars, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(month, app_id) DO UPDATE SET "
                "chars=excluded.chars, updated_at=excluded.updated_at",
                (key, app_id, new_used, time.time()),
            )
            conn.commit()
            return new_used
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
