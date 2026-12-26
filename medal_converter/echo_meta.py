from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

from .models import BookmarkInfo, ClipRecord
from .paths import is_same_or_subpath

SETTINGS_BACKUP_SUFFIX = ".pre_medalconverter.bak"
_SHARING_VIOLATION_WINERRORS = {5, 32, 33}
_ECHO_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm"}
_ECHO_KNOWN_SIDECAR_SUFFIXES = (
    ".jpg",
    ".card720.jpg",
    ".scrub.jpg",
    ".dur",
    ".marks.json",
    ".deaths.json",
    ".edsound.json",
    ".project.json",
    ".captions.json",
    ".srt",
    ".vtt",
)
_SAFE_SIDECAR_SUFFIX_RE = re.compile(r"\.[a-z0-9]+(?:\.[a-z0-9]+)?")
_LIBRARY_META_FILES = {
    "meta.json",
    "favorites.json",
    "opened.json",
    "cloud.json",
    "cloud.json.bak",
    "cloud_tidy.txt",
    "medal_echo_sync.json",
}


def _is_retryable_fs_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _SHARING_VIOLATION_WINERRORS


def write_text_atomic(path: Path, text: str, retries: int = 8, delay_s: float = 0.15) -> None:
    """Atomically write UTF-8 text WITHOUT BOM (required by Echo's serde_json parser)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        for attempt in range(retries):
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                if attempt < retries - 1 and _is_retryable_fs_error(exc):
                    time.sleep(delay_s)
                    continue
                raise
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_json_atomic(path: Path, data: object, indent: int | None = None) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    write_text_atomic(path, text)


def medal_bookmark_to_echo(bm: BookmarkInfo) -> dict | float:
    """Map Medal bookmark names across popular games to Echo's marks.slint / autoclip icon kinds."""
    name = bm.name.strip()
    low = name.lower()
    t = round(float(bm.time), 2)

    # Plain manual bookmarks serialize as a bare float (yellow triangle in Echo)
    if low in ("bookmark", "manual bookmark"):
        return t

    if "headshot" in low or low == "head":
        kind, label = "headshot", name
    elif low in ("ace", "5k", "penta kill", "pentakill", "rampage", "team wipe"):
        kind, label = "ace", name
    elif low in ("2k", "3k", "4k"):
        kind, label = "multi", name.upper()
    elif any(k in low for k in ("double kill", "triple kill", "quad kill", "quadra kill", "ultra kill", "multi-kill", "multikill")):
        kind, label = "multi", name
    elif "knife" in low:
        kind, label = "knife", "Knife Kill"
    elif "zeus" in low:
        kind, label = "zeus", "Zeus Kill"
    elif low in ("death", "died", "you died"):
        kind, label = "death", "Death"
    elif "assist" in low:
        kind, label = "assist", "Assist"
    elif any(k in low for k in ("clutch", "victory", "win")):
        kind, label = "trophy", name
    elif "epic save" in low:
        kind, label = "epic", "Epic Save"
    elif low == "save":
        kind, label = "save", "Save"
    elif "hat trick" in low:
        kind, label = "hat", "Hat Trick"
    elif "goal" in low:
        kind, label = "ball", "Goal"
    elif "demolition" in low or low == "demo":
        kind, label = "demo", name
    elif "steal" in low:
        kind, label = "gem", name
    elif "achievement" in low or "challenge" in low:
        ach = str((bm.data or {}).get("achievementName") or "").strip()
        kind, label = "medal", ach or name
    elif "advancement" in low:
        kind, label = "star", name
    elif low in ("kill", "first blood"):
        kind, label = "kill", name
    else:
        kind, label = "event", name

    return {"t": t, "k": kind, "l": label}


def _mark_time(entry: dict | float) -> float:
    return float(entry["t"]) if isinstance(entry, dict) else float(entry)


