"""百度通用文本翻译：签名、批量限制、月度额度保护。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens import baidu_quota, translate


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def json(self):
        return self._payload


class _Session:
    def __init__(self):
        self.calls = []

    def post(self, url, data=None, timeout=None):
        self.calls.append((url, data, timeout))
        q = data["q"]
        results = [
            {"src": source, "dst": f"译{index}"}
            for index, source in enumerate(q.split("\n"))
        ]
        return _Response(
            {"from": data["from"], "to": data["to"], "trans_result": results}
        )


class TestBaiduTranslator(unittest.TestCase):
    def _translator(self, tmp, **kwargs):
        options = {
            "app_id": "test-app",
            "secret_key": "test-secret",
            "source_lang": "ja",
            "target_lang": "zh-CN",
            "quota_path": Path(tmp) / "baidu_quota.sqlite3",
            "min_interval": 0,
        }
        options.update(kwargs)
        return translate.BaiduTranslator(**options)

    def test_signs_request_and_preserves_translation_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            translator = self._translator(tmp)
            fake = _Session()
            translator._session = fake
            out = translator.translate_lines(["こんにちは", "おはよう"])
            self.assertEqual(out, ["译0", "译1"])
            self.assertEqual(len(fake.calls), 1)
            url, data, _ = fake.calls[0]
            self.assertEqual(url, translate.BaiduTranslator.ENDPOINT)
            self.assertEqual(data["q"], "こんにちは\nおはよう")
            self.assertEqual(data["from"], "jp")
            self.assertEqual(data["to"], "zh")
            self.assertEqual(data["appid"], "test-app")
            expected = hashlib.md5(
                f"test-app{data['q']}{data['salt']}test-secret".encode("utf-8")
            ).hexdigest()
            self.assertEqual(data["sign"], expected)

    def test_quota_is_reserved_before_request_and_blocks_overage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            quota_path = Path(tmp) / "baidu_quota.sqlite3"
            translator = self._translator(tmp, monthly_limit=10)
            fake = _Session()
            translator._session = fake
            self.assertEqual(translator.translate_lines(["こんにちは", "おはよう"]), ["译0", "译1"])
            self.assertEqual(translator.snapshot()["used"], 10)
            self.assertEqual(translator.snapshot()["remaining"], 0)

            second = self._translator(tmp, monthly_limit=10)
            second_fake = _Session()
            second._session = second_fake
            with self.assertRaises(translate.BaiduQuotaExceeded):
                second.translate_lines(["さようなら"])
            self.assertEqual(second_fake.calls, [])
            self.assertEqual(baidu_quota.BaiduQuota(quota_path).used("test-app"), 10)

    def test_long_todo_is_split_under_query_char_and_byte_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            translator = self._translator(tmp, monthly_limit=1_000_000)
            fake = _Session()
            translator._session = fake
            texts = ["あ" * 400 for _ in range(6)]
            out = translator.translate_lines(texts)
            self.assertEqual(len(out), 6)
            self.assertEqual(len(fake.calls), 2)
            for _, data, _ in fake.calls:
                q = data["q"]
                self.assertLessEqual(len(q), translator.MAX_QUERY_CHARS)
                self.assertLessEqual(len(q.encode("utf-8")), translator.MAX_QUERY_BYTES)

    def test_missing_credentials_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(translate.TranslationError):
                translate.BaiduTranslator(app_id="", secret_key="key", quota_path=Path(tmp) / "q.sqlite3")
            with self.assertRaises(translate.TranslationError):
                translate.BaiduTranslator(app_id="app", secret_key="", quota_path=Path(tmp) / "q.sqlite3")


class TestBaiduQuota(unittest.TestCase):
    def test_snapshot_and_monthly_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            quota = baidu_quota.BaiduQuota(Path(tmp) / "quota.sqlite3")
            quota.reserve("app", 123, 1_000_000, month="2026-12")
            self.assertEqual(quota.snapshot("app", 1_000_000, month="2026-12")["used"], 123)
            self.assertEqual(quota.snapshot("app", 1_000_000, month="2027-01")["used"], 0)


if __name__ == "__main__":
    unittest.main()
