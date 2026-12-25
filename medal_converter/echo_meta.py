from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .models import BookmarkInfo, ClipRecord

SETTINGS_BACKUP_SUFFIX = ".pre_medalconverter.bak"


def write_text_atomic(path: Path, text: str) -> None:
    """Atomically write UTF-8 text WITHOUT BOM (required by Echo's serde_json parser)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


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
