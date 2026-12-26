from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

from .echo_meta import has_echo_clip_sidecars, read_echo_clip_sidecar_info, read_echo_library_meta
from .jsonb import decode_sqlite_jsonb
from .models import BookmarkInfo, ClipRecord
from .naming import _MEDAL_FILENAME_RE, clean_folder_name, resolve_game_name
from .paths import is_same_or_subpath

_MEDAL_ROOT_MARKERS = {"clips", "edits", "imported", "video-editor", ".thumbnails", "thumbnails"}
_MEDAL_STD_TOP_DIRS = {"clips", "edits", "imported", "video-editor"}
_UUID_RENDER_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)

SKIP_SCAN_DIRS = {
    "databases",
    "thumbnails",
    "thumbs",
    "temp",
    "tmp",
    "reels",
    "editor",
    "logs",
    "cache",
    "screenshots",
}
SCAN_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm"}


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    # URI read-only mode prevents locking or creating journal files on Medal's DB
    posix = db_path.resolve().as_posix()
    uri = f"file:{quote(posix)}?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        return sqlite3.connect(str(db_path), timeout=5.0)


def _clips_json_candidates(medal_db: Path | None) -> list[Path]:
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    candidates = [appdata / "Medal" / "store" / "clips.json"]
    if medal_db is not None:
        candidates.append(medal_db.parent / "store" / "clips.json")
    return candidates


