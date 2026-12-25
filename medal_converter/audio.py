from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .models import AudioStreamInfo, TrackSlotPlan
from .paths import subprocess_kwargs

ECHO_TRACK_SLOTS: tuple[tuple[int, str], ...] = (
    (0, "Mix"),
    (1, "Desktop"),
    (2, "Mic"),
    (3, "Game"),
    (4, "Voice chat"),
    (5, "Browser"),
    (6, "Music"),
)

_MEAN_VOL_RE = re.compile(r"mean_volume:\s*([\-0-9.]+|inf|-inf)\s*dB", re.IGNORECASE)

_VOICE_APPS: tuple[tuple[str, str], ...] = (
    ("discordcanary", "Discord Canary"),
    ("discordptb", "Discord PTB"),
    ("discord", "Discord"),
    ("vesktop", "Vesktop"),
    ("armcord", "ArmCord"),
    ("legcord", "Legcord"),
    ("yapfast", "Yapfast"),
    ("teamspeak", "TeamSpeak"),
    ("ts3client", "TeamSpeak"),
    ("ts5", "TeamSpeak"),
    ("ts6", "TeamSpeak"),
    ("mumble", "Mumble"),
    ("skype", "Skype"),
    ("zoom", "Zoom"),
    ("slack", "Slack"),
    ("ventrilo", "Ventrilo"),
    ("guilded", "Guilded"),
    ("element", "Element"),
    ("revolt", "Revolt"),
    ("overwolf", "Overwolf"),
)

_BROWSER_APPS: tuple[tuple[str, str], ...] = (
    ("operagx", "Opera GX"),
    ("opera", "Opera"),
    ("chrome", "Chrome"),
    ("chromium", "Chromium"),
    ("firefox", "Firefox"),
    ("waterfox", "Waterfox"),
    ("librewolf", "LibreWolf"),
    ("floorp", "Floorp"),
    ("msedge", "Edge"),
    ("brave", "Brave"),
    ("vivaldi", "Vivaldi"),
    ("arc", "Arc"),
    ("zen", "Zen"),
    ("edge", "Edge"),
    ("browser", "Browser"),
)

_MUSIC_APPS: tuple[tuple[str, str], ...] = (
    ("spotify", "Spotify"),
    ("applemusic", "Apple Music"),
    ("itunes", "iTunes"),
    ("tidal", "Tidal"),
    ("deezer", "Deezer"),
    ("foobar2000", "foobar2000"),
    ("foobar", "foobar2000"),
    ("musicbee", "MusicBee"),
    ("aimp", "AIMP"),
    ("winamp", "Winamp"),
    ("ytmusic", "YouTube Music"),
    ("vlc", "VLC"),
    ("music", "Music"),
)

_ROLE_TO_SLOT = {
    "mix": 0,
    "desktop": 1,
    "mic": 2,
    "game": 3,
    "voice": 4,
    "browser": 5,
    "music": 6,
}

_SILENT_DB_THRESHOLD = -70.0
_MP4_COPY_SAFE_AUDIO_CODECS = {"aac", "mp3", "ac3", "eac3", "alac", "opus"}
_MULTILINGUAL_MIC_TERMS = (
    "mic",
    "microphone",
    "mikrofon",
    "micro",
    "micrófono",
    "microfono",
    "microfone",
    "микрофон",
    "マイク",
    "마이크",
    "headset mic",
    "line in",
)


