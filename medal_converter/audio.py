from __future__ import annotations

import json
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from .models import AudioStreamInfo, TrackSlotPlan
from .mp4box import inspect_mp4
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
_SILENT_AAC_BITRATE_MAX = 3500  # Silent 48kHz stereo AAC in Medal is ~2.27 kbps; speech is 60-150+ kbps
_MP4_FAST_EXTS = {".mp4", ".m4v", ".mov"}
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


class SilenceCache:
    """Thread-safe cache holding one reusable silent 48kHz stereo AAC asset for instant -c copy."""

    def __init__(self, ffmpeg: Path, loop_seconds: float = 60.0) -> None:
        self._ffmpeg = ffmpeg
        self._loop_seconds = max(0.2, float(loop_seconds))
        self._lock = threading.Lock()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._path: Path | None = None

    def get_file(self) -> Path:
        with self._lock:
            if self._path is not None and self._path.is_file():
                return self._path
            self._tmpdir = tempfile.TemporaryDirectory(prefix="medal_echo_sil_")
            target = Path(self._tmpdir.name) / "silence_48k_stereo.m4a"
            cmd = [
                str(self._ffmpeg),
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-f", "lavfi",
                "-t", f"{self._loop_seconds:.3f}",
                "-i", "anullsrc=r=48000:cl=stereo",
                "-c:a", "aac",
                "-b:a", "32k",
                "-ac", "2",
                "-f", "mp4",
                str(target),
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
            if proc.returncode != 0 or not target.is_file():
                raise RuntimeError(f"Failed to generate reusable silence track: {proc.stderr.strip()}")
            self._path = target
            return target

    def cleanup(self) -> None:
        with self._lock:
            if self._tmpdir is not None:
                try:
                    self._tmpdir.cleanup()
                except OSError:
                    pass
                self._tmpdir = None
                self._path = None

    def __enter__(self) -> SilenceCache:
        return self

    def __exit__(self, *_exc) -> None:
        self.cleanup()


def probe_streams(ffprobe: Path, video_path: Path) -> tuple[list[AudioStreamInfo], float]:
    """Probe audio streams using fast MP4 box inspection first, falling back to ffprobe."""
    if video_path.suffix.lower() in _MP4_FAST_EXTS:
        parsed = inspect_mp4(video_path)
        if parsed is not None and (parsed.video_count >= 1 or parsed.audio_streams):
            return parsed.audio_streams, parsed.duration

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

    stream_by_idx = {s.audio_index: s for s in streams}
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

        # Fast preview shortcut: drop known-silent AAC tracks (~2.27 kbps) when a slot has multiple apps
        if len(items) > 1:
            active = [
                (idx, name)
                for idx, name in items
                if not (
                    (s_info := stream_by_idx.get(idx)) is not None
                    and s_info.codec.lower() == "aac"
                    and 0 < s_info.bitrate <= _SILENT_AAC_BITRATE_MAX
                )
            ]
            items = active if active else [items[0]]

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


def verify_echo_output(
    ffprobe: Path,
    video_path: Path,
    expected_handlers: list[str],
    orig_duration: float = 0.0,
) -> dict:
    """Fast structural & handler verification using MP4 box headers (ffprobe fallback)."""
    if not video_path.is_file() or video_path.stat().st_size <= 1024:
        video_path.unlink(missing_ok=True)
        raise RuntimeError(f"Remux output is missing or unexpectedly small: {video_path}")

    parsed = inspect_mp4(video_path) if video_path.suffix.lower() in _MP4_FAST_EXTS else None
    if parsed is not None:
        info = {
            "video_count": parsed.video_count,
            "video_codec": parsed.video_codec,
            "audio_count": len(parsed.audio_streams),
            "audio_tracks": [
                {
                    "index": s.index,
                    "codec": s.codec,
                    "handler_name": s.handler_name,
                    "title": s.title,
                    "name": s.name,
                }
                for s in parsed.audio_streams
            ],
            "duration": parsed.duration,
        }
    else:
        info = probe_video_info(ffprobe, video_path)

    if info["video_count"] < 1 or info["audio_count"] != len(expected_handlers):
        video_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Output verification failed for {video_path.name}: "
            f"video={info['video_count']}, audio={info['audio_count']} (expected >=1 and {len(expected_handlers)})"
        )

    actual_handlers = [tr["handler_name"] for tr in info["audio_tracks"]]
    if actual_handlers != expected_handlers:
        video_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Handler tag mismatch for {video_path.name}: got {actual_handlers!r}, expected {expected_handlers!r}"
        )

    out_dur = float(info.get("duration") or 0.0)
    if orig_duration > 0 and out_dur > 0:
        tol = max(2.5, orig_duration * 0.08)
        if abs(out_dur - orig_duration) > tol:
            video_path.unlink(missing_ok=True)
            raise RuntimeError(
                f"Output duration mismatch for {video_path.name}: "
                f"got {out_dur:.2f}s, expected ~{orig_duration:.2f}s"
            )

    return info


