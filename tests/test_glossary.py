"""作品术语表与系列名推断的离线测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens import glossary


class TestGlossary(unittest.TestCase):
    def test_series_title_from_season_folder_and_movie_file(self) -> None:
        self.assertEqual(
            glossary.series_title_for_video(
                Path(r"E:\Anime\驱魔少年 (2006)\Season 1\驱魔少年 - S01E11 - 第 11 集.mkv")
            ),
            "驱魔少年",
        )
        self.assertEqual(
            glossary.series_title_for_video(Path(r"E:\movies\Some Movie (2020).mkv")),
            "Some Movie",
        )

    def test_terms_are_added_to_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "glossary.json"
            path.write_text(
                json.dumps(
                    {
                        "驱魔少年": {
                            "work": "D.Gray-man",
                            "whisper_prompt": "エクソシスト",
                            "terms": {"イノセンス": "圣洁", "エクソシスト": "驱魔师"},
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"SUBLENS_GLOSSARY": str(path)}):
                info = glossary.get_video_glossary(
                    Path(r"E:\Anime\驱魔少年 (2006)\Season 1\E11.mkv")
                )
        self.assertEqual(info["title"], "驱魔少年")
        self.assertIn("イノセンス→圣洁", info["context"])
        self.assertIn("エクソシスト→驱魔师", info["context"])
        self.assertEqual(info["whisper_prompt"], "エクソシスト")

    def test_missing_title_has_generic_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "glossary.json"
            path.write_text("{}", encoding="utf-8")
            with mock.patch.dict(os.environ, {"SUBLENS_GLOSSARY": str(path)}):
                info = glossary.get_video_glossary(Path(r"E:\Anime\Unknown\E01.mkv"))
        self.assertEqual(info["whisper_prompt"], "")
        self.assertIn("简体中文译名", info["context"])
