"""本地 OpenAI 兼容翻译后端的离线单测（不请求真实模型）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens import translate


class TestLocalModelParsing(unittest.TestCase):
    def test_json_array_plain_and_fenced(self) -> None:
        self.assertEqual(
            translate.LocalModelTranslator._parse_json_array(
                '["你好。", "你要去哪里？"]', 2
            ),
            ["你好。", "你要去哪里？"],
        )
        self.assertEqual(
            translate.LocalModelTranslator._parse_json_array(
                '```json\n["好的。"]\n```', 1
            ),
            ["好的。"],
        )

    def test_json_object_translations(self) -> None:
        self.assertEqual(
            translate.LocalModelTranslator._parse_json_array(
                '{"translations": ["第一句。", "第二句。"]}', 2
            ),
            ["第一句。", "第二句。"],
        )
        self.assertEqual(
            translate.LocalModelTranslator._parse_json_array(
                '[{"id": 0, "text": "第一句。"}, {"id": 1, "text": "第二句。"}]', 2
            ),
            ["第一句。", "第二句。"],
        )

    def test_rejects_wrong_count(self) -> None:
        self.assertIsNone(
            translate.LocalModelTranslator._parse_json_array('["只有一条"]', 2)
        )

    def test_numbered_fallback_zero_and_one_based(self) -> None:
        self.assertEqual(
            translate.LocalModelTranslator._parse_numbered(
                "0: 你好。\n1: 再见。", 2
            ),
            ["你好。", "再见。"],
        )
        self.assertEqual(
            translate.LocalModelTranslator._parse_numbered(
                "1. 你好。\n2. 再见。", 2
            ),
            ["你好。", "再见。"],
        )

    def test_local_requires_model_name(self) -> None:
        with self.assertRaises(translate.TranslationError):
            translate.LocalModelTranslator(model="")

    def test_factory_returns_local_with_model_scoped_provider(self) -> None:
        t = translate.create_translator(
            provider="local",
            local_url="http://127.0.0.1:1234/v1",
            local_model="qwen4-35b-a3b",
            cache_path=None,
        )
        self.assertIsInstance(t, translate.LocalModelTranslator)
        self.assertEqual(t.provider, "local:qwen4-35b-a3b")

    def test_identity_guard(self) -> None:
        self.assertTrue(
            translate._is_identity(
                "Are we down there?", "Are we down there?"
            )
        )
        self.assertFalse(translate._is_identity("NASA", "NASA"))


if __name__ == "__main__":
    unittest.main()
