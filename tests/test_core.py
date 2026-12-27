"""离线单元测试：SRT 解析/排版、选轨、翻译过滤。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens import media, srt, translate


class TestSrt(unittest.TestCase):
    def test_parse_and_write_roundtrip(self) -> None:
        text = (
            "\ufeff1\r\n00:00:01,000 --> 00:00:03,500\r\n<i>Hello,</i>\r\nworld.\r\n\r\n"
            "2\r\n00:00:04,000 --> 00:00:06,000\r\n- Hi.\r\n- Bye.\r\n"
        )
        cues = srt.parse_srt(text)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start, 1.0)
        self.assertEqual(cues[0].end, 3.5)
        self.assertEqual(cues[0].lines, ["<i>Hello,</i>", "world."])
        self.assertEqual(cues[1].text, "- Hi.\n- Bye.")

    def test_format_timestamp(self) -> None:
        self.assertEqual(srt.format_timestamp(0), "00:00:00,000")
        self.assertEqual(srt.format_timestamp(3661.234), "01:01:01,234")

    def test_normalize_chinese(self) -> None:
        self.assertEqual(srt.normalize_chinese("我 们 20 分钟 后到。"), "我们20分钟后到。")
        self.assertEqual(srt.normalize_chinese("-你好"), "- 你好")
        self.assertEqual(srt.normalize_chinese("B-7、走"), "B-7，走")
        self.assertEqual(srt.normalize_chinese("等等......"), "等等……")

    def test_wrap_chinese(self) -> None:
        lines = srt.wrap_text(
            "这是一个很长的句子，应该分成两行，因为它超出了字幕行的最大字符限制。",
            max_chars=22,
            max_lines=2,
        )
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(len(line) <= 22 for line in lines))
        self.assertEqual("".join(lines), "这是一个很长的句子，应该分成两行，因为它超出了字幕行的最大字符限制。")

    def test_layout_dual_dialogue(self) -> None:
        lines = srt.layout_cue(["- 你要去哪里？", "- 我不知道。"])
        self.assertEqual(lines, ["- 你要去哪里？", "- 我不知道。"])

    def test_merge_asr_segments(self) -> None:
        cues = srt.merge_asr_segments(
            [(0.0, 1.0, "Hello"), (1.2, 2.0, "world."), (5.0, 6.0, "Next line.")]
        )
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].text, "Hello world.")
        self.assertEqual(cues[1].text, "Next line.")


class TestMedia(unittest.TestCase):
    def _stream(self, index: int, kind: str, codec: str, lang: str, **kwargs) -> media.StreamInfo:
        return media.StreamInfo(index=index, kind=kind, codec=codec, language=lang, **kwargs)

    def test_norm_lang(self) -> None:
        self.assertEqual(media.norm_lang("eng"), "en")
        self.assertEqual(media.norm_lang("zho"), "zh")
        self.assertEqual(media.norm_lang("zh-Hant"), "zh-TW")
        self.assertIsNone(media.norm_lang("und"))

    def test_select_subtitle_prefers_english_text(self) -> None:
        info = media.MediaInfo(
            path=Path("x.mkv"),
            format="matroska",
            duration=60,
            size=1,
            streams=[
                self._stream(0, "subtitle", "hdmv_pgs_subtitle", "eng"),
                self._stream(1, "subtitle", "srt", "dan"),
                self._stream(2, "subtitle", "srt", "eng", forced=True),
                self._stream(3, "subtitle", "srt", "eng"),
            ],
        )
        chosen = media.select_subtitle(info, "en")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.index, 3)

    def test_select_audio_prefers_language(self) -> None:
        info = media.MediaInfo(
            path=Path("x.mkv"),
            format="matroska",
            duration=60,
            size=1,
            streams=[
                self._stream(0, "audio", "aac", "jpn", channels=2),
                self._stream(1, "audio", "aac", "eng", channels=6, default=True),
            ],
        )
        self.assertEqual(media.select_audio(info, "en").index, 1)


class TestTranslate(unittest.TestCase):
    def test_should_translate(self) -> None:
        self.assertTrue(translate._should_translate("Hello world", "zh-CN"))
        self.assertFalse(translate._should_translate("你好世界", "zh-CN"))
        self.assertFalse(translate._should_translate("♪♪♪", "zh-CN"))
        self.assertFalse(translate._should_translate("   ", "zh-CN"))

    def test_clean(self) -> None:
        self.assertEqual(translate._clean(" 你好\n@@@\n世界 "), "你好世界")


if __name__ == "__main__":
    unittest.main()
