from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from medal_converter.audio import (
    SilenceCache,
    measure_mean_dbs_batch,
    plan_audio_tracks,
    probe_streams,
    probe_video_info,
    remux_to_echo_7tracks,
)
from medal_converter.converter import (
    cleanup_orphan_temps,
    delete_inplace_backups,
    execute_plans,
    list_inplace_backups,
    replan_records,
    restore_inplace_backups,
    scan_and_plan,
)
from medal_converter.echo_meta import (
    medal_bookmark_to_echo,
    merge_library_meta,
    restore_echo_clips_dir,
    update_echo_clips_dir,
    write_clip_sidecars,
)
from medal_converter.models import AudioStreamInfo, BookmarkInfo, ClipPlan, ClipRecord, ConvertOptions
from medal_converter.paths import find_echo_tools, subprocess_kwargs


def _make_synthetic_mp4(ffmpeg: Path, out: Path, track_specs: list[tuple[str, bool]], duration: float = 1.2) -> None:
    """Create a real synthetic MP4 with specified audio tracks: (medal_title, is_loud)."""
    cmd = [
        str(ffmpeg),
        "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-t", str(duration), "-i", "color=c=black:s=320x180:r=30",
    ]
    for i, (_name, is_loud) in enumerate(track_specs):
        freq = 330 + i * 110
        src = f"sine=f={freq}:r=48000:d={duration}" if is_loud else "anullsrc=r=48000:cl=stereo"
        cmd.extend(["-f", "lavfi", "-t", str(duration), "-i", src])

    cmd.extend(["-map", "0:v:0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"])
    for i, (name, _is_loud) in enumerate(track_specs):
        cmd.extend([
            "-map", f"{i + 1}:a:0",
            f"-c:a:{i}", "aac",
            f"-ac:a:{i}", "2",
            f"-b:a:{i}", "96k",
            f"-metadata:s:a:{i}", "handler_name=SoundHandler",
            f"-metadata:s:a:{i}", f"title={name}",
            f"-disposition:a:{i}", "default" if i == 0 else "0",
        ])
    cmd.extend(["-f", "mp4", str(out)])
    subprocess.run(cmd, check=True, **subprocess_kwargs())


def _ffprobe_handlers(ffprobe: Path, clip: Path) -> list[str]:
    out = subprocess.check_output(
        [
            str(ffprobe), "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=index:stream_tags=handler_name",
            "-of", "csv=p=0",
            str(clip),
        ],
        text=True,
        encoding="utf-8",
        **subprocess_kwargs(),
    )
    handlers = []
    for line in out.strip().splitlines():
        parts = line.split(",", 1)
        handlers.append(parts[1].strip().strip('"') if len(parts) == 2 else "")
    return handlers


