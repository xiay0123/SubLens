"""离线单元测试：SRT 解析/排版、选轨、翻译过滤。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens import asr, media, srt, translate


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

    def test_merge_short_fragments_repairs_word_tail(self) -> None:
        cues = [
            srt.Cue(1326.1, 1334.7, ["あなたが美しいだけあなた"]),
            srt.Cue(1334.7, 1338.4, ["が"]),
            srt.Cue(1338.4, 1348.4, ["美"]),
        ]
        merged = srt.merge_short_fragments(cues)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0].text, "あなたが美しいだけあなたが")
        self.assertEqual(merged[0].end, 1338.4)
        self.assertEqual(merged[0].index, 1)

    def test_merge_short_fragments_does_not_join_finished_sentence(self) -> None:
        cues = [srt.Cue(0.0, 2.0, ["你好。"]), srt.Cue(2.0, 2.4, ["嗯"])]
        merged = srt.merge_short_fragments(cues)
        self.assertEqual(len(merged), 2)

    def test_merge_short_fragments_respects_duration_cap(self) -> None:
        cues = [srt.Cue(0.0, 12.8, ["これは長い"]), srt.Cue(12.8, 13.5, ["です"])]
        self.assertEqual(len(srt.merge_short_fragments(cues)), 2)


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

    def test_pyav_pgssub_alias_is_bitmap_and_not_selected_as_text(self) -> None:
        info = media.MediaInfo(
            path=Path("x.mkv"),
            format="matroska",
            duration=60,
            size=1,
            streams=[
                self._stream(0, "subtitle", "pgssub", "eng"),
                self._stream(1, "subtitle", "pgssub", "zho"),
                self._stream(2, "subtitle", "dvdsub", "eng"),
            ],
        )
        self.assertTrue(info.streams[0].is_bitmap_subtitle)
        self.assertFalse(info.streams[0].is_text_subtitle)
        self.assertIsNone(media.select_subtitle(info, "en"))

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

    def test_mux_subtitle_copies_streams_and_keeps_ass_codec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "x.mkv"
            ass = root / "x.ass"
            srt = root / "x.srt"
            video.write_bytes(b"x")
            ass.write_text("[Script Info]\n", encoding="utf-8")
            srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
            info = media.MediaInfo(
                path=video, format="matroska", duration=60, size=1, streams=[]
            )
            captured = {}

            def fake_run(args, duration=None, desc=None):
                captured["args"] = [str(arg) for arg in args]

            with patch.object(media, "_run_ffmpeg", side_effect=fake_run):
                media.mux_subtitle(video, ass, root / "x.ass.mkv", info=info, title="外挂字幕")
                args = captured["args"]
                self.assertEqual(args[args.index("-c:s:0") + 1], "ass")
                self.assertIn("0:t?", args)
                self.assertEqual(args[args.index("-c") + 1], "copy")
                self.assertEqual(args[args.index("-map_metadata") + 1], "0")

                media.mux_subtitle(video, srt, root / "x.srt.mkv", info=info)
                args = captured["args"]
                self.assertEqual(args[args.index("-c:s:0") + 1], "srt")


class TestAsrWordTiming(unittest.TestCase):
    class Word:
        def __init__(self, start, end, word):
            self.start, self.end, self.word = start, end, word

    class Segment:
        def __init__(self, words):
            self.start = words[0].start
            self.end = words[-1].end
            self.text = "".join(w.word for w in words)
            self.words = words

    def test_words_are_split_at_long_vad_silence_gaps(self):
        words = [
            self.Word(0.21, 0.53, "ホ"),
            self.Word(0.53, 1.09, "ープ"),
            self.Word(18.66, 19.04, "走"),
            self.Word(19.04, 19.46, "り"),
            self.Word(20.08, 20.58, "安"),
            self.Word(20.58, 20.84, "ら"),
            self.Word(20.84, 21.88, "ぎ"),
        ]
        out = asr._segments_from_words([self.Segment(words)])
        self.assertEqual(out, [
            (0.21, 1.09, "ホープ"),
            (18.66, 21.88, "走り安らぎ"),
        ])

    def test_word_groups_respect_max_duration(self):
        words = [self.Word(i * 1.0, i * 1.0 + 0.8, f"w{i}") for i in range(12)]
        out = asr._segments_from_words([self.Segment(words)], max_gap=2.0, max_duration=4.0)
        self.assertTrue(all(end - start <= 4.0 for start, end, _ in out))
        self.assertEqual("".join(text for _, _, text in out), "".join(w.word for w in words))

    def test_sentence_punctuation_closes_a_word_group(self):
        words = [
            self.Word(0.0, 0.5, "Hello"),
            self.Word(0.6, 1.0, " world!"),
            self.Word(1.1, 1.5, " Again."),
        ]
        out = asr._segments_from_words([self.Segment(words)])
        self.assertEqual(out, [(0.0, 1.0, "Hello world!"), (1.1, 1.5, "Again.")])

    def test_hallucination_filter_uses_vad_support_and_common_phrases(self):
        class NoSpeechSegment:
            def __init__(self, start, end, text, no_speech_prob):
                self.start, self.end, self.text = start, end, text
                self.no_speech_prob = no_speech_prob

        spans = [(10.0, 20.0)]
        segs = [
            NoSpeechSegment(10.0, 12.0, "本物の台詞", 0.9),
            NoSpeechSegment(30.0, 35.0, "静かな幻聴", 0.9),
            NoSpeechSegment(30.0, 35.0, "小さな声", 0.1),
            NoSpeechSegment(31.0, 34.0, "ご視聴ありがとうございました", 0.9),
            NoSpeechSegment(15.0, 20.0, "ご視聴ありがとうございました", 0.1),
        ]
        segs[-1].avg_logprob = -0.2
        garbage = NoSpeechSegment(40.0, 41.0, "ううう", 0.05)
        garbage.avg_logprob = -2.5
        segs.append(garbage)
        kept = asr._filter_asr_segments(segs, spans)
        self.assertEqual([s.text for s in kept], ["本物の台詞", "小さな声"])

    def test_long_word_duration_is_capped(self):
        words = [self.Word(45.36, 59.76, "聴")]
        out = asr._segments_from_words([self.Segment(words)])
        self.assertEqual(out, [(45.36, 55.36, "聴")])


class TestTranslate(unittest.TestCase):
    def test_should_translate(self) -> None:
        self.assertTrue(translate._should_translate("Hello world", "zh-CN"))
        self.assertFalse(translate._should_translate("你好世界", "zh-CN"))
        self.assertFalse(translate._should_translate("♪♪♪", "zh-CN"))
        self.assertFalse(translate._should_translate("   ", "zh-CN"))
        # 日文含汉字时不能被当成“已经是中文”而跳过。
        self.assertTrue(
            translate._should_translate("お前はもう死んでいる。", "zh-CN", "auto")
        )
        self.assertTrue(
            translate._should_translate("夢ならばどれほどよかったでしょう。", "zh-CN")
        )
        self.assertTrue(translate._should_translate("東京", "zh-CN", "ja"))
        self.assertFalse(translate._should_translate("你好世界", "zh-CN", "auto"))

    def test_clean(self) -> None:
        self.assertEqual(translate._clean(" 你好\n@@@\n世界 "), "你好世界")

    def test_google_cloud_translator_accepts_web_proxy(self):
        translator = translate.create_translator(
            provider="google-cloud",
            api_key="test-key",
            proxy="http://127.0.0.1:7897",
        )
        self.assertIsInstance(translator, translate.GoogleCloudTranslator)
        self.assertEqual(translator.proxy, "http://127.0.0.1:7897")
        self.assertEqual(translator._session.proxies.get("https"), "http://127.0.0.1:7897")
        self.assertEqual(translator.api_key, "test-key")


class _FakeGoogleResponse:
    def __init__(self, status_code, headers=None, payload=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, response):
        self.response = response
        self.allow_redirects = []

    def post(self, url, data=None, timeout=None, allow_redirects=True):
        self.allow_redirects.append(allow_redirects)
        return self.response


class TestGooglePreflight(unittest.TestCase):
    def _preflight(self, session):
        translator = translate.GoogleWebTranslator(source_lang="en")
        with patch.object(translator, "_session", return_value=session):
            translator.preflight()

    def test_429_reports_google_limit_not_network_outage(self):
        session = _FakeSession(_FakeGoogleResponse(429))
        with self.assertRaises(translate.TranslationError) as ctx:
            self._preflight(session)
        message = str(ctx.exception)
        self.assertIn("限流", message)
        self.assertIn("Sorry", message)
        self.assertNotIn("无法连接谷歌翻译", message)
        self.assertEqual(session.allow_redirects, [False])

    def test_sorry_redirect_is_recognized_before_it_can_fail_on_www_google(self):
        session = _FakeSession(
            _FakeGoogleResponse(
                302,
                headers={"Location": "https://www.google.com/sorry/index?continue=x"},
            )
        )
        with self.assertRaises(translate.TranslationError) as ctx:
            self._preflight(session)
        self.assertIn("人机验证", str(ctx.exception))

    def test_successful_preflight_accepts_translate_payload(self):
        session = _FakeSession(
            _FakeGoogleResponse(200, payload=[["你好", "hello", None, None, 10]])
        )
        self._preflight(session)
        self.assertEqual(session.allow_redirects, [False])


if __name__ == "__main__":
    unittest.main()
