from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from .audio import SilenceCache, is_already_echo_7track, plan_audio_tracks, probe_streams, remux_to_echo_7tracks
from .echo_meta import (
    copy_echo_clip_sidecars,
    link_or_copy_thumbnail,
    load_existing_echo_clips,
    merge_library_meta,
    write_clip_sidecars,
    write_json_atomic,
    write_text_atomic,
)
from .medal_db import SCAN_VIDEO_EXTS, load_medal_clips
from .models import ClipPlan, ClipRecord, ConvertOptions, ConvertResult
from .mp4box import inspect_mp4
from .naming import build_stem, deduplicate_stems
from .paths import find_existing_echo_clips_dir, get_free_bytes, is_same_or_subpath, read_echo_my_apps, same_drive

SYNC_STATE_FILENAME = "medal_echo_sync.json"
_SHARING_VIOLATION_WINERRORS = {5, 32, 33}

ProgressCb = Callable[[int, int, str], None]
LogCb = Callable[[str], None]


def sync_state_path(output_dir: Path) -> Path:
    return output_dir / ".thumbs" / SYNC_STATE_FILENAME


def load_sync_state(output_dir: Path) -> dict[str, dict]:
    p = sync_state_path(output_dir)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_sync_state(output_dir: Path, state: dict[str, dict]) -> None:
    write_json_atomic(sync_state_path(output_dir), state, indent=2)


def _is_retryable_fs_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _SHARING_VIOLATION_WINERRORS


def _replace_patient(src: Path, dst: Path, retries: int = 10, delay_s: float = 0.25) -> None:
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if attempt < retries - 1 and _is_retryable_fs_error(exc):
                time.sleep(delay_s)
                continue
            raise


def _link_or_copy(src: Path, dst: Path, retries: int = 10, delay_s: float = 0.25) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        try:
            if os.path.samefile(src, dst):
                return "hardlink"
        except OSError:
            pass
        for attempt in range(retries):
            try:
                dst.unlink()
                break
            except OSError as exc:
                if attempt < retries - 1 and _is_retryable_fs_error(exc):
                    time.sleep(delay_s)
                    continue
                raise
    try:
        os.link(src, dst)
        return "hardlink"
    except OSError:
        shutil.copy2(src, dst)
        return "copy"


def _restore_timestamps(path: Path, mtime: float) -> None:
    try:
        os.utime(path, (mtime, mtime))
    except OSError:
        pass


def _estimate_extra_bytes(action: str, size_bytes: int, keep_backup: bool) -> int:
    if action in ("hardlink", "skip_synced"):
        return 0
    if action == "remux_inplace_hardlink":
        overhead = max(64 * 1024, int(size_bytes * 0.015))
        return overhead + (size_bytes if keep_backup else 0)
    return int(size_bytes * 1.015)


def _validate_paths(options: ConvertOptions) -> None:
    nm = os.path.normcase(os.path.abspath(str(options.medal_dir)))
    no = os.path.normcase(os.path.abspath(str(options.output_dir)))
    if nm == no:
        raise ValueError(
            "Echo output folder cannot be the same as the Medal clips folder. "
            "Please pick a separate folder (e.g. Echo_Clips)."
        )


def _collect_reserved_output_stems(output_dir: Path, sync_state: dict[str, dict]) -> set[str]:
    """Collect stems of video files in output_dir NOT managed by medal_echo_sync.json."""
    reserved: set[str] = set()
    if not output_dir.is_dir():
        return reserved
    synced_rels = {
        os.path.normcase(str(v["target_rel"]).replace("/", os.sep))
        for v in sync_state.values()
        if isinstance(v, dict) and v.get("target_rel")
    }
    for root, dirs, files in os.walk(output_dir):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            fp = root_path / fname
            if fp.suffix.lower() not in SCAN_VIDEO_EXTS:
                continue
            low_name = fname.lower()
            if ".tmp" in low_name or ".part" in low_name or ".echo_tmp" in low_name:
                continue
            try:
                rel_norm = os.path.normcase(str(fp.relative_to(output_dir)))
            except ValueError:
                continue
            if rel_norm not in synced_rels:
                reserved.add(fp.stem.lower())
    return reserved