def write_clip_sidecars(
    thumbs_dir: Path,
    stem: str,
    clip: ClipRecord,
    write_marks: bool = True,
    duration_override: float | None = None,
) -> None:
    """Write Echo sidecar files (.dur, .marks.json, .deaths.json) and clear stale .edsound.json."""
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    dur = duration_override if (duration_override and duration_override > 0) else clip.duration
    if dur and dur > 0:
        write_text_atomic(thumbs_dir / f"{stem}.dur", f"{dur:.3f}")

    if write_marks and clip.bookmarks:
        echo_marks = [medal_bookmark_to_echo(b) for b in clip.bookmarks if b.time >= 0]
        echo_marks.sort(key=_mark_time)
        if echo_marks:
            write_json_atomic(thumbs_dir / f"{stem}.marks.json", echo_marks)

        deaths = sorted(
            round(float(b.time), 2)
            for b in clip.bookmarks
            if b.time >= 0 and b.name.strip().lower() in ("death", "died", "you died")
        )
        if deaths:
            write_json_atomic(thumbs_dir / f"{stem}.deaths.json", deaths)

    # Force Echo to re-read the new track handler_name labels when opening in the Editor
    stale_edsound = thumbs_dir / f"{stem}.edsound.json"
    if stale_edsound.exists():
        stale_edsound.unlink(missing_ok=True)


def _link_or_copy_file(src: Path, dst: Path) -> bool:
    if dst.is_file() or not src.is_file():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
        return True
    except OSError:
        try:
            shutil.copy2(src, dst)
            return True
        except OSError:
            return False


def link_or_copy_thumbnail(
    clip: ClipRecord,
    medal_dir: Path,
    thumbs_dir: Path,
    stem: str,
) -> bool:
    """Hardlink (0 extra bytes) Medal's existing .jpg thumbnail into Echo's .thumbs/ folder."""
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    linked = False
    if clip.thumbnail_path is not None:
        linked = _link_or_copy_file(clip.thumbnail_path, thumbs_dir / f"{stem}.jpg")

    # Also reuse Echo's own scrub strip if the clip was previously opened in Medal's folder
    orig_scrub = medal_dir / ".thumbs" / f"{clip.source_path.stem}.scrub.jpg"
    if orig_scrub.is_file():
        _link_or_copy_file(orig_scrub, thumbs_dir / f"{stem}.scrub.jpg")
    return linked


def _read_json_safe(path: Path, default):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def read_echo_library_meta(thumbs_dir: Path) -> tuple[dict[str, tuple[list[str], str]], set[str]]:
    """Read Echo's library-wide meta.json (stem -> (tags, note)) and favorites.json."""
    meta_out: dict[str, tuple[list[str], str]] = {}
    fav_out: set[str] = set()
    if not thumbs_dir.is_dir():
        return meta_out, fav_out

    raw_meta = _read_json_safe(thumbs_dir / "meta.json", {})
    if isinstance(raw_meta, dict):
        for stem, entry in raw_meta.items():
            if not isinstance(stem, str) or not isinstance(entry, dict):
                continue
            tags_raw = entry.get("tags")
            tags = [str(t).strip() for t in tags_raw if isinstance(t, str) and str(t).strip()] if isinstance(tags_raw, list) else []
            note = str(entry.get("note") or "").strip()
            if tags or note:
                meta_out[stem] = (tags, note)

    raw_favs = _read_json_safe(thumbs_dir / "favorites.json", [])
    if isinstance(raw_favs, list):
        for stem in raw_favs:
            if isinstance(stem, str) and stem.strip():
                fav_out.add(stem)

    return meta_out, fav_out


def read_echo_clip_sidecar_info(thumbs_dir: Path, stem: str) -> tuple[float, list[BookmarkInfo], Path | None]:
    """Read duration, bookmarks (for preview counts), and thumbnail path from Echo sidecars."""
    if not thumbs_dir.is_dir():
        return 0.0, [], None

    dur = 0.0
    dur_path = thumbs_dir / f"{stem}.dur"
    if dur_path.is_file():
        try:
            val = float(dur_path.read_text(encoding="utf-8-sig").strip())
            if val > 0:
                dur = val
        except (OSError, ValueError):
            dur = 0.0

    marks: list[BookmarkInfo] = []
    marks_path = thumbs_dir / f"{stem}.marks.json"
    raw_marks = _read_json_safe(marks_path, [])
    if isinstance(raw_marks, list):
        for item in raw_marks:
            if isinstance(item, (int, float)):
                t = float(item)
                if t >= 0:
                    marks.append(BookmarkInfo(time=t, name="Bookmark"))
            elif isinstance(item, dict) and "t" in item:
                try:
                    t = float(item["t"])
                except (TypeError, ValueError):
                    continue
                if t >= 0:
                    lbl = str(item.get("l") or item.get("k") or "Bookmark").strip() or "Bookmark"
                    marks.append(BookmarkInfo(time=t, name=lbl))
        marks.sort(key=lambda b: b.time)

    thumb_path = thumbs_dir / f"{stem}.jpg"
    thumb: Path | None = thumb_path if thumb_path.is_file() else None
    return dur, marks, thumb


