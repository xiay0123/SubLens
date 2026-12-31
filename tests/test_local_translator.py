"""本地 OpenAI 兼容翻译后端的离线单测（不请求真实模型）。"""

from __future__ import annotations

import sys
import unittest
from unittest import mock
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

    def test_accepts_raw_newlines_inside_json_strings(self) -> None:
        parsed = translate.LocalModelTranslator._parse_json_array(
            '["我杀些废物，\\n这满世界都是废物。"]', 1
        )
        self.assertEqual(parsed, ["我杀些废物，\n这满世界都是废物。"])
        parsed = translate.LocalModelTranslator._parse_json_array(
            '["我杀些废物，\n这满世界都是废物。"]', 1
        )
        self.assertEqual(parsed, ["我杀些废物，\n这满世界都是废物。"])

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

    def test_context_separates_translation_cache(self) -> None:
        plain = translate.LocalModelTranslator(model="m")
        contextual = translate.LocalModelTranslator(model="m", context="作品：《测试》")
        self.assertEqual(plain.provider, "local:m")
        self.assertTrue(contextual.provider.startswith("local:m:ctx-"))
        self.assertNotEqual(plain.provider, contextual.provider)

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


class TestDeepSeekGatewayTranslator(unittest.TestCase):
    def test_factory_uses_dsh_gateway_and_disables_reasoning(self) -> None:
        with mock.patch.dict(
            "os.environ",
            {
                "SUBLENS_DEEPSEEK_URL": "http://127.0.0.1:3425/v1",
                "SUBLENS_DEEPSEEK_MODEL": "opencode-go/deepseek-v4.1-flash",
            },
            clear=False,
        ):
            t = translate.create_translator(provider="deepseek", cache_path=None)
        self.assertIsInstance(t, translate.DeepSeekGatewayTranslator)
        self.assertEqual(t.base_url, "http://127.0.0.1:3425/v1")
        self.assertEqual(t.model, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(t.reasoning_effort, "none")
        self.assertEqual(t.provider, "deepseek:opencode-go/deepseek-v4.1-flash")
        self.assertEqual(t.workers, 1)

    def test_chat_once_sends_reasoning_effort_none(self) -> None:
        class Response:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"choices": [{"message": {"content": '["你好。"]'}}]}

        class Session:
            def __init__(self):
                self.payloads = []

            def post(self, url, json=None, timeout=None):
                self.payloads.append(json)
                return Response()

        t = translate.LocalModelTranslator(
            base_url="http://127.0.0.1:3425/v1",
            model="opencode-go/deepseek-v4.1-flash",
            reasoning_effort="none",
        )
        session = Session()
        t._local.session = session
        self.assertEqual(t._chat_once(["Hello there."]), '["你好。"]')
        self.assertEqual(session.payloads[0]["reasoning_effort"], "none")


if __name__ == "__main__":
    unittest.main()