def _plan_single_clip(
    clip: ClipRecord,
    options: ConvertOptions,
    my_apps: list[dict],
    sync_state: dict[str, dict],
    cross_drive: bool,
    do_probe: bool,
) -> ClipPlan:
    warnings: list[str] = []
    cross_drive_clip = not same_drive(clip.source_path, options.output_dir)

    if clip.source_kind == "echo":
        track_summary = "Echo native"
        if do_probe and clip.source_path.suffix.lower() in {".mp4", ".m4v", ".mov"}:
            parsed = inspect_mp4(clip.source_path)
            if parsed is not None:
                clip.probed_streams = parsed.audio_streams
                if clip.duration <= 0 and parsed.duration > 0:
                    clip.duration = parsed.duration
                count = len(parsed.audio_streams)
                track_summary = f"Echo native · {count} track{'s' if count != 1 else ''}"
        elif clip.probed_streams is not None:
            count = len(clip.probed_streams)
            track_summary = f"Echo native · {count} track{'s' if count != 1 else ''}"

        target_folder = clip.rel_folder
        target_stem = build_stem(clip, keep_emojis=options.keep_emojis, append_date=options.append_date)
        ext = clip.source_path.suffix.lower() or ".mp4"
        target_dir = options.output_dir / target_folder if target_folder else options.output_dir
        target_path = target_dir / f"{target_stem}{ext}"

        action = "copy" if cross_drive_clip else "hardlink"
        if cross_drive_clip:
            warnings.append("Existing Echo folder is on a different drive — copying instead of hardlinking")

        already_synced = False
        entry = sync_state.get(clip.content_id)
        if isinstance(entry, dict) and entry.get("target_rel"):
            prev_path = options.output_dir / entry["target_rel"]
            if prev_path.is_file():
                if not cross_drive_clip:
                    try:
                        if os.path.samefile(clip.source_path, prev_path):
                            already_synced = True
                    except OSError:
                        pass
                else:
                    try:
                        prev_sz = int(entry.get("source_size") or -1)
                        prev_mt = float(entry.get("source_mtime") or 0.0)
                        if prev_sz == clip.size_bytes and abs(prev_mt - clip.mtime) < 2.0:
                            already_synced = True
                    except (TypeError, ValueError):
                        pass
                if already_synced:
                    target_path = prev_path
                    target_stem = prev_path.stem
                    target_folder = entry.get("target_folder", target_folder)
                    action = "skip_synced"
        elif target_path.is_file():
            try:
                if os.path.samefile(clip.source_path, target_path):
                    already_synced = True
                    action = "skip_synced"
            except OSError:
                pass

        is_hardlinked = False
        actual_extra_bytes = 0
        if already_synced:
            try:
                is_hardlinked = os.path.samefile(clip.source_path, target_path)
            except OSError:
                is_hardlinked = False
            if not is_hardlinked:
                try:
                    actual_extra_bytes = target_path.stat().st_size
                except OSError:
                    actual_extra_bytes = clip.size_bytes
        is_echo_7track = bool(clip.probed_streams and is_already_echo_7track(clip.probed_streams))

        extra_bytes = 0 if already_synced else (clip.size_bytes if action == "copy" else 0)
        return ClipPlan(
            clip=clip,
            target_folder=target_folder,
            target_stem=target_stem,
            target_path=target_path,
            action=action,
            needs_remux=False,
            track_summary=track_summary,
            slots=[],
            estimated_extra_bytes=extra_bytes,
            already_synced=already_synced,
            is_hardlinked=is_hardlinked,
            is_echo_7track=is_echo_7track,
            actual_extra_bytes=actual_extra_bytes,
            warnings=warnings,
        )

    if do_probe:
        try:
            streams, probed_dur = probe_streams(options.ffprobe_path, clip.source_path)
            clip.probed_streams = streams
            if clip.duration <= 0 and probed_dur > 0:
                clip.duration = probed_dur
        except Exception as exc:  # noqa: BLE001
            clip.probed_streams = []
            warnings.append(f"probe error: {exc}")

    if clip.probed_streams is not None and len(clip.probed_streams) > 0:
        needs_remux, slots, track_summary = plan_audio_tracks(
            clip.probed_streams,
            clip.db_audio_streams,
            my_apps,
            clip.recorder_process,
            clip.mic_device_name,
        )
    elif clip.db_audio_streams:
        count = len(clip.db_audio_streams)
        if count <= 1:
            needs_remux, slots, track_summary = False, [], f"{count} track (DB estimate)"
        elif count == 3 and [str(a.get("title", "")).lower() for a in clip.db_audio_streams] == ["all audio", "game", "mic"]:
            needs_remux, slots, track_summary = False, [], "3 tracks: Mix, Game, Mic (DB estimate)"
        else:
            needs_remux, slots, track_summary = True, [], f"{count}→7 tracks (DB estimate)"
    else:
        needs_remux, slots, track_summary = False, [], "Unprobed (skip --no-probe)"

    target_folder = clip.game or ""
    target_stem = build_stem(clip, keep_emojis=options.keep_emojis, append_date=options.append_date)
    ext = clip.source_path.suffix.lower() or ".mp4"
    target_dir = options.output_dir / target_folder if target_folder else options.output_dir
    target_path = target_dir / f"{target_stem}{ext}"

    if needs_remux:
        if options.mode == "inplace":
            action = "remux_inplace_hardlink" if not cross_drive_clip else "remux_copy"
        else:
            action = "remux_copy"
    else:
        action = "copy" if cross_drive_clip else "hardlink"

    if cross_drive_clip and action == "copy":
        warnings.append("Output folder is on a different drive — copying instead of hardlinking")

    already_synced = False
    entry = sync_state.get(clip.content_id)
    if isinstance(entry, dict):
        prev_rel = entry.get("target_rel")
        if prev_rel:
            prev_path = options.output_dir / prev_rel
            if prev_path.is_file():
                if options.mode == "inplace" and not cross_drive_clip:
                    # Only treat as synced if BOTH already Echo-compliant AND actually hardlinked (0 extra GB)
                    try:
                        linked = os.path.samefile(clip.source_path, prev_path)
                    except OSError:
                        linked = False
                    if not needs_remux and linked:
                        already_synced = True
                else:
                    prev_mode = entry.get("mode")
                    if not needs_remux or prev_mode in ("safe", "inplace"):
                        already_synced = True

                if already_synced:
                    target_path = prev_path
                    target_stem = prev_path.stem
                    target_folder = entry.get("target_folder", target_folder)
                    action = "skip_synced"

    is_hardlinked = False
    actual_extra_bytes = 0
    if already_synced:
        try:
            is_hardlinked = os.path.samefile(clip.source_path, target_path)
        except OSError:
            is_hardlinked = False
        if not is_hardlinked:
            try:
                actual_extra_bytes = target_path.stat().st_size
            except OSError:
                actual_extra_bytes = clip.size_bytes
    is_echo_7track = bool(
        (clip.probed_streams and is_already_echo_7track(clip.probed_streams))
        or (isinstance(entry, dict) and entry.get("action") in ("remux_copy", "remux_inplace_hardlink"))
    )

    extra_bytes = _estimate_extra_bytes(action, clip.size_bytes, options.keep_inplace_backup)

    return ClipPlan(
        clip=clip,
        target_folder=target_folder,
        target_stem=target_stem,
        target_path=target_path,
        action=action,
        needs_remux=needs_remux,
        track_summary=track_summary,
        slots=slots,
        estimated_extra_bytes=extra_bytes,
        already_synced=already_synced,
        is_hardlinked=is_hardlinked,
        is_echo_7track=is_echo_7track,
        actual_extra_bytes=actual_extra_bytes,
        warnings=warnings,
    )