def measure_mean_dbs_batch(ffmpeg: Path, video_path: Path, audio_indices: list[int]) -> dict[int, float]:
    """Measure mean volume (dB) of multiple audio tracks in ONE FFmpeg invocation."""
    if not audio_indices:
        return {}
    if len(audio_indices) == 1:
        idx = audio_indices[0]
        return {idx: measure_mean_db(ffmpeg, video_path, idx)}

    # Using -filter_complex gives each volumedetect a unique index (Parsed_volumedetect_0, _1, ...)
    cmd = [str(ffmpeg), "-hide_banner", "-nostats", "-i", str(video_path)]
    f_parts = [f"[0:a:{idx}]volumedetect[vd{pos}]" for pos, idx in enumerate(audio_indices)]
    cmd.extend(["-filter_complex", ";".join(f_parts)])
    for pos in range(len(audio_indices)):
        cmd.extend(["-map", f"[vd{pos}]"])
    cmd.extend(["-vn", "-sn", "-f", "null", "-"])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        **subprocess_kwargs(),
    )
    results: dict[int, float] = {}
    if proc.returncode == 0:
        current_pos: int | None = None
        for line in proc.stderr.splitlines():
            pm = re.search(r"Parsed_volumedetect_(\d+)", line)
            if pm:
                current_pos = int(pm.group(1))
            vm = _MEAN_VOL_RE.search(line)
            if vm and current_pos is not None and 0 <= current_pos < len(audio_indices):
                raw = vm.group(1).lower()
                val = -91.0 if "inf" in raw else float(raw)
                results[audio_indices[current_pos]] = val

    # Fall back per-track only for any indices missing from stderr output
    for idx in audio_indices:
        if idx not in results:
            results[idx] = measure_mean_db(ffmpeg, video_path, idx)
    return results


