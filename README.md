# Medal → Echo

[![Latest Release](https://img.shields.io/github/v/release/Zeyrox77/medal-to-echo?label=Release&color=4ade80)](https://github.com/Zeyrox77/medal-to-echo/releases/latest)
[![CI](https://github.com/Zeyrox77/medal-to-echo/actions/workflows/ci.yml/badge.svg)](https://github.com/Zeyrox77/medal-to-echo/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
![Platform: Windows](https://img.shields.io/badge/Platform-Windows-0078D6)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-stdlib%20only-4ade80)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow)

Losslessly migrate your **Medal.tv** clip library to **Echo (EchoClip)** — preserving **auto-clip titles** (`♠️Ace`, `👊3K`, `🔥4K`), **separated audio tracks** (`Game`, `Discord`, `Mic`, etc.), **kill/event bookmarks**, **thumbnails**, and **collections/tags** in **~0 GB extra disk space** at maximum speed.

---

## Why is this needed?

If you simply point Echo at your existing Medal folder, four things break:

1. **Missing auto-clip titles:** Medal keeps filenames generic (`MedalTVValorant20261224011242957.mp4`) and stores titles inside its SQLite database (`medal-*.db`). Echo reads clip titles directly from filenames.
2. **Missing or unnamed audio tracks:** Medal stores app names in the MP4 `name` tag and records 4–5 audio streams (`All Audio`, `Game`, `Discord.exe`, `Microphone`). Echo strictly reads `handler_name` and expects a fixed **7-track layout** for per-app audio (with prefixes like `Voice chat: Discord`).
3. **Missing event markers & thumbnails:** Medal's kill/round bookmarks live only inside its DB, and Echo otherwise has to regenerate every clip thumbnail from scratch.
4. **Folder clutter:** Pointing Echo directly at the Medal root creates `Clips/<Game>` alongside system folders (`Databases`, `Temp`, `Thumbnails`).

**Medal → Echo** bridges all four automatically with **zero video re-encoding** (`-c:v copy`).

---

## Speed & Reliability Highlights

- **Sub-second MP4 box scanner (`mp4box.py`):** Reads codecs, durations, track names, and exact bitrates via direct `seek()` — no `ffprobe` spawn per clip.
- **100% stream-copy remuxing:** Generates **one** tiny reusable silent AAC asset (`SilenceCache`) per batch and loops/copies it (`-c:a copy`) into empty slots — zero CPU audio encoding for silent tracks.
- **Bitrate silence shortcut + single-pass `volumedetect`:** Skips FFmpeg loudness probing entirely for silent Medal AAC tracks (~2.27 kbps) when multiple voice apps exist (e.g. Discord + another voice app).
- **No redundant `+faststart` double-write by default** (opt-in if you need web streaming).
- **Instant Echo loading:** Hardlinks Medal's existing `.Thumbnails/*.jpg` directly into Echo's `.thumbs/` folder (`0` extra bytes), so your Echo library loads instantly.
- **Preserves existing Echo clips:** Automatically detects and merges clips already recorded by Echo (whether in Echo's own separate folder, inside Medal's folder, or already in the output folder) — keeping filenames, `.marks.json`, `.deaths.json`, `.edsound.json`, `.project.json`, thumbnails, tags, notes, and favorites intact with stem-collision protection.
- **Zero external Python dependencies:** Uses only the Python 3.11+ standard library, including a pure-Python SQLite JSONB decoder for Python 3.11 / older SQLite builds.

---

## Migration Modes

| Mode | Original Medal Files | Extra Disk Space | Best For |
|---|---|---|---|
| **Space-Saver / In-Place + Hardlink** *(Default)* | Remuxes 4/5-track MP4s atomically in-place (optional `.medal_bak` backup) | **~0 GB** *(without backups)* | Keeping both Medal & Echo with no duplicate storage |
| **Safe / Read-Only** | **100% untouched** | Only for 4/5-track remuxed clips (`1/3`-track clips use hardlinks = `0 GB`) | Maximum safety before modifying originals |

> **Tip:** Close Medal and Echo completely before running Space-Saver mode. You can manage/restore/delete `.medal_bak` backups and stray temp files anytime from **Settings & Paths → Backup & Temp File Manager**.

---

## Audio Track Mapping (Medal → Echo 7-Track)

| Echo Slot | Echo `handler_name` | Mapped From |
|---|---|---|
| `a:0` | `Mix` *(default)* | Medal `All Audio` (stream 0) |
| `a:1` | `Desktop` | Desktop audio if present, else reusable silent AAC |
| `a:2` | `Mic` | `Microphone` / multilingual mic names / `recorder.microphoneDeviceName` |
| `a:3` | `Game` | Game executable track (e.g. `VALORANT-Win64-Shipping`, `Game`) |
| `a:4` | `Voice chat: <App>` | Discord, Discord PTB/Canary, Vesktop, TeamSpeak, Mumble, custom `my_apps`, … |
| `a:5` | `Browser: <App>` | Chrome, Firefox, Edge, Brave, Opera GX, Vivaldi, Zen, … |
| `a:6` | `Music: <App>` | Spotify, VLC, Tidal, Apple Music, foobar2000, … |

> 1-track clips and compliant 3-track Medal clips (`Mix`, `Game`, `Mic`) do **not** need remuxing — they are NTFS-hardlinked immediately. Non-MP4-safe codecs (e.g. `pcm_s16le`) are automatically transcoded to AAC.

---

## Quick Start

### Requirements
- **Windows 10 / 11**
- **Echo (EchoClip)** installed *(or FFmpeg/FFprobe on `PATH`)*
- *(Optional)* **Python 3.11+** only if running from source

### 1. Standalone Windows `.exe` (Recommended — No Python Required)
1. Open the **[Latest Release](https://github.com/Zeyrox77/medal-to-echo/releases/latest)** and download **`Medal-to-Echo.exe`**.
2. Double-click **`Medal-to-Echo.exe`** to launch the desktop GUI.
   > **SmartScreen note:** Because this open-source build is unsigned, Windows may display *"Windows protected your PC"*. Click **More info → Run anyway**. Every release binary is built transparently by GitHub Actions — you can verify its checksum against **`SHA256SUMS.txt`** on the release page.
3. The fast read-only scan runs automatically. Review your clips, stats, and disk space meter.
4. Click **`Test 1 Clip`** to convert a single clip and verify all 7 Echo `handler_name` tracks.
5. Click **`Convert All`** to migrate your library with live `clips/s` & ETA.
6. Click **`Switch Echo`** in the top banner (close Echo first) — revert anytime with **`Restore`**.

### 2. Run from Source (Python 3.11+)
Double-click **`Start_Medal_to_Echo.bat`**, or run:
```powershell
python main.py
```

### 3. Command Line (CLI)
Works identically with either `Medal-to-Echo.exe` or `python main.py`:
```powershell
# Fast read-only scan & preview
python main.py --cli --scan

# Convert & verify 1 clip
python main.py --cli --test-one

# Migrate all clips (default: Space-Saver ~0 GB extra)
python main.py --cli --convert

# Migrate with optional .medal_bak backups & 6 workers
python main.py --cli --convert --keep-backup --workers 6

# Safe read-only mode (leaves Medal originals untouched)
python main.py --cli --convert --mode safe

# Port/merge from a specific existing Echo clips folder (or skip it)
python main.py --cli --convert --echo-dir "D:\Echo"
python main.py --cli --convert --no-existing-echo

# Backup / temp cleanup utilities
python main.py --cli --restore-backups
python main.py --cli --clean-backups
```

### Building the Windows `.exe` Locally
```powershell
pip install pyinstaller
python scripts/build_exe.py
```
This generates `dist/Medal-to-Echo.exe` (with a multi-resolution icon and Windows version info) and `dist/SHA256SUMS.txt`.

---

## Using Migrated Clips in Echo

- **Where are the separated audio tracks?** Echo's standard player always plays Track 0 (`Mix`). Open any clip in **Echo's Editor** and press **`U`** (*Separate audio*) to view, mute, or adjust Game, Voice Chat, and Mic tracks individually.
- **Event bookmarks:** Appear directly on the seek bar inside Echo's player and editor.
- **Switching from Safe → Space-Saver:** Re-run in Space-Saver mode anytime — previously copied Safe-mode clips are automatically detected and replaced with NTFS hardlinks to reclaim disk space.

---

## Running Tests

The test suite is 100% self-contained (creates temporary synthetic MP4/MKV clips and synthetic SQLite JSONB databases inside temp directories):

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