def _finalize_plans(
    plans: list[ClipPlan],
    options: ConvertOptions,
    db_stats: dict,
    sync_state: dict[str, dict],
    cross_drive: bool,
) -> tuple[list[ClipPlan], dict]:
    reserved_stems = _collect_reserved_output_stems(options.output_dir, sync_state)
    deduplicate_stems(plans, reserved_stems=reserved_stems)
    plans.sort(key=lambda p: (p.clip.created_at or p.clip.mtime, p.clip.source_path.name.lower()), reverse=True)

    total_extra = sum(p.estimated_extra_bytes for p in plans if not p.already_synced)
    free_bytes = get_free_bytes(options.output_dir)

    summary = {
        **db_stats,
        "total": len(plans),
        "pending": sum(1 for p in plans if not p.already_synced),
        "hardlink": sum(1 for p in plans if p.action == "hardlink"),
        "copy": sum(1 for p in plans if p.action == "copy"),
        "remux": sum(1 for p in plans if p.action in ("remux_copy", "remux_inplace_hardlink")),
        "synced": sum(1 for p in plans if p.action == "skip_synced"),
        "synced_hardlink": sum(1 for p in plans if p.already_synced and p.is_hardlinked),
        "synced_copy": sum(1 for p in plans if p.already_synced and not p.is_hardlinked),
        "hardlink_total": sum(
            1 for p in plans if (p.already_synced and p.is_hardlinked) or p.action in ("hardlink", "remux_inplace_hardlink")
        ),
        "echo_7track_synced": sum(1 for p in plans if p.already_synced and p.is_echo_7track),
        "echo_7track_total": sum(1 for p in plans if p.is_echo_7track or p.needs_remux),
        "saved_bytes": sum(p.clip.size_bytes for p in plans if p.already_synced and p.is_hardlinked),
        "planned_saved_bytes": sum(
            p.clip.size_bytes
            for p in plans
            if not p.already_synced and p.action in ("hardlink", "remux_inplace_hardlink")
        ),
        "actual_extra_bytes": sum(p.actual_extra_bytes for p in plans if p.already_synced),
        "library_bytes": sum(p.clip.size_bytes for p in plans),
        "echo_existing": sum(1 for p in plans if p.clip.source_kind == "echo"),
        "with_bookmarks": sum(1 for p in plans if p.clip.bookmarks),
        "with_custom_title": sum(
            1 for p in plans
            if p.clip.raw_title and not p.clip.raw_title.lower().startswith(p.clip.game.lower() + " ")
        ),
        "games": sorted({p.target_folder for p in plans if p.target_folder}),
        "estimated_extra_bytes": total_extra,
        "free_bytes": free_bytes,
        "cross_drive": cross_drive,
        "warnings": sum(1 for p in plans if p.warnings),
    }
    return plans, summary


