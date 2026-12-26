from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from medal_converter.converter import scan_and_plan
from medal_converter.medal_db import load_medal_clips
from medal_converter.models import ConvertOptions
from medal_converter.paths import default_output_dir, infer_medal_dir_from_db


def _create_synthetic_medal_db(db_path: Path, rows: list[tuple[str, str, int, str, dict]]) -> None:
    """Create a realistic Medal SQLite DB using SQLite JSONB blobs when supported."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE contents (
              created_at INTEGER NOT NULL,
              category_id TEXT,
              video_path TEXT,
              image_path TEXT,
              thumbnail_path TEXT,
              metadata BLOB NOT NULL,
              remote_content_id TEXT UNIQUE,
              local_content_id TEXT UNIQUE NOT NULL,
              parent_id TEXT
            )
            """
        )
        # Use jsonb(?) when SQLite >= 3.45, otherwise fall back to plain JSON string
        try:
            conn.execute("SELECT jsonb('{}')").fetchone()
            expr = "jsonb(?)"
        except sqlite3.OperationalError:
            expr = "?"

        for lid, vp, ts, cat_id, meta in rows:
            conn.execute(
                f"INSERT INTO contents (created_at, category_id, video_path, metadata, local_content_id) "
                f"VALUES (?, ?, ?, {expr}, ?)",
                (ts, cat_id, vp, json.dumps(meta), lid),
            )
        conn.commit()
    finally:
        conn.close()