def _resolve_multi_source_slots(
    ffmpeg: Path,
    src: Path,
    slots: list[TrackSlotPlan],
    stream_map: dict[int, AudioStreamInfo] | None = None,
) -> list[TrackSlotPlan]:
    """Resolve multi-source slots using bitrate shortcut first, then single-pass volumedetect."""
    stream_map = stream_map or {}
    resolved: list[TrackSlotPlan] = []
    for sl in slots:
        if sl.is_silence or len(sl.source_audio_indices) <= 1:
            resolved.append(sl)
            continue

        # Fast path: silent Medal AAC tracks (~2.27 kbps) skip FFmpeg completely
        known_silent: set[int] = set()
        ambiguous: list[int] = []
        for idx in sl.source_audio_indices:
            info = stream_map.get(idx)
            if info and info.codec.lower() == "aac" and 0 < info.bitrate <= _SILENT_AAC_BITRATE_MAX:
                known_silent.add(idx)
            else:
                ambiguous.append(idx)

        measured: dict[int, float] = {}
        if len(ambiguous) >= 2:
            measured = measure_mean_dbs_batch(ffmpeg, src, ambiguous)

        loud: list[tuple[int, str]] = []
        for idx, name in zip(sl.source_audio_indices, sl.source_names):
            if idx in known_silent:
                continue
            if idx in measured and measured[idx] <= _SILENT_DB_THRESHOLD:
                continue
            loud.append((idx, name))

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
    source_streams: list[AudioStreamInfo] | None = None,
    silence_cache: SilenceCache | None = None,
    faststart: bool = False,
) -> tuple[list[TrackSlotPlan], dict]:
    """Losslessly remux src video + audio into Echo's 7-track MP4 layout at dst_tmp."""
    if len(slots) != 7:
        raise ValueError(f"Expected exactly 7 audio slots, got: {len(slots)}")

    stream_map: dict[int, AudioStreamInfo] = {}
    if source_streams is not None:
        stream_map = {s.audio_index: s for s in source_streams}
        if source_codecs is None:
            source_codecs = {s.audio_index: s.codec.lower() for s in source_streams}
        sil_dur = max(float(duration or 0.0), 0.1)
    else:
        parsed = inspect_mp4(src) if src.suffix.lower() in _MP4_FAST_EXTS else None
        if parsed is not None:
            if parsed.video_count < 1:
                raise RuntimeError(f"Clip has no video stream: {src.name}")
            stream_map = {s.audio_index: s for s in parsed.audio_streams}
            if source_codecs is None:
                source_codecs = {s.audio_index: s.codec.lower() for s in parsed.audio_streams}
            sil_dur = max(float(duration or parsed.duration or 0.0), 0.1)
        else:
            src_info = probe_video_info(ffprobe, src)
            if src_info["video_count"] < 1:
                raise RuntimeError(f"Clip has no video stream: {src.name}")
            if source_codecs is None:
                source_codecs = {
                    idx: str(tr.get("codec") or "").lower()
                    for idx, tr in enumerate(src_info.get("audio_tracks") or [])
                }
            sil_dur = max(float(duration or src_info.get("duration") or 0.0), 0.1)

    resolved_slots = _resolve_multi_source_slots(ffmpeg, src, slots, stream_map)
    has_silence = any(sl.is_silence for sl in resolved_slots)

    cmd: list[str] = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(src),
    ]

    # Reusable silent AAC asset looped & stream-copied to every silent slot (0% CPU encoding!)
    use_cached_silence = False
    silence_input_for_slot: dict[int, int] = {}
    if has_silence:
        if silence_cache is not None:
            sil_file = silence_cache.get_file()
            cmd.extend(["-stream_loop", "-1", "-t", f"{sil_dur:.3f}", "-i", str(sil_file)])
            use_cached_silence = True
        else:
            next_input = 1
            for sl in resolved_slots:
                if sl.is_silence:
                    cmd.extend(["-f", "lavfi", "-t", f"{sil_dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"])
                    silence_input_for_slot[sl.slot] = next_input
                    next_input += 1

    # Build filter_complex only when 2+ tracks in the same slot actually carry audio
    filters: list[str] = []
    for sl in resolved_slots:
        if sl.needs_mix and len(sl.source_audio_indices) > 1:
            ins = "".join(f"[0:a:{i}]" for i in sl.source_audio_indices)
            filters.append(f"{ins}amix=inputs={len(sl.source_audio_indices)}:normalize=0:duration=longest[mix_{sl.slot}]")

    if filters:
        cmd.extend(["-filter_complex", ";".join(filters)])

    cmd.extend(["-map", "0:v:0", "-c:v", "copy"])

    codec_args: list[str] = []
    meta_args: list[str] = []
    for sl in resolved_slots:
        if sl.is_silence:
            if use_cached_silence:
                cmd.extend(["-map", "1:a:0"])
                codec_args.extend([f"-c:a:{sl.slot}", "copy"])
            else:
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
                codec_args.extend([f"-c:a:{sl.slot}", "aac", f"-b:a:{sl.slot}", "192k", f"-ac:a:{sl.slot}", "2"])

        meta_args.extend([
            f"-metadata:s:a:{sl.slot}", f"handler_name={sl.label}",
            f"-metadata:s:a:{sl.slot}", f"title={sl.label}",
        ])
        disp = "default" if sl.slot == 0 else "0"
        meta_args.extend([f"-disposition:a:{sl.slot}", disp])

    cmd.extend(codec_args)
    cmd.extend(meta_args)
    if faststart:
        cmd.extend(["-movflags", "+faststart"])
    cmd.extend(["-f", "mp4", str(dst_tmp)])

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

    expected_handlers = [sl.label for sl in resolved_slots]
    info = verify_echo_output(ffprobe, dst_tmp, expected_handlers, orig_duration=sil_dur)
    return resolved_slots, info