def probe_streams(ffprobe: Path, video_path: Path) -> tuple[list[AudioStreamInfo], float]:
    """Run ffprobe once on a clip and return (audio_streams, duration_seconds)."""
    cmd = [
        str(ffprobe),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        **subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed ({video_path.name}): {proc.stderr.strip()}")

    payload = json.loads(proc.stdout or "{}")
    duration = 0.0
    try:
        duration = float((payload.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    audio_streams: list[AudioStreamInfo] = []
    audio_idx = 0
    for s in payload.get("streams") or []:
        if s.get("codec_type") != "audio":
            continue
        tags = s.get("tags") if isinstance(s.get("tags"), dict) else {}
        try:
            br = int(s.get("bit_rate") or 0)
        except (TypeError, ValueError):
            br = 0
        try:
            sr = int(s.get("sample_rate") or 0)
        except (TypeError, ValueError):
            sr = 0
        try:
            ch = int(s.get("channels") or 0)
        except (TypeError, ValueError):
            ch = 0

        audio_streams.append(
            AudioStreamInfo(
                index=int(s.get("index", audio_idx)),
                audio_index=audio_idx,
                codec=str(s.get("codec_name") or ""),
                name=str(tags.get("name") or ""),
                handler_name=str(tags.get("handler_name") or ""),
                title=str(tags.get("title") or ""),
                bitrate=br,
                sample_rate=sr,
                channels=ch,
            )
        )
        audio_idx += 1

    return audio_streams, duration


def probe_video_info(ffprobe: Path, video_path: Path) -> dict:
    """Return compact verification metadata (video count, codec, audio handlers/names)."""
    cmd = [
        str(ffprobe),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        **subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe verification failed: {proc.stderr.strip()}")

    payload = json.loads(proc.stdout or "{}")
    video_streams = [s for s in (payload.get("streams") or []) if s.get("codec_type") == "video"]
    audio_streams = [s for s in (payload.get("streams") or []) if s.get("codec_type") == "audio"]
    handlers = [
        {
            "index": s.get("index"),
            "codec": s.get("codec_name"),
            "handler_name": (s.get("tags") or {}).get("handler_name", ""),
            "title": (s.get("tags") or {}).get("title", ""),
            "name": (s.get("tags") or {}).get("name", ""),
        }
        for s in audio_streams
    ]
    dur = float((payload.get("format") or {}).get("duration") or 0.0)
    return {
        "video_count": len(video_streams),
        "video_codec": video_streams[0].get("codec_name", "") if video_streams else "",
        "audio_count": len(audio_streams),
        "audio_tracks": handlers,
        "duration": dur,
    }


def _effective_stream_name(stream: AudioStreamInfo, db_title: str = "") -> str:
    for cand in (stream.name, stream.title, db_title):
        c = (cand or "").strip()
        if c:
            return c
    hn = (stream.handler_name or "").strip()
    if hn and hn.lower() != "soundhandler":
        return hn
    return ""


def _clean_app_label(raw: str) -> str:
    s = raw.strip()
    if s.lower().endswith(".exe"):
        s = s[:-4]
    return s.strip()


def classify_stream(
    stream: AudioStreamInfo,
    db_title: str = "",
    my_apps: list[dict] | None = None,
    recorder_process: str = "",
    recorder_mic_name: str = "",
) -> tuple[str, str]:
    """Classify an audio stream into (echo_role, pretty_app_name)."""
    eff = _effective_stream_name(stream, db_title)
    low = eff.lower()
    base = re.sub(r"\.exe$", "", low).strip()

    # Track 0 is always the full mix in Medal and Echo
    if stream.audio_index == 0 or low in ("all audio", "mix", "all"):
        return "mix", ""

    # Echo's already-labeled handler names (e.g. "Voice chat: Discord")
    if low.startswith("voice chat"):
        app = eff.split(":", 1)[1].strip() if ":" in eff else ""
        return "voice", app
    if low.startswith("browser"):
        app = eff.split(":", 1)[1].strip() if ":" in eff else ""
        return "browser", app
    if low.startswith("music"):
        app = eff.split(":", 1)[1].strip() if ":" in eff else ""
        return "music", app

    if recorder_mic_name:
        mic_low = recorder_mic_name.lower().strip()
        if mic_low and eff and (mic_low in low or low in mic_low):
            return "mic", ""

    if base in _MULTILINGUAL_MIC_TERMS or any(
        term in base for term in ("microphone", "mikrofon", "micrófono", "microfono", "microfone", "микрофон", "マイク", "마이크", "headset mic", "line in")
    ) or re.search(r"\b(mic|micro)\b", base):
        return "mic", ""

    if base in ("desktop", "system", "all desktop sound", "system audio"):
        return "desktop", ""

    # Honor user's custom Echo my_apps assignments
    for app in my_apps or []:
        exe = re.sub(r"\.exe$", "", str(app.get("exe") or "").lower()).strip()
        track = str(app.get("track") or "").lower().strip()
        pretty = str(app.get("name") or "").strip()
        if exe and track in ("game", "voice", "browser", "music") and exe in base:
            return track, pretty or _clean_app_label(eff)

    for key, pretty in _VOICE_APPS:
        if key in base:
            return "voice", pretty

    for key, pretty in _BROWSER_APPS:
        if key in ("zen", "arc", "edge"):
            if base == key or base == f"ms{key}":
                return "browser", pretty
        elif key in base:
            return "browser", pretty

    for key, pretty in _MUSIC_APPS:
        if key in base:
            return "music", pretty

    if recorder_process:
        rec_low = re.sub(r"\.exe$", "", recorder_process.lower()).strip()
        if rec_low and (rec_low in base or base in rec_low):
            return "game", ""

    return "game", ""


def is_already_echo_7track(streams: list[AudioStreamInfo]) -> bool:
    if len(streams) != 7:
        return False
    h0 = streams[0].handler_name.strip().lower()
    h1 = streams[1].handler_name.strip().lower()
    h2 = streams[2].handler_name.strip().lower()
    h3 = streams[3].handler_name.strip().lower()
    return (
        h0 == "mix"
        and h1.startswith("desktop")
        and h2 == "mic"
        and h3.startswith("game")
    )


def is_compliant_echo_3track(
    streams: list[AudioStreamInfo],
    db_audio_streams: list[dict] | None = None,
    my_apps: list[dict] | None = None,
    recorder_process: str = "",
    recorder_mic_name: str = "",
) -> bool:
    if len(streams) != 3:
        return False
    db_titles = _map_db_titles(db_audio_streams)
    roles = [
        classify_stream(s, db_titles.get(s.audio_index, ""), my_apps, recorder_process, recorder_mic_name)[0]
        for s in streams
    ]
    return roles == ["mix", "game", "mic"]


def _map_db_titles(db_audio_streams: list[dict] | None) -> dict[int, str]:
    out: dict[int, str] = {}
    if not db_audio_streams:
        return out
    for pos, item in enumerate(db_audio_streams):
        title = str(item.get("title") or "").strip()
        # Medal DB index starts at 1 for the first audio stream (video is index 0)
        raw_idx = item.get("index")
        if isinstance(raw_idx, int) and raw_idx >= 1:
            out[raw_idx - 1] = title
        else:
            out[pos] = title
    return out


def _format_slot_label(base_name: str, app_names: list[str]) -> str:
    dedup: list[str] = []
    for n in app_names:
        c = n.strip()
        if c and c not in dedup:
            dedup.append(c)
    if dedup:
        return f"{base_name}: {' + '.join(dedup)}"
    return base_name


def plan_audio_tracks(
    streams: list[AudioStreamInfo],
    db_audio_streams: list[dict] | None = None,
    my_apps: list[dict] | None = None,
    recorder_process: str = "",
    recorder_mic_name: str = "",
) -> tuple[bool, list[TrackSlotPlan], str]:
    """Return (needs_remux, slots, human_summary)."""
    if len(streams) == 0:
        return False, [], "No audio (Hardlink)"
    if len(streams) == 1:
        return False, [], "1 track (Hardlink)"

    if is_already_echo_7track(streams):
        voice = streams[4].handler_name.strip() or "Voice chat"
        return False, [], f"Already Echo 7-track ({voice})"

    if is_compliant_echo_3track(streams, db_audio_streams, my_apps, recorder_process, recorder_mic_name):
        return False, [], "3 tracks: Mix, Game, Mic (OK)"

    db_titles = _map_db_titles(db_audio_streams)
    buckets: dict[str, list[tuple[int, str]]] = {
        "mix": [],
        "desktop": [],
        "mic": [],
        "game": [],
        "voice": [],
        "browser": [],
        "music": [],
    }
    for s in streams:
        role, app_name = classify_stream(s, db_titles.get(s.audio_index, ""), my_apps, recorder_process, recorder_mic_name)
        buckets[role].append((s.audio_index, app_name))

    # Guarantee slot 0 (Mix) maps to stream 0
    if not buckets["mix"]:
        buckets["mix"].append((0, ""))

    slots: list[TrackSlotPlan] = []
    summary_parts: list[str] = []
    slot_to_role = {v: k for k, v in _ROLE_TO_SLOT.items()}
    for slot_idx, base_label in ECHO_TRACK_SLOTS:
        role = slot_to_role[slot_idx]
        items = buckets[role]
        if not items:
            slots.append(
                TrackSlotPlan(
                    slot=slot_idx,
                    role=role,
                    label=base_label,
                    source_audio_indices=[],
                    source_names=[],
                    needs_mix=False,
                    is_silence=True,
                )
            )
            continue

        indices = [x[0] for x in items]
        names = [x[1] for x in items]
        # Only attach app names to Voice chat / Browser / Music (matches Echo's parse_track_app)
        label = _format_slot_label(base_label, names) if role in ("voice", "browser", "music") else base_label
        slots.append(
            TrackSlotPlan(
                slot=slot_idx,
                role=role,
                label=label,
                source_audio_indices=indices,
                source_names=names,
                needs_mix=len(indices) > 1,
                is_silence=False,
            )
        )
        if role in ("game", "voice", "browser", "music", "mic"):
            if role == "voice" and names:
                summary_parts.append("+".join(dict.fromkeys(n for n in names if n)))
            else:
                summary_parts.append(base_label)

    detail = ", ".join(summary_parts) if summary_parts else "Mix"
    return True, slots, f"{len(streams)}→7 tracks ({detail})"


def measure_mean_db(ffmpeg: Path, video_path: Path, audio_index: int) -> float:
    """Measure mean volume (dB) of one audio stream using ffmpeg volumedetect."""
    cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-nostats",
        "-i", str(video_path),
        "-map", f"0:a:{audio_index}",
        "-af", "volumedetect",
        "-vn", "-sn",
        "-f", "null", "-",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        **subprocess_kwargs(),
    )
    if proc.returncode != 0:
        return -91.0
    m = _MEAN_VOL_RE.search(proc.stderr)
    if not m:
        return -91.0
    raw = m.group(1).lower()
    if "inf" in raw:
        return -91.0
    try:
        return float(raw)
    except ValueError:
        return -91.0


def _resolve_multi_source_slots(
    ffmpeg: Path,
    src: Path,
    slots: list[TrackSlotPlan],
) -> list[TrackSlotPlan]:
    """Resolve slots with multiple source tracks by dropping silent ones (avoids needless re-encode)."""
    resolved: list[TrackSlotPlan] = []
    for sl in slots:
        if sl.is_silence or len(sl.source_audio_indices) <= 1:
            resolved.append(sl)
            continue

        dbs = [measure_mean_db(ffmpeg, src, idx) for idx in sl.source_audio_indices]
        loud = [
            (idx, name)
            for idx, name, db in zip(sl.source_audio_indices, sl.source_names, dbs)
            if db > _SILENT_DB_THRESHOLD
        ]

        base_label = dict(ECHO_TRACK_SLOTS)[sl.slot]
        if len(loud) == 1:
            idx, name = loud[0]
            label = _format_slot_label(base_label, [name]) if sl.role in ("voice", "browser", "music") else base_label
            resolved.append(
                TrackSlotPlan(
                    slot=sl.slot,
                    role=sl.role,
                    label=label,
                    source_audio_indices=[idx],
                    source_names=[name],
                    needs_mix=False,
                    is_silence=False,
                )
            )
        elif len(loud) == 0:
            # All tracks silent: keep the first track as a pure copy
            first_idx = sl.source_audio_indices[0]
            first_name = sl.source_names[0]
            label = _format_slot_label(base_label, [first_name]) if sl.role in ("voice", "browser", "music") else base_label
            resolved.append(
                TrackSlotPlan(
                    slot=sl.slot,
                    role=sl.role,
                    label=label,
                    source_audio_indices=[first_idx],
                    source_names=[first_name],
                    needs_mix=False,
                    is_silence=False,
                )
            )
        else:
            indices = [x[0] for x in loud]
            names = [x[1] for x in loud]
            label = _format_slot_label(base_label, names) if sl.role in ("voice", "browser", "music") else base_label
            resolved.append(
                TrackSlotPlan(
                    slot=sl.slot,
                    role=sl.role,
                    label=label,
                    source_audio_indices=indices,
                    source_names=names,
                    needs_mix=True,
                    is_silence=False,
                )
            )
    return resolved


def remux_to_echo_7tracks(
    ffmpeg: Path,
    ffprobe: Path,
    src: Path,
    dst_tmp: Path,
    duration: float,
    slots: list[TrackSlotPlan],
    source_codecs: dict[int, str] | None = None,
) -> tuple[list[TrackSlotPlan], dict]:
    """Losslessly remux src video + audio into Echo's 7-track MP4 layout at dst_tmp."""
    if len(slots) != 7:
        raise ValueError(f"Expected exactly 7 audio slots, got: {len(slots)}")

    src_info = probe_video_info(ffprobe, src)
    if src_info["video_count"] < 1:
        raise RuntimeError(f"Clip has no video stream: {src.name}")

    if source_codecs is None:
        source_codecs = {
            idx: str(tr.get("codec") or "").lower()
            for idx, tr in enumerate(src_info.get("audio_tracks") or [])
        }

    resolved_slots = _resolve_multi_source_slots(ffmpeg, src, slots)
    sil_dur = max(float(duration or src_info.get("duration") or 0.0), 0.1)

    cmd: list[str] = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(src),
    ]

    # One tiny silent lavfi input per silent slot (most reliable across FFmpeg builds)
    silence_input_for_slot: dict[int, int] = {}
    next_input = 1
    for sl in resolved_slots:
        if sl.is_silence:
            cmd.extend(["-f", "lavfi", "-t", f"{sil_dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"])
            silence_input_for_slot[sl.slot] = next_input
            next_input += 1

    # Build filter_complex only if any slot needs mixing (e.g. multiple active voice apps)
    filters: list[str] = []
    for sl in resolved_slots:
        if sl.needs_mix and len(sl.source_audio_indices) > 1:
            ins = "".join(f"[0:a:{i}]" for i in sl.source_audio_indices)
            filters.append(f"{ins}amix=inputs={len(sl.source_audio_indices)}:normalize=0:duration=longest[mix_{sl.slot}]")

    if filters:
        cmd.extend(["-filter_complex", ";".join(filters)])

    # Copy video stream untouched
    cmd.extend(["-map", "0:v:0", "-c:v", "copy"])

    codec_args: list[str] = []
    meta_args: list[str] = []
    for sl in resolved_slots:
        if sl.is_silence:
            inp_idx = silence_input_for_slot[sl.slot]
            cmd.extend(["-map", f"{inp_idx}:a:0"])
            codec_args.extend([f"-c:a:{sl.slot}", "aac", f"-b:a:{sl.slot}", "32k", f"-ac:a:{sl.slot}", "2"])
        elif sl.needs_mix:
            cmd.extend(["-map", f"[mix_{sl.slot}]"])
            codec_args.extend([f"-c:a:{sl.slot}", "aac", f"-b:a:{sl.slot}", "192k", f"-ac:a:{sl.slot}", "2"])
        else:
            src_idx = sl.source_audio_indices[0]
            cmd.extend(["-map", f"0:a:{src_idx}"])
            src_codec = (source_codecs.get(src_idx) or "").lower()
            if not src_codec or src_codec in _MP4_COPY_SAFE_AUDIO_CODECS:
                codec_args.extend([f"-c:a:{sl.slot}", "copy"])
            else:
                # Transcode MP4-incompatible codecs (e.g. PCM, Vorbis, FLAC) safely to AAC
                codec_args.extend([f"-c:a:{sl.slot}", "aac", f"-b:a:{sl.slot}", "192k", f"-ac:a:{sl.slot}", "2"])

        # handler_name is read by Echo; title is written by FFmpeg MP4 muxer to udta/name (VLC/Resolve/Medal)
        meta_args.extend([
            f"-metadata:s:a:{sl.slot}", f"handler_name={sl.label}",
            f"-metadata:s:a:{sl.slot}", f"title={sl.label}",
        ])
        disp = "default" if sl.slot == 0 else "0"
        meta_args.extend([f"-disposition:a:{sl.slot}", disp])

    cmd.extend(codec_args)
    cmd.extend(meta_args)
    cmd.extend(["-movflags", "+faststart", "-f", "mp4", str(dst_tmp)])

    dst_tmp.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        **subprocess_kwargs(),
    )
    if proc.returncode != 0:
        if dst_tmp.exists():
            dst_tmp.unlink(missing_ok=True)
        raise RuntimeError(f"FFmpeg remux failed ({src.name}): {proc.stderr.strip()}")

    if not dst_tmp.is_file() or dst_tmp.stat().st_size <= 1024:
        if dst_tmp.exists():
            dst_tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Remux output is missing or unexpectedly small: {dst_tmp}")

    info = probe_video_info(ffprobe, dst_tmp)
    if info["video_count"] < 1 or info["audio_count"] != 7:
        dst_tmp.unlink(missing_ok=True)
        raise RuntimeError(
            f"Output verification failed for {src.name}: "
            f"video={info['video_count']}, audio={info['audio_count']} (expected >=1 and 7)"
        )

    return resolved_slots, info
