from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def default_worker_count() -> int:
    """Pick a balanced default worker count based on logical CPU cores."""
    return min(6, max(2, (os.cpu_count() or 4) // 2))


@dataclass
class AudioStreamInfo:
    index: int
    audio_index: int
    codec: str
    name: str = ""
    handler_name: str = ""
    title: str = ""
    bitrate: int = 0
    sample_rate: int = 0
    channels: int = 0
    mean_db: float | None = None


@dataclass
class BookmarkInfo:
    time: float
    name: str
    data: dict = field(default_factory=dict)


@dataclass
class ClipRecord:
    content_id: str
    source_path: Path
    rel_folder: str
    game: str
    raw_title: str
    created_at: int
    mtime: float
    size_bytes: int
    duration: float
    is_edit: bool = False
    is_favorited: bool = False
    tags: list[str] = field(default_factory=list)
    collections: list[str] = field(default_factory=list)
    bookmarks: list[BookmarkInfo] = field(default_factory=list)
    db_audio_streams: list[dict] = field(default_factory=list)
    recorder_process: str = ""
    mic_device_name: str = ""
    thumbnail_path: Path | None = None
    probed_streams: list[AudioStreamInfo] | None = None
    from_db: bool = True
    source_kind: str = "medal"  # "medal" | "echo"
    echo_source_dir: Path | None = None
    note: str = ""


@dataclass
class TrackSlotPlan:
    slot: int
    role: str
    label: str
    source_audio_indices: list[int] = field(default_factory=list)
    source_names: list[str] = field(default_factory=list)
    needs_mix: bool = False
    is_silence: bool = False


@dataclass
class ClipPlan:
    clip: ClipRecord
    target_folder: str
    target_stem: str
    target_path: Path
    action: str  # "hardlink", "copy", "remux_copy", "remux_inplace_hardlink", "skip_synced"
    needs_remux: bool
    track_summary: str
    slots: list[TrackSlotPlan] = field(default_factory=list)
    estimated_extra_bytes: int = 0
    already_synced: bool = False
    is_hardlinked: bool = False
    is_echo_7track: bool = False
    actual_extra_bytes: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def target_rel(self) -> str:
        if self.target_folder:
            return f"{self.target_folder}/{self.target_path.name}"
        return self.target_path.name


@dataclass
class ConvertOptions:
    medal_dir: Path
    medal_db: Path | None
    output_dir: Path
    ffmpeg_path: Path
    ffprobe_path: Path
    mode: str = "inplace"  # "inplace" (default; remux in-place + hardlink, .medal_bak backups on by default) | "safe" (read-only originals)
    keep_emojis: bool = True
    append_date: bool = True
    write_marks: bool = True
    write_meta: bool = True
    copy_thumbnails: bool = True
    include_unindexed: bool = True
    include_existing_echo: bool = True
    existing_echo_dir: Path | None = None
    keep_inplace_backup: bool = True
    faststart: bool = False
    max_workers: int = field(default_factory=default_worker_count)
    echo_settings_path: Path | None = None


@dataclass
class ConvertResult:
    content_id: str
    target_path: Path | None
    status: str  # "ok", "skipped", "error"
    message: str
    duration_s: float = 0.0
    action: str = ""
    warnings: list[str] = field(default_factory=list)
