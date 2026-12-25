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

from .audio import plan_audio_tracks, probe_streams, remux_to_echo_7tracks
from .echo_meta import merge_library_meta, write_clip_sidecars, write_json_atomic
from .medal_db import load_medal_clips
from .models import ClipPlan, ClipRecord, ConvertOptions, ConvertResult
from .naming import build_stem, deduplicate_stems
from .paths import get_free_bytes, read_echo_my_apps, same_drive

SYNC_STATE_FILENAME = "medal_echo_sync.json"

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


def _estimate_extra_bytes(action: str, size_bytes: int) -> int:
    if action in ("hardlink", "skip_synced"):
        return 0
    if action == "remux_inplace_hardlink":
        return max(128 * 1024, int(size_bytes * 0.02))
    return int(size_bytes * 1.02)


def _plan_single_clip(
    clip: ClipRecord,
    options: ConvertOptions,
    my_apps: list[dict],
    sync_state: dict[str, dict],
    cross_drive: bool,
    do_probe: bool,
) -> ClipPlan:
    warnings: list[str] = []
    if do_probe:
        try:
            streams, probed_dur = probe_streams(options.ffprobe_path, clip.source_path)
            clip.probed_streams = streams
            if clip.duration <= 0 and probed_dur > 0:
                clip.duration = probed_dur
        except Exception as exc:  # noqa: BLE001
            clip.probed_streams = []
            warnings.append(f"ffprobe error: {exc}")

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
            action = "remux_inplace_hardlink" if not cross_drive else "remux_copy"
        else:
            action = "remux_copy"
    else:
        action = "copy" if cross_drive else "hardlink"

    if cross_drive and action == "copy":
        warnings.append("Output folder is on a different drive — copying instead of hardlinking")

    already_synced = False
    entry = sync_state.get(clip.content_id)
    if isinstance(entry, dict):
        prev_rel = entry.get("target_rel")
        prev_mode = entry.get("mode")
        if prev_rel:
            prev_path = options.output_dir / prev_rel
            if prev_path.is_file() and (
                not needs_remux
                or prev_mode == options.mode
                or (options.mode == "safe" and prev_mode == "inplace")
            ):
                already_synced = True
                target_path = prev_path
                target_stem = prev_path.stem
                target_folder = entry.get("target_folder", target_folder)
                action = "skip_synced"

    extra_bytes = _estimate_extra_bytes(action, clip.size_bytes)
    if options.mode == "inplace" and options.keep_inplace_backup and action == "remux_inplace_hardlink":
        extra_bytes += clip.size_bytes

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
        warnings=warnings,
    )


