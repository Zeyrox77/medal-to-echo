from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from medal_converter.audio import probe_streams, probe_video_info
from medal_converter.mp4box import inspect_mp4
from medal_converter.paths import find_echo_tools, subprocess_kwargs


def _make_mp4(ffmpeg: Path, out: Path, specs: list[tuple[str, bool, str]], duration: float = 1.2) -> None:
    """Create synthetic MP4/MKV with (title, is_loud, handler_name) audio tracks."""
    cmd = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-t", str(duration), "-i", "color=c=black:s=320x180:r=30",
    ]
    for i, (_t, loud, _h) in enumerate(specs):
        src = f"sine=f={330 + i * 110}:r=48000:d={duration}" if loud else "anullsrc=r=48000:cl=stereo"
        cmd.extend(["-f", "lavfi", "-t", str(duration), "-i", src])
    cmd.extend(["-map", "0:v:0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"])
    for i, (title, _loud, handler) in enumerate(specs):
        cmd.extend([
            "-map", f"{i + 1}:a:0",
            f"-c:a:{i}", "aac",
            f"-ac:a:{i}", "2",
            f"-b:a:{i}", "128k",
            f"-metadata:s:a:{i}", f"handler_name={handler}",
            f"-metadata:s:a:{i}", f"title={title}",
            f"-disposition:a:{i}", "default" if i == 0 else "0",
        ])
    cmd.append(str(out))
    subprocess.run(cmd, check=True, **subprocess_kwargs())


class TestMP4Box(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ff, fp = find_echo_tools()
        if not ff or not fp:
            raise unittest.SkipTest("ffmpeg/ffprobe not available")
        cls.ffmpeg = ff
        cls.ffprobe = fp

    def test_parity_with_ffprobe_and_bitrate_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mp4 = root / "four.mp4"
            specs = [
                ("All Audio", True, "SoundHandler"),
                ("VALORANT-Win64-Shipping", True, "SoundHandler"),
                ("Discord.exe", False, "SoundHandler"),
                ("Microphone", True, "SoundHandler"),
            ]
            _make_mp4(self.ffmpeg, mp4, specs, duration=1.5)

            parsed = inspect_mp4(mp4)
            self.assertIsNotNone(parsed)
            assert parsed is not None

            fp_info = probe_video_info(self.ffprobe, mp4)
            self.assertEqual(parsed.video_count, fp_info["video_count"])
            self.assertEqual(parsed.video_codec, fp_info["video_codec"])
            self.assertEqual(len(parsed.audio_streams), fp_info["audio_count"])
            self.assertAlmostEqual(parsed.duration, fp_info["duration"], delta=0.05)

            for s, fp_tr in zip(parsed.audio_streams, fp_info["audio_tracks"]):
                self.assertEqual(s.name, fp_tr["name"])
                self.assertEqual(s.handler_name, fp_tr["handler_name"])
                self.assertEqual(s.codec, fp_tr["codec"])

            # Silent AAC bitrate must be well below 3500 bps; loud sine well above 30000 bps
            self.assertLess(parsed.audio_streams[2].bitrate, 3500)
            self.assertGreater(parsed.audio_streams[1].bitrate, 30000)

            # probe_streams fast path returns identical stream count & names
            fast_streams, fast_dur = probe_streams(self.ffprobe, mp4)
            self.assertEqual(len(fast_streams), 4)
            self.assertAlmostEqual(fast_dur, fp_info["duration"], delta=0.05)

    def test_7track_handler_names_and_non_mp4_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mp4 = root / "seven.mp4"
            labels = ["Mix", "Desktop", "Mic", "Game", "Voice chat: Discord", "Browser", "Music"]
            _make_mp4(self.ffmpeg, mp4, [(l, i in (0, 2, 3, 4), l) for i, l in enumerate(labels)], duration=1.0)
            parsed = inspect_mp4(mp4)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual([s.handler_name for s in parsed.audio_streams], labels)

            mkv = root / "sample.mkv"
            _make_mp4(self.ffmpeg, mkv, [("All Audio", True, "SoundHandler")], duration=0.5)
            self.assertIsNone(inspect_mp4(mkv))


if __name__ == "__main__":
    unittest.main()