class TestMedalDbSelfContained(unittest.TestCase):
    def test_jsonb_db_parsing_categories_bookmarks_and_unindexed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "Medal"
            val_dir = medal_dir / "Clips" / "Valorant"
            cs_dir = medal_dir / "Clips" / "CS2"
            edits_dir = medal_dir / "Edits"
            imp_dir = medal_dir / "Imported"
            db_dir = medal_dir / "Databases"
            for d in (val_dir, cs_dir, edits_dir, imp_dir, db_dir):
                d.mkdir(parents=True)

            c_val = val_dir / "MedalTVValorant20261224011242957.mp4"
            c_cs = cs_dir / "MedalTVCS220261220150000123.mp4"
            c_edit = edits_dir / "MedalTVValorant20261224020000111-tr-edit.mp4"
            c_imp = imp_dir / "MedalTVValorant20261210100000999.mp4"
            c_unindexed = val_dir / "MedalTVValorant20261225090000000.mp4"
            for p in (c_val, c_cs, c_edit, c_imp, c_unindexed):
                p.write_bytes(b"fake-mp4-data")

            db_path = db_dir / "medal-testuser.db"
            _create_synthetic_medal_db(
                db_path,
                [
                    (
                        "id-val-1",
                        str(c_val),
                        1798071162,
                        "cat_val",
                        {
                            "title": "♠️Ace",
                            "clipDuration": 45.2,
                            "isFavorited": True,
                            "tags": ["ranked"],
                            "collections": [{"name": "Best Plays"}],
                            "bookmarks": [
                                {"time": 5.1, "name": "Kill"},
                                {"time": 12.5, "name": "Ace"},
                                {"time": 20.0, "name": "Death"},
                                {"time": 25.0, "name": "Clutch"},
                                {"time": 30.0, "name": "Bookmark"},
                            ],
                            "audioStreams": [
                                {"index": 1, "title": "All Audio"},
                                {"index": 2, "title": "VALORANT-Win64-Shipping"},
                                {"index": 3, "title": "Discord.exe"},
                                {"index": 4, "title": "Microphone"},
                            ],
                            "recorder": {"processName": "VALORANT-Win64-Shipping"},
                        },
                    ),
                    (
                        "id-cs-1",
                        str(c_cs),
                        1798000000,
                        "cat_cs",
                        {
                            "title": "👊3K",
                            "clipDuration": 22.0,
                            "bookmarks": [
                                {"time": 2.0, "name": "Headshot"},
                                {"time": 8.0, "name": "Steam Achievement", "data": {"achievementName": "Clutch Master"}},
                            ],
                            "audioStreams": [
                                {"index": 1, "title": "All Audio"},
                                {"index": 2, "title": "Game"},
                                {"index": 3, "title": "Mic"},
                            ],
                        },
                    ),
                    (
                        "id-edit-1",
                        str(c_edit),
                        1798080000,
                        "cat_val",
                        {"title": "Valorant 24.12.2026 02:00:00", "clipDuration": 11.5},
                    ),
                    (
                        "id-imp-1",
                        str(c_imp),
                        1797000000,
                        "cat_val",
                        {"title": "Fast doublekill.mp4", "clipDuration": 30.0},
                    ),
                    (
                        "id-missing-1",
                        str(val_dir / "deleted_clip.mp4"),
                        1796000000,
                        "cat_val",
                        {"title": "Gone"},
                    ),
                ],
            )

            # Infer Medal directory directly from DB
            self.assertEqual(infer_medal_dir_from_db(db_path), medal_dir)

            records, stats = load_medal_clips(medal_dir, db_path, include_unindexed=True)
            self.assertEqual(stats["db_rows"], 5)
            self.assertEqual(stats["db_existing"], 4)
            self.assertEqual(stats["db_missing"], 1)
            self.assertEqual(stats["unindexed"], 1)
            self.assertEqual(stats["db_errors"], 0)
            self.assertEqual(len(records), 5)

            by_id = {r.content_id: r for r in records}
            self.assertEqual(by_id["id-val-1"].raw_title, "♠️Ace")
            self.assertTrue(by_id["id-val-1"].is_favorited)
            self.assertEqual(by_id["id-val-1"].collections, ["Best Plays"])
            self.assertEqual(by_id["id-val-1"].tags, ["ranked"])
            self.assertEqual(len(by_id["id-val-1"].bookmarks), 5)
            self.assertEqual(by_id["id-edit-1"].game, "Valorant")
            self.assertTrue(by_id["id-edit-1"].is_edit)
            self.assertEqual(by_id["id-imp-1"].game, "Valorant")
            self.assertFalse(by_id["id-imp-1"].is_edit)

            # Full read-only scan_and_plan must not create output_dir
            dummy_out = root / "Echo_Clips"
            opts = ConvertOptions(
                medal_dir=medal_dir,
                medal_db=db_path,
                output_dir=dummy_out,
                ffmpeg_path=Path("ffmpeg"),
                ffprobe_path=Path("ffprobe"),
                mode="safe",
            )
            with patch.dict("os.environ", {"APPDATA": str(root / "AppData")}):
                plans, summary = scan_and_plan(opts, do_probe=False)
            self.assertFalse(dummy_out.exists())
            self.assertEqual(summary["total"], 5)
            self.assertEqual(summary["games"], ["CS2", "Valorant"])
            self.assertEqual(summary["remux"], 1)
            stems = [p.target_stem for p in plans]
            self.assertEqual(len(stems), len({s.lower() for s in stems}))

    def test_legacy_clips_json_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "Medal"
            clips_dir = medal_dir / "Clips" / "Rocket League"
            clips_dir.mkdir(parents=True)
            vid = clips_dir / "goal.mp4"
            vid.write_bytes(b"fake")

            fake_appdata = root / "AppData"
            store_dir = fake_appdata / "Medal" / "store"
            store_dir.mkdir(parents=True)
            (store_dir / "clips.json").write_text(
                json.dumps(
                    {
                        "legacy-1": {
                            "uuid": "legacy-uuid-1",
                            "FilePath": str(vid),
                            "TimeCreated": 1798000000,
                            "GameCategory": "cat_rl",
                            "Content": {
                                "contentTitle": "Zero Second Goal",
                                "videoLengthSeconds": 18,
                                "category": {"categoryId": "cat_rl", "categoryName": "Rocket League"},
                                "bookmarks": [{"time": 10.5, "name": "Goal"}],
                            },
                        },
                        "non_dict_entry": 42,
                    }
                ),
                encoding="utf-8",
            )

            with patch.dict("os.environ", {"APPDATA": str(fake_appdata)}):
                records, stats = load_medal_clips(medal_dir, medal_db=None, include_unindexed=False)

            self.assertEqual(stats["db_existing"], 1)
            self.assertEqual(stats["db_errors"], 0)
            self.assertEqual(records[0].content_id, "legacy-uuid-1")
            self.assertEqual(records[0].raw_title, "Zero Second Goal")
            self.assertEqual(records[0].game, "Rocket League")
            self.assertEqual(records[0].bookmarks[0].name, "Goal")

    def test_default_output_dir_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m = Path(tmp) / "MedalClips"
            out = default_output_dir(m)
            self.assertEqual(out.name, "Echo_Clips")
            self.assertNotEqual(out, m)


if __name__ == "__main__":
    unittest.main()
