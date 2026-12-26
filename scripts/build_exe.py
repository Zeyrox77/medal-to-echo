"""Build the standalone Windows executable (Medal-to-Echo.exe) with pure-Python assets."""

from __future__ import annotations

import argparse
import hashlib
import re
import struct
import subprocess
import sys
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_EXE_NAME = "Medal-to-Echo"
ICON_SIZES = (16, 32, 48, 256)

# Palette matching medal_converter/gui.py _create_app_icon()
_COL_BG_OUTSIDE = (0x00, 0x00, 0x00, 0x00)
_COL_BG_CARD = (0x16, 0x1B, 0x26, 0xFF)
_COL_BORDER = (0x2F, 0x3B, 0x57, 0xFF)
_COL_CYAN = (0x38, 0xBD, 0xF8, 0xFF)
_COL_ACCENT = (0x6C, 0x8C, 0xFF, 0xFF)
_COL_PLAY = (0x86, 0xA1, 0xFF, 0xFF)


def read_app_version(repo_root: Path = REPO_ROOT) -> str:
    init_file = repo_root / "medal_converter" / "__init__.py"
    text = init_file.read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not m:
        raise RuntimeError(f"Could not find __version__ in {init_file}")
    return m.group(1)


def _render_icon_grid_32() -> list[list[tuple[int, int, int, int]]]:
    """Render the 32x32 design grid matching the in-app Tkinter icon."""
    size = 32
    grid = [[_COL_BG_CARD for _ in range(size)] for _ in range(size)]

    for y in range(size):
        for x in range(size):
            dx = min(x, size - 1 - x)
            dy = min(y, size - 1 - y)
            if dx + dy < 4:
                grid[y][x] = _COL_BG_OUTSIDE
            elif x == 0 or y == 0 or x == size - 1 or y == size - 1 or dx + dy == 4:
                grid[y][x] = _COL_BORDER

    # Three vertical audio waveform bars
    for bx, y1, y2, col in ((6, 12, 20, _COL_CYAN), (10, 8, 24, _COL_ACCENT), (14, 14, 22, _COL_CYAN)):
        for y in range(y1, y2):
            for x in range(bx, bx + 2):
                grid[y][x] = col

    # Right-pointing play triangle
    for y in range(9, 24):
        width = max(0, 8 - abs(y - 16))
        for x in range(19, 19 + width):
            grid[y][x] = _COL_PLAY

    return grid


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_png_rgba(size: int, grid_32: list[list[tuple[int, int, int, int]]]) -> bytes:
    raw = bytearray()
    for y in range(size):
        src_y = min(31, (y * 32) // size)
        raw.append(0)  # filter type 0 (None)
        row = grid_32[src_y]
        for x in range(size):
            src_x = min(31, (x * 32) // size)
            r, g, b, a = row[src_x]
            raw.extend((r, g, b, a))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def build_ico(path: Path) -> Path:
    """Generate a multi-resolution Vista+ PNG-in-ICO file (16, 32, 48, 256 px)."""
    grid = _render_icon_grid_32()
    images = [(sz, _encode_png_rgba(sz, grid)) for sz in ICON_SIZES]

    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = bytearray()
    blobs = bytearray()

    for sz, png_bytes in images:
        dim = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        blobs.extend(png_bytes)
        offset += len(png_bytes)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + bytes(entries) + bytes(blobs))
    return path


def _version_tuple(version: str) -> tuple[int, int, int, int]:
    parts = [int(p) for p in re.findall(r"\d+", version)[:4]]
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def build_version_file(path: Path, version: str) -> Path:
    """Write a PyInstaller Windows PE VSVersionInfo resource file."""
    vt = _version_tuple(version)
    content = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={vt},
    prodvers={vt},
    mask=0x3F,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', 'Zeyrox77'),
          StringStruct('FileDescription', 'Medal to Echo - Lossless Clip Migrator'),
          StringStruct('FileVersion', '{version}'),
          StringStruct('InternalName', '{APP_EXE_NAME}'),
          StringStruct('LegalCopyright', 'MIT License - Zeyrox77'),
          StringStruct('OriginalFilename', '{APP_EXE_NAME}.exe'),
          StringStruct('ProductName', 'Medal to Echo'),
          StringStruct('ProductVersion', '{version}')
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def build_pyinstaller_cmd(
    repo_root: Path,
    ico_path: Path,
    version_file: Path,
    dist_dir: Path,
    build_dir: Path,
) -> list[str]:
    work_dir = build_dir / "pyinstaller"
    return [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--noupx",
        "--name",
        APP_EXE_NAME,
        "--icon",
        str(ico_path),
        "--version-file",
        str(version_file),
        "--collect-submodules",
        "medal_converter",
        "--hidden-import",
        "medal_converter.gui",
        "--hidden-import",
        "medal_converter.cli",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(build_dir),
        str(repo_root / "main.py"),
    ]


def write_sha256sums(exe_path: Path, out_path: Path) -> str:
    h = hashlib.sha256()
    with exe_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(f"{digest}  {exe_path.name}\n", encoding="utf-8", newline="\n")
    return digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build standalone Windows Medal-to-Echo.exe")
    parser.add_argument(
        "--assets-only",
        action="store_true",
        help="Generate only the .ico and PE version info assets without running PyInstaller",
    )
    args = parser.parse_args(argv)

    version = read_app_version(REPO_ROOT)
    build_dir = REPO_ROOT / "build"
    dist_dir = REPO_ROOT / "dist"
    ico_path = build_ico(build_dir / "medal_to_echo.ico")
    version_file = build_version_file(build_dir / "version_info.txt", version)
    print(f"Generated assets for v{version}: {ico_path.name}, {version_file.name}")

    if args.assets_only:
        return 0

    cmd = build_pyinstaller_cmd(REPO_ROOT, ico_path, version_file, dist_dir, build_dir)
    print("Running PyInstaller...")
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT))
    if proc.returncode != 0:
        print(f"ERROR: PyInstaller exited with code {proc.returncode}", file=sys.stderr)
        return proc.returncode

    exe_path = dist_dir / f"{APP_EXE_NAME}.exe"
    if not exe_path.is_file():
        print(f"ERROR: Expected output executable not found: {exe_path}", file=sys.stderr)
        return 1

    checksum_path = dist_dir / "SHA256SUMS.txt"
    digest = write_sha256sums(exe_path, checksum_path)
    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"Built: {exe_path} ({size_mb:.2f} MB)")
    print(f"SHA256: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
