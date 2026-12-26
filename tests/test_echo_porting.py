from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from medal_converter.converter import execute_plans, load_sync_state, scan_and_plan
from medal_converter.models import ConvertOptions
from medal_converter.paths import find_echo_tools


def _write_fake_mp4(path: Path, payload: bytes = b"\x00\x00\x00\x18ftypmp42fake-video-data") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _write_echo_sidecars(thumbs: Path, stem: str) -> None:
    thumbs.mkdir(parents=True, exist_ok=True)
    (thumbs / f"{stem}.jpg").write_bytes(b"\xff\xd8\xff\xe0thumb")
    (thumbs / f"{stem}.card720.jpg").write_bytes(b"\xff\xd8\xff\xe0card720")
    (thumbs / f"{stem}.scrub.jpg").write_bytes(b"\xff\xd8\xff\xe0scrub")
    (thumbs / f"{stem}.dur").write_text("14.500", encoding="utf-8")
    (thumbs / f"{stem}.marks.json").write_text(
        json.dumps([{"t": 3.5, "k": "kill", "l": "Kill"}, 8.2]),
        encoding="utf-8",
    )
    (thumbs / f"{stem}.deaths.json").write_text(json.dumps([11.0]), encoding="utf-8")
    (thumbs / f"{stem}.edsound.json").write_text(json.dumps({"muted": [1]}), encoding="utf-8")
    (thumbs / f"{stem}.project.json").write_text(json.dumps({"trim": [1.0, 12.0]}), encoding="utf-8")