def replan_records(
    records: list[ClipRecord],
    options: ConvertOptions,
    db_stats: dict | None = None,
) -> tuple[list[ClipPlan], dict]:
    """Instant in-memory re-plan reusing already-probed audio streams (< 5 ms for 500 clips)."""
    _validate_paths(options)
    my_apps = read_echo_my_apps(options.echo_settings_path)
    sync_state = load_sync_state(options.output_dir)
    cross_drive = not same_drive(options.medal_dir, options.output_dir)
    plans = [
        _plan_single_clip(rec, options, my_apps, sync_state, cross_drive, do_probe=False)
        for rec in records
    ]
    return _finalize_plans(plans, options, db_stats or {}, sync_state, cross_drive)


def scan_and_plan(
    options: ConvertOptions,
    progress_cb: ProgressCb | None = None,
    cancel_event: threading.Event | None = None,
    do_probe: bool = True,
) -> tuple[list[ClipPlan], dict]:
    """Read-only scan of Medal DB + folder (+ optional existing Echo folder), fast MP4 header probe, and planning."""
    _validate_paths(options)
    if progress_cb:
        progress_cb(0, 1, "Reading Medal database...")

    records, db_stats = load_medal_clips(
        options.medal_dir,
        options.medal_db,
        include_unindexed=options.include_unindexed,
        exclude_dirs=[options.output_dir],
    )

    if options.include_existing_echo:
        echo_src = options.existing_echo_dir or find_existing_echo_clips_dir(
            options.echo_settings_path,
            options.medal_dir,
            options.output_dir,
        )
        if echo_src is not None and echo_src.is_dir() and not is_same_or_subpath(echo_src, options.output_dir):
            if progress_cb:
                progress_cb(0, 1, "Scanning existing Echo clips...")
            seen_paths: set[str] = set()
            seen_inodes: set[tuple[int, int]] = set()
            for rec in records:
                seen_paths.add(os.path.normcase(os.path.abspath(str(rec.source_path))))
                try:
                    st = rec.source_path.stat()
                    if st.st_ino != 0:
                        seen_inodes.add((st.st_dev, st.st_ino))
                except OSError:
                    pass
            echo_records, echo_count = load_existing_echo_clips(
                echo_src,
                seen_paths,
                seen_inodes,
                exclude_dirs=[options.output_dir, options.medal_dir],
            )
            records.extend(echo_records)
            db_stats["echo_existing"] = echo_count
    my_apps = read_echo_my_apps(options.echo_settings_path)
    sync_state = load_sync_state(options.output_dir)
    cross_drive = not same_drive(options.medal_dir, options.output_dir)

    total = len(records)
    plans: list[ClipPlan] = []
    if total > 0:
        if do_probe:
            workers = max(1, min(8, os.cpu_count() or 4))
            done = 0
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {
                    ex.submit(_plan_single_clip, rec, options, my_apps, sync_state, cross_drive, True): rec
                    for rec in records
                }
                for fut in as_completed(futs):
                    if cancel_event and cancel_event.is_set():
                        ex.shutdown(wait=False, cancel_futures=True)
                        break
                    plans.append(fut.result())
                    done += 1
                    if progress_cb and (done % 25 == 0 or done == total):
                        progress_cb(done, total, f"Analyzing tracks ({done}/{total})...")
        else:
            for i, rec in enumerate(records, 1):
                if cancel_event and cancel_event.is_set():
                    break
                plans.append(_plan_single_clip(rec, options, my_apps, sync_state, cross_drive, False))
                if progress_cb and (i % 50 == 0 or i == total):
                    progress_cb(i, total, f"Planning clips ({i}/{total})...")

    return _finalize_plans(plans, options, db_stats, sync_state, cross_drive)


