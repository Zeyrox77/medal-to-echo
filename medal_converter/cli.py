from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from .audio import probe_video_info
from .converter import (
    cleanup_orphan_temps,
    delete_inplace_backups,
    execute_plans,
    restore_inplace_backups,
    scan_and_plan,
)
from .models import ConvertOptions, default_worker_count
from .paths import (
    default_output_dir,
    find_default_medal_dir,
    find_echo_settings,
    find_echo_tools,
    find_medal_db,
    format_bytes,
)


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Medal → Echo lossless clip migrator (CLI)")
    parser.add_argument("--cli", action="store_true", help="Run in command-line mode")
    parser.add_argument("--scan", action="store_true", help="Read-only scan and preview only")
    parser.add_argument("--convert", action="store_true", help="Convert / sync all pending clips")
    parser.add_argument("--test-one", action="store_true", help="Convert and verify a single clip")
    parser.add_argument("--restore-backups", action="store_true", help="Restore all .medal_bak backup files")
    parser.add_argument("--clean-backups", action="store_true", help="Delete all .medal_bak backup files")
    parser.add_argument("--no-probe", action="store_true", help="Skip MP4 header probe during scan")
    parser.add_argument("--medal-dir", type=Path, default=None, help="Medal clips root folder")
    parser.add_argument("--medal-db", type=Path, default=None, help="Path to Medal SQLite DB (medal-*.db)")
    parser.add_argument("--output-dir", type=Path, default=None, help="Echo output library folder")
    parser.add_argument("--echo-dir", type=Path, default=None, help="Existing Echo clips folder to port/merge")
    parser.add_argument("--no-existing-echo", action="store_true", help="Do not merge clips from an existing Echo folder")
    parser.add_argument("--ffmpeg", type=Path, default=None, help="Custom path to ffmpeg executable")
    parser.add_argument("--ffprobe", type=Path, default=None, help="Custom path to ffprobe executable")
    parser.add_argument(
        "--mode",
        choices=("inplace", "safe"),
        default="inplace",
        help="inplace (default, remux + hardlink with .medal_bak backups on by default) or safe (keep Medal files untouched)",
    )
    parser.add_argument(
        "--keep-backup",
        action="store_true",
        help="Keep .medal_bak backups in inplace mode (enabled by default)",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Disable .medal_bak backups in inplace mode (uses ~0 GB extra space)",
    )
    parser.add_argument("--faststart", action="store_true", help="Add MP4 +faststart (slower, web-streaming ready)")
    parser.add_argument("--no-thumbs", action="store_true", help="Do not hardlink Medal thumbnails into Echo")
    parser.add_argument("--strip-emojis", action="store_true", help="Remove emojis from auto-clip titles")
    parser.add_argument("--no-date", action="store_true", help="Do not append date to custom clip titles")
    parser.add_argument("--no-marks", action="store_true", help="Skip writing .marks.json / .deaths.json")
    parser.add_argument("--no-meta", action="store_true", help="Skip updating meta.json / favorites.json")
    parser.add_argument(
        "--workers",
        type=int,
        default=default_worker_count(),
        help="Parallel worker count (1-8)",
    )
    parser.add_argument("--limit", type=int, default=20, help="Max preview rows printed with --scan")
    args = parser.parse_args(argv)

    medal_dir = args.medal_dir or find_default_medal_dir()
    output_dir = args.output_dir or default_output_dir(medal_dir)

    if args.restore_backups:
        restored, errs = restore_inplace_backups(medal_dir)
        print(f"Restored {restored} backup(s), {errs} error(s).")
        return 0 if errs == 0 else 1

    if args.clean_backups:
        deleted, freed = delete_inplace_backups(medal_dir)
        temps = cleanup_orphan_temps(medal_dir, output_dir)
        print(f"Deleted {deleted} backup(s) ({format_bytes(freed)} freed), removed {temps} temp file(s).")
        return 0

    medal_db = args.medal_db or find_medal_db(medal_dir)
    ff_auto, fp_auto = find_echo_tools()
    ff = args.ffmpeg or ff_auto
    fp = args.ffprobe or fp_auto

    if not ff or not fp or not ff.is_file() or not fp.is_file():
        print("ERROR: ffmpeg / ffprobe not found. Install Echo or pass --ffmpeg / --ffprobe.", file=sys.stderr)
        return 1

    options = ConvertOptions(
        medal_dir=medal_dir,
        medal_db=medal_db,
        output_dir=output_dir,
        ffmpeg_path=ff,
        ffprobe_path=fp,
        mode=args.mode,
        keep_emojis=not args.strip_emojis,
        append_date=not args.no_date,
        write_marks=not args.no_marks,
        write_meta=not args.no_meta,
        copy_thumbnails=not args.no_thumbs,
        include_unindexed=True,
        include_existing_echo=not args.no_existing_echo,
        existing_echo_dir=args.echo_dir,
        keep_inplace_backup=not args.no_backup,
        faststart=args.faststart,
        max_workers=max(1, min(8, args.workers)),
        echo_settings_path=find_echo_settings(),
    )

    t0 = time.perf_counter()
    try:
        plans, summary = scan_and_plan(
            options,
            progress_cb=lambda d, t, m: print(f"[{d}/{t}] {m}", end="\r", flush=True),
            do_probe=not args.no_probe,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    scan_s = time.perf_counter() - t0
    print()
    print(f"=== Medal → Echo Preview ({scan_s:.2f}s) ===")
    print(f"Medal folder : {medal_dir}")
    print(f"Medal DB     : {medal_db or '(none — using fallback/filesystem)'}")
    print(f"Output dir   : {output_dir}")
    print(f"Mode         : {options.mode} (workers: {options.max_workers}, backup: {options.keep_inplace_backup})")
    print(
        f"DB rows      : {summary['db_rows']} "
        f"(existing: {summary['db_existing']}, missing: {summary['db_missing']}, unindexed: {summary['unindexed']})"
    )
    print(f"Total clips  : {summary['total']}")
    if summary.get("echo_existing", 0) > 0:
        print(f"  Existing Echo : {summary['echo_existing']}")
    print(f"  Hardlink   : {summary['hardlink']}")
    if summary.get("synced_hardlink", 0) > 0:
        print(f"  Hardlinked : {summary['hardlink_total']} ({format_bytes(summary.get('saved_bytes', 0))} shared)")
    print(f"  Remux      : {summary['remux']}")
    print(f"  Synced     : {summary['synced']}")
    print(f"  Bookmarks  : {summary['with_bookmarks']}")
    print(f"Games        : {', '.join(summary['games'])}")
    print(f"Extra space  : {format_bytes(summary['estimated_extra_bytes'])} / Free: {format_bytes(summary['free_bytes'])}")

    if args.scan or (not args.convert and not args.test_one):
        print(f"\nSample clips (first {min(args.limit, len(plans))}):")
        for p in plans[: args.limit]:
            bm_txt = f"{len(p.clip.bookmarks)}m" if p.clip.bookmarks else "-"
            print(f"  [{p.action:<22}] {p.target_folder:<22} | {p.target_stem:<34} | {p.track_summary} | {bm_txt}")
        return 0

    if args.test_one:
        chosen = next((p for p in plans if p.needs_remux and p.clip.bookmarks), plans[0] if plans else None)
        if not chosen:
            print("No clips found.")
            return 1
        print(f"\nTesting 1 clip: {chosen.target_rel}")
        results = execute_plans([chosen], options, log_cb=print)
        r = results[0]
        if r.status == "ok" and r.target_path and r.target_path.is_file():
            info = probe_video_info(fp, r.target_path)
            print(f"Verification: video={info['video_codec']}, audio_tracks={info['audio_count']}")
            for tr in info["audio_tracks"]:
                print(f"  - handler_name={tr['handler_name']!r}, name={tr['name']!r}")
        return 0 if r.status == "ok" else 1

    if args.convert:
        pending = [p for p in plans if p.action != "skip_synced"]
        if not pending:
            print("All clips are already synced.")
            return 0
        t1 = time.perf_counter()
        results = execute_plans(
            pending,
            options,
            progress_cb=lambda d, t, m: print(f"{m:<80}", end="\r", flush=True),
            log_cb=print,
        )
        errs = sum(1 for r in results if r.status == "error")
        oks = sum(1 for r in results if r.status == "ok")
        print(f"\nDone in {time.perf_counter() - t1:.1f}s: {oks} succeeded, {errs} failed.")
        return 0 if errs == 0 else 1

    return 0
