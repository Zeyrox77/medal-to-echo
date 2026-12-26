# Medal → Echo

[![Latest Release](https://img.shields.io/github/v/release/Zeyrox77/medal-to-echo?label=Release&color=4ade80)](https://github.com/Zeyrox77/medal-to-echo/releases/latest)
[![CI](https://github.com/Zeyrox77/medal-to-echo/actions/workflows/ci.yml/badge.svg)](https://github.com/Zeyrox77/medal-to-echo/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
![Platform: Windows](https://img.shields.io/badge/Platform-Windows-0078D6)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-stdlib%20only-4ade80)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow)

Losslessly migrate your **Medal.tv** clip library to **Echo (EchoClip)** — preserving **auto-clip titles** (`♠️Ace`, `👊3K`, `🔥4K`), **separated audio tracks** (`Game`, `Discord`, `Mic`, etc.), **kill/event bookmarks**, **thumbnails**, and **collections/tags** at maximum speed, with **automatic `.medal_bak` backups enabled by default** (and **~0 GB extra final disk space** once backups are removed).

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
| **Space-Saver / In-Place + Hardlink** *(Default)* | Remuxes 4/5-track Medal MP4s atomically in-place, with **`.medal_bak` backups enabled by default** | Temporarily uses space for backed-up 4/5-track clips; **~0 GB extra** once backups are deleted (or immediately if disabled) | Best balance of safety and keeping both Medal & Echo on the same disk blocks |
| **Safe / Read-Only** | **100% untouched** | Separate copy only for 4/5-track remuxed clips (`1/3`-track clips use hardlinks = `0 GB`) | Never modifying files inside Medal's folder |

> **Tip:** Close Medal and Echo completely before running In-Place mode. You can restore or delete `.medal_bak` backups and clean stray temp files anytime from **Settings & Paths → Backup & Temp File Manager**.

### Backups & Disk Space (Enabled by Default)

Because the default In-Place mode modifies 4/5-track Medal MP4 files directly, **`.medal_bak` backups are enabled by default** to protect your original clips — this is the safest option for everyone.

**Recommended workflow:**
1. Leave **Keep backups** enabled *(default)*.
2. Run the migration and verify your clips in **Echo** (and **Medal** if you still use it).
3. Once everything looks good, click **Delete Backups (Free Space)** under **Settings & Paths → Backup & Temp File Manager** (or run `--clean-backups`) to reclaim the extra disk space — leaving your library at **~0 GB extra**.
4. If anything doesn't look right, click **Restore Originals (.medal_bak)** (or run `--restore-backups`) to revert every modified file in seconds.

> **Need to save space immediately?** You can uncheck **Keep backups** in the GUI (or pass `--no-backup` in CLI) to avoid creating duplicate `.medal_bak` files and use **~0 GB extra space** right away.
>
> **Personal note:** On my own library (~489 clips), migrating directly without backups worked smoothly with zero issues — so backups are **not strictly required**, but keeping them on by default provides an extra safety net with zero risk if you have the temporary disk space.

| Option | Pros | Cons |
|---|---|---|
| **Backups ON *(Default — Recommended)*** | Safest option; 1-click rollback to untouched original Medal MP4s; clean 1-click deletion after testing | Temporarily duplicates 4/5-track clips on disk until you delete the `.medal_bak` files |
| **Backups OFF (`--no-backup`)** | **~0 GB extra disk space** immediately from the start; slightly fewer disk writes | No automatic rollback if an original file is ever needed again |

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

# Migrate all clips (default: In-Place + Hardlink with .medal_bak backups enabled)
python main.py --cli --convert

# Migrate with ~0 GB extra space immediately (disables .medal_bak backups)
python main.py --cli --convert --no-backup

# Migrate with 6 parallel workers
python main.py --cli --convert --workers 6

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