class TestAudioAndRemux(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ff, fp = find_echo_tools()
        if not ff or not fp:
            raise unittest.SkipTest("ffmpeg/ffprobe not available")
        cls.ffmpeg = ff
        cls.ffprobe = fp

    def _run_plan_for_file(self, src: Path, out_dir: Path, mode: str, keep_backup: bool = False, **clip_kwargs):
        streams, dur = probe_streams(self.ffprobe, src)
        my_apps = [{"exe": "customvoice", "name": "CustomVoice", "track": "voice"}]
        needs_remux, slots, summary = plan_audio_tracks(streams, [], my_apps, "VALORANT-Win64-Shipping")
        st = src.stat()
        rec = ClipRecord(
            content_id=clip_kwargs.get("content_id", src.stem),
            source_path=src,
            rel_folder="Clips/Valorant",
            game="Valorant",
            raw_title=clip_kwargs.get("raw_title", "♠️Ace"),
            created_at=int(st.st_mtime),
            mtime=st.st_mtime,
            size_bytes=st.st_size,
            duration=dur,
            bookmarks=clip_kwargs.get("bookmarks", []),
            collections=clip_kwargs.get("collections", []),
            is_favorited=clip_kwargs.get("is_favorited", False),
            thumbnail_path=clip_kwargs.get("thumbnail_path"),
            probed_streams=streams,
        )
        action = ("remux_inplace_hardlink" if mode == "inplace" else "remux_copy") if needs_remux else "hardlink"
        plan = ClipPlan(
            clip=rec,
            target_folder="Valorant",
            target_stem=f"Ace_{src.stem}",
            target_path=out_dir / "Valorant" / f"Ace_{src.stem}.mp4",
            action=action,
            needs_remux=needs_remux,
            track_summary=summary,
            slots=slots,
        )
        opts = ConvertOptions(
            medal_dir=src.parent.parent.parent,
            medal_db=None,
            output_dir=out_dir,
            ffmpeg_path=self.ffmpeg,
            ffprobe_path=self.ffprobe,
            mode=mode,
            keep_inplace_backup=keep_backup,
            copy_thumbnails=True,
            max_workers=1,
        )
        results = execute_plans([plan], opts)
        return plan, results[0]

    def test_long_clip_with_short_cached_silence_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "long_four.mp4"
            dst = root / "long_out.mp4"
            _make_synthetic_mp4(
                self.ffmpeg,
                src,
                [
                    ("All Audio", True),
                    ("VALORANT-Win64-Shipping", True),
                    ("Discord.exe", True),
                    ("Microphone", True),
                ],
                duration=2.2,
            )
            streams, dur = probe_streams(self.ffprobe, src)
            needs_remux, slots, _ = plan_audio_tracks(streams, [], [], "VALORANT-Win64-Shipping")
            self.assertTrue(needs_remux)

            # Force looping by creating a tiny 0.4s silence asset and applying it to a 2.2s video
            with SilenceCache(self.ffmpeg, loop_seconds=0.4) as sil_cache:
                _resolved, info = remux_to_echo_7tracks(
                    self.ffmpeg,
                    self.ffprobe,
                    src,
                    dst,
                    dur,
                    slots,
                    source_streams=streams,
                    silence_cache=sil_cache,
                    faststart=False,
                )
            self.assertEqual(info["audio_count"], 7)
            self.assertEqual(
                _ffprobe_handlers(self.ffprobe, dst),
                ["Mix", "Desktop", "Mic", "Game", "Voice chat: Discord", "Browser", "Music"],
            )
            self.assertAlmostEqual(info["duration"], 2.2, delta=0.2)

    def test_measure_mean_dbs_batch_single_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "batch.mp4"
            _make_synthetic_mp4(
                self.ffmpeg,
                src,
                [("All Audio", True), ("Discord.exe", False), ("customvoice", True)],
                duration=1.0,
            )
            dbs = measure_mean_dbs_batch(self.ffmpeg, src, [1, 2])
            self.assertIn(1, dbs)
            self.assertIn(2, dbs)
            self.assertLess(dbs[1], -70.0)
            self.assertGreater(dbs[2], -40.0)

    def test_1track_and_3track_are_hardlinked_with_thumbnails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "medal" / "Clips" / "Valorant"
            thumb_dir = root / "medal" / ".Thumbnails"
            src_dir.mkdir(parents=True)
            thumb_dir.mkdir(parents=True)
            out_dir = root / "echo"

            p1 = src_dir / "one.mp4"
            t1 = thumb_dir / "one.jpg"
            t1.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-data")
            p3 = src_dir / "three.mp4"
            _make_synthetic_mp4(self.ffmpeg, p1, [("All Audio", True)])
            _make_synthetic_mp4(self.ffmpeg, p3, [("All Audio", True), ("Game", True), ("Mic", True)])

            plan1, res1 = self._run_plan_for_file(p1, out_dir, "safe", thumbnail_path=t1)
            self.assertEqual(res1.status, "ok")
            self.assertEqual(plan1.action, "hardlink")
            self.assertEqual(os.stat(p1).st_ino, os.stat(plan1.target_path).st_ino)
            out_thumb = out_dir / ".thumbs" / f"{plan1.target_stem}.jpg"
            self.assertTrue(out_thumb.is_file())
            self.assertEqual(os.stat(t1).st_ino, os.stat(out_thumb).st_ino)

            plan3, res3 = self._run_plan_for_file(p3, out_dir, "safe")
            self.assertEqual(res3.status, "ok")
            self.assertEqual(plan3.action, "hardlink")
            self.assertEqual(os.stat(p3).st_ino, os.stat(plan3.target_path).st_ino)

    def test_4track_medal_remux_to_7_echo_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "medal" / "Clips" / "Valorant"
            src_dir.mkdir(parents=True)
            out_dir = root / "echo"

            src = src_dir / "four.mp4"
            _make_synthetic_mp4(
                self.ffmpeg,
                src,
                [
                    ("All Audio", True),
                    ("VALORANT-Win64-Shipping", True),
                    ("Discord.exe", True),
                    ("Microphone", True),
                ],
            )
            orig_mtime = 1760000000.0
            os.utime(src, (orig_mtime, orig_mtime))

            plan, res = self._run_plan_for_file(
                src,
                out_dir,
                "safe",
                bookmarks=[
                    BookmarkInfo(0.3, "Kill"),
                    BookmarkInfo(0.6, "Ace"),
                    BookmarkInfo(0.9, "Death"),
                ],
                collections=["June Best"],
                is_favorited=True,
            )
            self.assertEqual(res.status, "ok", res.message)
            self.assertTrue(plan.target_path.is_file())
            self.assertEqual(probe_video_info(self.ffprobe, src)["audio_count"], 4)

            handlers = _ffprobe_handlers(self.ffprobe, plan.target_path)
            self.assertEqual(
                handlers,
                ["Mix", "Desktop", "Mic", "Game", "Voice chat: Discord", "Browser", "Music"],
            )
            vinfo = probe_video_info(self.ffprobe, plan.target_path)
            self.assertEqual(vinfo["video_codec"], "h264")
            self.assertAlmostEqual(plan.target_path.stat().st_mtime, orig_mtime, delta=1.0)

            thumbs = out_dir / ".thumbs"
            marks_bytes = (thumbs / f"{plan.target_stem}.marks.json").read_bytes()
            self.assertFalse(marks_bytes.startswith(b"\xef\xbb\xbf"))
            marks = json.loads(marks_bytes.decode("utf-8"))
            self.assertEqual(
                marks,
                [
                    {"t": 0.3, "k": "kill", "l": "Kill"},
                    {"t": 0.6, "k": "ace", "l": "Ace"},
                    {"t": 0.9, "k": "death", "l": "Death"},
                ],
            )
            deaths = json.loads((thumbs / f"{plan.target_stem}.deaths.json").read_text("utf-8"))
            self.assertEqual(deaths, [0.9])
            meta = json.loads((thumbs / "meta.json").read_text("utf-8"))
            self.assertEqual(meta[plan.target_stem]["tags"], ["June Best"])
            favs = json.loads((thumbs / "favorites.json").read_text("utf-8"))
            self.assertIn(plan.target_stem, favs)

    def test_5track_silent_discord_loud_custom_voice_fast_bitrate_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "medal" / "Clips" / "Valorant"
            src_dir.mkdir(parents=True)
            out_dir = root / "echo"

            src = src_dir / "five_silent_discord.mp4"
            _make_synthetic_mp4(
                self.ffmpeg,
                src,
                [
                    ("All Audio", True),
                    ("VALORANT-Win64-Shipping", True),
                    ("Discord.exe", False),
                    ("customvoice", True),
                    ("Microphone", True),
                ],
            )
            plan, res = self._run_plan_for_file(src, out_dir, "safe")
            self.assertEqual(res.status, "ok", res.message)
            handlers = _ffprobe_handlers(self.ffprobe, plan.target_path)
            self.assertEqual(
                handlers,
                ["Mix", "Desktop", "Mic", "Game", "Voice chat: CustomVoice", "Browser", "Music"],
            )

    def test_5track_both_voice_loud_mixed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "medal" / "Clips" / "Valorant"
            src_dir.mkdir(parents=True)
            out_dir = root / "echo"

            src = src_dir / "five_both_loud.mp4"
            _make_synthetic_mp4(
                self.ffmpeg,
                src,
                [
                    ("All Audio", True),
                    ("VALORANT-Win64-Shipping", True),
                    ("Discord.exe", True),
                    ("customvoice", True),
                    ("Microphone", True),
                ],
            )
            plan, res = self._run_plan_for_file(src, out_dir, "safe")
            self.assertEqual(res.status, "ok", res.message)
            handlers = _ffprobe_handlers(self.ffprobe, plan.target_path)
            self.assertEqual(
                handlers,
                ["Mix", "Desktop", "Mic", "Game", "Voice chat: Discord + CustomVoice", "Browser", "Music"],
            )

    def test_inplace_backup_manager_and_temp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "medal"
            src_dir = medal_dir / "Clips" / "Valorant"
            src_dir.mkdir(parents=True)
            out_dir = root / "echo"

            src = src_dir / "inplace.mp4"
            _make_synthetic_mp4(
                self.ffmpeg,
                src,
                [
                    ("All Audio", True),
                    ("VALORANT-Win64-Shipping", True),
                    ("Discord.exe", True),
                    ("Microphone", True),
                ],
            )
            plan, res = self._run_plan_for_file(src, out_dir, "inplace", keep_backup=True)
            self.assertEqual(res.status, "ok", res.message)
            baks = list_inplace_backups(medal_dir)
            self.assertEqual(len(baks), 1)
            self.assertEqual(probe_video_info(self.ffprobe, baks[0])["audio_count"], 4)
            self.assertEqual(probe_video_info(self.ffprobe, src)["audio_count"], 7)
            self.assertEqual(os.stat(src).st_ino, os.stat(plan.target_path).st_ino)
            self.assertEqual(_ffprobe_handlers(self.ffprobe, plan.target_path)[4], "Voice chat: Discord")

            # Temp orphan cleanup
            orphan = src_dir / "stray.echo_tmp.mp4"
            orphan.write_bytes(b"tmp")
            self.assertEqual(cleanup_orphan_temps(medal_dir, out_dir), 1)
            self.assertFalse(orphan.exists())

            # Restore backup restores original 4-track MP4
            restored, errs = restore_inplace_backups(medal_dir)
            self.assertEqual((restored, errs), (1, 0))
            self.assertEqual(probe_video_info(self.ffprobe, src)["audio_count"], 4)
            self.assertEqual(list_inplace_backups(medal_dir), [])

            # Re-run with keep_backup=True then delete backups
            _plan2, res2 = self._run_plan_for_file(src, out_dir, "inplace", keep_backup=True)
            self.assertEqual(res2.status, "ok")
            deleted, freed = delete_inplace_backups(medal_dir)
            self.assertEqual(deleted, 1)
            self.assertGreater(freed, 0)
            self.assertEqual(list_inplace_backups(medal_dir), [])

    def test_safe_to_inplace_deduplication_and_live_replan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "medal"
            clips_dir = medal_dir / "Clips" / "Valorant"
            clips_dir.mkdir(parents=True)
            out_dir = root / "echo"

            src = clips_dir / "four_dedup.mp4"
            _make_synthetic_mp4(
                self.ffmpeg,
                src,
                [
                    ("All Audio", True),
                    ("VALORANT-Win64-Shipping", True),
                    ("Discord.exe", True),
                    ("Microphone", True),
                ],
            )
            with patch.dict("os.environ", {"APPDATA": str(root / "AppData")}):
                # 1. Convert in Safe mode (creates separate copy, nlink==1)
                safe_opts = ConvertOptions(
                    medal_dir=medal_dir,
                    medal_db=None,
                    output_dir=out_dir,
                    ffmpeg_path=self.ffmpeg,
                    ffprobe_path=self.ffprobe,
                    mode="safe",
                    max_workers=1,
                )
                plans_s, _ = scan_and_plan(safe_opts, do_probe=True)
                res_s = execute_plans(plans_s, safe_opts)
                self.assertEqual(res_s[0].status, "ok")
                self.assertNotEqual(os.stat(src).st_ino, os.stat(plans_s[0].target_path).st_ino)

                # 2. Switch to Space-Saver (inplace) via live in-memory replan_records!
                inplace_opts = ConvertOptions(
                    medal_dir=medal_dir,
                    medal_db=None,
                    output_dir=out_dir,
                    ffmpeg_path=self.ffmpeg,
                    ffprobe_path=self.ffprobe,
                    mode="inplace",
                    keep_inplace_backup=False,
                    max_workers=1,
                )
                records = [p.clip for p in plans_s]
                plans_i, sum_i = replan_records(records, inplace_opts, {})
                self.assertEqual(sum_i["synced"], 0)
                self.assertEqual(plans_i[0].action, "remux_inplace_hardlink")

                # 3. Execute inplace -> replaces separate copy with hardlink (0 extra GB!)
                res_i = execute_plans(plans_i, inplace_opts)
                self.assertEqual(res_i[0].status, "ok")
                self.assertEqual(os.stat(src).st_ino, os.stat(plans_i[0].target_path).st_ino)

                # 4. Subsequent scan in inplace mode now marks it synced!
                plans_done, sum_done = scan_and_plan(inplace_opts, do_probe=True)
                self.assertEqual(sum_done["synced"], 1)
                self.assertEqual(plans_done[0].action, "skip_synced")

    def test_idempotent_sync_and_settings_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "medal"
            clips_dir = medal_dir / "Clips" / "Valorant"
            clips_dir.mkdir(parents=True)
            out_dir = root / "echo"

            src = clips_dir / "sync.mp4"
            _make_synthetic_mp4(self.ffmpeg, src, [("All Audio", True)])

            opts = ConvertOptions(
                medal_dir=medal_dir,
                medal_db=None,
                output_dir=out_dir,
                ffmpeg_path=self.ffmpeg,
                ffprobe_path=self.ffprobe,
                mode="inplace",
                max_workers=1,
            )
            with patch.dict("os.environ", {"APPDATA": str(root / "AppData")}):
                self.assertTrue(opts.keep_inplace_backup)
                plans1, _ = scan_and_plan(opts, do_probe=True)
                self.assertEqual(len(plans1), 1)
                self.assertEqual(plans1[0].action, "hardlink")
                res1 = execute_plans(plans1, opts)
                self.assertEqual(res1[0].status, "ok")

                plans2, summary2 = scan_and_plan(opts, do_probe=True)
                self.assertEqual(summary2["synced"], 1)
                self.assertEqual(summary2["synced_hardlink"], 1)
                self.assertEqual(summary2["hardlink_total"], 1)
                self.assertGreater(summary2["saved_bytes"], 0)
                self.assertEqual(summary2["actual_extra_bytes"], 0)
                self.assertEqual(plans2[0].action, "skip_synced")

            fake_settings = root / "settings.json"
            fake_settings.write_text(json.dumps({"clips_dir": "C:\\OldClips", "fps": 60}), encoding="utf-8")
            bak = update_echo_clips_dir(fake_settings, out_dir)
            self.assertTrue(bak.is_file())
            self.assertEqual(json.loads(fake_settings.read_text("utf-8"))["clips_dir"], str(out_dir))
            restored = restore_echo_clips_dir(fake_settings)
            self.assertEqual(restored, "C:\\OldClips")
            self.assertEqual(json.loads(fake_settings.read_text("utf-8"))["clips_dir"], "C:\\OldClips")

    def test_bookmark_mapping_across_games(self) -> None:
        self.assertEqual(medal_bookmark_to_echo(BookmarkInfo(1.234, "3K")), {"t": 1.23, "k": "multi", "l": "3K"})
        self.assertEqual(medal_bookmark_to_echo(BookmarkInfo(2.5, "Headshot")), {"t": 2.5, "k": "headshot", "l": "Headshot"})
        self.assertEqual(medal_bookmark_to_echo(BookmarkInfo(5.0, "Clutch")), {"t": 5.0, "k": "trophy", "l": "Clutch"})
        self.assertEqual(medal_bookmark_to_echo(BookmarkInfo(7.0, "Goal")), {"t": 7.0, "k": "ball", "l": "Goal"})
        self.assertEqual(medal_bookmark_to_echo(BookmarkInfo(8.0, "Epic Save")), {"t": 8.0, "k": "epic", "l": "Epic Save"})
        self.assertEqual(medal_bookmark_to_echo(BookmarkInfo(9.5, "Bookmark")), 9.5)
        self.assertEqual(
            medal_bookmark_to_echo(BookmarkInfo(14.78, "Steam Achievement", {"achievementName": "First Win"})),
            {"t": 14.78, "k": "medal", "l": "First Win"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            thumbs = Path(tmp) / ".thumbs"
            thumbs.mkdir()
            (thumbs / "clipA.edsound.json").write_text("{}", encoding="utf-8")
            rec = ClipRecord(
                content_id="x",
                source_path=Path("a.mp4"),
                rel_folder="",
                game="Valorant",
                raw_title="Ace",
                created_at=1,
                mtime=1.0,
                size_bytes=1,
                duration=25.5,
                bookmarks=[BookmarkInfo(3.0, "Ace"), BookmarkInfo(6.0, "Bookmark")],
            )
            write_clip_sidecars(thumbs, "clipA", rec, write_marks=True)
            self.assertFalse((thumbs / "clipA.edsound.json").exists())
            self.assertEqual((thumbs / "clipA.dur").read_text("utf-8"), "25.500")
            marks = json.loads((thumbs / "clipA.marks.json").read_text("utf-8"))
            self.assertEqual(marks, [{"t": 3.0, "k": "ace", "l": "Ace"}, 6.0])
            merge_library_meta(thumbs, {"clipA": (["Tag1", "Tag2"], "note")}, ["clipA"])
            merge_library_meta(thumbs, {"clipA": (["Tag2", "Tag3"], "")}, ["clipA"])
            meta = json.loads((thumbs / "meta.json").read_text("utf-8"))
            self.assertEqual(meta["clipA"]["tags"], ["Tag1", "Tag2", "Tag3"])
            favs = json.loads((thumbs / "favorites.json").read_text("utf-8"))
            self.assertEqual(favs, ["clipA"])

    def test_plan_audio_tracks_silent_bitrate_preview_shortcut(self) -> None:
        streams_one_silent = [
            AudioStreamInfo(index=1, audio_index=0, codec="aac", name="All Audio", bitrate=195000),
            AudioStreamInfo(index=2, audio_index=1, codec="aac", name="Game", bitrate=180000),
            AudioStreamInfo(index=3, audio_index=2, codec="aac", name="Discord", bitrate=92000),
            AudioStreamInfo(index=4, audio_index=3, codec="aac", name="Yapfast", bitrate=2273),
            AudioStreamInfo(index=5, audio_index=4, codec="aac", name="Microphone", bitrate=190000),
        ]
        needs_remux, slots, summary = plan_audio_tracks(streams_one_silent)
        self.assertTrue(needs_remux)
        voice_slot = next(s for s in slots if s.slot == 4)
        self.assertEqual(voice_slot.label, "Voice chat: Discord")
        self.assertFalse(voice_slot.needs_mix)
        self.assertIn("Discord", summary)
        self.assertNotIn("Yapfast", summary)

        streams_both_loud = [
            AudioStreamInfo(index=1, audio_index=0, codec="aac", name="All Audio", bitrate=195000),
            AudioStreamInfo(index=2, audio_index=1, codec="aac", name="Game", bitrate=180000),
            AudioStreamInfo(index=3, audio_index=2, codec="aac", name="Discord", bitrate=92000),
            AudioStreamInfo(index=4, audio_index=3, codec="aac", name="Yapfast", bitrate=108000),
            AudioStreamInfo(index=5, audio_index=4, codec="aac", name="Microphone", bitrate=190000),
        ]
        _nr, slots_both, summary_both = plan_audio_tracks(streams_both_loud)
        voice_both = next(s for s in slots_both if s.slot == 4)
        self.assertTrue(voice_both.needs_mix)
        self.assertEqual(voice_both.label, "Voice chat: Discord + Yapfast")
        self.assertIn("Discord+Yapfast", summary_both)


if __name__ == "__main__":
    unittest.main()
