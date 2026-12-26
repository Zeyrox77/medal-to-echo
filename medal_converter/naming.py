from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from .models import ClipPlan, ClipRecord

LOOKALIKE_COLON = "\uA789"  # ꞉ — same replacement Echo's file_name.rs uses
FORBIDDEN_FILE_CHARS = set(r'\/*?<>|')
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv", ".wmv")

_DEFAULT_DATE_TITLE_RE = re.compile(
    r"^[A-Za-z0-9 &:'_\-\uA789]+ \d{1,2}\.\d{1,2}\.\d{4} \d{1,2}:\d{2}:\d{2}$"
)
_MEDAL_FILENAME_RE = re.compile(r"^MedalTV([A-Za-z0-9_]+?)(\d{14,})", re.IGNORECASE)
_ECHO_EDIT_SUFFIX_RE = re.compile(r"\((edit|trim)( \d+)?\)$", re.IGNORECASE)
_ECHO_DATE_SUFFIX_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2}(?: \((?:edit|trim)(?: \d+)?\))?$",
    re.IGNORECASE,
)

# Emoji & symbol ranges used by Medal auto-clips (♠️, 👊, 🔥, 🗡️, ✌️, ⚔️, 💰, etc.)
_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"  # flags
    "\U0001F300-\U0001F5FF"  # misc symbols & pictographs
    "\U0001F600-\U0001F64F"  # emoticons
    "\U0001F680-\U0001F6FF"  # transport & map
    "\U0001F700-\U0001F77F"  # alchemical
    "\U0001F780-\U0001F7FF"  # geometric extended
    "\U0001F800-\U0001F8FF"  # supplemental arrows
    "\U0001F900-\U0001F9FF"  # supplemental symbols & pictographs
    "\U0001FA00-\U0001FA6F"  # chess symbols
    "\U0001FA70-\U0001FAFF"  # symbols extended-A
    "\U00002600-\U000026FF"  # misc symbols (♠, ⚔, etc.)
    "\U00002700-\U000027BF"  # dingbats (✌, etc.)
    "\U0000FE0E\U0000FE0F"   # variation selectors
    "\U0000200D"             # ZWJ
    "\U000020E3"             # combining enclosing keycap
    "]+",
    flags=re.UNICODE,
)

# Split CamelCase names parsed from MedalTV<Game><timestamp> filenames
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

_WINDOWS_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def clean_clip_name(name: str) -> str:
    """Port of Echo's prototype-native/src/file_name.rs clean() + clip_name()."""
    out: list[str] = []
    open_quote = True
    for ch in name.strip():
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            continue
        if ch == '"':
            out.append("\u201C" if open_quote else "\u201D")
            open_quote = not open_quote
        elif ch == ":":
            out.append(LOOKALIKE_COLON)
        elif ch in FORBIDDEN_FILE_CHARS:
            continue
        else:
            out.append(ch)
    cleaned = "".join(out)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.strip(".").strip()
    if cleaned.lower() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def clean_folder_name(name: str) -> str:
    """Clean a game folder name safely for Windows and Echo."""
    out: list[str] = []
    for ch in name.strip():
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            continue
        if ch == ":":
            continue
        if ch in r'\/*?"<>|':
            continue
        out.append(ch)
    cleaned = re.sub(r"\s+", " ", "".join(out)).strip().strip(".").strip()
    if cleaned.lower() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def strip_emojis(text: str) -> str:
    """Remove emojis and normalize whitespace (e.g. '⚔️Kill 💰Thrifty' -> 'Kill Thrifty')."""
    no_emoji = _EMOJI_RE.sub(" ", text)
    # Remove spaces directly before commas caused by emoji removal
    no_emoji = re.sub(r"\s+,", ",", no_emoji)
    return re.sub(r"\s+", " ", no_emoji).strip()


