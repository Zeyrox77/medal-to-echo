from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from medal_converter.audio import classify_stream, plan_audio_tracks, probe_streams, remux_to_echo_7tracks
from medal_converter.jsonb import decode_sqlite_jsonb
from medal_converter.medal_db import load_medal_clips
from medal_converter.models import AudioStreamInfo
from medal_converter.paths import find_echo_tools, subprocess_kwargs


class TestUniversalCompatibility(unittest.TestCase):
    def test_pure_python_jsonb_matches_sqlite_json(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            try:
                conn.execute("SELECT jsonb('{}')").fetchone()
            except sqlite3.OperationalError:
                self.skipTest("SQLite JSONB not available in this build")

            sample = {
                "title": "♠️Ace \"Clutch\"\n👊3K\\test",
                "clipDuration": 58.183,
                "zero": 0,
                "neg": -42,
                "big_int": 1798071162,
                "flag_true": True,
                "flag_false": False,
                "nothing": None,
                "empty_list": [],
                "nested": {
                    "a": [1, 2.5, "héllo", "日本語", {"k": "v"}],
                },
                # Force 2-byte big-endian size header (> 256 bytes)
                "padding": "x" * 400,
                "actionsPerMinute": [i * 1.25 for i in range(60)],
            }
            blob = conn.execute("SELECT jsonb(?)", (json.dumps(sample),)).fetchone()[0]
            self.assertIsInstance(blob, bytes)
            decoded = decode_sqlite_jsonb(blob)
            self.assertEqual(decoded, sample)
        finally:
            conn.close()

    def test_medal_db_fallback_jsonb_and_relocated_path_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new_medal = root / "MovedMedal"
            val_dir = new_medal / "Clips" / "Valorant"
            val_dir.mkdir(parents=True)
            real_clip = val_dir / "MedalTVValorant20261224011242957.mp4"
            real_clip.write_bytes(b"fake-video")

            db_path = root / "medal-user.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    """
                    CREATE TABLE contents (
                      created_at INTEGER NOT NULL,
                      category_id TEXT,
                      video_path TEXT,
                      metadata BLOB NOT NULL,
                      local_content_id TEXT UNIQUE NOT NULL
                    )
                    """
                )
                meta = {
                    "title": "🔥4K",
                    "clipDuration": 31.4,
                    "recorder": {
                        "processName": "VALORANT-Win64-Shipping",
                        "microphoneDeviceName": "HyperX Cloud II",
                    },
                    "bookmarks": [{"time": 4.2, "name": "Kill"}],
                }
                try:
                    conn.execute("SELECT jsonb('{}')").fetchone()
                    expr = "jsonb(?)"
                except sqlite3.OperationalError:
                    expr = "?"
                # Store OLD drive path that does NOT exist on disk
                old_path = r"Z:\OldDrive\OldMedal\Clips\Valorant\MedalTVValorant20261224011242957.mp4"
                conn.execute(
                    f"INSERT INTO contents (created_at, category_id, video_path, metadata, local_content_id) "
                    f"VALUES (?, ?, ?, {expr}, ?)",
                    (1798071162, "cat_val", old_path, json.dumps(meta), "reloc-1"),
                )
                conn.commit()
            finally:
                conn.close()

            # Force _read_metadata_json to return raw blobs (simulating SQLite < 3.45)
            def _raw_reader(c: sqlite3.Connection) -> list[tuple]:
                return c.execute(
                    "SELECT local_content_id, video_path, created_at, category_id, metadata "
                    "FROM contents WHERE video_path IS NOT NULL"
                ).fetchall()

            with patch("medal_converter.medal_db._read_metadata_json", side_effect=_raw_reader):
                records, stats = load_medal_clips(new_medal, db_path, include_unindexed=False)

            self.assertEqual(stats["db_errors"], 0)
            self.assertEqual(stats["db_existing"], 1)
            self.assertEqual(records[0].source_path, real_clip)
            self.assertEqual(records[0].raw_title, "🔥4K")
            self.assertEqual(records[0].mic_device_name, "HyperX Cloud II")
            self.assertEqual(records[0].bookmarks[0].name, "Kill")

    def test_multilingual_mic_detection(self) -> None:
        cases = [
            ("Mikrofon (Realtek Audio)", ""),
            ("Micro casque", ""),
            ("Micrófono USB", ""),
            ("микрофон", ""),
            ("Headset Device XYZ", "Headset Device XYZ"),
        ]
        for name, rec_mic in cases:
            s = AudioStreamInfo(index=2, audio_index=2, codec="aac", name=name)
            role, _ = classify_stream(s, recorder_mic_name=rec_mic)
            self.assertEqual(role, "mic", f"Failed to detect mic for {name!r} / {rec_mic!r}")

    def test_non_aac_pcm_audio_transcoded_safely_during_remux(self) -> None:
        ff, fp = find_echo_tools()
        if not ff or not fp:
            self.skipTest("ffmpeg/ffprobe not available")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "pcm_input.mkv"
            dst = root / "echo_out.mp4"

            # Create an MKV with H.264 video + 4 PCM audio tracks (cannot be stream-copied into MP4)
            cmd = [
                str(ff), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-t", "1.0", "-i", "color=c=black:s=320x180:r=30",
                "-f", "lavfi", "-t", "1.0", "-i", "sine=f=440:r=48000",
                "-f", "lavfi", "-t", "1.0", "-i", "sine=f=550:r=48000",
                "-f", "lavfi", "-t", "1.0", "-i", "sine=f=660:r=48000",
                "-f", "lavfi", "-t", "1.0", "-i", "sine=f=770:r=48000",
                "-map", "0:v:0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-map", "1:a:0", "-c:a:0", "pcm_s16le", "-metadata:s:a:0", "title=All Audio",
                "-map", "2:a:0", "-c:a:1", "pcm_s16le", "-metadata:s:a:1", "title=Game",
                "-map", "3:a:0", "-c:a:2", "pcm_s16le", "-metadata:s:a:2", "title=Discord.exe",
                "-map", "4:a:0", "-c:a:3", "pcm_s16le", "-metadata:s:a:3", "title=Mikrofon",
                str(src),
            ]
            subprocess.run(cmd, check=True, **subprocess_kwargs())

            streams, dur = probe_streams(fp, src)
            needs_remux, slots, _summary = plan_audio_tracks(streams, [], [], "Game")
            self.assertTrue(needs_remux)

            _resolved, info = remux_to_echo_7tracks(ff, fp, src, dst, dur, slots)
            self.assertEqual(info["audio_count"], 7)
            self.assertEqual(info["video_codec"], "h264")
            self.assertEqual(info["audio_tracks"][0]["handler_name"], "Mix")
            self.assertEqual(info["audio_tracks"][2]["handler_name"], "Mic")
            self.assertEqual(info["audio_tracks"][3]["handler_name"], "Game")
            self.assertEqual(info["audio_tracks"][4]["handler_name"], "Voice chat: Discord")
            # Every output audio track in MP4 should now be AAC
            for tr in info["audio_tracks"]:
                self.assertEqual(tr["codec"], "aac")


if __name__ == "__main__":
    unittest.main()
