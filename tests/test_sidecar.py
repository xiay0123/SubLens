"""自动复用已有中文字幕：检测、候选排序、原地封装与翻译跳过。"""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens import media, pipeline, sidecar


CHINESE_TEXT = (
    "1\n00:00:00,000 --> 00:00:01,000\n"
    "你好世界，这是一条足够长的中文字幕测试文本。\n\n"
)
ENGLISH_TEXT = (
    "1\n00:00:00,000 --> 00:00:01,000\n"
    "Hello world, this is a sufficiently long English subtitle test.\n\n"
)
JAPANESE_TEXT = (
    "1\n00:00:00,000 --> 00:00:01,000\n"
    "こんにちは世界、これは十分に長い日本語の字幕テストです。\n\n"
)


def _stream(index, kind, codec, language=None, title=None, *, default=False, forced=False):
    return media.StreamInfo(
        index=index,
        kind=kind,
        codec=codec,
        language=language,
        title=title,
        default=default,
        forced=forced,
    )


class TestChineseDetection(unittest.TestCase):
    def test_embedded_chinese_prefers_text_and_ignores_forced_only(self):
        info = media.MediaInfo(
            path=Path("x.mkv"),
            format="matroska",
            duration=60,
            size=1,
            streams=[
                _stream(0, "video", "h264"),
                _stream(1, "subtitle", "srt", "jpn", "日本語"),
                _stream(2, "subtitle", "pgssub", "chi", "中文图形字幕"),
                _stream(3, "subtitle", "srt", "chi", "简体中文", default=True),
                _stream(4, "subtitle", "srt", "chi", "强制中文", forced=True),
            ],
        )
        found = sidecar.find_embedded_chinese_subtitle(info)
        self.assertIsNotNone(found)
        self.assertEqual(found.index, 3)

        only_forced = media.MediaInfo(
            path=Path("x.mkv"), format="matroska", duration=60, size=1,
            streams=[_stream(0, "subtitle", "srt", "chi", "强制中文", forced=True)],
        )
        self.assertIsNone(sidecar.find_embedded_chinese_subtitle(only_forced))

    def test_external_ranking_skips_other_languages_and_forced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "x.mkv").write_bytes(b"dummy")
            (root / "x.zh-CN.srt").write_text(CHINESE_TEXT, encoding="utf-8")
            (root / "x.zh.srt").write_text(CHINESE_TEXT, encoding="utf-8")
            (root / "x.zh-en.srt").write_text(CHINESE_TEXT, encoding="utf-8")
            (root / "x.chinese(繁).default.ass").write_text(
                "[Script Info]\n[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,"
                "這是足夠長的中文字幕測試文字\n",
                encoding="utf-8",
            )
            (root / "x.chinese(简英).default.ass").write_text(
                "[Script Info]\n[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,"
                "这是足够长的中文字幕测试文字\n",
                encoding="utf-8",
            )
            (root / "x.en.srt").write_text(ENGLISH_TEXT, encoding="utf-8")
            (root / "x.ja.srt").write_text(JAPANESE_TEXT, encoding="utf-8")
            (root / "x.forced.zh.srt").write_text(CHINESE_TEXT, encoding="utf-8")

            candidates = sidecar.find_external_chinese_subtitles(root / "x.mkv")
            names = [c.path.name for c in candidates]
            self.assertEqual(names[0], "x.zh-CN.srt")
            self.assertNotIn("x.en.srt", names)
            self.assertNotIn("x.ja.srt", names)
            self.assertNotIn("x.forced.zh.srt", names)
            self.assertEqual(candidates[0].title, "简体中文")
            self.assertIn("x.zh.srt", names)
            self.assertEqual(
                sidecar.external_title(False, True, False), "繁體中文"
            )
            self.assertEqual(
                sidecar.external_title(True, False, True), "简英双语"
            )

    def test_neutral_zh_sidecar_preferred_over_traditional_in_zh_cn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "x.mkv").write_bytes(b"dummy")
            (root / "x.zh.srt").write_text(CHINESE_TEXT, encoding="utf-8")
            (root / "x.chinese(繁).default.ass").write_text(
                "[Script Info]\n[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,"
                "這是足夠長的中文字幕測試文字\n",
                encoding="utf-8",
            )
            self.assertEqual(
                sidecar.best_external_chinese_subtitle(root / "x.mkv").path.name,
                "x.zh.srt",
            )
            self.assertEqual(
                sidecar.best_external_chinese_subtitle(
                    root / "x.mkv", "zh-TW"
                ).path.name,
                "x.chinese(繁).default.ass",
            )

    def test_unlabelled_sidecar_is_sniffed_by_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "plain.mkv").write_bytes(b"dummy")
            (root / "plain.srt").write_text(CHINESE_TEXT, encoding="utf-8")
            found = sidecar.best_external_chinese_subtitle(root / "plain.mkv")
            self.assertIsNotNone(found)
            self.assertEqual(found.path.name, "plain.srt")
            (root / "plain.srt").write_text(ENGLISH_TEXT, encoding="utf-8")
            self.assertIsNone(sidecar.best_external_chinese_subtitle(root / "plain.mkv"))


class TestInPlaceReuseWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.ffmpeg = media.find_ffmpeg()
        except Exception:
            cls.ffmpeg = ""

    def setUp(self):
        if not self.ffmpeg:
            self.skipTest("没有 ffmpeg，跳过真实封装测试")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_video(self, path, *, english_default=False):
        subprocess.run(
            [
                self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=64x36:r=10:d=1",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(path),
            ],
            check=True,
        )
        if english_default:
            english = self.root / "english.srt"
            english.write_text(ENGLISH_TEXT, encoding="utf-8")
            raw = path.with_name("raw.mkv")
            path.replace(raw)
            media.mux_subtitle(
                raw, english, path, info=media.probe(raw),
                language="eng", title="English",
            )
            raw.unlink()
            english.unlink()
        return path

    def test_external_chinese_is_embedded_in_place_without_extra_video(self):
        video = self._make_video(self.root / "movie.mkv", english_default=True)
        (self.root / "movie.zh.srt").write_text(CHINESE_TEXT, encoding="utf-8")
        before = media.probe(video)
        self.assertIsNone(sidecar.find_embedded_chinese_subtitle(before))
        output = io.StringIO()
        with mock.patch.object(
            pipeline, "translate_cues", side_effect=AssertionError("不应进入翻译")
        ), contextlib.redirect_stdout(output):
            code = pipeline.run(
                pipeline.RunOptions(
                    video=video,
                    reuse_existing_subs=True,
                    target_lang="zh-CN",
                )
            )
        self.assertEqual(code, 0)
        self.assertIn("已原地封装外挂中文字幕", output.getvalue())
        files = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(files, ["movie.mkv", "movie.zh.srt"])
        after = media.probe(video)
        chi = sidecar.find_embedded_chinese_subtitle(after)
        self.assertIsNotNone(chi)
        self.assertTrue(chi.default)
        english = [s for s in after.subtitle_streams if s.language == "eng"]
        self.assertTrue(english)
        self.assertFalse(english[0].default)

        second = io.StringIO()
        with mock.patch.object(
            pipeline, "translate_cues", side_effect=AssertionError("不应进入翻译")
        ), contextlib.redirect_stdout(second):
            code2 = pipeline.run(
                pipeline.RunOptions(video=video, reuse_existing_subs=True)
            )
        self.assertEqual(code2, 0)
        self.assertIn("已有内嵌中文字幕", second.getvalue())

if __name__ == "__main__":
    unittest.main()