def strip_accidental_video_ext(title: str) -> str:
    """Remove accidental trailing video extension such as 'Fast doublekill.mp4'."""
    t = title.strip()
    low = t.lower()
    for ext in VIDEO_EXTENSIONS:
        if low.endswith(ext) and len(t) > len(ext):
            return t[: -len(ext)].rstrip()
    return t


def is_default_medal_title(title: str) -> bool:
    t = title.strip()
    if not t:
        return True
    low = t.lower()
    if low in ("untitled", "untitled - copy", "untitled clip"):
        return True
    if _DEFAULT_DATE_TITLE_RE.match(t):
        return True
    return False


def _game_from_medal_filename(filename: str) -> str:
    m = _MEDAL_FILENAME_RE.match(filename)
    if not m:
        return ""
    raw = m.group(1)
    # Keep known all-caps game names intact (e.g. REPO, YAPYAP)
    if raw.isupper():
        return raw
    return _CAMEL_SPLIT_RE.sub(" ", raw).strip()


def _game_from_title_prefix(raw_title: str) -> str:
    t = raw_title.strip()
    if _DEFAULT_DATE_TITLE_RE.match(t):
        parts = t.rsplit(" ", 2)
        if len(parts) == 3:
            return parts[0].strip()
    return ""


def _game_from_caption_or_proc(recorder: dict) -> str:
    cap = (recorder.get("captionName") or "").strip()
    if cap:
        # Normalize ALL CAPS like "VALORANT" only if known
        if cap.upper() == "VALORANT":
            return "Valorant"
        return clean_folder_name(cap)
    proc = (recorder.get("processName") or "").strip()
    if proc:
        proc = re.sub(r"-Win64-Shipping$", "", proc, flags=re.IGNORECASE)
        if proc.upper() == "VALORANT":
            return "Valorant"
        return clean_folder_name(proc)
    return ""


def resolve_game_name(
    video_path: Path,
    medal_dir: Path,
    category_id: str | None,
    cat_map: dict[str, str],
    raw_title: str,
    recorder: dict | None = None,
) -> tuple[str, bool]:
    """Return (game_folder, is_edit) for a Medal clip path."""
    recorder = recorder or {}
    try:
        rel_parts = video_path.resolve().relative_to(medal_dir.resolve()).parts
    except ValueError:
        try:
            rel_parts = video_path.relative_to(medal_dir).parts
        except ValueError:
            rel_parts = video_path.parts[-3:]

    top = rel_parts[0].lower() if len(rel_parts) >= 2 else ""

    if top == "clips" and len(rel_parts) >= 3:
        return clean_folder_name(rel_parts[1]), False

    if top in ("edits", "video-editor"):
        is_edit = True
        fallback = "Edits"
    elif top == "imported":
        is_edit = False
        fallback = "Imported"
    else:
        is_edit = False
        fallback = clean_folder_name(rel_parts[0]) if len(rel_parts) >= 2 else "Clips"

    if category_id and cat_map.get(category_id):
        return clean_folder_name(cat_map[category_id]), is_edit

    by_name = _game_from_medal_filename(video_path.name)
    if by_name:
        return clean_folder_name(by_name), is_edit

    by_title = _game_from_title_prefix(raw_title)
    if by_title:
        return clean_folder_name(by_title), is_edit

    by_rec = _game_from_caption_or_proc(recorder)
    if by_rec:
        return clean_folder_name(by_rec), is_edit

    return clean_folder_name(fallback) or "Clips", is_edit


def format_echo_date(ts: int | float) -> str:
    """Format timestamp to match Echo's exact 20-byte ' YYYY-MM-DD HH-MM-SS' date_at() pattern."""
    d = dt.datetime.fromtimestamp(float(ts))
    return d.strftime("%Y-%m-%d %H-%M-%S")