def _execute_one_plan(
    plan: ClipPlan,
    options: ConvertOptions,
    silence_cache: SilenceCache,
    cancel_event: threading.Event | None = None,
) -> tuple[ConvertResult, dict | None]:
    t0 = time.perf_counter()
    clip = plan.clip
    src = clip.source_path
    dst = plan.target_path
    thumbs_dir = options.output_dir / ".thumbs"
    warnings = list(plan.warnings)

    if cancel_event and cancel_event.is_set():
        return (
            ConvertResult(
                content_id=clip.content_id,
                target_path=dst,
                status="skipped",
                message="Cancelled",
                duration_s=time.perf_counter() - t0,
                action=plan.action,
            ),
            None,
        )

    if plan.action == "skip_synced" and dst.is_file():
        if clip.source_kind == "echo" and clip.echo_source_dir:
            copy_echo_clip_sidecars(
                clip.echo_source_dir / ".thumbs",
                src.stem,
                thumbs_dir,
                plan.target_stem,
            )
        elif options.copy_thumbnails:
            link_or_copy_thumbnail(clip, options.medal_dir, thumbs_dir, plan.target_stem)
        return (
            ConvertResult(
                content_id=clip.content_id,
                target_path=dst,
                status="skipped",
                message="Already synced",
                duration_s=time.perf_counter() - t0,
                action="skip_synced",
            ),
            None,
        )

    if not src.is_file():
        return (
            ConvertResult(
                content_id=clip.content_id,
                target_path=None,
                status="error",
                message=f"Source file missing: {src}",
                duration_s=time.perf_counter() - t0,
                action=plan.action,
            ),
            None,
        )

    # Native Echo clip: preserve video, sidecars, .edsound.json & .project.json untouched
    if clip.source_kind == "echo":
        actual_action = "hardlink"
        try:
            used = _link_or_copy(src, dst)
            _restore_timestamps(dst, clip.mtime)
            actual_action = used
            if clip.echo_source_dir is not None:
                copy_echo_clip_sidecars(
                    clip.echo_source_dir / ".thumbs",
                    src.stem,
                    thumbs_dir,
                    plan.target_stem,
                )
            dur_dst = thumbs_dir / f"{plan.target_stem}.dur"
            if not dur_dst.is_file() and clip.duration > 0:
                write_text_atomic(dur_dst, f"{clip.duration:.3f}")
            _restore_timestamps(dst, clip.mtime)

            msg = (
                "Echo clip hardlinked (sidecars preserved)"
                if used == "hardlink"
                else "Echo clip copied (sidecars preserved)"
            )
            sync_entry = {
                "source_path": str(src),
                "source_kind": "echo",
                "target_rel": plan.target_rel,
                "target_folder": plan.target_folder,
                "target_stem": plan.target_stem,
                "mode": options.mode,
                "action": actual_action,
                "converted_at": dt.datetime.now().isoformat(timespec="seconds"),
                "source_size": clip.size_bytes,
                "source_mtime": clip.mtime,
            }
            return (
                ConvertResult(
                    content_id=clip.content_id,
                    target_path=dst,
                    status="ok",
                    message=msg,
                    duration_s=time.perf_counter() - t0,
                    action=actual_action,
                    warnings=warnings,
                ),
                sync_entry,
            )
        except Exception as exc:  # noqa: BLE001
            return (
                ConvertResult(
                    content_id=clip.content_id,
                    target_path=dst,
                    status="error",
                    message=str(exc),
                    duration_s=time.perf_counter() - t0,
                    action=actual_action,
                    warnings=warnings,
                ),
                None,
            )

    # Probe on demand if scan ran with --no-probe
    slots = plan.slots
    needs_remux = plan.needs_remux
    if needs_remux and not slots:
        my_apps = read_echo_my_apps(options.echo_settings_path)
        streams, dur = probe_streams(options.ffprobe_path, src)
        clip.probed_streams = streams
        if clip.duration <= 0 and dur > 0:
            clip.duration = dur
        needs_remux, slots, _ = plan_audio_tracks(
            streams, clip.db_audio_streams, my_apps, clip.recorder_process, clip.mic_device_name
        )

    cross_drive = not same_drive(src, dst)
    # Re-validate action against current options.mode (defense-in-depth)
    if needs_remux:
        actual_action = "remux_inplace_hardlink" if (options.mode == "inplace" and not cross_drive) else "remux_copy"
    else:
        actual_action = "copy" if cross_drive else "hardlink"

    source_codecs = {s.audio_index: s.codec.lower() for s in clip.probed_streams} if clip.probed_streams else None
    out_dur = clip.duration

    try:
        if not needs_remux or actual_action in ("hardlink", "copy"):
            used = _link_or_copy(src, dst)
            _restore_timestamps(dst, clip.mtime)
            actual_action = used
            msg = "Hardlink created" if used == "hardlink" else "Copied (different drive)"
        elif actual_action == "remux_copy":
            dst_tmp = dst.with_name(f"{dst.stem}.echo_tmp{dst.suffix}")
            resolved_slots, info = remux_to_echo_7tracks(
                options.ffmpeg_path,
                options.ffprobe_path,
                src,
                dst_tmp,
                clip.duration,
                slots,
                source_codecs=source_codecs,
                source_streams=clip.probed_streams,
                silence_cache=silence_cache,
                faststart=options.faststart,
            )
            out_dur = info.get("duration") or clip.duration
            _restore_timestamps(dst_tmp, clip.mtime)
            _replace_patient(dst_tmp, dst)
            voice_lbl = next((s.label for s in resolved_slots if s.slot == 4), "Voice chat")
            msg = f"Remuxed to 7 tracks ({voice_lbl})"
        else:  # remux_inplace_hardlink
            src_tmp = src.with_name(f"{src.stem}.echo_tmp{src.suffix}")
            resolved_slots, info = remux_to_echo_7tracks(
                options.ffmpeg_path,
                options.ffprobe_path,
                src,
                src_tmp,
                clip.duration,
                slots,
                source_codecs=source_codecs,
                source_streams=clip.probed_streams,
                silence_cache=silence_cache,
                faststart=options.faststart,
            )
            out_dur = info.get("duration") or clip.duration
            _restore_timestamps(src_tmp, clip.mtime)

            if options.keep_inplace_backup:
                bak = src.with_name(f"{src.name}.medal_bak")
                if bak.exists():
                    bak.unlink()
                _replace_patient(src, bak)
                try:
                    _replace_patient(src_tmp, src)
                except Exception:
                    if bak.exists() and not src.exists():
                        _replace_patient(bak, src)
                    raise
            else:
                _replace_patient(src_tmp, src)

            used = _link_or_copy(src, dst)
            _restore_timestamps(dst, clip.mtime)
            voice_lbl = next((s.label for s in resolved_slots if s.slot == 4), "Voice chat")
            msg = f"In-place 7 tracks + {used} ({voice_lbl})"

        write_clip_sidecars(
            thumbs_dir=thumbs_dir,
            stem=plan.target_stem,
            clip=clip,
            write_marks=options.write_marks,
            duration_override=out_dur,
        )
        if options.copy_thumbnails:
            link_or_copy_thumbnail(clip, options.medal_dir, thumbs_dir, plan.target_stem)
        _restore_timestamps(dst, clip.mtime)

        try:
            final_size = src.stat().st_size
        except OSError:
            final_size = clip.size_bytes

        sync_entry = {
            "source_path": str(src),
            "source_kind": "medal",
            "target_rel": plan.target_rel,
            "target_folder": plan.target_folder,
            "target_stem": plan.target_stem,
            "mode": options.mode,
            "action": actual_action,
            "converted_at": dt.datetime.now().isoformat(timespec="seconds"),
            "source_size": final_size,
            "source_mtime": clip.mtime,
        }
        return (
            ConvertResult(
                content_id=clip.content_id,
                target_path=dst,
                status="ok",
                message=msg,
                duration_s=time.perf_counter() - t0,
                action=actual_action,
                warnings=warnings,
            ),
            sync_entry,
        )
    except Exception as exc:  # noqa: BLE001
        return (
            ConvertResult(
                content_id=clip.content_id,
                target_path=dst,
                status="error",
                message=str(exc),
                duration_s=time.perf_counter() - t0,
                action=actual_action,
                warnings=warnings,
            ),
            None,
        )


