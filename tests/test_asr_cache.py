"""Whisper 识别缓存：键隔离、损坏回退与读取写出。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sublens import asr_cache


class TestAsrCache(unittest.TestCase):
    def _video(self, root: str) -> Path:
        path = Path(root) / "episode.mkv"
        path.write_bytes(b"fake-video")
        return path

    def test_key_is_stable_and_invalidated_by_any_asr_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            video = self._video(tmp)
            kwargs = dict(
                model="large-v3",
                language="ja",
                initial_prompt="作品术语",
                audio_index=1,
                device="cuda",
                compute_type="float16",
                algorithm_version="v1",
            )
            key = asr_cache.make_key(video, **kwargs)
            self.assertEqual(key, asr_cache.make_key(video, **kwargs))
            for field, value in (
                ("model", "large-v3-turbo"),
                ("language", "en"),
                ("initial_prompt", "其他术语"),
                ("audio_index", 2),
                ("algorithm_version", "v2"),
            ):
                changed = dict(kwargs)
                changed[field] = value
                self.assertNotEqual(key, asr_cache.make_key(video, **changed), field)
            stat = video.stat()
            os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            self.assertNotEqual(key, asr_cache.make_key(video, **kwargs))

    def test_roundtrip_and_corruption_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            key = "a" * 40
            path = asr_cache.cache_path(key, Path(tmp))
            segments = [(0.2, 1.1, "こんにちは"), (1.2, 2.0, "テスト")]
            asr_cache.save(path, key, segments, {"model": "large-v3"})
            self.assertTrue(path.is_file())
            self.assertEqual(asr_cache.load(path, key), segments)
            self.assertIsNone(asr_cache.load(path, "wrong-key"))
            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(asr_cache.load(path, key))

    def test_old_schema_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            path.write_text(
                '{"schema": 0, "key": "k", "segments": [[0, 1, "x"]]}',
                encoding="utf-8",
            )
            self.assertIsNone(asr_cache.load(path, "k"))


if __name__ == "__main__":
    unittest.main()
