from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import quote

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_MEDAL_SUBDIRS = {"clips", "edits", "imported", "video-editor"}


def subprocess_kwargs() -> dict:
    """Return Windows-safe kwargs to hide console windows for helper processes."""
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return kwargs


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))


def _localappdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))


def find_echo_settings() -> Path:
    """Locate Echo's settings.json, falling back to the legacy Clipper directory."""
    primary = _appdata() / "EchoClip" / "settings.json"
    if primary.is_file():
        return primary
    legacy = _appdata() / "Clipper" / "settings.json"
    if legacy.is_file():
        return legacy
    return primary


def read_echo_settings(settings_path: Path | None = None) -> dict:
    p = settings_path or find_echo_settings()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def read_echo_my_apps(settings_path: Path | None = None) -> list[dict]:
    """Read user-configured per-app audio track rules from Echo's settings.json."""
    data = read_echo_settings(settings_path)
    apps = data.get("my_apps")
    if not isinstance(apps, list):
        return []
    return [a for a in apps if isinstance(a, dict) and a.get("exe")]


def find_echo_tools() -> tuple[Path | None, Path | None]:
    """Locate ffmpeg and ffprobe, preferring Echo's bundled binaries."""
    local = _localappdata()
    prog_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
    search_dirs = [
        local / "Echo" / "tools",
        local / "EchoClip" / "tools",
        local / "Programs" / "Echo" / "tools",
        prog_files / "Echo" / "tools",
    ]
    ff_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    fp_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"

    ff_out: Path | None = None
    fp_out: Path | None = None
    for d in search_dirs:
        if ff_out is None and (d / ff_name).is_file():
            ff_out = d / ff_name
        if fp_out is None and (d / fp_name).is_file():
            fp_out = d / fp_name

    if ff_out is None and (w := shutil.which("ffmpeg")):
        ff_out = Path(w)
    if fp_out is None and (w := shutil.which("ffprobe")):
        fp_out = Path(w)
    return ff_out, fp_out


def find_all_medal_dbs(medal_dir: Path | None = None) -> list[Path]:
    """Return Medal SQLite databases sorted by size and recency (guest DB last as fallback)."""
    candidates: list[Path] = []
    guest_candidates: list[Path] = []
    seen: set[str] = set()

    def _collect(folder: Path) -> None:
        if not folder.is_dir():
            return
        for p in folder.glob("medal-*.db"):
            if not p.is_file():
                continue
            key = os.path.normcase(os.path.abspath(str(p)))
            if key in seen:
                continue
            seen.add(key)
            if p.name.lower() == "medal-guest.db":
                try:
                    if p.stat().st_size > 0:
                        guest_candidates.append(p)
                except OSError:
                    pass
            else:
                candidates.append(p)

    _collect(_appdata() / "Medal")
    if medal_dir is not None:
        _collect(medal_dir / "Databases")

    candidates.sort(key=lambda p: (p.stat().st_size, p.stat().st_mtime), reverse=True)
    guest_candidates.sort(key=lambda p: (p.stat().st_size, p.stat().st_mtime), reverse=True)
    return [*candidates, *guest_candidates]


def find_medal_db(medal_dir: Path | None = None) -> Path | None:
    dbs = find_all_medal_dbs(medal_dir)
    return dbs[0] if dbs else None


def _looks_like_medal_dir(p: Path) -> bool:
    return p.is_dir() and ((p / "Clips").is_dir() or (p / "Databases").is_dir())