def execute_plans(
    plans: list[ClipPlan],
    options: ConvertOptions,
    progress_cb: ProgressCb | None = None,
    log_cb: LogCb | None = None,
    cancel_event: threading.Event | None = None,
) -> list[ConvertResult]:
    """Execute ClipPlans concurrently using a single reusable SilenceCache and live ETA reporting."""
    _validate_paths(options)
    options.output_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir = options.output_dir / ".thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    sync_state = load_sync_state(options.output_dir)
    results: list[ConvertResult] = []
    meta_updates: dict[str, tuple[list[str], str]] = {}
    fav_stems: list[str] = []

    total = len(plans)
    workers = max(1, min(8, int(options.max_workers or 4)))
    if total == 0:
        return results

    done = 0
    batch_start = time.perf_counter()
    try:
        with SilenceCache(options.ffmpeg_path) as silence_cache:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                fut_to_plan = {
                    ex.submit(_execute_one_plan, p, options, silence_cache, cancel_event): p
                    for p in plans
                }
                for fut in as_completed(fut_to_plan):
                    if cancel_event and cancel_event.is_set():
                        for pending_fut in fut_to_plan:
                            pending_fut.cancel()
                        if log_cb:
                            log_cb("Cancellation requested — waiting for active jobs to finish safely...")
                        # Collect the result that just completed if not cancelled
                        if not fut.cancelled():
                            plan = fut_to_plan[fut]
                            res, sync_entry = fut.result()
                            results.append(res)
                            if res.status == "ok" and sync_entry is not None:
                                sync_state[plan.clip.content_id] = sync_entry
                                if options.write_meta:
                                    combined_tags = [*plan.clip.collections, *plan.clip.tags]
                                    if combined_tags or plan.clip.note:
                                        meta_updates[plan.target_stem] = (combined_tags, plan.clip.note)
                                    if plan.clip.is_favorited:
                                        fav_stems.append(plan.target_stem)
                        break

                    plan = fut_to_plan[fut]
                    res, sync_entry = fut.result()
                    results.append(res)
                    done += 1

                    if res.status == "ok" and sync_entry is not None:
                        sync_state[plan.clip.content_id] = sync_entry
                        if options.write_meta:
                            combined_tags = [*plan.clip.collections, *plan.clip.tags]
                            if combined_tags or plan.clip.note:
                                meta_updates[plan.target_stem] = (combined_tags, plan.clip.note)
                            if plan.clip.is_favorited:
                                fav_stems.append(plan.target_stem)

                    if log_cb:
                        icon = "✓" if res.status == "ok" else ("↷" if res.status == "skipped" else "✗")
                        log_cb(f"[{icon}] {plan.target_rel} — {res.message} ({res.duration_s:.2f}s)")
                    if progress_cb:
                        elapsed = max(0.01, time.perf_counter() - batch_start)
                        rate = done / elapsed
                        eta_s = (total - done) / rate if rate > 0 else 0
                        progress_cb(done, total, f"{done}/{total} · {rate:.1f} clips/s · ~{int(eta_s)}s left · {plan.target_stem}")
    finally:
        if options.write_meta and (meta_updates or fav_stems):
            merge_library_meta(thumbs_dir, meta_updates, fav_stems)
        save_sync_state(options.output_dir, sync_state)

    return results