def has_echo_clip_sidecars(thumbs_dir: Path, stem: str) -> bool:
    """Return True if any Echo per-clip sidecar file exists for stem."""
    if not thumbs_dir.is_dir():
        return False
    for suffix in (
        ".marks.json",
        ".deaths.json",
        ".edsound.json",
        ".project.json",
        ".card720.jpg",
        ".scrub.jpg",
        ".dur",
        ".jpg",
    ):
        if (thumbs_dir / f"{stem}{suffix}").is_file():
            return True
    return False


def copy_echo_clip_sidecars(
    src_thumbs_dir: Path,
    orig_stem: str,
    dst_thumbs_dir: Path,
    target_stem: str,
) -> int:
    """Hardlink/copy all Echo per-clip sidecars for orig_stem without deleting or overwriting."""
    if not src_thumbs_dir.is_dir():
        return 0
    dst_thumbs_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"{orig_stem}."
    copied = 0
    handled_names: set[str] = set()

    # Fast direct lookup for well-known Echo sidecar suffixes
    for suffix in _ECHO_KNOWN_SIDECAR_SUFFIXES:
        src = src_thumbs_dir / f"{orig_stem}{suffix}"
        if src.is_file():
            handled_names.add(src.name.lower())
            if _link_or_copy_file(src, dst_thumbs_dir / f"{target_stem}{suffix}"):
                copied += 1

    # Also catch any extra safe per-clip sidecars (e.g. future Echo extensions)
    try:
        entries = list(os.scandir(src_thumbs_dir))
    except OSError:
        return copied

    for entry in entries:
        if not entry.is_file():
            continue
        name = entry.name
        low_name = name.lower()
        if low_name in handled_names or low_name in _LIBRARY_META_FILES:
            continue
        if not name.startswith(prefix):
            continue
        suffix = name[len(orig_stem) :]
        low_suffix = suffix.lower()
        if ".tmp" in low_suffix or low_suffix.endswith(".bak"):
            continue
        if not _SAFE_SIDECAR_SUFFIX_RE.fullmatch(low_suffix):
            continue
        if _link_or_copy_file(Path(entry.path), dst_thumbs_dir / f"{target_stem}{suffix}"):
            copied += 1

    return copied


def load_existing_echo_clips(
    echo_dir: Path,
    seen_paths: set[str],
    seen_inodes: set[tuple[int, int]],
    exclude_dirs: list[Path] | None = None,
) -> tuple[list[ClipRecord], int]:
    """Scan an existing Echo clips directory and build native ClipRecord entries."""
    if not echo_dir.is_dir():
        return [], 0

    thumbs_dir = echo_dir / ".thumbs"
    meta_map, fav_set = read_echo_library_meta(thumbs_dir)
    records: list[ClipRecord] = []
    excludes = [d for d in (exclude_dirs or []) if d is not None]

    for root, dirs, files in os.walk(echo_dir):
        root_path = Path(root)
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".") and not any(is_same_or_subpath(root_path / d, ex) for ex in excludes)
        ]

        for fname in files:
            fp = root_path / fname
            if fp.suffix.lower() not in _ECHO_VIDEO_EXTS:
                continue
            low_name = fname.lower()
            if ".tmp" in low_name or ".part" in low_name or low_name.endswith(".medal_bak") or ".echo_tmp" in low_name:
                continue
            norm = os.path.normcase(os.path.abspath(str(fp)))
            if norm in seen_paths:
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            ino_key = (st.st_dev, st.st_ino)
            if st.st_ino != 0 and ino_key in seen_inodes:
                continue

            seen_paths.add(norm)
            if st.st_ino != 0:
                seen_inodes.add(ino_key)

            try:
                rel_folder = str(fp.parent.resolve().relative_to(echo_dir.resolve())).replace("\\", "/")
                if rel_folder == ".":
                    rel_folder = ""
            except ValueError:
                rel_folder = ""

            game = rel_folder.split("/")[0] if rel_folder else "Echo"
            dur, marks, thumb = read_echo_clip_sidecar_info(thumbs_dir, fp.stem)
            tags, note = meta_map.get(fp.stem, ([], ""))

            records.append(
                ClipRecord(
                    content_id=f"echo:{rel_folder}/{fname}".lower(),
                    source_path=fp,
                    rel_folder=rel_folder,
                    game=game,
                    raw_title=fp.stem,
                    created_at=int(st.st_mtime),
                    mtime=st.st_mtime,
                    size_bytes=st.st_size,
                    duration=dur,
                    is_favorited=(fp.stem in fav_set),
                    tags=list(tags),
                    bookmarks=marks,
                    thumbnail_path=thumb,
                    from_db=False,
                    source_kind="echo",
                    echo_source_dir=echo_dir,
                    note=note,
                )
            )

    records.sort(key=lambda r: (r.created_at, r.source_path.name.lower()), reverse=True)
    return records, len(records)


