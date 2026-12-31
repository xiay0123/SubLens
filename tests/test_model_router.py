"""语言自动检测与本地模型自动路由。"""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens import model_router, pipeline, srt


class TestLanguageDetection(unittest.TestCase):
    def test_detects_english_japanese_chinese(self):
        self.assertEqual(
            model_router.detect_language_from_text(
                "I can't believe it's been over a year. Let's get some food."
            ),
            "en",
        )
        self.assertEqual(
            model_router.detect_language_from_text(
                "これは日本語の字幕です。ちょっと待ってください。"
            ),
            "ja",
        )
        self.assertEqual(
            model_router.detect_language_from_text("这是中文字幕，不需要翻译。"), "zh"
        )
        self.assertIsNone(model_router.detect_language_from_text("12345 … !!!"))

    def test_resolve_source_language_prefers_explicit_then_text(self):
        self.assertEqual(
            model_router.resolve_source_language("en-US", ["こんにちは"]), "en"
        )
        self.assertEqual(
            model_router.resolve_source_language(
                "auto", ["Hello there, how are you doing today?"]
            ),
            "en",
        )
        self.assertEqual(
            model_router.resolve_source_language(None, ["こんにちは 元気ですか"]),
            "ja",
        )


class TestModelRouting(unittest.TestCase):
    def _profile(self, key, alias, label, tmp):
        path = Path(tmp) / f"{key}.gguf"
        path.write_bytes(b"x")
        return model_router.ModelProfile(
            key=key, label=label, alias=alias, path=path
        )

    def test_english_routes_qwen_and_japanese_routes_hymt3(self):
        with tempfile.TemporaryDirectory() as tmp:
            qwen = self._profile("qwen3.8-27b", "qwen3.8-27b", "Qwen", tmp)
            hy = self._profile("hy-mt3-30b-a3b", "hy-mt3-30b-a3b", "Hy", tmp)

            def fake_profile(key):
                return qwen if key == "qwen3.8-27b" else hy

            with mock.patch.object(model_router, "_profile_for", side_effect=fake_profile):
                self.assertEqual(model_router.route_for_language("en").key, "qwen3.8-27b")
                self.assertEqual(model_router.route_for_language("en-US").key, "qwen3.8-27b")
                self.assertEqual(model_router.route_for_language("ja").key, "hy-mt3-30b-a3b")
                self.assertEqual(model_router.route_for_language("fr").key, "hy-mt3-30b-a3b")
                self.assertEqual(model_router.route_for_language(None).key, "hy-mt3-30b-a3b")

    def test_ensure_model_reuses_current_model(self):
        profile = SimpleNamespace(alias="qwen3.8-27b")
        with mock.patch.object(model_router, "_model_ids", return_value=[profile.alias]):
            with mock.patch.object(model_router, "_start_model") as start:
                self.assertFalse(model_router.ensure_model(profile))
                start.assert_not_called()

    def test_ensure_model_switches_from_other_model(self):
        profile = SimpleNamespace(alias="qwen3.8-27b")
        with mock.patch.object(
            model_router, "_model_ids", side_effect=[["hy-mt3-30b-a3b"], [], []]
        ), mock.patch.object(model_router, "_health_ok", return_value=True), mock.patch.object(
            model_router, "_stop_current_model"
        ) as stop, mock.patch.object(model_router, "_start_model") as start:
            # _model_ids 被调用三次：检查当前模型；_stop_current_model 查看端口；
            # 切换后的再次确认在 _start_model 的等待循环内。
            self.assertTrue(model_router.ensure_model(profile))
            stop.assert_called_once()
            start.assert_called_once_with(profile)


class _FakeTranslator:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.failed = 0
        self.cache_hits = 0

    def translate_lines(self, lines, progress=None):
        if progress:
            progress(len(lines))
        return ["中文" for _ in lines]


class TestAutoProviderIntegration(unittest.TestCase):
    def test_translate_cues_routes_auto_to_resolved_local_model(self):
        cues = [srt.Cue(0, 1, ["Hello there, how are you doing today?"])]
        route = SimpleNamespace(
            profile=SimpleNamespace(alias="qwen3.8-27b", label="Qwen3.8-27B"),
            changed=True,
        )
        captured = {}

        def fake_create(**kwargs):
            captured.update(kwargs)
            return _FakeTranslator()

        with mock.patch.object(
            model_router, "prepare_route", return_value=("en", route)
        ) as prepare, mock.patch.object(
            pipeline.translate, "create_translator", side_effect=fake_create
        ), redirect_stdout(io.StringIO()) as out:
            translated, stats = pipeline.translate_cues(
                cues,
                source_lang=None,
                target_lang="zh-CN",
                provider="local-auto",
                workers=4,
                cache_path=None,
            )
        self.assertEqual(captured["provider"], "local")
        self.assertEqual(captured["local_model"], "qwen3.8-27b")
        self.assertEqual(captured["source_lang"], "en")
        self.assertEqual(captured["workers"], 4)
        self.assertEqual(translated[0].text, "中文")
        self.assertIn("自动模型路由", out.getvalue())
        self.assertIn("Qwen3.8-27B", out.getvalue())
        prepare.assert_called_once()

    def test_translate_cues_routes_japanese_to_hymt3(self):
        cues = [srt.Cue(0, 1, ["これは日本語の字幕です。ちょっと待ってください。"])]
        route = SimpleNamespace(
            profile=SimpleNamespace(alias="hy-mt3-30b-a3b", label="Hy-MT3-30B-A3B"),
            changed=False,
        )
        captured = {}

        def fake_create(**kwargs):
            captured.update(kwargs)
            return _FakeTranslator()

        with mock.patch.object(
            model_router, "prepare_route", return_value=("ja", route)
        ), mock.patch.object(
            pipeline.translate, "create_translator", side_effect=fake_create
        ), redirect_stdout(io.StringIO()):
            pipeline.translate_cues(
                cues,
                source_lang=None,
                provider="local-auto",
                workers=4,
                cache_path=None,
            )
        self.assertEqual(captured["provider"], "local")
        self.assertEqual(captured["local_model"], "hy-mt3-30b-a3b")
        self.assertEqual(captured["source_lang"], "ja")


if __name__ == "__main__":
    unittest.main()
