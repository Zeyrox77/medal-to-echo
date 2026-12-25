from __future__ import annotations

import ctypes
import datetime as dt
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __app_name__, __version__
from .audio import probe_video_info
from .converter import execute_plans, scan_and_plan
from .echo_meta import restore_echo_clips_dir, settings_backup_path, update_echo_clips_dir
from .models import ClipPlan, ConvertOptions
from .paths import (
    default_output_dir,
    find_default_medal_dir,
    find_echo_settings,
    find_echo_tools,
    find_medal_db,
    format_bytes,
    read_echo_settings,
    running_target_processes,
)

# Modern Midnight Dark Palette
BG = "#0f1218"
SURFACE = "#171b24"
SURFACE_ALT = "#1f2533"
ROW_ALT = "#1a1f2b"
BORDER = "#262c3d"
ACCENT = "#6c8cff"
ACCENT_HOVER = "#86a1ff"
CYAN = "#38bdf8"
SUCCESS = "#4ade80"
WARNING = "#fbbf24"
DANGER = "#f87171"
TEXT = "#e6eaf2"
MUTED = "#94a3b8"


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


def _enable_dark_titlebar(root: tk.Tk) -> None:
    if os.name != "nt":
        return
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        value = ctypes.c_int(1)
        # DWMWA_USE_IMMUTABLE_DARK_MODE = 20 (Windows 11 / 20H1+), fallback 19
        res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(value), ctypes.sizeof(value)
        )
        if res != 0:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 19, ctypes.byref(value), ctypes.sizeof(value)
            )
    except Exception:  # noqa: BLE001
        pass


def _create_app_icon(root: tk.Tk) -> tk.PhotoImage:
    """Build a crisp 32x32 geometric app icon (play arrow + audio bars) without external files."""
    size = 32
    img = tk.PhotoImage(width=size, height=size, master=root)
    bg_hex = "#161b26"
    border_hex = "#2d3852"
    img.put(bg_hex, to=(0, 0, size, size))

    for x in range(size):
        for y in range(size):
            # Rounded corner cutout (transparent feel via outer dark tone)
            dx = min(x, size - 1 - x)
            dy = min(y, size - 1 - y)
            if dx + dy < 4:
                img.put(BG, (x, y))
            elif x == 0 or y == 0 or x == size - 1 or y == size - 1 or dx + dy == 4:
                img.put(border_hex, (x, y))

    # Left audio bars (cyan -> accent)
    bars = [(6, 12, 20, CYAN), (10, 8, 24, ACCENT), (14, 14, 22, CYAN)]
    for bx, y1, y2, col in bars:
        img.put(col, to=(bx, y1, bx + 2, y2))

    # Right play triangle (accent)
    for y in range(9, 24):
        dist = abs(y - 16)
        width = max(0, 8 - dist)
        if width > 0:
            img.put(ACCENT_HOVER, to=(19, y, 19 + width, y + 1))

    return img


def _fmt_duration(seconds: float) -> str:
    if seconds <= 0:
        return "—"
    s = int(round(seconds))
    m, sec = divmod(s, 60)
    return f"{m}:{sec:02d}"


def _action_label(action: str) -> str:
    return {
        "hardlink": "Hardlink",
        "copy": "Copy",
        "remux_copy": "Remux (Copy)",
        "remux_inplace_hardlink": "In-Place + Link",
        "skip_synced": "Synced",
    }.get(action, action)


def _open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]


def _make_card(parent: tk.Misc, padding: int = 10) -> tk.Frame:
    """Create a clean 1px bordered dark surface card."""
    outer = tk.Frame(parent, bg=BORDER, bd=0, highlightthickness=0)
    inner = tk.Frame(outer, bg=SURFACE, bd=0, padx=padding, pady=padding)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    outer.inner = inner  # type: ignore[attr-defined]
    return outer