def merge_library_meta(
    thumbs_dir: Path,
    meta_updates: dict[str, tuple[list[str], str]],
    fav_stems: list[str],
) -> None:
    """Safely merge tags/notes into meta.json and starred clips into favorites.json."""
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    if meta_updates:
        meta_path = thumbs_dir / "meta.json"
        existing = _read_json_safe(meta_path, {})
        if not isinstance(existing, dict):
            existing = {}

        changed = False
        for stem, (new_tags, new_note) in meta_updates.items():
            clean_new_tags = [t.strip() for t in new_tags if t and t.strip()]
            note = (new_note or "").strip()
            if not clean_new_tags and not note:
                continue

            entry = existing.get(stem)
            if not isinstance(entry, dict):
                entry = {}

            old_tags = entry.get("tags") if isinstance(entry.get("tags"), list) else []
            merged_tags: list[str] = []
            for t in [*old_tags, *clean_new_tags]:
                if isinstance(t, str) and t.strip() and t.strip() not in merged_tags:
                    merged_tags.append(t.strip())

            old_note = str(entry.get("note") or "").strip()
            entry["tags"] = merged_tags
            entry["note"] = old_note or note
            existing[stem] = entry
            changed = True

        if changed:
            write_json_atomic(meta_path, existing)

    if fav_stems:
        fav_path = thumbs_dir / "favorites.json"
        existing_favs = _read_json_safe(fav_path, [])
        if not isinstance(existing_favs, list):
            existing_favs = []
        changed = False
        for stem in fav_stems:
            if stem and stem not in existing_favs:
                existing_favs.append(stem)
                changed = True
        if changed:
            write_json_atomic(fav_path, existing_favs)


def settings_backup_path(settings_path: Path) -> Path:
    return settings_path.with_name(settings_path.name + SETTINGS_BACKUP_SUFFIX)


def update_echo_clips_dir(settings_path: Path, new_clips_dir: Path) -> Path:
    """Atomically switch Echo's clips_dir with a one-time backup of original settings.json."""
    if not settings_path.is_file():
        raise FileNotFoundError(f"Echo settings.json not found: {settings_path}")

    backup = settings_backup_path(settings_path)
    if not backup.exists():
        shutil.copy2(settings_path, backup)

    data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Echo settings.json has an unexpected JSON format.")

    data["clips_dir"] = str(new_clips_dir)
    write_json_atomic(settings_path, data, indent=2)
    return backup


def restore_echo_clips_dir(settings_path: Path) -> str | None:
    """Restore original clips_dir from backup while keeping other Echo settings intact."""
    backup = settings_backup_path(settings_path)
    if not backup.is_file() or not settings_path.is_file():
        return None

    bak_data = json.loads(backup.read_text(encoding="utf-8-sig"))
    orig_dir = bak_data.get("clips_dir")
    if not isinstance(orig_dir, str) or not orig_dir:
        return None

    cur_data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    cur_data["clips_dir"] = orig_dir
    write_json_atomic(settings_path, cur_data, indent=2)
    return orig_dir