def scan_and_plan(
    options: ConvertOptions,
    progress_cb: ProgressCb | None = None,
    cancel_event: threading.Event | None = None,
    do_probe: bool = True,
) -> tuple[list[ClipPlan], dict]:
    """Read-only scan of Medal DB + folder, ffprobe analysis, and conversion plan generation."""
    if progress_cb:
        progress_cb(0, 1, "Reading Medal database...")

    records, db_stats = load_medal_clips(
        options.medal_dir,
        options.medal_db,
        include_unindexed=options.include_unindexed,
    )
    my_apps = read_echo_my_apps(options.echo_settings_path)
    sync_state = load_sync_state(options.output_dir)
    cross_drive = not same_drive(options.medal_dir, options.output_dir)

    total = len(records)
    plans: list[ClipPlan] = []
    if total > 0:
        if do_probe:
            workers = max(1, min(6, os.cpu_count() or 4))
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
                    plan = fut.result()
                    plans.append(plan)
                    done += 1
                    if progress_cb and (done % 5 == 0 or done == total):
                        progress_cb(done, total, f"Analyzing audio tracks ({done}/{total})...")
        else:
            for i, rec in enumerate(records, 1):
                if cancel_event and cancel_event.is_set():
                    break
                plans.append(_plan_single_clip(rec, options, my_apps, sync_state, cross_drive, False))
                if progress_cb and (i % 25 == 0 or i == total):
                    progress_cb(i, total, f"Planning clips ({i}/{total})...")

    deduplicate_stems(plans)
    plans.sort(key=lambda p: (p.clip.created_at or p.clip.mtime, p.clip.source_path.name.lower()), reverse=True)

    for p in plans:
        if p.already_synced:
            entry = sync_state.get(p.clip.content_id) or {}
            prev_rel = entry.get("target_rel")
            if prev_rel:
                p.target_path = options.output_dir / prev_rel
                p.target_stem = p.target_path.stem

    total_extra = sum(p.estimated_extra_bytes for p in plans if not p.already_synced)
    free_bytes = get_free_bytes(options.output_dir)

    summary = {
        **db_stats,
        "total": len(plans),
        "hardlink": sum(1 for p in plans if p.action == "hardlink"),
        "copy": sum(1 for p in plans if p.action == "copy"),
        "remux": sum(1 for p in plans if p.action in ("remux_copy", "remux_inplace_hardlink")),
        "synced": sum(1 for p in plans if p.action == "skip_synced"),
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


def _link_or_copy(src: Path, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        try:
            if os.path.samefile(src, dst):
                return "hardlink"
        except OSError:
            pass
        dst.unlink()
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


def _execute_one_plan(
    plan: ClipPlan,
    options: ConvertOptions,
) -> tuple[ConvertResult, dict | None]:
    t0 = time.perf_counter()
    clip = plan.clip
    src = clip.source_path
    dst = plan.target_path
    thumbs_dir = options.output_dir / ".thumbs"
    warnings = list(plan.warnings)

    if plan.action == "skip_synced" and dst.is_file():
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

    # Probe on demand if scan ran with --no-probe
    slots = plan.slots
    needs_remux = plan.needs_remux
    if needs_remux and not slots:
        my_apps = read_echo_my_apps(options.echo_settings_path)
        streams, dur = probe_streams(options.ffprobe_path, src)
        if clip.duration <= 0 and dur > 0:
            clip.duration = dur
        needs_remux, slots, _ = plan_audio_tracks(
            streams, clip.db_audio_streams, my_apps, clip.recorder_process, clip.mic_device_name
        )

    source_codecs: dict[int, str] | None = None
    if clip.probed_streams:
        source_codecs = {s.audio_index: s.codec.lower() for s in clip.probed_streams}

    actual_action = plan.action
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
            )
            out_dur = info.get("duration") or clip.duration
            _restore_timestamps(dst_tmp, clip.mtime)
            os.replace(dst_tmp, dst)
            voice_lbl = next((s.label for s in resolved_slots if s.slot == 4), "Voice chat")
            msg = f"Remuxed to 7 tracks ({voice_lbl})"
        elif actual_action == "remux_inplace_hardlink":
            src_tmp = src.with_name(f"{src.stem}.echo_tmp{src.suffix}")
            resolved_slots, info = remux_to_echo_7tracks(
                options.ffmpeg_path,
                options.ffprobe_path,
                src,
                src_tmp,
                clip.duration,
                slots,
                source_codecs=source_codecs,
            )
            out_dur = info.get("duration") or clip.duration
            _restore_timestamps(src_tmp, clip.mtime)

            bak = src.with_name(f"{src.name}.medal_bak")
            if bak.exists():
                bak.unlink()
            os.replace(src, bak)
            try:
                os.replace(src_tmp, src)
            except Exception:
                if bak.exists() and not src.exists():
                    os.replace(bak, src)
                raise

            if not options.keep_inplace_backup:
                bak.unlink(missing_ok=True)

            used = _link_or_copy(src, dst)
            _restore_timestamps(dst, clip.mtime)
            voice_lbl = next((s.label for s in resolved_slots if s.slot == 4), "Voice chat")
            msg = f"In-place 7 tracks + {used} ({voice_lbl})"
        else:
            used = _link_or_copy(src, dst)
            _restore_timestamps(dst, clip.mtime)
            actual_action = used
            msg = "Hardlink created" if used == "hardlink" else "Copied"

        write_clip_sidecars(
            thumbs_dir=thumbs_dir,
            stem=plan.target_stem,
            clip=clip,
            write_marks=options.write_marks,
            duration_override=out_dur,
        )
        _restore_timestamps(dst, clip.mtime)

        sync_entry = {
            "source_path": str(src),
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


def execute_plans(
    plans: list[ClipPlan],
    options: ConvertOptions,
    progress_cb: ProgressCb | None = None,
    log_cb: LogCb | None = None,
    cancel_event: threading.Event | None = None,
) -> list[ConvertResult]:
    """Execute a batch of ClipPlans concurrently and merge Echo library metadata safely."""
    options.output_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir = options.output_dir / ".thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    sync_state = load_sync_state(options.output_dir)
    results: list[ConvertResult] = []
    meta_updates: dict[str, tuple[list[str], str]] = {}
    fav_stems: list[str] = []

    total = len(plans)
    workers = max(1, min(4, int(options.max_workers or 2)))

    if total == 0:
        return results

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_to_plan = {ex.submit(_execute_one_plan, p, options): p for p in plans}
        for fut in as_completed(fut_to_plan):
            if cancel_event and cancel_event.is_set():
                ex.shutdown(wait=False, cancel_futures=True)
                if log_cb:
                    log_cb("Cancellation requested — finishing active jobs...")
                break

            plan = fut_to_plan[fut]
            res, sync_entry = fut.result()
            results.append(res)
            done += 1

            if res.status == "ok" and sync_entry is not None:
                sync_state[plan.clip.content_id] = sync_entry
                if options.write_meta:
                    combined_tags = [*plan.clip.collections, *plan.clip.tags]
                    if combined_tags:
                        meta_updates[plan.target_stem] = (combined_tags, "")
                    if plan.clip.is_favorited:
                        fav_stems.append(plan.target_stem)

            if log_cb:
                icon = "✓" if res.status == "ok" else ("↷" if res.status == "skipped" else "✗")
                log_cb(f"[{icon}] {plan.target_rel} — {res.message} ({res.duration_s:.2f}s)")
            if progress_cb:
                progress_cb(done, total, f"{done}/{total}: {plan.target_stem}")

    if options.write_meta and (meta_updates or fav_stems):
        merge_library_meta(thumbs_dir, meta_updates, fav_stems)
    save_sync_state(options.output_dir, sync_state)

    return results