class MedalConverterApp:
    def __init__(self, root: tk.Tk, auto_scan: bool = True) -> None:
        self.root = root
        self.root.title(f"{__app_name__} v{__version__}")
        self.root.geometry("1280x850")
        self.root.minsize(1040, 700)
        self.root.configure(bg=BG)

        self._app_icon = _create_app_icon(self.root)
        try:
            self.root.iconphoto(True, self._app_icon)
        except tk.TclError:
            pass
        _enable_dark_titlebar(self.root)

        self.echo_settings_path = find_echo_settings()
        default_medal = find_default_medal_dir()
        default_db = find_medal_db(default_medal)
        ff, fp = find_echo_tools()

        self.medal_dir_var = tk.StringVar(value=str(default_medal))
        self.medal_db_var = tk.StringVar(value=str(default_db) if default_db else "")
        self.output_dir_var = tk.StringVar(value=str(default_output_dir(default_medal)))
        self.ffmpeg_path = ff
        self.ffprobe_path = fp

        self.mode_var = tk.StringVar(value="safe")
        self.keep_emojis_var = tk.BooleanVar(value=True)
        self.append_date_var = tk.BooleanVar(value=True)
        self.write_marks_var = tk.BooleanVar(value=True)
        self.write_meta_var = tk.BooleanVar(value=True)
        self.include_unindexed_var = tk.BooleanVar(value=True)
        self.keep_backup_var = tk.BooleanVar(value=True)
        self.workers_var = tk.IntVar(value=2)

        self.search_var = tk.StringVar(value="")
        self.filter_var = tk.StringVar(value="All clips")
        self.status_text_var = tk.StringVar(value="Ready.")

        self.plans: list[ClipPlan] = []
        self.plan_by_iid: dict[str, ClipPlan] = {}
        self.summary: dict = {}
        self.sort_col: str = ""
        self.sort_rev: bool = False

        self._busy = False
        self._cancel_event = threading.Event()
        self._ui_queue: queue.Queue[tuple] = queue.Queue()

        self._headings = {
            "status": ("Action", 120),
            "game": ("Game", 145),
            "title": ("New Echo Title", 300),
            "audio": ("Audio Track Plan", 245),
            "marks": ("Marks", 58),
            "size": ("Size", 82),
            "orig": ("Original Filename", 260),
        }

        self._setup_styles()
        self._build_ui()
        self._update_status_pills()
        self._draw_disk_meter()

        self.search_var.trace_add("write", lambda *_: self._refresh_table())
        self.filter_var.trace_add("write", lambda *_: self._refresh_table())
        self.mode_var.trace_add("write", lambda *_: self._on_mode_change())

        self._poll_queue()
        if auto_scan and self.ffprobe_path and Path(self.medal_dir_var.get()).is_dir():
            self.root.after(200, self.start_scan)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(
            ".",
            background=BG,
            foreground=TEXT,
            fieldbackground=SURFACE,
            borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT)
        style.configure("Muted.TLabel", background=SURFACE, foreground=MUTED, font=("Segoe UI", 8))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 16, "bold"))
        style.configure("Sub.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))

        style.configure(
            "Pill.TLabel",
            background=SURFACE_ALT,
            foreground=TEXT,
            padding=(9, 4),
            font=("Segoe UI", 8, "bold"),
        )

        style.configure(
            "TEntry",
            fieldbackground=SURFACE_ALT,
            foreground=TEXT,
            insertcolor=TEXT,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=5,
        )
        style.configure(
            "TSpinbox",
            fieldbackground=SURFACE_ALT,
            foreground=TEXT,
            arrowcolor=TEXT,
            bordercolor=BORDER,
            padding=3,
        )
        style.configure(
            "TCombobox",
            fieldbackground=SURFACE_ALT,
            background=SURFACE_ALT,
            foreground=TEXT,
            arrowcolor=TEXT,
            bordercolor=BORDER,
            padding=4,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", SURFACE_ALT)],
            foreground=[("readonly", TEXT)],
            selectbackground=[("readonly", SURFACE_ALT)],
            selectforeground=[("readonly", TEXT)],
        )

        style.configure(
            "TCheckbutton",
            background=SURFACE,
            foreground=TEXT,
            indicatorbackground=SURFACE_ALT,
            indicatorcolor=ACCENT,
        )
        style.map("TCheckbutton", background=[("active", SURFACE)], foreground=[("active", TEXT), ("disabled", MUTED)])

        style.configure(
            "TRadiobutton",
            background=SURFACE,
            foreground=TEXT,
            indicatorbackground=SURFACE_ALT,
            indicatorcolor=ACCENT,
        )
        style.map("TRadiobutton", background=[("active", SURFACE)], foreground=[("active", TEXT)])

        style.configure(
            "TButton",
            background=SURFACE_ALT,
            foreground=TEXT,
            bordercolor=BORDER,
            padding=(11, 6),
            font=("Segoe UI", 9),
        )
        style.map(
            "TButton",
            background=[("active", "#2a3246"), ("disabled", SURFACE)],
            foreground=[("disabled", "#5c667a")],
        )

        style.configure(
            "Primary.TButton",
            background=ACCENT,
            foreground="#0b0e14",
            padding=(14, 6),
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Primary.TButton",
            background=[("active", ACCENT_HOVER), ("disabled", "#2c3654")],
            foreground=[("disabled", MUTED)],
        )

        style.configure(
            "Outline.TButton",
            background=SURFACE,
            foreground=CYAN,
            bordercolor=CYAN,
            padding=(11, 6),
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Outline.TButton",
            background=[("active", "#1c2d3d"), ("disabled", SURFACE)],
            foreground=[("disabled", "#5c667a")],
        )

        style.configure(
            "Danger.TButton",
            background="#3a1d24",
            foreground=DANGER,
            bordercolor="#5c2833",
            padding=(10, 6),
            font=("Segoe UI", 9),
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#4f2530"), ("disabled", SURFACE)],
            foreground=[("disabled", "#5c667a")],
        )

        style.configure(
            "Treeview",
            background=SURFACE,
            fieldbackground=SURFACE,
            foreground=TEXT,
            rowheight=25,
            borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background=SURFACE_ALT,
            foreground=TEXT,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padding=(7, 6),
        )
        style.map("Treeview", background=[("selected", "#2d3f73")], foreground=[("selected", "#ffffff")])
        style.map("Treeview.Heading", background=[("active", "#2b3348")])

        style.configure("TNotebook", background=SURFACE, borderwidth=0, tabmargins=(2, 2, 0, 0))
        style.configure("TNotebook.Tab", background=SURFACE_ALT, foreground=MUTED, padding=(14, 6), font=("Segoe UI", 9))
        style.map("TNotebook.Tab", background=[("selected", SURFACE)], foreground=[("selected", TEXT)])

        style.configure(
            "TScrollbar",
            background=SURFACE_ALT,
            troughcolor=SURFACE,
            bordercolor=SURFACE,
            arrowcolor=MUTED,
        )
        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor=SURFACE_ALT,
            background=ACCENT,
            borderwidth=0,
            thickness=8,
        )

    def _build_ui(self) -> None:
        # Top header
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=16, pady=(14, 8))

        left_top = ttk.Frame(top)
        left_top.pack(side="left", fill="x", expand=True)
        ttk.Label(left_top, text="Medal → Echo", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            left_top,
            text="Losslessly migrate Medal.tv clips, auto-clip titles, multi-track audio & event bookmarks to Echo.",
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(1, 0))

        pills = ttk.Frame(top)
        pills.pack(side="right", anchor="ne")
        self.pill_db = ttk.Label(pills, text="DB: …", style="Pill.TLabel")
        self.pill_db.pack(side="left", padx=3)
        self.pill_ff = ttk.Label(pills, text="FFmpeg: …", style="Pill.TLabel")
        self.pill_ff.pack(side="left", padx=3)
        self.btn_locate_ff = ttk.Button(pills, text="Locate FFmpeg…", command=self._locate_ffmpeg)
        self.pill_echo = ttk.Label(pills, text="Echo: …", style="Pill.TLabel")
        self.pill_echo.pack(side="left", padx=3)

        # Configuration card
        cfg_outer = _make_card(self.root, padding=12)
        cfg_outer.pack(fill="x", padx=16, pady=(0, 8))
        cfg = cfg_outer.inner  # type: ignore[attr-defined]

        path_grid = tk.Frame(cfg, bg=SURFACE)
        path_grid.pack(fill="x")
        path_grid.columnconfigure(1, weight=1)

        self._add_path_row(
            path_grid, 0, "Medal Clips Folder:", self.medal_dir_var, self._browse_medal_dir,
            extra_btn=("Auto-Detect", self._auto_detect_paths),
        )
        self._add_path_row(path_grid, 1, "Medal Database (Read-Only):", self.medal_db_var, self._browse_medal_db)
        self._add_path_row(path_grid, 2, "Echo Output Folder:", self.output_dir_var, self._browse_output_dir)

        tk.Frame(cfg, height=1, bg=BORDER).pack(fill="x", pady=9)

        opt_row = tk.Frame(cfg, bg=SURFACE)
        opt_row.pack(fill="x")

        mode_frame = tk.Frame(opt_row, bg=SURFACE)
        mode_frame.pack(side="left", anchor="nw", padx=(0, 26))
        ttk.Label(mode_frame, text="Migration Mode", style="Card.TLabel", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(0, 2))
        ttk.Radiobutton(
            mode_frame,
            text="Safe / Read-Only (Recommended) — Medal folder is never modified",
            variable=self.mode_var,
            value="safe",
        ).pack(anchor="w", pady=1)
        ttk.Radiobutton(
            mode_frame,
            text="Space-Saver / In-Place + Hardlink — ~0 GB extra space",
            variable=self.mode_var,
            value="inplace",
        ).pack(anchor="w", pady=1)
        self.chk_backup = ttk.Checkbutton(
            mode_frame,
            text="Keep .medal_bak backup copies before replacing originals",
            variable=self.keep_backup_var,
        )
        self.chk_backup.pack(anchor="w", padx=(22, 0))
        self.chk_backup.configure(state="disabled")

        flags_frame = tk.Frame(opt_row, bg=SURFACE)
        flags_frame.pack(side="left", anchor="nw", fill="x", expand=True)
        ttk.Label(flags_frame, text="Options", style="Card.TLabel", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 2)
        )
        ttk.Checkbutton(flags_frame, text="Keep emojis in titles (♠️Ace, 👊3K)", variable=self.keep_emojis_var).grid(row=1, column=0, sticky="w", padx=(0, 16), pady=1)
        ttk.Checkbutton(flags_frame, text="Append date to custom titles", variable=self.append_date_var).grid(row=1, column=1, sticky="w", padx=(0, 16), pady=1)
        ttk.Checkbutton(flags_frame, text="Include unindexed video files", variable=self.include_unindexed_var).grid(row=1, column=2, sticky="w", pady=1)
        ttk.Checkbutton(flags_frame, text="Export event bookmarks (.marks.json)", variable=self.write_marks_var).grid(row=2, column=0, sticky="w", padx=(0, 16), pady=1)
        ttk.Checkbutton(flags_frame, text="Export tags, collections & favorites", variable=self.write_meta_var).grid(row=2, column=1, sticky="w", padx=(0, 16), pady=1)

        worker_frame = tk.Frame(flags_frame, bg=SURFACE)
        worker_frame.grid(row=2, column=2, sticky="w", pady=1)
        ttk.Label(worker_frame, text="Workers:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        ttk.Spinbox(worker_frame, from_=1, to=4, width=4, textvariable=self.workers_var).pack(side="left")

        # Disk space capacity meter
        meter_row = tk.Frame(cfg, bg=SURFACE)
        meter_row.pack(fill="x", pady=(9, 0))
        self.disk_label = ttk.Label(meter_row, text="Disk Space: run a scan to estimate required space.", style="Muted.TLabel")
        self.disk_label.pack(anchor="w", pady=(0, 3))
        self.disk_canvas = tk.Canvas(meter_row, height=7, bg=SURFACE_ALT, highlightthickness=0, bd=0)
        self.disk_canvas.pack(fill="x")
        self.disk_canvas.bind("<Configure>", lambda _e: self._draw_disk_meter())

        # Search, filter & summary bar
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=16, pady=(2, 5))

        ttk.Label(bar, text="Search:").pack(side="left", padx=(0, 6))
        ttk.Entry(bar, textvariable=self.search_var, width=28).pack(side="left", padx=(0, 12))

        ttk.Label(bar, text="Filter:").pack(side="left", padx=(0, 6))
        ttk.Combobox(
            bar,
            textvariable=self.filter_var,
            values=[
                "All clips",
                "Pending only",
                "Remux needed",
                "Hardlink only",
                "Already synced",
                "With bookmarks",
                "With warnings",
            ],
            state="readonly",
            width=19,
        ).pack(side="left", padx=(0, 14))

        self.summary_lbl = ttk.Label(bar, text="No scan completed yet.", style="Sub.TLabel")
        self.summary_lbl.pack(side="left", fill="x", expand=True)

        # Split pane (preview table + inspector/log/guide notebook)
        paned = ttk.PanedWindow(self.root, orient="vertical")
        paned.pack(fill="both", expand=True, padx=16, pady=2)

        table_outer = _make_card(paned, padding=0)
        paned.add(table_outer, weight=3)
        table_card = table_outer.inner  # type: ignore[attr-defined]

        cols = tuple(self._headings.keys())
        self.tree = ttk.Treeview(table_card, columns=cols, show="headings", selectmode="extended")
        for col, (label, width) in self._headings.items():
            self.tree.heading(col, text=label, command=lambda c=col: self._sort_by(c))
            self.tree.column(col, width=width, minwidth=50, anchor="e" if col in ("marks", "size") else "w")

        self.tree.tag_configure("remux_even", background=SURFACE, foreground=WARNING)
        self.tree.tag_configure("remux_odd", background=ROW_ALT, foreground=WARNING)
        self.tree.tag_configure("hardlink_even", background=SURFACE, foreground=TEXT)
        self.tree.tag_configure("hardlink_odd", background=ROW_ALT, foreground=TEXT)
        self.tree.tag_configure("synced_even", background=SURFACE, foreground=SUCCESS)
        self.tree.tag_configure("synced_odd", background=ROW_ALT, foreground=SUCCESS)
        self.tree.tag_configure("warn_even", background=SURFACE, foreground=DANGER)
        self.tree.tag_configure("warn_odd", background=ROW_ALT, foreground=DANGER)

        vsb = ttk.Scrollbar(table_card, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_card, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_card.rowconfigure(0, weight=1)
        table_card.columnconfigure(0, weight=1)
        self.tree.bind("<<TreeviewSelect>>", self._on_select_clip)
        self.tree.bind("<Button-3>", self._show_context_menu)

        # Context menu
        self.ctx_menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=SURFACE_ALT,
            fg=TEXT,
            activebackground=ACCENT,
            activeforeground="#0b0e14",
            bd=1,
            relief="solid",
        )
        self.ctx_menu.add_command(label="Test Selected Clip (1 Clip)", command=self.start_test_one)
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(label="Open Source Folder", command=self._open_selected_source_folder)
        self.ctx_menu.add_command(label="Open Output Folder", command=self._open_output_dir)

        # Bottom notebook
        bottom_outer = _make_card(paned, padding=0)
        paned.add(bottom_outer, weight=2)
        bottom_card = bottom_outer.inner  # type: ignore[attr-defined]

        nb = ttk.Notebook(bottom_card)
        nb.pack(fill="both", expand=True)

        detail_tab = tk.Frame(nb, bg=SURFACE, padx=8, pady=6)
        log_tab = tk.Frame(nb, bg=SURFACE, padx=8, pady=6)
        guide_tab = tk.Frame(nb, bg=SURFACE, padx=12, pady=10)
        nb.add(detail_tab, text="Clip Inspector")
        nb.add(log_tab, text="Activity Log")
        nb.add(guide_tab, text="Quick Guide")

        self.detail_text = tk.Text(
            detail_tab,
            height=9,
            bg=SURFACE_ALT,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Consolas", 9),
            wrap="word",
            padx=8,
            pady=6,
        )
        d_scroll = ttk.Scrollbar(detail_tab, orient="vertical", command=self.detail_text.yview)
        self.detail_text.configure(yscrollcommand=d_scroll.set, state="disabled")
        self.detail_text.pack(side="left", fill="both", expand=True)
        d_scroll.pack(side="right", fill="y")

        log_top = tk.Frame(log_tab, bg=SURFACE)
        log_top.pack(fill="x", pady=(0, 4))
        ttk.Button(log_top, text="Clear Log", command=self._clear_log).pack(side="right")

        log_body = tk.Frame(log_tab, bg=SURFACE)
        log_body.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            log_body,
            height=8,
            bg=SURFACE_ALT,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Consolas", 9),
            wrap="word",
            padx=8,
            pady=6,
        )
        l_scroll = ttk.Scrollbar(log_body, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=l_scroll.set, state="disabled")
        self.log_text.pack(side="left", fill="both", expand=True)
        l_scroll.pack(side="right", fill="y")

        guide_text = tk.Text(
            guide_tab,
            height=9,
            bg=SURFACE,
            fg=TEXT,
            relief="flat",
            font=("Segoe UI", 9),
            wrap="word",
            padx=4,
            pady=2,
        )
        guide_text.insert(
            "1.0",
            "How Medal → Echo Works\n"
            "• Auto-Clip Titles: Echo reads clip titles from filenames. Medal stores titles inside its SQLite DB. "
            "This tool names Echo files using your real Medal titles (e.g. '♠️Ace 2026-12-24 01-12-42.mp4') so Echo displays and sorts them accurately.\n"
            "• Separated Audio Tracks: Echo expects 7 tracks in a fixed order with specific 'handler_name' tags "
            "(Mix, Desktop, Mic, Game, Voice chat: Discord, Browser, Music). 4/5-track Medal clips are losslessly remuxed (-c:v copy) with zero video quality loss.\n"
            "• Where to Find Tracks in Echo: Echo's regular player always plays Track 0 (Mix). Open a clip in Echo's Editor and press U "
            "('Separate audio') to see and adjust Game, Voice Chat, and Mic tracks individually.\n"
            "• Event Bookmarks: Kill, 2K, 3K, 4K, Ace, Clutch, Death, Rocket League goals, and Steam Achievements are exported to .thumbs/<name>.marks.json (and .deaths.json).\n"
            "• Safe vs. Space-Saver Mode: Safe mode leaves your Medal folder 100% untouched. Space-Saver remuxes 4/5-track MP4s atomically in-place (optional .medal_bak backup) "
            "and uses NTFS hardlinks for ~0 GB extra space.\n"
            "• Rollback & Incremental Sync: Clicking 'Switch Echo Folder' creates a one-time backup (settings.json.pre_medalconverter.bak) so 'Restore Echo Folder' can revert anytime. "
            "Re-running later only processes new clips.",
        )
        guide_text.configure(state="disabled")
        guide_text.pack(fill="both", expand=True)

        # Progress & Action bar
        prog_frame = ttk.Frame(self.root)
        prog_frame.pack(fill="x", padx=16, pady=(6, 2))
        self.progress = ttk.Progressbar(prog_frame, style="Accent.Horizontal.TProgressbar", mode="determinate")
        self.progress.pack(fill="x")
        ttk.Label(prog_frame, textvariable=self.status_text_var, style="Sub.TLabel").pack(anchor="w", pady=(3, 0))

        actions = ttk.Frame(self.root)
        actions.pack(fill="x", padx=16, pady=(4, 14))

        self.btn_scan = ttk.Button(actions, text="Scan / Refresh", command=self.start_scan)
        self.btn_scan.pack(side="left", padx=(0, 6))

        self.btn_test = ttk.Button(actions, text="Test 1 Clip", style="Outline.TButton", command=self.start_test_one)
        self.btn_test.pack(side="left", padx=(0, 6))

        self.btn_convert = ttk.Button(actions, text="Convert / Sync All", style="Primary.TButton", command=self.start_convert_all)
        self.btn_convert.pack(side="left", padx=(0, 6))

        self.btn_cancel = ttk.Button(actions, text="Cancel", style="Danger.TButton", command=self.cancel_work, state="disabled")
        self.btn_cancel.pack(side="left", padx=(0, 12))

        self.btn_open_out = ttk.Button(actions, text="Open Output Folder", command=self._open_output_dir)
        self.btn_open_out.pack(side="right", padx=(6, 0))

        self.btn_echo_restore = ttk.Button(actions, text="Restore Echo Folder", command=self._restore_echo_dir)
        self.btn_echo_restore.pack(side="right", padx=(6, 0))

        self.btn_echo_switch = ttk.Button(actions, text="Switch Echo Folder", command=self._switch_echo_dir)
        self.btn_echo_switch.pack(side="right", padx=(6, 0))

    def _add_path_row(
        self,
        parent: tk.Frame,
        row: int,
        label: str,
        var: tk.StringVar,
        cmd,
        extra_btn: tuple[str, object] | None = None,
    ) -> None:
        ttk.Label(parent, text=label, style="Card.TLabel", width=24).grid(row=row, column=0, sticky="w", pady=2)
        ttk.Entry(parent, textvariable=var).grid(row=row, column=1, sticky="ew", padx=(4, 6), pady=2)
        btn_col = 2
        ttk.Button(parent, text="Browse…", command=cmd).grid(row=row, column=btn_col, pady=2)
        if extra_btn:
            ttk.Button(parent, text=extra_btn[0], command=extra_btn[1]).grid(row=row, column=btn_col + 1, padx=(6, 0), pady=2)  # type: ignore[arg-type]

    def _on_mode_change(self) -> None:
        state = "normal" if self.mode_var.get() == "inplace" else "disabled"
        self.chk_backup.configure(state=state)

    def _auto_detect_paths(self) -> None:
        medal_dir = find_default_medal_dir()
        db = find_medal_db(medal_dir)
        self.medal_dir_var.set(str(medal_dir))
        self.medal_db_var.set(str(db) if db else "")
        self.output_dir_var.set(str(default_output_dir(medal_dir)))
        self._log(f"Auto-detected Medal folder: {medal_dir}")
        self._update_status_pills()

    def _locate_ffmpeg(self) -> None:
        f = filedialog.askopenfilename(
            title="Select ffmpeg.exe (ffprobe.exe should be in the same folder)",
            filetypes=[("FFmpeg executable", "ffmpeg*.exe"), ("All files", "*.*")],
        )
        if not f:
            return
        ff = Path(f)
        fp = ff.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if not fp.is_file():
            f2 = filedialog.askopenfilename(
                title="Select ffprobe.exe",
                filetypes=[("FFprobe executable", "ffprobe*.exe"), ("All files", "*.*")],
            )
            if not f2:
                return
            fp = Path(f2)
        self.ffmpeg_path = ff
        self.ffprobe_path = fp
        self._log(f"Using FFmpeg: {ff}")
        self._update_status_pills()

    def _browse_medal_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.medal_dir_var.get() or str(Path.home()), title="Select Medal Clips Folder")
        if d:
            self.medal_dir_var.set(d)
            if not self.medal_db_var.get():
                found = find_medal_db(Path(d))
                if found:
                    self.medal_db_var.set(str(found))
            self._update_status_pills()

    def _browse_medal_db(self) -> None:
        f = filedialog.askopenfilename(
            title="Select Medal SQLite Database",
            filetypes=[("SQLite database", "*.db"), ("All files", "*.*")],
        )
        if f:
            self.medal_db_var.set(f)
            self._update_status_pills()

    def _browse_output_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.output_dir_var.get() or str(Path.home()), title="Select Echo Output Folder")
        if d:
            self.output_dir_var.set(d)
            self._update_status_pills()

    def _build_options(self) -> ConvertOptions | None:
        if not self.ffmpeg_path or not self.ffprobe_path:
            messagebox.showerror(
                "FFmpeg Not Found",
                "Echo's ffmpeg.exe / ffprobe.exe was not found automatically.\n"
                "Click 'Locate FFmpeg…' in the top bar or install Echo / add FFmpeg to PATH.",
            )
            return None
        medal_dir = Path(self.medal_dir_var.get().strip())
        if not medal_dir.is_dir():
            messagebox.showerror("Medal Folder Missing", f"Directory does not exist:\n{medal_dir}")
            return None
        db_str = self.medal_db_var.get().strip()
        medal_db = Path(db_str) if db_str else None
        if medal_db and not medal_db.is_file():
            messagebox.showerror("Medal Database Missing", f"Database file does not exist:\n{medal_db}")
            return None
        out_str = self.output_dir_var.get().strip()
        if not out_str:
            messagebox.showerror("Output Folder Missing", "Please choose a valid Echo output folder.")
            return None
        return ConvertOptions(
            medal_dir=medal_dir,
            medal_db=medal_db,
            output_dir=Path(out_str),
            ffmpeg_path=self.ffmpeg_path,
            ffprobe_path=self.ffprobe_path,
            mode=self.mode_var.get(),
            keep_emojis=self.keep_emojis_var.get(),
            append_date=self.append_date_var.get(),
            write_marks=self.write_marks_var.get(),
            write_meta=self.write_meta_var.get(),
            include_unindexed=self.include_unindexed_var.get(),
            keep_inplace_backup=self.keep_backup_var.get(),
            max_workers=max(1, min(4, int(self.workers_var.get() or 2))),
            echo_settings_path=self.echo_settings_path,
        )

    def _update_status_pills(self) -> None:
        db_p = Path(self.medal_db_var.get()) if self.medal_db_var.get().strip() else None
        if db_p and db_p.is_file():
            self.pill_db.configure(text="Medal DB: Ready", foreground=SUCCESS)
        else:
            self.pill_db.configure(text="Medal DB: Missing", foreground=DANGER)

        if self.ffmpeg_path and self.ffprobe_path:
            self.pill_ff.configure(text="FFmpeg: Ready", foreground=SUCCESS)
            self.btn_locate_ff.pack_forget()
        else:
            self.pill_ff.configure(text="FFmpeg: Missing", foreground=DANGER)
            self.btn_locate_ff.pack(side="left", padx=3, after=self.pill_ff)

        echo_cfg = read_echo_settings(self.echo_settings_path)
        cur_clips = str(echo_cfg.get("clips_dir") or "Not set")
        if len(cur_clips) > 30:
            cur_clips = "…" + cur_clips[-29:]
        self.pill_echo.configure(text=f"Echo: {cur_clips}", foreground=TEXT)

        has_bak = settings_backup_path(self.echo_settings_path).is_file()
        self.btn_echo_restore.configure(state="normal" if (has_bak and not self._busy) else "disabled")

    def _draw_disk_meter(self) -> None:
        w = max(1, self.disk_canvas.winfo_width())
        h = max(1, self.disk_canvas.winfo_height())
        self.disk_canvas.delete("all")
        self.disk_canvas.create_rectangle(0, 0, w, h, fill=SURFACE_ALT, outline="")

        if not self.summary:
            return
        extra = int(self.summary.get("estimated_extra_bytes", 0))
        free = int(self.summary.get("free_bytes", 0))
        if free <= 0:
            self.disk_label.configure(text=f"Estimated extra space: {format_bytes(extra)}  |  Free space: unknown", foreground=MUTED)
            return

        ratio = min(1.0, extra / max(1, free))
        if extra > free:
            col = DANGER
        elif ratio > 0.75:
            col = WARNING
        else:
            col = SUCCESS

        self.disk_label.configure(
            text=f"Estimated extra space: {format_bytes(extra)}  |  Available on output drive: {format_bytes(free)}  ({ratio * 100:.0f}% of free space)",
            foreground=col,
        )
        bar_w = max(3 if extra > 0 else 0, int(w * ratio))
        if bar_w > 0:
            self.disk_canvas.create_rectangle(0, 0, bar_w, h, fill=col, outline="")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_scan.configure(state=state)
        self.btn_test.configure(state=state)
        self.btn_convert.configure(state=state)
        self.btn_echo_switch.configure(state=state)
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        has_bak = settings_backup_path(self.echo_settings_path).is_file()
        self.btn_echo_restore.configure(state="normal" if (has_bak and not busy) else "disabled")

    def _log(self, msg: str) -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self._ui_queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    done, total, text = item[1], item[2], item[3]
                    self.progress["maximum"] = max(1, total)
                    self.progress["value"] = done
                    self.status_text_var.set(text)
                elif kind == "log":
                    self._log(item[1])
                elif kind == "scan_done":
                    self.plans, self.summary = item[1], item[2]
                    self._refresh_table()
                    self._update_status_pills()
                    self._draw_disk_meter()
                    self._set_busy(False)
                    self._log(
                        f"Scan complete: {self.summary['total']} clips "
                        f"({self.summary['remux']} remux, {self.summary['hardlink']} hardlink, "
                        f"{self.summary['synced']} synced, {self.summary['with_bookmarks']} with bookmarks)."
                    )
                    self.status_text_var.set("Preview updated.")
                elif kind == "convert_done":
                    results, is_test, test_info = item[1], item[2], item[3]
                    self._set_busy(False)
                    ok = sum(1 for r in results if r.status == "ok")
                    skip = sum(1 for r in results if r.status == "skipped")
                    err = sum(1 for r in results if r.status == "error")
                    self.status_text_var.set(f"Done: {ok} succeeded, {skip} skipped, {err} failed.")
                    self._log(f"Finished: {ok} succeeded, {skip} skipped, {err} failed.")
                    if is_test and test_info:
                        messagebox.showinfo("1-Clip Test Result", test_info)
                    elif not is_test:
                        messagebox.showinfo(
                            "Migration Complete",
                            f"Succeeded: {ok}\nSkipped: {skip}\nFailed: {err}\n\n"
                            "Tip: Open any converted clip in Echo's Editor and press U ('Separate audio') to view Game, Voice Chat, and Mic tracks.",
                        )
                    if ok > 0:
                        self.start_scan()
                elif kind == "error":
                    self._set_busy(False)
                    self.status_text_var.set("An error occurred.")
                    self._log(f"ERROR: {item[1]}")
                    messagebox.showerror("Error", item[1])
        except queue.Empty:
            pass
        self.root.after(80, self._poll_queue)

    def start_scan(self) -> None:
        if self._busy:
            return
        options = self._build_options()
        if not options:
            return
        self._cancel_event.clear()
        self._set_busy(True)
        self.progress["value"] = 0
        self.status_text_var.set("Starting scan...")
        self._log(f"Scanning {options.medal_dir} (mode: {options.mode})...")

        def worker() -> None:
            try:
                plans, summary = scan_and_plan(
                    options,
                    progress_cb=lambda d, t, m: self._ui_queue.put(("progress", d, t, m)),
                    cancel_event=self._cancel_event,
                    do_probe=True,
                )
                self._ui_queue.put(("scan_done", plans, summary))
            except Exception as exc:  # noqa: BLE001
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _filtered_plans(self) -> list[ClipPlan]:
        q = self.search_var.get().strip().lower()
        flt = self.filter_var.get()
        out: list[ClipPlan] = []
        for p in self.plans:
            if flt == "Pending only" and p.action == "skip_synced":
                continue
            elif flt == "Remux needed" and p.action not in ("remux_copy", "remux_inplace_hardlink"):
                continue
            elif flt == "Hardlink only" and p.action != "hardlink":
                continue
            elif flt == "Already synced" and p.action != "skip_synced":
                continue
            elif flt == "With bookmarks" and not p.clip.bookmarks:
                continue
            elif flt == "With warnings" and not p.warnings:
                continue

            if q:
                hay = f"{p.target_folder} {p.target_stem} {p.clip.raw_title} {p.clip.source_path.name} {p.track_summary}".lower()
                if q not in hay:
                    continue
            out.append(p)
        return out

    def _sort_by(self, col: str) -> None:
        if self.sort_col == col:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_col = col
            self.sort_rev = False
        for c, (label, _w) in self._headings.items():
            arrow = (" ▼" if self.sort_rev else " ▲") if c == self.sort_col else ""
            self.tree.heading(c, text=f"{label}{arrow}")
        self._refresh_table()

    def _refresh_table(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.plan_by_iid.clear()
        items = self._filtered_plans()

        key_map = {
            "status": lambda p: p.action,
            "game": lambda p: p.target_folder.lower(),
            "title": lambda p: p.target_stem.lower(),
            "audio": lambda p: p.track_summary.lower(),
            "marks": lambda p: len(p.clip.bookmarks),
            "size": lambda p: p.clip.size_bytes,
            "orig": lambda p: p.clip.source_path.name.lower(),
        }
        if self.sort_col in key_map:
            items.sort(key=key_map[self.sort_col], reverse=self.sort_rev)

        for i, p in enumerate(items):
            iid = str(i)
            self.plan_by_iid[iid] = p
            parity = "even" if i % 2 == 0 else "odd"
            if p.warnings:
                tag = f"warn_{parity}"
            elif p.action == "skip_synced":
                tag = f"synced_{parity}"
            elif p.action in ("remux_copy", "remux_inplace_hardlink"):
                tag = f"remux_{parity}"
            else:
                tag = f"hardlink_{parity}"

            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    _action_label(p.action),
                    p.target_folder,
                    p.target_stem,
                    p.track_summary,
                    len(p.clip.bookmarks) or "",
                    format_bytes(p.clip.size_bytes),
                    p.clip.source_path.name,
                ),
                tags=(tag,),
            )

        if self.summary:
            s = self.summary
            self.summary_lbl.configure(
                text=(
                    f"Showing {len(items)} / {s['total']}  ·  "
                    f"Remux: {s['remux']}  ·  Hardlink: {s['hardlink']}  ·  "
                    f"Synced: {s['synced']}  ·  Bookmarks: {s['with_bookmarks']}  ·  "
                    f"Games: {len(s['games'])}"
                )
            )

    def _show_context_menu(self, event: tk.Event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid:
            self.tree.selection_set(iid)
            try:
                self.ctx_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.ctx_menu.grab_release()

    def _open_selected_source_folder(self) -> None:
        sel = self.tree.selection()
        if sel and sel[0] in self.plan_by_iid:
            _open_folder(self.plan_by_iid[sel[0]].clip.source_path.parent)

    def _on_select_clip(self, _event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        plan = self.plan_by_iid.get(sel[0])
        if not plan:
            return
        c = plan.clip
        lines = [
            f"Source:       {c.source_path}",
            f"Echo Target:  {plan.target_path}",
            f"Action:       {_action_label(plan.action)}  |  Duration: {_fmt_duration(c.duration)}  |  Size: {format_bytes(c.size_bytes)}",
            f"Medal Title:  {c.raw_title or '(empty)'}  |  Game: {plan.target_folder}  |  Edit: {'Yes' if c.is_edit else 'No'}",
        ]
        if c.collections or c.tags:
            lines.append(f"Tags/Coll.:   {', '.join([*c.collections, *c.tags])}")
        if plan.warnings:
            lines.append(f"WARNING:      {'; '.join(plan.warnings)}")

        lines.append("\nMedal Audio Tracks (current):")
        if c.probed_streams:
            for s in c.probed_streams:
                lbl = s.name or s.title or s.handler_name or "—"
                lines.append(f"  a:{s.audio_index} [{s.codec}] name={s.name!r} handler={s.handler_name!r} ({lbl})")
        else:
            lines.append("  (no audio streams detected)")

        lines.append("\nEcho Audio Track Plan (target):")
        if plan.slots:
            for sl in plan.slots:
                src_desc = "Silence (AAC 32k)" if sl.is_silence else f"Source a:{sl.source_audio_indices}{' (amix)' if sl.needs_mix else ' (copy)'}"
                lines.append(f"  a:{sl.slot}  {sl.label:<28} ← {src_desc}")
        else:
            lines.append(f"  {plan.track_summary}")

        if c.bookmarks:
            lines.append(f"\nEvent Bookmarks ({len(c.bookmarks)}):")
            for bm in c.bookmarks[:15]:
                lines.append(f"  {_fmt_duration(bm.time)}  {bm.name}")
            if len(c.bookmarks) > 15:
                lines.append(f"  ... (+{len(c.bookmarks) - 15} more)")

        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", "\n".join(lines))
        self.detail_text.configure(state="disabled")

    def _warn_running_processes(self, require_closed_for_inplace: bool = False) -> bool:
        procs = running_target_processes()
        if not procs:
            return True
        msg = "The following apps are currently running:\n• " + "\n• ".join(procs)
        if require_closed_for_inplace:
            msg += "\n\nIn Space-Saver (In-Place) mode, please close Medal and Echo first so files are not locked."
        else:
            msg += "\n\nSafe mode never modifies Medal originals, though Echo may hold cached metadata files."
        msg += "\n\nContinue anyway?"
        return messagebox.askyesno("Running Processes Detected", msg)

    def _check_disk_space_warning(self, plans: list[ClipPlan]) -> bool:
        extra = sum(p.estimated_extra_bytes for p in plans if p.action != "skip_synced")
        free = self.summary.get("free_bytes", 0)
        if free > 0 and extra > free:
            return messagebox.askyesno(
                "Low Disk Space",
                f"Estimated extra space: {format_bytes(extra)}\nAvailable on output drive: {format_bytes(free)}\n\n"
                "There may not be enough free space in Safe mode.\n"
                "Tip: Space-Saver (In-Place) mode uses almost zero extra disk space.\n\nStart anyway?",
            )
        return True

    def start_test_one(self) -> None:
        if self._busy:
            return
        options = self._build_options()
        if not options:
            return
        if not self.plans:
            messagebox.showinfo("No Scan Yet", "Please click 'Scan / Refresh' first.")
            return

        sel = self.tree.selection()
        if sel and sel[0] in self.plan_by_iid:
            chosen = self.plan_by_iid[sel[0]]
        else:
            chosen = next(
                (p for p in self.plans if p.needs_remux and p.clip.bookmarks),
                next((p for p in self.plans if p.needs_remux), self.plans[0]),
            )

        if not self._warn_running_processes(require_closed_for_inplace=options.mode == "inplace"):
            return

        self._cancel_event.clear()
        self._set_busy(True)
        self._log(f"Running 1-clip test: {chosen.target_rel} ({_action_label(chosen.action)})")

        def worker() -> None:
            try:
                results = execute_plans(
                    [chosen],
                    options,
                    progress_cb=lambda d, t, m: self._ui_queue.put(("progress", d, t, m)),
                    log_cb=lambda m: self._ui_queue.put(("log", m)),
                    cancel_event=self._cancel_event,
                )
                r = results[0]
                info_txt = f"Clip: {chosen.target_stem}\nStatus: {r.status}\nResult: {r.message}\n"
                if r.status == "ok" and r.target_path and r.target_path.is_file():
                    vinfo = probe_video_info(options.ffprobe_path, r.target_path)
                    info_txt += f"\nOutput: {r.target_path}\nVideo: {vinfo['video_codec']}  |  Audio Tracks: {vinfo['audio_count']}\n"
                    for tr in vinfo["audio_tracks"]:
                        info_txt += f"  • handler_name={tr['handler_name']!r} (name={tr['name']!r})\n"
                self._ui_queue.put(("convert_done", results, True, info_txt))
            except Exception as exc:  # noqa: BLE001
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def start_convert_all(self) -> None:
        if self._busy:
            return
        options = self._build_options()
        if not options:
            return
        if not self.plans:
            messagebox.showinfo("No Scan Yet", "Please click 'Scan / Refresh' first.")
            return

        pending = [p for p in self.plans if p.action != "skip_synced"]
        if not pending:
            messagebox.showinfo("All Caught Up", "Every clip is already synced.")
            return

        if not self._warn_running_processes(require_closed_for_inplace=options.mode == "inplace"):
            return
        if not self._check_disk_space_warning(pending):
            return

        extra = sum(p.estimated_extra_bytes for p in pending)
        remux_n = sum(1 for p in pending if p.action in ("remux_copy", "remux_inplace_hardlink"))
        hl_n = sum(1 for p in pending if p.action == "hardlink")
        if not messagebox.askyesno(
            "Start Migration?",
            f"Mode: {'Safe / Read-Only' if options.mode == 'safe' else 'Space-Saver / In-Place'}\n"
            f"Output folder: {options.output_dir}\n\n"
            f"• Pending clips: {len(pending)}\n"
            f"• Remux to 7 Echo tracks: {remux_n}\n"
            f"• Hardlink (0 extra space): {hl_n}\n"
            f"• Estimated extra space: {format_bytes(extra)}\n\n"
            "Proceed now?",
        ):
            return

        self._cancel_event.clear()
        self._set_busy(True)
        self._log(f"Starting migration of {len(pending)} clips...")

        def worker() -> None:
            try:
                results = execute_plans(
                    pending,
                    options,
                    progress_cb=lambda d, t, m: self._ui_queue.put(("progress", d, t, m)),
                    log_cb=lambda m: self._ui_queue.put(("log", m)),
                    cancel_event=self._cancel_event,
                )
                self._ui_queue.put(("convert_done", results, False, None))
            except Exception as exc:  # noqa: BLE001
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def cancel_work(self) -> None:
        if self._busy:
            self._cancel_event.set()
            self.status_text_var.set("Cancelling active jobs...")

    def _open_output_dir(self) -> None:
        out_str = self.output_dir_var.get().strip()
        if out_str:
            _open_folder(Path(out_str))

    def _switch_echo_dir(self) -> None:
        out_dir = Path(self.output_dir_var.get().strip())
        if not out_dir.is_dir():
            messagebox.showwarning("Output Folder Missing", f"Convert at least one clip or create this folder first:\n{out_dir}")
            return
        if running_target_processes(("EchoClip.exe",)):
            if not messagebox.askyesno(
                "Echo Is Running",
                "EchoClip.exe is currently running and may overwrite settings.json on exit.\n"
                "It is recommended to close Echo first.\n\nSwitch folder anyway?",
            ):
                return
        if not messagebox.askyesno(
            "Switch Echo Clips Folder",
            f"Update Echo's 'clips_dir' in settings.json to:\n\n{out_dir}\n\n"
            "A one-time backup will be created automatically so you can restore anytime.",
        ):
            return
        try:
            bak = update_echo_clips_dir(self.echo_settings_path, out_dir)
            self._log(f"Switched Echo clips_dir to {out_dir} (backup: {bak.name})")
            self._update_status_pills()
            messagebox.showinfo("Echo Updated", f"Echo now points to:\n{out_dir}\n\nBackup saved at:\n{bak}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Failed to Switch Echo Folder", str(exc))

    def _restore_echo_dir(self) -> None:
        try:
            orig = restore_echo_clips_dir(self.echo_settings_path)
            if orig:
                self._log(f"Restored Echo clips_dir to {orig}")
                self._update_status_pills()
                messagebox.showinfo("Echo Restored", f"Echo now points back to:\n{orig}")
            else:
                messagebox.showinfo("No Backup Found", "No settings backup was found to restore.")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Failed to Restore Echo Folder", str(exc))


def launch_gui(auto_scan: bool = True) -> None:
    _enable_dpi_awareness()
    root = tk.Tk()
    MedalConverterApp(root, auto_scan=auto_scan)
    root.mainloop()