# ---------- Backup Manager & Temp Cleanup Helpers ----------

def list_inplace_backups(medal_dir: Path) -> list[Path]:
    if not medal_dir.is_dir():
        return []
    return sorted(p for p in medal_dir.rglob("*.medal_bak") if p.is_file())


def restore_inplace_backups(medal_dir: Path) -> tuple[int, int]:
    """Restore every *.medal_bak file back to its original filename. Returns (restored, errors)."""
    restored = 0
    errors = 0
    for bak in list_inplace_backups(medal_dir):
        if not bak.name.lower().endswith(".medal_bak"):
            continue
        orig = bak.with_name(bak.name[: -len(".medal_bak")])
        try:
            _replace_patient(bak, orig)
            restored += 1
        except OSError:
            errors += 1
    return restored, errors


def delete_inplace_backups(medal_dir: Path) -> tuple[int, int]:
    """Delete all *.medal_bak files to reclaim disk space. Returns (deleted_count, freed_bytes)."""
    deleted = 0
    freed = 0
    for bak in list_inplace_backups(medal_dir):
        try:
            sz = bak.stat().st_size
            bak.unlink()
            deleted += 1
            freed += sz
        except OSError:
            pass
    return deleted, freed


def cleanup_orphan_temps(*dirs: Path) -> int:
    """Remove leftover *.echo_tmp.* files from interrupted runs."""
    removed = 0
    seen: set[str] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        for p in d.rglob("*.echo_tmp*"):
            if not p.is_file():
                continue
            key = os.path.normcase(os.path.abspath(str(p)))
            if key in seen:
                continue
            seen.add(key)
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed
