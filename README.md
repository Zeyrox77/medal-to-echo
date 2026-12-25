# Medal → Echo

[![CI](https://github.com/Zeyrox77/medal-to-echo/actions/workflows/ci.yml/badge.svg)](https://github.com/Zeyrox77/medal-to-echo/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
![Platform: Windows](https://img.shields.io/badge/Platform-Windows-0078D6)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-stdlib%20only-4ade80)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow)

Losslessly migrate your **Medal.tv** clip library to **Echo (EchoClip)** — preserving **auto-clip titles** (`♠️Ace`, `👊3K`, `🔥4K`), **separated audio tracks** (`Game`, `Discord`, `Mic`, etc.), **kill/event bookmarks**, and **collections/tags** without breaking Medal.

---

## Why is this needed?

If you simply point Echo at your existing Medal folder, three things break:

1. **Missing auto-clip titles:** Medal keeps filenames generic (`MedalTVValorant20261224011242957.mp4`) and stores titles inside its SQLite database (`medal-*.db`). Echo reads clip titles directly from filenames.
2. **Missing or unnamed audio tracks:** Medal stores app names in the MP4 `name` tag and records 4–5 audio streams (`All Audio`, `Game`, `Discord.exe`, `Microphone`). Echo strictly reads `handler_name` and expects a fixed **7-track layout** for per-app audio (with prefixes like `Voice chat: Discord`).
3. **Missing event markers & folder clutter:** Medal's kill/round bookmarks live only inside its DB, and pointing Echo directly at the Medal root creates `Clips/<Game>` alongside system folders (`Databases`, `Temp`, `Thumbnails`).

**Medal → Echo** bridges all three automatically using Echo's own `ffmpeg.exe` / `ffprobe.exe` — with **zero video re-encoding** (`-c:v copy`).

---

## Features

- **Zero external Python dependencies:** Uses only the Python 3.11+ standard library (`tkinter`/`ttk`, `sqlite3`, `subprocess`, `concurrent.futures`).
- **Auto-detection:** Automatically finds your Medal folder (`recorder.clipFolder`), Medal SQLite DB (read-only URI mode, plus legacy `clips.json` fallback), Echo settings (including `my_apps` custom track rules), and Echo's bundled FFmpeg/FFprobe.
- **Modern dark desktop GUI & full CLI:** Live search, filters, sortable preview table, Clip Inspector, disk space meter, Activity Log, built-in Quick Guide, **1-Clip Test** with `ffprobe` verification popup, and right-click context menu.
- **Multi-game event bookmarks:** Exports Valorant, CS2, League of Legends, Rocket League, Minecraft, Dota 2, and Steam Achievement bookmarks to Echo's `.thumbs/<name>.marks.json` (and deaths to `.deaths.json`).
- **Smart dual-voice handling:** When multiple voice apps are present (e.g. Discord + another app), measures track loudness — pure stream copy if only one is active, or `amix` if both have audio.
- **Safe & reversible:** Keeps original timestamps (`mtime`), merges tags/favorites without overwriting existing Echo metadata, creates a one-time backup before switching Echo's `clips_dir`, and tracks synced clips in `medal_echo_sync.json` for fast incremental re-runs.

---

## Migration Modes

| Mode | Original Medal Files | Extra Disk Space | Best For |
|---|---|---|---|
| **Safe / Read-Only** *(Default)* | **100% untouched** | Only for 4/5-track remuxed clips (1/3-track clips use NTFS hardlinks = `0 GB`) | Maximum safety & keeping Medal untouched |
| **Space-Saver / In-Place + Hardlink** | Remuxes 4/5-track MP4s atomically in-place (optional `.medal_bak` backup) | **~0 GB** (without backups) | Low free disk space on the clips drive |

---

## Audio Track Mapping (Medal → Echo 7-Track)

| Echo Slot | Echo `handler_name` | Mapped From |
|---|---|---|
| `a:0` | `Mix` *(default)* | Medal `All Audio` (stream 0) |
| `a:1` | `Desktop` | Desktop audio if present, else silent AAC track |
| `a:2` | `Mic` | `Microphone` / `Mic` |
| `a:3` | `Game` | Game executable track (e.g. `VALORANT-Win64-Shipping`, `Game`) |
| `a:4` | `Voice chat: <App>` | Discord, Discord PTB/Canary, Vesktop, TeamSpeak, Mumble, custom `my_apps`, … |
| `a:5` | `Browser: <App>` | Chrome, Firefox, Edge, Brave, Opera GX, Vivaldi, Zen, … |
| `a:6` | `Music: <App>` | Spotify, VLC, Tidal, Apple Music, foobar2000, … |

> **Note:** 1-track clips and compliant 3-track Medal clips (`Mix`, `Game`, `Mic`) do **not** need remuxing — they are NTFS-hardlinked directly.

---

## Quick Start

### Requirements
- **Windows 10 / 11**
- **Python 3.11+** (tested on 3.11 and 3.13)
- **Echo (EchoClip)** installed *(or FFmpeg/FFprobe on `PATH`)*

### 1. Desktop GUI (Recommended)
Double-click **`Start_Medal_to_Echo.bat`**, or run:
```powershell
python main.py
```
1. Let the automatic read-only scan finish and review the preview table & disk meter.
2. Click **`Test 1 Clip`** to convert a single clip and verify its exact `handler_name` audio tracks via `ffprobe`.
3. Click **`Convert / Sync All`** to migrate the rest of your library.
4. Click **`Switch Echo Folder`** (close Echo first) to point Echo at your new output folder. You can revert anytime using **`Restore Echo Folder`**.

### 2. Command Line (CLI)
```powershell
# Read-only scan & preview
python main.py --cli --scan

# Fast preview without ffprobe
python main.py --cli --scan --no-probe

# Convert & verify 1 clip
python main.py --cli --test-one

# Migrate all clips (safe read-only mode)
python main.py --cli --convert --mode safe

# Custom paths & clean titles without emojis
python main.py --cli --convert --medal-dir "D:\MyMedalClips" --output-dir "D:\Echo_Clips" --strip-emojis
```

---

## Using Migrated Clips in Echo

- **Where are the separated audio tracks?** Echo's standard player always plays Track 0 (`Mix`). Open any clip in **Echo's Editor** and press **`U`** (*Separate audio*) to view, mute, or adjust Game, Voice Chat, and Mic tracks individually.
- **Event bookmarks:** Appear directly on the seek bar inside Echo's player and editor.
- **Keeping Medal & Echo in sync:** Re-run **Medal → Echo** anytime you record new clips in Medal — already synced clips are automatically skipped.

---

## Running Tests

The test suite is 100% self-contained (creates temporary synthetic MP4 clips and a synthetic SQLite JSONB database inside temp directories):

```powershell
python -m unittest discover -s tests -v
```

---

## Safety & Privacy

- Medal's SQLite database is always opened in **strict read-only URI mode** (`?mode=ro`).
- No telemetry, no network requests, no cloud uploads — everything runs 100% locally on your PC.
- Original Echo settings are backed up once to `settings.json.pre_medalconverter.bak` before any folder switch.

## License

[MIT](LICENSE)
