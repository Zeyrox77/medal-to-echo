from __future__ import annotations

import ast
import hashlib
import importlib.util
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main as app_main


def _load_build_script():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "build_exe.py"
    spec = importlib.util.spec_from_file_location("build_exe", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["build_exe"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestBuildScript(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_build_script()

    def test_build_ico_has_valid_png_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ico_path = Path(tmp) / "icon.ico"
            self.mod.build_ico(ico_path)
            data = ico_path.read_bytes()

            reserved, ico_type, count = struct.unpack_from("<HHH", data, 0)
            self.assertEqual(reserved, 0)
            self.assertEqual(ico_type, 1)
            self.assertEqual(count, len(self.mod.ICON_SIZES))

            for idx, expected_size in enumerate(self.mod.ICON_SIZES):
                w, h, _colors, _res, _planes, _bpp, byte_len, offset = struct.unpack_from(
                    "<BBBBHHII", data, 6 + idx * 16
                )
                expected_dim = 0 if expected_size >= 256 else expected_size
                self.assertEqual(w, expected_dim)
                self.assertEqual(h, expected_dim)
                png = data[offset : offset + byte_len]
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(png[12:16], b"IHDR")
                pw, ph = struct.unpack_from(">II", png, 16)
                self.assertEqual((pw, ph), (expected_size, expected_size))
                self.assertTrue(png.endswith(b"IEND\xaeB`\x82"))

    def test_build_version_file_is_valid_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version = self.mod.read_app_version()
            vf = self.mod.build_version_file(Path(tmp) / "version_info.txt", version)
            text = vf.read_text(encoding="utf-8")
            ast.parse(text)
            self.assertIn(f"'{version}'", text)
            self.assertIn("Medal-to-Echo.exe", text)

    def test_write_sha256sums(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "Medal-to-Echo.exe"
            payload = b"sample-executable-content"
            exe.write_bytes(payload)
            sums = Path(tmp) / "SHA256SUMS.txt"
            digest = self.mod.write_sha256sums(exe, sums)
            expected = hashlib.sha256(payload).hexdigest()
            self.assertEqual(digest, expected)
            self.assertEqual(sums.read_text(encoding="utf-8"), f"{expected}  Medal-to-Echo.exe\n")

    def test_main_cli_flags_and_none_streams(self) -> None:
        self.assertIn("--restore-backups", app_main.CLI_FLAGS)
        self.assertIn("--clean-backups", app_main.CLI_FLAGS)
        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            with patch.object(sys, "frozen", True, create=True):
                with patch("ctypes.windll.kernel32.AttachConsole", return_value=0):
                    app_main._prepare_cli_streams()
                    self.assertIsNotNone(sys.stdout)
                    self.assertIsNotNone(sys.stderr)
                    sys.stdout.write("ok")
                    sys.stdout.close()
                    sys.stderr.close()


if __name__ == "__main__":
    unittest.main()
