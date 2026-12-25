"""Pure-Python MP4/MOV box inspector — reads codec, duration, track labels & bitrates via seek() only."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from .models import AudioStreamInfo

_FOURCC_TO_CODEC = {
    "avc1": "h264",
    "avc3": "h264",
    "hvc1": "hevc",
    "hev1": "hevc",
    "av01": "av1",
    "mp4v": "mpeg4",
    "vp09": "vp9",
    "mp4a": "aac",
    "Opus": "opus",
    "opus": "opus",
    "ac-3": "ac3",
    "ec-3": "eac3",
    "alac": "alac",
    ".mp3": "mp3",
    "fLaC": "flac",
    "flac": "flac",
    "sowt": "pcm_s16le",
    "twos": "pcm_s16be",
}

_MAX_BOXES_PER_LEVEL = 1024
_MAX_STSZ_ENTRIES = 2_000_000


@dataclass
class MP4ProbeResult:
    duration: float = 0.0
    video_count: int = 0
    video_codec: str = ""
    audio_streams: list[AudioStreamInfo] = field(default_factory=list)


def _iter_boxes(f: BinaryIO, start: int, end: int) -> list[tuple[bytes, int, int]]:
    out: list[tuple[bytes, int, int]] = []
    pos = start
    while pos + 8 <= end and len(out) < _MAX_BOXES_PER_LEVEL:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size, btype = struct.unpack(">I4s", hdr)
        head = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            (size,) = struct.unpack(">Q", ext)
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            break
        out.append((btype, pos + head, pos + size))
        pos += size
    return out


def _find_box(f: BinaryIO, start: int, end: int, target: bytes) -> tuple[int, int] | None:
    for btype, bs, be in _iter_boxes(f, start, end):
        if btype == target:
            return bs, be
    return None


def _parse_timescale_duration(f: BinaryIO, start: int, end: int) -> float:
    """Parse mvhd or mdhd version 0/1 duration in seconds."""
    if end - start < 20:
        return 0.0
    f.seek(start)
    ver = f.read(1)[0]
    if ver == 1:
        if end - start < 32:
            return 0.0
        f.seek(start + 20)
        raw = f.read(12)
        if len(raw) < 12:
            return 0.0
        timescale, duration = struct.unpack(">IQ", raw)
    else:
        f.seek(start + 12)
        raw = f.read(8)
        if len(raw) < 8:
            return 0.0
        timescale, duration = struct.unpack(">II", raw)
    if timescale <= 0:
        return 0.0
    return float(duration) / float(timescale)


def _decode_handler_name(raw: bytes) -> str:
    if not raw:
        return ""
    # Strip trailing NULs first only after checking QuickTime Pascal length prefix
    if raw[0] > 0 and raw[0] == len(raw) - 1:
        raw = raw[1:]
    return raw.rstrip(b"\x00").decode("utf-8", errors="replace").strip()


def _parse_stsz_total_bytes(f: BinaryIO, start: int, end: int) -> int:
    if end - start < 12:
        return 0
    f.seek(start + 4)  # skip version(1) + flags(3)
    hdr = f.read(8)
    if len(hdr) < 8:
        return 0
    sample_size, sample_count = struct.unpack(">II", hdr)
    if sample_size > 0:
        return sample_size * sample_count
    if sample_count == 0 or sample_count > _MAX_STSZ_ENTRIES:
        return 0
    byte_len = sample_count * 4
    if start + 12 + byte_len > end:
        return 0
    raw = f.read(byte_len)
    if len(raw) < byte_len:
        return 0
    return sum(struct.unpack(f">{sample_count}I", raw))


def _parse_codec(f: BinaryIO, start: int, end: int) -> str:
    if end - start < 16:
        return ""
    f.seek(start + 12)
    raw = f.read(4)
    if len(raw) < 4:
        return ""
    fourcc = raw.decode("latin1", errors="ignore")
    return _FOURCC_TO_CODEC.get(fourcc, fourcc.lower())


def inspect_mp4(path: Path) -> MP4ProbeResult | None:
    """Inspect MP4/MOV moov headers in sub-millisecond time without spawning ffprobe.

    Returns None for non-MP4 files or unreadable headers so callers fall back to ffprobe.
    """
    try:
        file_size = path.stat().st_size
    except OSError:
        return None
    if file_size < 16:
        return None

    try:
        with path.open("rb") as f:
            moov = _find_box(f, 0, file_size, b"moov")
            if moov is None:
                return None

            result = MP4ProbeResult()
            audio_idx = 0

            for btype, bs, be in _iter_boxes(f, *moov):
                if btype == b"mvhd":
                    result.duration = _parse_timescale_duration(f, bs, be)
                elif btype != b"trak":
                    continue

                trak_boxes = _iter_boxes(f, bs, be)
                mdia = next(((s, e) for k, s, e in trak_boxes if k == b"mdia"), None)
                if mdia is None:
                    continue

                mdia_boxes = _iter_boxes(f, *mdia)
                hdlr = next(((s, e) for k, s, e in mdia_boxes if k == b"hdlr"), None)
                if hdlr is None or hdlr[1] - hdlr[0] < 12:
                    continue

                f.seek(hdlr[0])
                hraw = f.read(min(512, hdlr[1] - hdlr[0]))
                if len(hraw) < 12:
                    continue
                htype = hraw[8:12]
                hname = _decode_handler_name(hraw[24:]) if len(hraw) > 24 else ""

                minf = next(((s, e) for k, s, e in mdia_boxes if k == b"minf"), None)
                stbl = _find_box(f, *minf, b"stbl") if minf else None
                stsd = _find_box(f, *stbl, b"stsd") if stbl else None
                codec = _parse_codec(f, *stsd) if stsd else ""

                if htype == b"vide":
                    result.video_count += 1
                    if not result.video_codec:
                        result.video_codec = codec
                    continue

                if htype != b"soun":
                    continue

                # Track duration & average bitrate from stsz
                mdhd = next(((s, e) for k, s, e in mdia_boxes if k == b"mdhd"), None)
                trak_dur = _parse_timescale_duration(f, *mdhd) if mdhd else result.duration
                if trak_dur <= 0:
                    trak_dur = result.duration

                bitrate = 0
                if stbl and trak_dur > 0:
                    stsz = _find_box(f, *stbl, b"stsz")
                    if stsz:
                        total_bytes = _parse_stsz_total_bytes(f, *stsz)
                        if total_bytes > 0:
                            bitrate = int((total_bytes * 8) / trak_dur)

                # Medal stores per-app track names inside trak > udta > name
                udta_name = ""
                udta = next(((s, e) for k, s, e in trak_boxes if k == b"udta"), None)
                if udta:
                    name_box = _find_box(f, *udta, b"name")
                    if name_box and name_box[1] - name_box[0] > 0:
                        f.seek(name_box[0])
                        nraw = f.read(min(512, name_box[1] - name_box[0]))
                        udta_name = nraw.rstrip(b"\x00").decode("utf-8", errors="replace").strip()

                result.audio_streams.append(
                    AudioStreamInfo(
                        index=result.video_count + audio_idx,
                        audio_index=audio_idx,
                        codec=codec,
                        name=udta_name,
                        handler_name=hname,
                        title=udta_name,
                        bitrate=bitrate,
                    )
                )
                audio_idx += 1

            return result
    except (OSError, struct.error, ValueError):
        return None