class TestEchoPorting(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ff, fp = find_echo_tools()
        if not ff or not fp:
            raise unittest.SkipTest("ffmpeg/ffprobe not available")
        cls.ffmpeg = ff
        cls.ffprobe = fp

    def _make_opts(
        self,
        medal_dir: Path,
        out_dir: Path,
        echo_settings: Path | None = None,
        existing_echo_dir: Path | None = None,
        include_existing_echo: bool = True,
    ) -> ConvertOptions:
        return ConvertOptions(
            medal_dir=medal_dir,
            medal_db=None,
            output_dir=out_dir,
            ffmpeg_path=self.ffmpeg,
            ffprobe_path=self.ffprobe,
            mode="inplace",
            include_unindexed=True,
            include_existing_echo=include_existing_echo,
            existing_echo_dir=existing_echo_dir,
            echo_settings_path=echo_settings,
            max_workers=2,
        )

    def test_scenario_a_separate_echo_folder_same_drive_and_cross_drive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "Medal"
            medal_dir.mkdir()
            echo_dir = root / "ExistingEcho"
            out_dir = root / "Echo_Clips"
            echo_settings = root / "settings.json"
            echo_settings.write_text(json.dumps({"clips_dir": str(echo_dir)}), encoding="utf-8")

            stem = "♠️Clutch 2026-12-20 19-30-00"
            clip = echo_dir / "Valorant" / f"{stem}.mp4"
            _write_fake_mp4(clip, b"native-echo-video-bytes-123456")
            _write_echo_sidecars(echo_dir / ".thumbs", stem)
            (echo_dir / ".thumbs" / "meta.json").write_text(
                json.dumps({stem: {"tags": ["Ranked", "Best"], "note": "Insane clutch"}}),
                encoding="utf-8",
            )
            (echo_dir / ".thumbs" / "favorites.json").write_text(json.dumps([stem]), encoding="utf-8")

            opts = self._make_opts(medal_dir, out_dir, echo_settings=echo_settings)
            with patch.dict(os.environ, {"APPDATA": str(root / "appdata")}):
                plans, summary = scan_and_plan(opts, do_probe=False)
                self.assertEqual(summary["echo_existing"], 1)
                self.assertEqual(len(plans), 1)
                p = plans[0]
                self.assertEqual(p.clip.source_kind, "echo")
                self.assertEqual(p.action, "hardlink")
                self.assertFalse(p.needs_remux)
                self.assertEqual(p.target_stem, stem)
                self.assertEqual(p.target_folder, "Valorant")
                self.assertEqual(len(p.clip.bookmarks), 2)
                self.assertEqual(p.clip.note, "Insane clutch")
                self.assertTrue(p.clip.is_favorited)

                results = execute_plans(plans, opts)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0].status, "ok", results[0].message)
                self.assertTrue(os.path.samefile(clip, p.target_path))

                dst_thumbs = out_dir / ".thumbs"
                for suffix in (
                    ".jpg",
                    ".card720.jpg",
                    ".scrub.jpg",
                    ".dur",
                    ".marks.json",
                    ".deaths.json",
                    ".edsound.json",
                    ".project.json",
                ):
                    self.assertTrue((dst_thumbs / f"{stem}{suffix}").is_file(), f"Missing sidecar {suffix}")

                meta = json.loads((dst_thumbs / "meta.json").read_text("utf-8"))
                self.assertEqual(meta[stem]["tags"], ["Ranked", "Best"])
                self.assertEqual(meta[stem]["note"], "Insane clutch")
                favs = json.loads((dst_thumbs / "favorites.json").read_text("utf-8"))
                self.assertIn(stem, favs)

                # Re-scan must be idempotent (skip_synced)
                plans2, summary2 = scan_and_plan(opts, do_probe=False)
                self.assertEqual(summary2["synced"], 1)
                self.assertEqual(plans2[0].action, "skip_synced")

                # Simulate cross-drive copy path
                out_dir_copy = root / "Echo_Clips_Cross"
                opts_copy = self._make_opts(medal_dir, out_dir_copy, echo_settings=echo_settings)
                with patch("medal_converter.converter.same_drive", return_value=False):
                    plans_c, summary_c = scan_and_plan(opts_copy, do_probe=False)
                    self.assertEqual(plans_c[0].action, "copy")
                    self.assertEqual(summary_c["copy"], 1)
                    self.assertEqual(plans_c[0].estimated_extra_bytes, clip.stat().st_size)
                    res_c = execute_plans(plans_c, opts_copy)
                    self.assertEqual(res_c[0].status, "ok")
                    self.assertTrue(plans_c[0].target_path.is_file())
                    self.assertTrue((out_dir_copy / ".thumbs" / f"{stem}.project.json").is_file())

                    plans_c2, summary_c2 = scan_and_plan(opts_copy, do_probe=False)
                    self.assertEqual(summary_c2["synced"], 1)
                    self.assertEqual(plans_c2[0].action, "skip_synced")

    def test_scenario_b_echo_clip_inside_medal_dir_and_uuid_render_not_misclassified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "Medal"
            out_dir = root / "Echo_Clips"

            echo_stem = "Valorant 2026-12-25 18-40-12"
            echo_clip = medal_dir / "Valorant" / f"{echo_stem}.mp4"
            _write_fake_mp4(echo_clip)
            _write_echo_sidecars(medal_dir / ".thumbs", echo_stem)
            (medal_dir / ".thumbs" / "meta.json").write_text(
                json.dumps({echo_stem: {"tags": ["EchoNative"], "note": "Keep me"}}),
                encoding="utf-8",
            )
            (medal_dir / ".thumbs" / "favorites.json").write_text(json.dumps([echo_stem]), encoding="utf-8")

            # Medal Video-Editor UUID export must NOT be classified as a native Echo clip
            uuid_clip = medal_dir / "Video-Editor" / "exports" / "253f8ecd-9c75-48cc-bb01-d85003bc215d-render.mp4"
            _write_fake_mp4(uuid_clip)

            opts = self._make_opts(medal_dir, out_dir)
            with patch.dict(os.environ, {"APPDATA": str(root / "appdata")}):
                plans, summary = scan_and_plan(opts, do_probe=False)
                self.assertEqual(summary["echo_existing"], 1)

                by_name = {p.clip.source_path.name: p for p in plans}
                pe = by_name[echo_clip.name]
                self.assertEqual(pe.clip.source_kind, "echo")
                self.assertEqual(pe.target_stem, echo_stem)  # not wiped, not double-dated!
                self.assertFalse(pe.needs_remux)

                pu = by_name[uuid_clip.name]
                self.assertEqual(pu.clip.source_kind, "medal")

                res = execute_plans([pe], opts)
                self.assertEqual(res[0].status, "ok")
                self.assertTrue((out_dir / ".thumbs" / f"{echo_stem}.edsound.json").is_file())
                self.assertTrue((out_dir / ".thumbs" / f"{echo_stem}.project.json").is_file())
                meta = json.loads((out_dir / ".thumbs" / "meta.json").read_text("utf-8"))
                self.assertEqual(meta[echo_stem]["note"], "Keep me")

    def test_scenario_c_native_echo_clip_in_output_dir_reserved_from_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "Medal"
            out_dir = root / "Echo_Clips"

            # Native Echo clip already sitting in output_dir (not in medal_echo_sync.json)
            native_clip = out_dir / "Valorant" / "Ace.mp4"
            _write_fake_mp4(native_clip, b"do-not-overwrite-native")

            # Unindexed custom Medal clip whose stem collides with "Ace"
            medal_clip = medal_dir / "Clips" / "Valorant" / "Ace.mp4"
            _write_fake_mp4(medal_clip, b"medal-clip-bytes")

            opts = self._make_opts(medal_dir, out_dir)
            opts.append_date = False
            with patch.dict(os.environ, {"APPDATA": str(root / "appdata")}):
                plans, _summary = scan_and_plan(opts, do_probe=False)
                self.assertEqual(len(plans), 1)
                self.assertEqual(plans[0].target_stem, "Ace (2)")
                res = execute_plans(plans, opts)
                self.assertEqual(res[0].status, "ok")
                self.assertEqual(native_clip.read_bytes(), b"do-not-overwrite-native")
                self.assertEqual(plans[0].target_path.read_bytes(), b"medal-clip-bytes")

    def test_path_guards_same_dir_and_nested_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "Medal"
            medal_dir.mkdir()

            opts_same = self._make_opts(medal_dir, medal_dir)
            with self.assertRaises(ValueError):
                scan_and_plan(opts_same, do_probe=False)
            with self.assertRaises(ValueError):
                execute_plans([], opts_same)

            nested_out = medal_dir / "Echo_Output"
            _write_fake_mp4(nested_out / "Valorant" / "already_here.mp4")
            _write_fake_mp4(medal_dir / "Clips" / "Valorant" / "MedalTVValorant20261224010203000.mp4")
            opts_nested = self._make_opts(medal_dir, nested_out)
            with patch.dict(os.environ, {"APPDATA": str(root / "appdata")}):
                plans, _summary = scan_and_plan(opts_nested, do_probe=False)
                self.assertEqual(len(plans), 1)
                self.assertEqual(plans[0].clip.source_path.name, "MedalTVValorant20261224010203000.mp4")

    def test_clean_cancellation_persists_sync_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            medal_dir = root / "Medal"
            out_dir = root / "Echo_Clips"
            for i in range(6):
                _write_fake_mp4(medal_dir / "Clips" / "Valorant" / f"MedalTVValorant2026122401020{i}000.mp4")

            opts = self._make_opts(medal_dir, out_dir)
            with patch.dict(os.environ, {"APPDATA": str(root / "appdata")}):
                plans, _summary = scan_and_plan(opts, do_probe=False)
                cancel = threading.Event()
                # Cancel after first completed clip via progress_cb
                def _on_prog(done: int, _total: int, _msg: str) -> None:
                    if done >= 1:
                        cancel.set()

                results = execute_plans(plans, opts, progress_cb=_on_prog, cancel_event=cancel)
                self.assertGreaterEqual(len(results), 1)
                state = load_sync_state(out_dir)
                ok_count = sum(1 for r in results if r.status == "ok")
                self.assertGreaterEqual(ok_count, 1)
                self.assertEqual(len(state), ok_count)


if __name__ == "__main__":
    unittest.main()
