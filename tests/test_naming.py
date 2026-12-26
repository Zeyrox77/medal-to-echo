from __future__ import annotations

import datetime as dt
import re
import unittest
from pathlib import Path

from medal_converter.models import ClipPlan, ClipRecord
from medal_converter.naming import (
    LOOKALIKE_COLON,
    build_stem,
    clean_clip_name,
    deduplicate_stems,
    is_default_medal_title,
    resolve_game_name,
    strip_accidental_video_ext,
    strip_emojis,
)


def _date_at(stem: str) -> int | None:
    """Exact Python equivalent of Echo's library.rs date_at()."""
    m = re.search(r" \d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2}", stem)
    return m.start() if m else None


class TestNaming(unittest.TestCase):
    def test_clean_clip_name_matches_echo_rules(self) -> None:
        self.assertEqual(clean_clip_name('"Plant bomb"'), "\u201CPlant bomb\u201D")
        self.assertEqual(clean_clip_name('He said "go" and "stop"'), "He said \u201Cgo\u201D and \u201Cstop\u201D")
        self.assertEqual(clean_clip_name("a/b:c?d"), f"ab{LOOKALIKE_COLON}cd")
        self.assertEqual(clean_clip_name(" ..hidden. "), "hidden")
        self.assertEqual(clean_clip_name("CS2 ace."), "CS2 ace")
        self.assertEqual(clean_clip_name("..."), "")

    def test_strip_emojis(self) -> None:
        self.assertEqual(strip_emojis("♠️Ace"), "Ace")
        self.assertEqual(strip_emojis("👊3K"), "3K")
        self.assertEqual(strip_emojis("🔥4K"), "4K")
        self.assertEqual(strip_emojis("🗡️Knife Kill"), "Knife Kill")
        self.assertEqual(strip_emojis("⚔️Kill 💰Thrifty"), "Kill Thrifty")
        self.assertEqual(strip_emojis("✌️2K, Clutch"), "2K, Clutch")
        self.assertEqual(strip_emojis("Knife Kill, ✌️2K"), "Knife Kill, 2K")

    def test_strip_accidental_ext(self) -> None:
        self.assertEqual(strip_accidental_video_ext("Fast doublekill.mp4"), "Fast doublekill")
        self.assertEqual(strip_accidental_video_ext("Normal title"), "Normal title")

    def test_default_medal_title_detection(self) -> None:
        self.assertTrue(is_default_medal_title(""))
        self.assertTrue(is_default_medal_title("Untitled"))
        self.assertTrue(is_default_medal_title("Untitled - Copy"))
        self.assertTrue(is_default_medal_title("Valorant 19.10.2025 14:57:46"))
        self.assertTrue(is_default_medal_title("Minecraft 1.3.2026 00:21:30"))
        self.assertFalse(is_default_medal_title("♠️Ace"))
        self.assertFalse(is_default_medal_title("Fast doublekill.mp4"))
        self.assertFalse(is_default_medal_title("You're Fired!"))

    def test_build_stem_date_format_and_edit_badge(self) -> None:
        ts = int(dt.datetime(2026, 12, 24, 1, 12, 42).timestamp())
        rec = ClipRecord(
            content_id="1",
            source_path=Path("C:/Medal/Clips/Valorant/MedalTVValorant20261224011242957.mp4"),
            rel_folder="Clips/Valorant",
            game="Valorant",
            raw_title="♠️Ace",
            created_at=ts,
            mtime=float(ts),
            size_bytes=1000,
            duration=30.0,
        )
        stem_emoji = build_stem(rec, keep_emojis=True, append_date=True)
        self.assertEqual(stem_emoji, "♠️Ace 2026-12-24 01-12-42")
        self.assertIsNotNone(_date_at(stem_emoji))

        stem_clean = build_stem(rec, keep_emojis=False, append_date=True)
        self.assertEqual(stem_clean, "Ace 2026-12-24 01-12-42")
        self.assertIsNotNone(_date_at(stem_clean))

        rec_edit = ClipRecord(
            content_id="2",
            source_path=Path("C:/Medal/Edits/MedalTVValorant20260418174055835-tr-edit.mp4"),
            rel_folder="Edits",
            game="Valorant",
            raw_title="Valorant 18.4.2026 17:40:57",
            created_at=ts,
            mtime=float(ts),
            size_bytes=1000,
            duration=12.0,
            is_edit=True,
        )
        edit_stem = build_stem(rec_edit, keep_emojis=True, append_date=True)
        self.assertTrue(edit_stem.endswith(" (edit)"))
        self.assertIn("2026-12-24 01-12-42", edit_stem)

    def test_resolve_game_name(self) -> None:
        root = Path("C:/Medal")
        cat_map = {"val_id": "Valorant"}
        self.assertEqual(
            resolve_game_name(root / "Clips/Valorant/x.mp4", root, "val_id", cat_map, ""),
            ("Valorant", False),
        )
        self.assertEqual(
            resolve_game_name(root / "Edits/MedalTVValorant20260418174055835-tr-edit.mp4", root, "val_id", cat_map, ""),
            ("Valorant", True),
        )
        self.assertEqual(
            resolve_game_name(root / "Edits/MedalTVCSGO20260407224157110-tr-edit.mp4", root, None, {}, ""),
            ("CSGO", True),
        )
        self.assertEqual(
            resolve_game_name(root / "Imported/MedalTVValorant20251011182718.mp4", root, "val_id", cat_map, "Fast doublekill.mp4"),
            ("Valorant", False),
        )

    def test_deduplicate_stems_case_insensitive(self) -> None:
        def mk_plan(cid: str, folder: str, stem: str, ts: int) -> ClipPlan:
            rec = ClipRecord(
                content_id=cid,
                source_path=Path(f"C:/src/{cid}.mp4"),
                rel_folder="",
                game=folder,
                raw_title=stem,
                created_at=ts,
                mtime=float(ts),
                size_bytes=1,
                duration=1.0,
            )
            return ClipPlan(
                clip=rec,
                target_folder=folder,
                target_stem=stem,
                target_path=Path(f"C:/out/{folder}/{stem}.mp4"),
                action="hardlink",
                needs_remux=False,
                track_summary="",
            )

        plans = [
            mk_plan("a", "Valorant", "Ace", 100),
            mk_plan("b", "Valorant", "ace", 101),
            mk_plan("c", "Minecraft", "Ace", 102),
        ]
        deduplicate_stems(plans)
        lowers = [p.target_stem.lower() for p in plans]
        self.assertEqual(len(lowers), len(set(lowers)))
        self.assertEqual(plans[0].target_stem, "Ace")
        self.assertEqual(plans[1].target_stem, "ace (2)")
        self.assertEqual(plans[2].target_stem, "Ace (3)")

    def test_build_stem_no_double_date_and_echo_verbatim(self) -> None:
        ts = int(dt.datetime(2026, 12, 25, 22, 15, 0).timestamp())
        medal_rec = ClipRecord(
            content_id="m1",
            source_path=Path("C:/Medal/Clips/Valorant/MedalTVValorant20261225221500123.mp4"),
            rel_folder="Clips/Valorant",
            game="Valorant",
            raw_title="Ace 2026-12-25 22-15-00",
            created_at=ts,
            mtime=float(ts),
            size_bytes=1000,
            duration=20.0,
        )
        self.assertEqual(
            build_stem(medal_rec, keep_emojis=True, append_date=True),
            "Ace 2026-12-25 22-15-00",
        )

        echo_rec = ClipRecord(
            content_id="e1",
            source_path=Path("C:/Echo/Valorant/♠️Ace 2026-12-05 22-23-58 (edit).mp4"),
            rel_folder="Valorant",
            game="Valorant",
            raw_title="♠️Ace 2026-12-05 22-23-58 (edit)",
            created_at=ts,
            mtime=float(ts),
            size_bytes=1000,
            duration=15.0,
            is_edit=True,
            source_kind="echo",
        )
        self.assertEqual(
            build_stem(echo_rec, keep_emojis=False, append_date=True),
            "♠️Ace 2026-12-05 22-23-58 (edit)",
        )

    def test_deduplicate_stems_respects_reserved_and_synced(self) -> None:
        def mk_plan(cid: str, folder: str, stem: str, ts: int, synced: bool = False) -> ClipPlan:
            rec = ClipRecord(
                content_id=cid,
                source_path=Path(f"C:/src/{cid}.mp4"),
                rel_folder="",
                game=folder,
                raw_title=stem,
                created_at=ts,
                mtime=float(ts),
                size_bytes=1,
                duration=1.0,
            )
            return ClipPlan(
                clip=rec,
                target_folder=folder,
                target_stem=stem,
                target_path=Path(f"C:/out/{folder}/{stem}.mp4"),
                action="skip_synced" if synced else "hardlink",
                needs_remux=False,
                track_summary="",
                already_synced=synced,
            )

        plans = [
            mk_plan("new1", "Valorant", "MyClip", 100),
            mk_plan("old1", "Valorant", "SyncedClip", 500, synced=True),
            mk_plan("new2", "Valorant", "SyncedClip", 200),
        ]
        deduplicate_stems(plans, reserved_stems={"myclip"})
        self.assertEqual(plans[0].target_stem, "MyClip (2)")
        self.assertEqual(plans[1].target_stem, "SyncedClip")
        self.assertEqual(plans[2].target_stem, "SyncedClip (2)")


if __name__ == "__main__":
    unittest.main()