def _read_medal_store_settings() -> dict:
    store_settings = _appdata() / "Medal" / "store" / "settings.json"
    if not store_settings.is_file():
        return {}
    try:
        data = json.loads(store_settings.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _extract_medal_store_dir() -> Path | None:
    data = _read_medal_store_settings()
    if not data:
        return None

    # Exact Medal store key: recorder.clipFolder
    recorder = data.get("recorder")
    if isinstance(recorder, dict):
        clip_folder = recorder.get("clipFolder")
        if isinstance(clip_folder, str) and clip_folder.strip():
            p = Path(clip_folder.strip())
            if _looks_like_medal_dir(p):
                return p

    # Fallback scan for older Medal settings schemas
    for key in ("recordPath", "captureLocation", "clipFolder", "storage"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            p = Path(val.strip())
            if _looks_like_medal_dir(p):
                return p
        elif isinstance(val, dict):
            for v in val.values():
                if isinstance(v, str) and re.match(r"^[A-Za-z]:[\\/]", v):
                    p = Path(v.strip())
                    if _looks_like_medal_dir(p):
                        return p
    return None


def read_medal_audio_display_names() -> dict[str, str]:
    """Read optional exe -> displayName hints from Medal's recorder audio metadata."""
    data = _read_medal_store_settings()
    recorder = data.get("recorder")
    if not isinstance(recorder, dict):
        return {}
    audio = recorder.get("audio")
    if not isinstance(audio, dict):
        return {}
    meta = audio.get("processMetadata")
    if not isinstance(meta, dict):
        return {}
    out: dict[str, str] = {}
    for exe, info in meta.items():
        if isinstance(exe, str) and isinstance(info, dict):
            disp = str(info.get("displayName") or "").strip()
            if disp:
                out[exe.lower()] = disp
    return out


def infer_medal_dir_from_db(db_path: Path) -> Path | None:
    """Infer the Medal root capture folder by inspecting up to 50 video_path rows (read-only)."""
    if not db_path.is_file():
        return None
    uri = f"file:{quote(db_path.resolve().as_posix())}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
    except sqlite3.OperationalError:
        return None
    try:
        rows = conn.execute(
            "SELECT video_path FROM contents WHERE video_path IS NOT NULL LIMIT 50"
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()

    for (vp_str,) in rows:
        if not vp_str:
            continue
        p = Path(vp_str)
        for parent in p.parents:
            if parent.name.lower() in _MEDAL_SUBDIRS:
                root = parent.parent
                if _looks_like_medal_dir(root):
                    return root
    return None


def find_default_medal_dir() -> Path:
    """Auto-detect the user's Medal capture folder without hardcoded personal paths."""
    # 1. Medal's own recorder.clipFolder setting
    store_dir = _extract_medal_store_dir()
    if store_dir is not None:
        return store_dir

    # 2. Infer from Medal SQLite database video_path entries
    db = find_medal_db()
    if db is not None:
        inferred = infer_medal_dir_from_db(db)
        if inferred is not None:
            return inferred

    # 3. Echo's current clips_dir if it already points to a Medal folder
    echo_cfg = read_echo_settings()
    clips_dir = echo_cfg.get("clips_dir")
    if isinstance(clips_dir, str) and clips_dir.strip():
        p = Path(clips_dir.strip())
        if _looks_like_medal_dir(p):
            return p

    # 4. Standard Medal default directory
    return Path.home() / "Videos" / "Medal"


def default_output_dir(medal_dir: Path) -> Path:
    """Pick a sibling Echo_Clips folder on the same drive so NTFS hardlinks work."""
    resolved = Path(os.path.abspath(str(medal_dir)))
    if resolved.parent == resolved.anchor or (resolved.anchor and str(resolved.parent) == resolved.anchor):
        cand = Path(resolved.anchor) / "Echo_Clips"
    else:
        cand = resolved.parent / "Echo_Clips"
    if os.path.normcase(os.path.abspath(str(cand))) == os.path.normcase(str(resolved)):
        return resolved.parent / "Echo_Library"
    return cand


def is_same_or_subpath(child: Path, parent: Path) -> bool:
    """Return True if child equals parent or lies inside parent (Windows case-insensitive)."""
    try:
        nc = os.path.normcase(os.path.abspath(str(child)))
        np = os.path.normcase(os.path.abspath(str(parent)))
        if nc == np:
            return True
        return os.path.commonpath([nc, np]) == np
    except (OSError, ValueError):
        return False


def find_existing_echo_clips_dir(
    echo_settings_path: Path | None,
    medal_dir: Path,
    output_dir: Path,
) -> Path | None:
    """Return Echo's current clips_dir if it is a separate existing folder to port/merge."""
    echo_cfg = read_echo_settings(echo_settings_path)
    clips_dir = echo_cfg.get("clips_dir")
    if not isinstance(clips_dir, str) or not clips_dir.strip():
        return None
    p = Path(clips_dir.strip())
    if not p.is_dir():
        return None
    np = os.path.normcase(os.path.abspath(str(p)))
    nm = os.path.normcase(os.path.abspath(str(medal_dir)))
    no = os.path.normcase(os.path.abspath(str(output_dir)))
    if np == no or is_same_or_subpath(p, output_dir):
        return None
    if np == nm:
        # Scenario B: Echo currently points at Medal's folder; handled directly by load_medal_clips
        return None
    return p


def same_drive(a: Path, b: Path) -> bool:
    try:
        ra = Path(os.path.abspath(str(a)))
        rb = Path(os.path.abspath(str(b)))
        return ra.drive.lower() == rb.drive.lower()
    except OSError:
        return False


def get_free_bytes(path: Path) -> int:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    try:
        return shutil.disk_usage(cur).free
    except OSError:
        return 0


def format_bytes(num_bytes: int | float) -> str:
    n = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{n:.0f} {unit}"
            return f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} TB"


def running_target_processes(names: tuple[str, ...] = ("Medal.exe", "MedalEncoder.exe", "EchoClip.exe", "Echo.exe")) -> list[str]:
    if os.name != "nt":
        return []
    targets = {n.lower(): n for n in names}
    found: set[str] = set()
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **subprocess_kwargs(),
        )
        if out.returncode != 0:
            return []
        for row in csv.reader(io.StringIO(out.stdout)):
            if not row:
                continue
            proc = row[0].strip().lower()
            if proc in targets:
                found.add(targets[proc])
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted(found)