def _load_clips_json_categories(medal_db: Path | None) -> dict[str, str]:
    cats: dict[str, str] = {}
    for cj_path in _clips_json_candidates(medal_db):
        if not cj_path.is_file():
            continue
        try:
            data = json.loads(cj_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        for val in data.values():
            if not isinstance(val, dict):
                continue
            content = val.get("Content")
            if not isinstance(content, dict):
                continue
            cat = content.get("category")
            if not isinstance(cat, dict):
                continue
            cid = cat.get("categoryId")
            cname = cat.get("categoryName")
            if isinstance(cid, str) and isinstance(cname, str) and cid and cname:
                cats.setdefault(cid, clean_folder_name(cname))
    return cats


def _load_legacy_clips_json(
    medal_dir: Path,
    cat_map: dict[str, str],
) -> tuple[list[tuple[str, Path, int, str | None, dict]], int]:
    """Fallback loader for older Medal installations using store/clips.json."""
    rows: list[tuple[str, Path, int, str | None, dict]] = []
    errors = 0
    for cj_path in _clips_json_candidates(None):
        if not cj_path.is_file():
            continue
        try:
            data = json.loads(cj_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            errors += 1
            continue
        if not isinstance(data, dict):
            continue
        for key, val in data.items():
            if not isinstance(val, dict):
                continue
            vp_str = val.get("FilePath")
            if not isinstance(vp_str, str) or not vp_str.strip():
                continue
            content = val.get("Content") if isinstance(val.get("Content"), dict) else {}
            cat = content.get("category") if isinstance(content.get("category"), dict) else {}
            cid = val.get("GameCategory") or content.get("categoryId") or cat.get("categoryId")
            cname = cat.get("categoryName")
            if isinstance(cid, str) and isinstance(cname, str) and cid and cname:
                cat_map.setdefault(cid, clean_folder_name(cname))

            raw_title = str(content.get("contentTitle") or val.get("GameTitle") or "").strip()
            created_at = int(val.get("TimeCreated") or 0)
            lid = str(val.get("uuid") or key)
            tp_str = val.get("Image") if isinstance(val.get("Image"), str) else None

            meta = {
                "title": raw_title,
                "clipDuration": content.get("videoLengthSeconds") or 0.0,
                "isFavorited": bool(val.get("isFavorited") or content.get("isFavorited")),
                "tags": content.get("tags") if isinstance(content.get("tags"), list) else [],
                "userTags": content.get("userTags") if isinstance(content.get("userTags"), list) else [],
                "collections": content.get("collections") if isinstance(content.get("collections"), list) else [],
                "bookmarks": content.get("bookmarks") if isinstance(content.get("bookmarks"), list) else [],
                "audioStreams": [],
                "recorder": {},
            }
            vp = Path(vp_str)
            # Only include legacy clips.json entries belonging to the selected medal_dir
            try:
                vp.resolve().relative_to(medal_dir.resolve())
            except ValueError:
                continue
            rows.append((lid, vp, Path(tp_str) if tp_str else None, created_at, str(cid) if cid else None, meta))

            if cid and cid not in cat_map:
                try:
                    parts = vp.resolve().relative_to(medal_dir.resolve()).parts
                except ValueError:
                    parts = vp.parts[-3:]
                if len(parts) >= 3 and parts[0].lower() == "clips":
                    cat_map[str(cid)] = clean_folder_name(parts[1])
        if rows:
            break
    return rows, errors


def _parse_collections(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            name = (item.get("name") or "").strip()
            if name and name not in out:
                out.append(name)
        elif isinstance(item, str) and item.strip():
            name = item.strip()
            if name not in out:
                out.append(name)
    return out


def _parse_tags(meta: dict) -> list[str]:
    tags: list[str] = []
    for key in ("tags", "userTags"):
        val = meta.get(key)
        if not isinstance(val, list):
            continue
        for item in val:
            if isinstance(item, str):
                t = item.strip()
            elif isinstance(item, dict):
                t = str(item.get("name") or item.get("label") or "").strip()
            else:
                continue
            if t and t not in tags:
                tags.append(t)
    return tags


def _parse_bookmarks(raw: object) -> list[BookmarkInfo]:
    if not isinstance(raw, list):
        return []
    out: list[BookmarkInfo] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        t = item.get("time")
        name = str(item.get("name") or "").strip()
        if t is None or not name:
            continue
        try:
            tf = float(t)
        except (TypeError, ValueError):
            continue
        if tf < 0:
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        out.append(BookmarkInfo(time=tf, name=name, data=data))
    out.sort(key=lambda b: b.time)
    return out


def _recover_relocated_path(vp: Path, medal_dir: Path) -> Path | None:
    """If a user moved their Medal folder, try matching relative Clips/Edits/Imported subpath."""
    parts = vp.parts
    for i, part in enumerate(parts):
        if part.lower() in _MEDAL_ROOT_MARKERS:
            candidate = medal_dir.joinpath(*parts[i:])
            if candidate.is_file():
                return candidate
    return None


def _decode_metadata_blob(meta_raw: object) -> dict | None:
    if isinstance(meta_raw, dict):
        return meta_raw
    if isinstance(meta_raw, (bytes, bytearray, memoryview)):
        raw = bytes(meta_raw)
        # Try pure-Python SQLite JSONB decoder first (needed on SQLite < 3.45)
        try:
            decoded = decode_sqlite_jsonb(raw)
            if isinstance(decoded, dict):
                return decoded
        except (ValueError, UnicodeDecodeError):
            pass
        try:
            decoded = json.loads(raw.decode("utf-8", errors="replace"))
            return decoded if isinstance(decoded, dict) else {}
        except json.JSONDecodeError:
            return None
    if isinstance(meta_raw, str):
        try:
            decoded = json.loads(meta_raw)
            return decoded if isinstance(decoded, dict) else {}
        except json.JSONDecodeError:
            return None
    return {}


def _read_metadata_json(conn: sqlite3.Connection) -> list[tuple]:
    cur = conn.cursor()
    # Try SQLite's built-in json(metadata) for JSONB blobs (SQLite 3.45+)
    try:
        return cur.execute(
            "SELECT local_content_id, video_path, thumbnail_path, created_at, category_id, json(metadata) "
            "FROM contents WHERE video_path IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        # Fallback for SQLite < 3.45 (Python 3.11 / early 3.12): decode JSONB in Python
        try:
            return cur.execute(
                "SELECT local_content_id, video_path, thumbnail_path, created_at, category_id, metadata "
                "FROM contents WHERE video_path IS NOT NULL"
            ).fetchall()
        except sqlite3.OperationalError:
            # Minimal schema fallback (e.g. older DB without thumbnail_path column)
            rows = cur.execute(
                "SELECT local_content_id, video_path, created_at, category_id, metadata "
                "FROM contents WHERE video_path IS NOT NULL"
            ).fetchall()
            return [(lid, vp, None, ca, cat, m) for lid, vp, ca, cat, m in rows]


def _resolve_thumbnail_path(tp: Path | None, vp: Path, medal_dir: Path) -> Path | None:
    if tp is not None:
        if tp.is_file():
            return tp
        rec = _recover_relocated_path(tp, medal_dir)
        if rec is not None:
            return rec
    stem = vp.stem
    for folder in (".Thumbnails", "Thumbnails"):
        cand = medal_dir / folder / f"{stem}.jpg"
        if cand.is_file():
            return cand
    return None


def load_medal_clips(
    medal_dir: Path,
    medal_db: Path | None,
    include_unindexed: bool = True,
    exclude_dirs: list[Path] | None = None,
) -> tuple[list[ClipRecord], dict[str, int]]:
    """Read Medal DB (strictly read-only) or legacy clips.json, plus optional unindexed files."""
    records: list[ClipRecord] = []
    seen_paths: set[str] = set()
    stats = {
        "db_rows": 0,
        "db_existing": 0,
        "db_missing": 0,
        "unindexed": 0,
        "db_errors": 0,
    }

    cat_map = _load_clips_json_categories(medal_db)
    raw_rows: list[tuple[str, Path, Path | None, int, str | None, dict]] = []

    if medal_db is not None and medal_db.is_file():
        conn = _connect_readonly(medal_db)
        try:
            rows = _read_metadata_json(conn)
        finally:
            conn.close()

        stats["db_rows"] = len(rows)
        for row in rows:
            if len(row) == 6:
                lid, vp_str, tp_str, created_at, cat_id, meta_raw = row
            else:
                lid, vp_str, created_at, cat_id, meta_raw = row
                tp_str = None
            if not vp_str:
                continue
            vp = Path(vp_str)
            tp = Path(tp_str) if tp_str else None
            meta = _decode_metadata_blob(meta_raw)
            if meta is None:
                stats["db_errors"] += 1
                meta = {}

            raw_rows.append((str(lid), vp, tp, int(created_at or 0), cat_id, meta))

            if cat_id and cat_id not in cat_map:
                try:
                    parts = vp.resolve().relative_to(medal_dir.resolve()).parts
                except ValueError:
                    parts = vp.parts[-3:]
                if len(parts) >= 3 and parts[0].lower() == "clips":
                    cat_map[cat_id] = clean_folder_name(parts[1])
    else:
        raw_rows, leg_errs = _load_legacy_clips_json(medal_dir, cat_map)
        stats["db_rows"] = len(raw_rows)
        stats["db_errors"] += leg_errs

    for lid, vp, tp, created_at, cat_id, meta in raw_rows:
        if not vp.is_file():
            recovered = _recover_relocated_path(vp, medal_dir)
            if recovered is None:
                stats["db_missing"] += 1
                continue
            vp = recovered
        norm = os.path.normcase(os.path.abspath(str(vp)))
        seen_paths.add(norm)
        stats["db_existing"] += 1

        st = vp.stat()
        recorder = meta.get("recorder") if isinstance(meta.get("recorder"), dict) else {}
        raw_title = str(meta.get("title") or "").strip()
        game, is_edit = resolve_game_name(vp, medal_dir, cat_id, cat_map, raw_title, recorder)

        try:
            rel_folder = str(vp.parent.resolve().relative_to(medal_dir.resolve())).replace("\\", "/")
            if rel_folder == ".":
                rel_folder = ""
        except ValueError:
            rel_folder = ""

        dur = 0.0
        try:
            dur = float(meta.get("clipDuration") or 0.0)
        except (TypeError, ValueError):
            dur = 0.0

        db_audio = meta.get("audioStreams") if isinstance(meta.get("audioStreams"), list) else []
        db_audio = [a for a in db_audio if isinstance(a, dict)]

        records.append(
            ClipRecord(
                content_id=lid,
                source_path=vp,
                rel_folder=rel_folder,
                game=game,
                raw_title=raw_title,
                created_at=created_at if created_at > 0 else int(st.st_mtime),
                mtime=st.st_mtime,
                size_bytes=st.st_size,
                duration=dur,
                is_edit=is_edit,
                is_favorited=bool(meta.get("isFavorited")),
                tags=_parse_tags(meta),
                collections=_parse_collections(meta.get("collections")),
                bookmarks=_parse_bookmarks(meta.get("bookmarks")),
                db_audio_streams=db_audio,
                recorder_process=str(recorder.get("processName") or ""),
                mic_device_name=str(recorder.get("microphoneDeviceName") or ""),
                thumbnail_path=_resolve_thumbnail_path(tp, vp, medal_dir),
                from_db=True,
            )
        )

    if include_unindexed and medal_dir.is_dir():
        excludes = [d for d in (exclude_dirs or []) if d is not None]
        medal_thumbs = medal_dir / ".thumbs"
        echo_meta, echo_favs = read_echo_library_meta(medal_thumbs) if medal_thumbs.is_dir() else ({}, set())

        for root, dirs, files in os.walk(medal_dir):
            root_path = Path(root)
            rel_root = root_path.relative_to(medal_dir)
            if len(rel_root.parts) == 0:
                dirs[:] = [
                    d
                    for d in dirs
                    if not d.startswith(".")
                    and d.lower() not in SKIP_SCAN_DIRS
                    and not any(is_same_or_subpath(root_path / d, ex) for ex in excludes)
                ]
            else:
                dirs[:] = [
                    d
                    for d in dirs
                    if not d.startswith(".")
                    and not any(is_same_or_subpath(root_path / d, ex) for ex in excludes)
                ]

            for fname in files:
                fp = root_path / fname
                if fp.suffix.lower() not in SCAN_VIDEO_EXTS:
                    continue
                low_name = fname.lower()
                if ".tmp" in low_name or ".part" in low_name or low_name.endswith(".medal_bak") or ".echo_tmp" in low_name:
                    continue
                norm = os.path.normcase(os.path.abspath(str(fp)))
                if norm in seen_paths:
                    continue
                seen_paths.add(norm)
                stats["unindexed"] += 1

                st = fp.stat()
                rel_folder = str(fp.parent.relative_to(medal_dir)).replace("\\", "/")
                if rel_folder == ".":
                    rel_folder = ""
                top_dir = rel_root.parts[0].lower() if rel_root.parts else ""

                is_medal_name = bool(_MEDAL_FILENAME_RE.match(fname))
                is_uuid_render = bool(_UUID_RENDER_RE.match(fp.stem))
                has_echo_meta = (
                    (medal_thumbs.is_dir() and has_echo_clip_sidecars(medal_thumbs, fp.stem))
                    or fp.stem in echo_meta
                    or fp.stem in echo_favs
                )

                if not is_medal_name and not is_uuid_render and (has_echo_meta or top_dir not in _MEDAL_STD_TOP_DIRS):
                    # Likely recorded natively by Echo while pointing at the Medal folder
                    dur, marks, echo_thumb = read_echo_clip_sidecar_info(medal_thumbs, fp.stem)
                    tags, note = echo_meta.get(fp.stem, ([], ""))
                    game = rel_folder.split("/")[0] if rel_folder else "Clips"
                    thumb = echo_thumb or _resolve_thumbnail_path(None, fp, medal_dir)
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
                            is_edit=False,
                            is_favorited=(fp.stem in echo_favs),
                            tags=list(tags),
                            bookmarks=marks,
                            thumbnail_path=thumb,
                            from_db=False,
                            source_kind="echo",
                            echo_source_dir=medal_dir,
                            note=note,
                        )
                    )
                else:
                    raw_title = fp.stem if (not is_medal_name and not is_uuid_render) else ""
                    game, is_edit = resolve_game_name(fp, medal_dir, None, cat_map, raw_title, {})
                    records.append(
                        ClipRecord(
                            content_id=f"fs:{rel_folder}/{fname}".lower(),
                            source_path=fp,
                            rel_folder=rel_folder,
                            game=game,
                            raw_title=raw_title,
                            created_at=int(st.st_mtime),
                            mtime=st.st_mtime,
                            size_bytes=st.st_size,
                            duration=0.0,
                            is_edit=is_edit,
                            thumbnail_path=_resolve_thumbnail_path(None, fp, medal_dir),
                            from_db=False,
                        )
                    )

    records.sort(key=lambda r: (r.created_at, r.source_path.name.lower()), reverse=True)
    return records, stats