def build_stem(clip: ClipRecord, keep_emojis: bool = True, append_date: bool = True) -> str:
    """Build target filename stem (without .mp4) compatible with Echo's library.rs."""
    ts = clip.created_at if clip.created_at > 0 else clip.mtime
    date_str = format_echo_date(ts)

    # Preserve native Echo clip stems verbatim (never strip emojis, double-date, or re-tag)
    if clip.source_kind == "echo":
        return clean_clip_name(clip.raw_title or clip.source_path.stem) or f"Clip {date_str}"

    raw = strip_accidental_video_ext(clip.raw_title or "")
    if is_default_medal_title(raw):
        base = clean_clip_name(clip.game or "Clip") or "Clip"
        stem = f"{base} {date_str}"
    else:
        title = raw if keep_emojis else strip_emojis(raw)
        title = clean_clip_name(title)
        if not title:
            base = clean_clip_name(clip.game or "Clip") or "Clip"
            stem = f"{base} {date_str}"
        elif append_date and not _ECHO_DATE_SUFFIX_RE.search(title):
            stem = f"{title} {date_str}"
        else:
            stem = title

    if clip.is_edit and not _ECHO_EDIT_SUFFIX_RE.search(stem):
        stem = f"{stem} (edit)"

    # Keep filename safely below Windows limits (leave room for extension and .thumbs suffixes)
    max_len = 150
    if len(stem) > max_len:
        if append_date or is_default_medal_title(raw):
            suffix = f" {date_str}"
            if clip.is_edit and not stem.endswith(" (edit)"):
                suffix = f" {date_str} (edit)"
            elif clip.is_edit:
                suffix = f" {date_str} (edit)"
            stem = f"{stem[: max_len - len(suffix)].rstrip()}{suffix}"
        else:
            stem = stem[:max_len].rstrip()

    return clean_clip_name(stem) or f"Clip {date_str}"


def deduplicate_stems(plans: list[ClipPlan], reserved_stems: set[str] | None = None) -> None:
    """Ensure every clip has a unique case-insensitive stem globally (Echo keys .thumbs by stem)."""
    used_stems: set[str] = {s.lower() for s in (reserved_stems or ()) if s}
    used_rel_paths: set[str] = set()

    # Lock already-synced clips first so existing Echo files & sidecars are never renamed
    for plan in plans:
        if plan.already_synced:
            used_stems.add(plan.target_stem.lower())
            used_rel_paths.add(plan.target_rel.lower())

    # Deterministic order: oldest first, then source filename
    ordered = sorted(
        (p for p in plans if not p.already_synced),
        key=lambda p: (p.clip.created_at or p.clip.mtime, p.clip.source_path.name.lower()),
    )
    for plan in ordered:
        ext = plan.clip.source_path.suffix.lower() or ".mp4"
        if ext not in (".mp4", ".mkv", ".mov", ".webm"):
            ext = ".mp4"

        base_stem = clean_clip_name(plan.target_stem) or f"Clip {format_echo_date(plan.clip.mtime)}"
        folder = plan.target_folder
        candidate = base_stem
        idx = 2

        while True:
            rel_key = f"{folder}/{candidate}{ext}".lower() if folder else f"{candidate}{ext}".lower()
            if candidate.lower() not in used_stems and rel_key not in used_rel_paths:
                break
            # Preserve trailing (edit) badge nicely if present
            m = _ECHO_EDIT_SUFFIX_RE.search(base_stem)
            if m:
                prefix = base_stem[: m.start()].rstrip()
                suffix = m.group(0)
                candidate = f"{prefix} ({idx}) {suffix}"
            else:
                candidate = f"{base_stem} ({idx})"
            idx += 1

        used_stems.add(candidate.lower())
        rel_final = f"{folder}/{candidate}{ext}".lower() if folder else f"{candidate}{ext}".lower()
        used_rel_paths.add(rel_final)

        plan.target_stem = candidate
        out_root = plan.target_path.parent
        # Preserve original output root calculated by caller
        plan.target_path = out_root / f"{candidate}{ext}"
