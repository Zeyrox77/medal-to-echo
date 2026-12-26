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
from .converter import (
    cleanup_orphan_temps,
    delete_inplace_backups,
    execute_plans,
    list_inplace_backups,
    load_sync_state,
    replan_records,
    restore_inplace_backups,
    scan_and_plan,
)
from .echo_meta import restore_echo_clips_dir, settings_backup_path, update_echo_clips_dir
from .models import ClipPlan, ClipRecord, ConvertOptions, default_worker_count
from .naming import strip_emojis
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

# Refined Obsidian Dark Palette
BG = "#0b0f17"
SIDEBAR = "#0f141f"
FOOTER = "#101521"
SURFACE = "#141b29"
SURFACE_ALT = "#1b2436"
ROW_ALT = "#171f30"
BORDER = "#243047"
ACCENT = "#5b82ff"
ACCENT_HOVER = "#789aff"
CYAN = "#38bdf8"
SUCCESS = "#34d399"
SUCCESS_BG = "#0f2922"
SUCCESS_BORDER = "#1f5c49"
WARNING = "#fbbf24"
DANGER = "#f87171"
TEXT = "#eef2f9"
TEXT_SYNCED = "#c6e8d4"
MUTED = "#8896b0"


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
    """Build a crisp 32x32 geometric app icon (audio waves + play arrow)."""
    size = 32
    img = tk.PhotoImage(width=size, height=size, master=root)
    img.put("#161b26", to=(0, 0, size, size))

    for x in range(size):
        for y in range(size):
            dx = min(x, size - 1 - x)
            dy = min(y, size - 1 - y)
            if dx + dy < 4:
                img.put(BG, (x, y))
            elif x == 0 or y == 0 or x == size - 1 or y == size - 1 or dx + dy == 4:
                img.put("#2f3b57", (x, y))

    for bx, y1, y2, col in ((6, 12, 20, CYAN), (10, 8, 24, ACCENT), (14, 14, 22, CYAN)):
        img.put(col, to=(bx, y1, bx + 2, y2))

    for y in range(9, 24):
        width = max(0, 8 - abs(y - 16))
        if width > 0:
            img.put(ACCENT_HOVER, to=(19, y, 19 + width, y + 1))

    return img


def _fmt_duration(seconds: float) -> str:
    if seconds <= 0:
        return "—"
    s = int(round(seconds))
    m, sec = divmod(s, 60)
    return f"{m}:{sec:02d}"


def _action_label(plan_or_action: ClipPlan | str) -> str:
    if isinstance(plan_or_action, ClipPlan):
        action = plan_or_action.action
        if action == "skip_synced":
            return "✓ Synced" if plan_or_action.is_hardlinked else "✓ Synced (Copy)"
        if plan_or_action.clip.source_kind == "echo":
            if action == "hardlink":
                return "★ Echo Link"
            if action == "copy":
                return "★ Echo Copy"
    else:
        action = plan_or_action
    return {
        "hardlink": "● Hardlink",
        "copy": "● Copy",
        "remux_copy": "● Remux",
        "remux_inplace_hardlink": "● In-Place",
        "skip_synced": "✓ Synced",
    }.get(action, action)


def _open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]


def _make_card(
    parent: tk.Misc,
    padding: int = 10,
    bg: str = SURFACE,
    border: str = BORDER,
    top_accent: str | None = None,
) -> tk.Frame:
    outer = tk.Frame(parent, bg=border, bd=0, highlightthickness=0)
    shell = tk.Frame(outer, bg=bg, bd=0)
    shell.pack(fill="both", expand=True, padx=1, pady=1)
    if top_accent:
        accent_bar = tk.Frame(shell, bg=top_accent, height=2, bd=0, highlightthickness=0)
        accent_bar.pack(side="top", fill="x")
        outer.accent_bar = accent_bar  # type: ignore[attr-defined]
    inner = tk.Frame(shell, bg=bg, bd=0, padx=padding, pady=padding)
    inner.pack(fill="both", expand=True)
    outer.inner = inner  # type: ignore[attr-defined]
    return outer


def _norm_path_str(p: str) -> str:
    if not p:
        return ""
    try:
        return os.path.normcase(os.path.abspath(p.strip()))
    except OSError:
        return p.strip().lower()


class MedalConverterApp:
    def __init__(self, root: tk.Tk, auto_scan: bool = True) -> None:
        self.root = root
        self.root.title(f"{__app_name__} v{__version__}")
        self._apply_responsive_geometry()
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

        # In-Place + Hardlink is the default; .medal_bak backups are ON by default for safety
        self.mode_var = tk.StringVar(value="inplace")
        self.keep_emojis_var = tk.BooleanVar(value=True)
        self.append_date_var = tk.BooleanVar(value=True)
        self.write_marks_var = tk.BooleanVar(value=True)
        self.write_meta_var = tk.BooleanVar(value=True)
        self.copy_thumbs_var = tk.BooleanVar(value=True)
        self.include_unindexed_var = tk.BooleanVar(value=True)
        self.include_existing_echo_var = tk.BooleanVar(value=True)
        self.keep_backup_var = tk.BooleanVar(value=True)
        self.faststart_var = tk.BooleanVar(value=False)
        self.workers_var = tk.IntVar(value=default_worker_count())

        self.search_var = tk.StringVar(value="")
        self.filter_var = tk.StringVar(value="All clips")
        self.status_text_var = tk.StringVar(value="Ready.")
        self.footer_right_var = tk.StringVar(value="No scan yet")
        self.title_preview_var = tk.StringVar(value="")
        self.dirty_hint_var = tk.StringVar(value="")
        self.ff_path_var = tk.StringVar(value="")
        self.echo_dir_display_var = tk.StringVar(value="")
        self.echo_banner_var = tk.StringVar(value="")
        self.backup_info_var = tk.StringVar(value="Checking backups…")

        self._records: list[ClipRecord] = []
        self._db_stats: dict = {}
        self.plans: list[ClipPlan] = []
        self.plan_by_iid: dict[str, ClipPlan] = {}
        self.summary: dict = {}
        self.sort_col: str = ""
        self.sort_rev: bool = False
        self._active_page: str = "clips"
        self._details_open: bool = False

        self._busy = False
        self._cancel_event = threading.Event()
        self._ui_queue: queue.Queue[tuple] = queue.Queue()

        self._headings = {
            "status": ("Status", 104),
            "game": ("Game", 120),
            "title": ("New Echo Title", 240),
            "audio": ("Audio Tracks", 185),
            "marks": ("Marks", 52),
            "size": ("Size", 74),
        }

        self._setup_styles()
        self._build_ui()
        self._show_page("clips")
        self._update_status_indicators()
        self._update_title_preview()
        self._draw_sync_meter()
        self._draw_disk_meter()
        self._on_mode_change(replan=False)

        self.search_var.trace_add("write", lambda *_: self._refresh_table())
        self.filter_var.trace_add("write", lambda *_: self._refresh_table())
        self.output_dir_var.trace_add("write", lambda *_: self._update_echo_banner())
        self.mode_var.trace_add("write", lambda *_: self._on_mode_change(replan=True))
        self.keep_emojis_var.trace_add("write", lambda *_: self._on_replan_option_changed(preview=True))
        self.append_date_var.trace_add("write", lambda *_: self._on_replan_option_changed(preview=True))
        self.keep_backup_var.trace_add("write", lambda *_: self._on_replan_option_changed())
        self.include_unindexed_var.trace_add("write", lambda *_: self._mark_rescan_needed())
        self.include_existing_echo_var.trace_add("write", lambda *_: self._mark_rescan_needed())

        self._poll_queue()
        if auto_scan and self.ffprobe_path and Path(self.medal_dir_var.get()).is_dir():
            self.root.after(180, self.start_scan)

    def _apply_responsive_geometry(self) -> None:
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w = min(1140, max(880, int(sw * 0.76)))
        h = min(700, max(580, int(sh * 0.76)))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 12)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.minsize(840, 540)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=BG, foreground=TEXT, fieldbackground=SURFACE, borderwidth=0, font=("Segoe UI", 9))
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT)
        style.configure("Muted.TLabel", background=SURFACE, foreground=MUTED, font=("Segoe UI", 8))

        style.configure(
            "TEntry",
            fieldbackground=SURFACE_ALT,
            foreground=TEXT,
            insertcolor=TEXT,
            borderwidth=1,
            bordercolor=BORDER,
            lightcolor=SURFACE_ALT,
            darkcolor=SURFACE_ALT,
            focuscolor=ACCENT,
            padding=4,
        )
        style.configure(
            "TSpinbox",
            fieldbackground=SURFACE_ALT,
            foreground=TEXT,
            arrowcolor=TEXT,
            borderwidth=1,
            bordercolor=BORDER,
            lightcolor=SURFACE_ALT,
            darkcolor=SURFACE_ALT,
            focuscolor=ACCENT,
            padding=3,
        )
        style.configure(
            "TCombobox",
            fieldbackground=SURFACE_ALT,
            background=SURFACE_ALT,
            foreground=TEXT,
            arrowcolor=MUTED,
            borderwidth=1,
            bordercolor=BORDER,
            lightcolor=SURFACE_ALT,
            darkcolor=SURFACE_ALT,
            focuscolor=ACCENT,
            padding=4,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", SURFACE_ALT)],
            foreground=[("readonly", TEXT)],
            selectbackground=[("readonly", SURFACE_ALT)],
            selectforeground=[("readonly", TEXT)],
            bordercolor=[("focus", ACCENT), ("active", "#364766")],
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
            padding=(10, 5),
            font=("Segoe UI", 9),
        )
        style.map("TButton", background=[("active", "#2a3349"), ("disabled", SURFACE)], foreground=[("disabled", "#566075")])

        style.configure(
            "Small.TButton",
            background=SURFACE_ALT,
            foreground=TEXT,
            bordercolor=BORDER,
            padding=(8, 3),
            font=("Segoe UI", 8),
        )
        style.map("Small.TButton", background=[("active", "#2a3349"), ("disabled", SURFACE)], foreground=[("disabled", "#566075")])

        style.configure(
            "Primary.TButton",
            background=ACCENT,
            foreground="#0b0e14",
            padding=(12, 5),
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Primary.TButton", background=[("active", ACCENT_HOVER), ("disabled", "#2c3654")], foreground=[("disabled", MUTED)])

        style.configure(
            "Banner.TButton",
            background=CYAN,
            foreground="#08111a",
            padding=(11, 4),
            font=("Segoe UI", 8, "bold"),
        )
        style.map("Banner.TButton", background=[("active", "#67d0ff"), ("disabled", "#244352")], foreground=[("disabled", MUTED)])

        style.configure(
            "Outline.TButton",
            background=FOOTER,
            foreground=CYAN,
            bordercolor=CYAN,
            padding=(10, 5),
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Outline.TButton", background=[("active", "#1b2e40"), ("disabled", FOOTER)], foreground=[("disabled", "#566075")])

        style.configure(
            "Success.TButton",
            background="#14382c",
            foreground="#6ee7b7",
            bordercolor=SUCCESS_BORDER,
            lightcolor=SUCCESS_BORDER,
            darkcolor=SUCCESS_BORDER,
            padding=(12, 5),
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Success.TButton",
            background=[("active", "#1a4738"), ("disabled", "#142722")],
            foreground=[("disabled", "#5f8c7a")],
        )

        style.configure(
            "Danger.TButton",
            background="#3a1d24",
            foreground=DANGER,
            bordercolor="#5e2a36",
            padding=(9, 5),
            font=("Segoe UI", 9),
        )
        style.map("Danger.TButton", background=[("active", "#4f2530"), ("disabled", FOOTER)], foreground=[("disabled", "#566075")])

        # Remove harsh white outer border drawn by clam around Treeview
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure(
            "Treeview",
            background=SURFACE,
            fieldbackground=SURFACE,
            foreground=TEXT,
            rowheight=27,
            borderwidth=0,
            relief="flat",
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background=SURFACE_ALT,
            foreground=TEXT,
            bordercolor=SURFACE_ALT,
            lightcolor=SURFACE_ALT,
            darkcolor=SURFACE_ALT,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padding=(8, 6),
        )
        style.map("Treeview", background=[("selected", "#263b6e")], foreground=[("selected", "#ffffff")])
        style.map("Treeview.Heading", background=[("active", "#26324a")])

        style.configure(
            "TScrollbar",
            background="#2a3650",
            troughcolor=SURFACE,
            bordercolor=SURFACE,
            lightcolor=SURFACE,
            darkcolor=SURFACE,
            arrowcolor=MUTED,
            gripcount=0,
        )
        style.map("TScrollbar", background=[("active", "#3a4b6e")])

        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor=SURFACE_ALT,
            background=ACCENT,
            bordercolor=SURFACE_ALT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            pbarrelief="flat",
            troughrelief="flat",
            borderwidth=0,
            thickness=5,
        )
        style.configure(
            "Success.Horizontal.TProgressbar",
            troughcolor=SURFACE_ALT,
            background=SUCCESS,
            bordercolor=SURFACE_ALT,
            lightcolor=SUCCESS,
            darkcolor=SUCCESS,
            pbarrelief="flat",
            troughrelief="flat",
            borderwidth=0,
            thickness=5,
        )

    def _build_ui(self) -> None:
        # 1. TOP HEADER (packed FIRST so it never clips)
        header = tk.Frame(self.root, bg=SIDEBAR, height=46)
        header.pack(side="top", fill="x")
        header.pack_propagate(False)

        header_inner = tk.Frame(header, bg=SIDEBAR, padx=14)
        header_inner.pack(fill="both", expand=True)

        tk.Label(header_inner, text="Medal → Echo", bg=SIDEBAR, fg=TEXT, font=("Segoe UI", 14, "bold")).pack(side="left")
        tk.Label(
            header_inner,
            text=f"v{__version__}  ·  Fast Lossless Clip Migrator",
            bg=SIDEBAR,
            fg=MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(10, 0), pady=(2, 0))

        self.hdr_dirty_lbl = tk.Label(header_inner, textvariable=self.dirty_hint_var, bg=SIDEBAR, fg=WARNING, font=("Segoe UI", 8, "bold"))
        self.hdr_dirty_lbl.pack(side="right")

        tk.Frame(self.root, bg=BORDER, height=1).pack(side="top", fill="x")

        # 2. BOTTOM PINNED FOOTER BAR (packed SECOND — ALWAYS 100% VISIBLE even at 840x540!)
        tk.Frame(self.root, bg=BORDER, height=1).pack(side="bottom", fill="x")

        footer = tk.Frame(self.root, bg=FOOTER, padx=12, pady=7)
        footer.pack(side="bottom", fill="x")
        self.footer_frame = footer

        prog_row = tk.Frame(footer, bg=FOOTER)
        prog_row.pack(fill="x", pady=(0, 6))
        self.progress = ttk.Progressbar(prog_row, style="Accent.Horizontal.TProgressbar", mode="determinate")
        self.progress.pack(fill="x", pady=(0, 3))

        status_row = tk.Frame(prog_row, bg=FOOTER)
        status_row.pack(fill="x")
        tk.Label(status_row, textvariable=self.status_text_var, bg=FOOTER, fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(side="left", fill="x", expand=True)
        tk.Label(status_row, textvariable=self.footer_right_var, bg=FOOTER, fg=TEXT, font=("Segoe UI", 8, "bold"), anchor="e").pack(side="right")

        btn_row = tk.Frame(footer, bg=FOOTER)
        btn_row.pack(fill="x")

        left_btns = tk.Frame(btn_row, bg=FOOTER)
        left_btns.pack(side="left")

        self.btn_scan = ttk.Button(left_btns, text="Scan", command=self.start_scan)
        self.btn_scan.pack(side="left", padx=(0, 5))

        self.btn_test = ttk.Button(left_btns, text="Test 1 Clip", style="Outline.TButton", command=self.start_test_one)
        self.btn_test.pack(side="left", padx=(0, 5))

        self.btn_convert = ttk.Button(left_btns, text="Convert All", style="Primary.TButton", command=self.start_convert_all)
        self.btn_convert.pack(side="left", padx=(0, 5))

        self.btn_cancel = ttk.Button(left_btns, text="Cancel", style="Danger.TButton", command=self.cancel_work, state="disabled")
        self.btn_cancel.pack(side="left")

        right_btns = tk.Frame(btn_row, bg=FOOTER)
        right_btns.pack(side="right")

        self.btn_open_out = ttk.Button(right_btns, text="Open Folder", command=self._open_output_dir)
        self.btn_open_out.pack(side="left")

        # 3. MAIN BODY (packed LAST)
        body = tk.Frame(self.root, bg=BG)
        body.pack(side="top", fill="both", expand=True)

        # Left Navigation Sidebar
        sidebar = tk.Frame(body, bg=SIDEBAR, width=186)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        tk.Frame(body, bg=BORDER, width=1).pack(side="left", fill="y")

        nav_holder = tk.Frame(sidebar, bg=SIDEBAR, pady=10)
        nav_holder.pack(fill="x")

        self._nav_items: dict[str, tuple[tk.Frame, tk.Frame, tk.Label]] = {}
        for key, label in (
            ("clips", "◈  Clips & Migrate"),
            ("settings", "⚙  Settings & Paths"),
            ("log", "≡  Log & Guide"),
        ):
            row = tk.Frame(nav_holder, bg=SIDEBAR, cursor="hand2", height=36)
            row.pack(fill="x", padx=8, pady=2)
            row.pack_propagate(False)
            indicator = tk.Frame(row, bg=SIDEBAR, width=3)
            indicator.pack(side="left", fill="y")
            lbl = tk.Label(row, text=label, bg=SIDEBAR, fg=MUTED, font=("Segoe UI", 9, "bold"), anchor="w", padx=11)
            lbl.pack(side="left", fill="both", expand=True)
            for widget in (row, indicator, lbl):
                widget.bind("<Button-1>", lambda _e, k=key: self._show_page(k))
            self._nav_items[key] = (row, indicator, lbl)

        # Bottom System Status Card in Sidebar
        status_card = _make_card(sidebar, padding=9, bg=SURFACE)
        status_card.pack(side="bottom", fill="x", padx=10, pady=10)
        sc = status_card.inner  # type: ignore[attr-defined]
        tk.Label(sc, text="SYSTEM STATUS", bg=SURFACE, fg=MUTED, font=("Segoe UI", 7, "bold"), anchor="w").pack(fill="x", pady=(0, 5))

        self.dot_db, self.lbl_db = self._add_status_line(sc, "Medal DB")
        self.dot_ff, self.lbl_ff = self._add_status_line(sc, "FFmpeg")
        self.btn_locate_ff_side = ttk.Button(sc, text="Locate FFmpeg…", style="Small.TButton", command=self._locate_ffmpeg)
        self.dot_echo, self.lbl_echo = self._add_status_line(sc, "Echo")
        self.dot_sync, self.lbl_sync = self._add_status_line(sc, "Library")
        self.dot_bak, self.lbl_bak = self._add_status_line(sc, "Backups")
        self.lbl_bak.configure(cursor="hand2")
        self.lbl_bak.bind("<Button-1>", lambda _e: self._show_page("settings"))

        # Content Page Container
        self.content = tk.Frame(body, bg=BG)
        self.content.pack(side="left", fill="both", expand=True)

        self.pages: dict[str, tk.Frame] = {
            "clips": self._build_clips_page(self.content),
            "settings": self._build_settings_page(self.content),
            "log": self._build_log_page(self.content),
        }

    def _add_status_line(self, parent: tk.Frame, name: str) -> tuple[tk.Label, tk.Label]:
        row = tk.Frame(parent, bg=SURFACE)
        row.pack(fill="x", pady=1)
        dot = tk.Label(row, text="●", bg=SURFACE, fg=MUTED, font=("Segoe UI", 8))
        dot.pack(side="left")
        tk.Label(row, text=name, bg=SURFACE, fg=TEXT, font=("Segoe UI", 8), anchor="w").pack(side="left", padx=(4, 0))
        val = tk.Label(row, text="…", bg=SURFACE, fg=MUTED, font=("Segoe UI", 8, "bold"), anchor="e")
        val.pack(side="right")
        return dot, val

    def _show_page(self, key: str) -> None:
        self._active_page = key
        for k, frame in self.pages.items():
            if k == key:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        for k, (row, indicator, lbl) in self._nav_items.items():
            if k == key:
                row.configure(bg=SURFACE_ALT)
                indicator.configure(bg=ACCENT)
                lbl.configure(bg=SURFACE_ALT, fg=TEXT)
            else:
                row.configure(bg=SIDEBAR)
                indicator.configure(bg=SIDEBAR)
                lbl.configure(bg=SIDEBAR, fg=MUTED)
        if key == "settings":
            self._refresh_backup_status()

    def _build_clips_page(self, parent: tk.Frame) -> tk.Frame:
        page = tk.Frame(parent, bg=BG, padx=12, pady=10)

        # PROMINENT TOP ECHO CONNECTION BANNER (always 1 click away!)
        banner_outer = _make_card(page, padding=7, bg="#182132", border="#2d4061")
        banner_outer.pack(fill="x", pady=(0, 8))
        self.echo_banner_outer = banner_outer
        bn = banner_outer.inner  # type: ignore[attr-defined]
        self.echo_banner_inner = bn

        self.echo_banner_dot = tk.Label(bn, text="●", bg="#182132", fg=WARNING, font=("Segoe UI", 9))
        self.echo_banner_dot.pack(side="left", padx=(2, 6))
        self.echo_banner_lbl = tk.Label(
            bn,
            textvariable=self.echo_banner_var,
            bg="#182132",
            fg=TEXT,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.echo_banner_lbl.pack(side="left", fill="x", expand=True)

        self.btn_echo_banner_restore = ttk.Button(bn, text="Restore", style="Small.TButton", command=self._restore_echo_dir)
        self.btn_echo_banner = ttk.Button(bn, text="Switch Echo", style="Banner.TButton", command=self._switch_echo_dir)
        self.btn_echo_banner.pack(side="right", padx=(6, 0))

        # 4 Compact Dashboard Stat Cards (with 2px top accent bars & live meters)
        stats_row = tk.Frame(page, bg=BG)
        stats_row.pack(fill="x", pady=(0, 8))
        for i in range(4):
            stats_row.columnconfigure(i, weight=1, uniform="stat")

        mig_outer = _make_card(stats_row, padding=8, top_accent=ACCENT)
        mig_outer.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        self.stat_total_accent = mig_outer.accent_bar  # type: ignore[attr-defined]
        mg = mig_outer.inner  # type: ignore[attr-defined]
        tk.Label(mg, text="MIGRATION", bg=SURFACE, fg=MUTED, font=("Segoe UI", 7, "bold"), anchor="w").pack(fill="x")
        self.stat_total_val = tk.Label(mg, text="—", bg=SURFACE, fg=TEXT, font=("Segoe UI", 12, "bold"), anchor="w")
        self.stat_total_val.pack(fill="x", pady=(1, 1))
        self.stat_total_sub = tk.Label(mg, text="Scanning…", bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), anchor="w")
        self.stat_total_sub.pack(fill="x")
        self.sync_canvas = tk.Canvas(mg, height=4, bg=SURFACE_ALT, highlightthickness=0, bd=0)
        self.sync_canvas.pack(fill="x", pady=(3, 0))
        self.sync_canvas.bind("<Configure>", lambda _e: self._draw_sync_meter())

        self.stat_remux_val, self.stat_remux_sub, self.stat_remux_accent = self._make_stat_card(
            stats_row, 1, "7-TRACK AUDIO", "—", "Game · Voice · Mic", CYAN, top_accent=CYAN
        )
        self.stat_link_val, self.stat_link_sub, _link_accent = self._make_stat_card(
            stats_row, 2, "HARDLINKS", "—", "0 GB extra space", SUCCESS, top_accent=SUCCESS
        )

        space_outer = _make_card(stats_row, padding=8, top_accent=CYAN)
        space_outer.grid(row=0, column=3, sticky="nsew", padx=(4, 0))
        self.stat_space_accent = space_outer.accent_bar  # type: ignore[attr-defined]
        sp = space_outer.inner  # type: ignore[attr-defined]
        tk.Label(sp, text="EXTRA SPACE", bg=SURFACE, fg=MUTED, font=("Segoe UI", 7, "bold"), anchor="w").pack(fill="x")
        self.stat_space_val = tk.Label(sp, text="—", bg=SURFACE, fg=CYAN, font=("Segoe UI", 12, "bold"), anchor="w")
        self.stat_space_val.pack(fill="x", pady=(1, 1))
        self.stat_space_sub = tk.Label(sp, text="Free: —", bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), anchor="w")
        self.stat_space_sub.pack(fill="x")
        self.disk_canvas = tk.Canvas(sp, height=4, bg=SURFACE_ALT, highlightthickness=0, bd=0)
        self.disk_canvas.pack(fill="x", pady=(3, 0))
        self.disk_canvas.bind("<Configure>", lambda _e: self._draw_disk_meter())

        # Quick Mode Strip (live in-memory re-plan!)
        mode_outer = _make_card(page, padding=6)
        mode_outer.pack(fill="x", pady=(0, 7))
        ms = mode_outer.inner  # type: ignore[attr-defined]

        tk.Label(ms, text="Mode:", bg=SURFACE, fg=MUTED, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(2, 6))
        ttk.Radiobutton(ms, text="In-Place (Hardlink)", variable=self.mode_var, value="inplace").pack(side="left", padx=(0, 8))
        ttk.Radiobutton(ms, text="Safe (Read-Only)", variable=self.mode_var, value="safe").pack(side="left", padx=(0, 10))
        self.chk_backup_quick = ttk.Checkbutton(ms, text="Keep backups", variable=self.keep_backup_var)
        self.chk_backup_quick.pack(side="left", padx=(0, 10))
        ttk.Checkbutton(ms, text="Keep emojis", variable=self.keep_emojis_var).pack(side="left")

        link = tk.Label(ms, text="Settings →", bg=SURFACE, fg=CYAN, font=("Segoe UI", 8, "bold"), cursor="hand2")
        link.pack(side="right", padx=(6, 2))
        link.bind("<Button-1>", lambda _e: self._show_page("settings"))

        # Search & Filter Row
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x", pady=(0, 6))
        tk.Label(bar, text="Search:", bg=BG, fg=MUTED, font=("Segoe UI", 8)).pack(side="left", padx=(0, 5))
        ttk.Entry(bar, textvariable=self.search_var, width=24).pack(side="left", padx=(0, 10))
        tk.Label(bar, text="Filter:", bg=BG, fg=MUTED, font=("Segoe UI", 8)).pack(side="left", padx=(0, 5))
        ttk.Combobox(
            bar,
            textvariable=self.filter_var,
            values=[
                "All clips",
                "Pending only",
                "Remux needed",
                "Hardlink only",
                "Existing Echo clips",
                "Already synced",
                "With bookmarks",
                "With warnings",
            ],
            state="readonly",
            width=16,
        ).pack(side="left", padx=(0, 10))
        self.summary_lbl = tk.Label(bar, text="", bg=BG, fg=MUTED, font=("Segoe UI", 8), anchor="e")
        self.summary_lbl.pack(side="right", fill="x", expand=True)

        # Collapsible Selected-Clip Details Drawer
        drawer_outer = _make_card(page, padding=6)
        drawer_outer.pack(side="bottom", fill="x", pady=(6, 0))
        self.drawer_inner = drawer_outer.inner  # type: ignore[attr-defined]

        drawer_hdr = tk.Frame(self.drawer_inner, bg=SURFACE)
        drawer_hdr.pack(fill="x")
        self.drawer_toggle = tk.Label(
            drawer_hdr,
            text="▸ Selected Clip Details",
            bg=SURFACE,
            fg=TEXT,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.drawer_toggle.pack(side="left")
        self.drawer_toggle.bind("<Button-1>", lambda _e: self._toggle_details())
        self.drawer_hint = tk.Label(
            drawer_hdr,
            text="Click a clip to inspect paths, tracks & bookmarks",
            bg=SURFACE,
            fg=MUTED,
            font=("Segoe UI", 8),
        )
        self.drawer_hint.pack(side="right")

        self.detail_body = tk.Frame(self.drawer_inner, bg=SURFACE)
        # Collapsed by default so the clip table has maximum breathing room
        self.detail_text = tk.Text(
            self.detail_body,
            height=4,
            bg=SURFACE_ALT,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Consolas", 8),
            wrap="word",
            padx=8,
            pady=4,
        )
        d_scroll = ttk.Scrollbar(self.detail_body, orient="vertical", command=self.detail_text.yview)
        self.detail_text.configure(yscrollcommand=d_scroll.set, state="disabled")
        self.detail_text.pack(side="left", fill="both", expand=True)
        d_scroll.pack(side="right", fill="y")

        # Preview Table
        table_outer = _make_card(page, padding=0)
        table_outer.pack(fill="both", expand=True)
        tc = table_outer.inner  # type: ignore[attr-defined]

        cols = tuple(self._headings.keys())
        self.tree = ttk.Treeview(tc, columns=cols, show="headings", selectmode="extended")
        for col, (label, width) in self._headings.items():
            self.tree.heading(col, text=label, command=lambda c=col: self._sort_by(c))
            stretch = col in ("title", "audio")
            self.tree.column(
                col,
                width=width,
                minwidth=48,
                stretch=stretch,
                anchor="e" if col in ("marks", "size") else "w",
            )

        self.tree.tag_configure("remux_even", background=SURFACE, foreground=WARNING)
        self.tree.tag_configure("remux_odd", background=ROW_ALT, foreground=WARNING)
        self.tree.tag_configure("hardlink_even", background=SURFACE, foreground=TEXT)
        self.tree.tag_configure("hardlink_odd", background=ROW_ALT, foreground=TEXT)
        self.tree.tag_configure("echo_even", background=SURFACE, foreground=CYAN)
        self.tree.tag_configure("echo_odd", background=ROW_ALT, foreground=CYAN)
        self.tree.tag_configure("synced_even", background=SURFACE, foreground=TEXT_SYNCED)
        self.tree.tag_configure("synced_odd", background=ROW_ALT, foreground=TEXT_SYNCED)
        self.tree.tag_configure("warn_even", background=SURFACE, foreground=DANGER)
        self.tree.tag_configure("warn_odd", background=ROW_ALT, foreground=DANGER)

        vsb = ttk.Scrollbar(tc, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select_clip)
        self.tree.bind("<Button-3>", self._show_context_menu)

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
        self.ctx_menu.add_command(label="Test Selected Clip", command=self.start_test_one)
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(label="Open Source Folder", command=self._open_selected_source_folder)
        self.ctx_menu.add_command(label="Open Output Folder", command=self._open_output_dir)

        return page

    def _make_stat_card(
        self,
        parent: tk.Frame,
        col: int,
        title: str,
        val: str,
        sub: str,
        color: str,
        top_accent: str | None = None,
    ) -> tuple[tk.Label, tk.Label, tk.Frame | None]:
        outer = _make_card(parent, padding=8, top_accent=top_accent)
        padx = (0, 4) if col == 0 else ((4, 0) if col == 3 else (4, 4))
        outer.grid(row=0, column=col, sticky="nsew", padx=padx)
        inner = outer.inner  # type: ignore[attr-defined]
        accent_bar = getattr(outer, "accent_bar", None)
        tk.Label(inner, text=title, bg=SURFACE, fg=MUTED, font=("Segoe UI", 7, "bold"), anchor="w").pack(fill="x")
        v_lbl = tk.Label(inner, text=val, bg=SURFACE, fg=color, font=("Segoe UI", 12, "bold"), anchor="w")
        v_lbl.pack(fill="x", pady=(1, 1))
        s_lbl = tk.Label(inner, text=sub, bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), anchor="w")
        s_lbl.pack(fill="x")
        return v_lbl, s_lbl, accent_bar

    def _toggle_details(self) -> None:
        self._details_open = not self._details_open
        if self._details_open:
            self.detail_body.pack(fill="x", pady=(4, 0))
            self.drawer_toggle.configure(text="▾ Selected Clip Details")
        else:
            self.detail_body.pack_forget()
            self.drawer_toggle.configure(text="▸ Selected Clip Details")

    def _build_settings_page(self, parent: tk.Frame) -> tk.Frame:
        page = tk.Frame(parent, bg=BG)

        canvas = tk.Canvas(page, bg=BG, highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        inner = tk.Frame(canvas, bg=BG, padx=14, pady=12)
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))

        def _on_wheel(e: tk.Event) -> None:
            if self._active_page == "settings":
                canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")

        canvas.bind_all("<MouseWheel>", _on_wheel, add="+")

        # Card 1: Folders & Tools
        c1 = _make_card(inner, padding=12)
        c1.pack(fill="x", pady=(0, 10))
        f1 = c1.inner  # type: ignore[attr-defined]
        tk.Label(f1, text="Folders & Tools", bg=SURFACE, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(0, 8))

        grid1 = tk.Frame(f1, bg=SURFACE)
        grid1.pack(fill="x")
        grid1.columnconfigure(1, weight=1)
        self._add_path_row(grid1, 0, "Medal Clips Folder:", self.medal_dir_var, self._browse_medal_dir, ("Auto-Detect", self._auto_detect_paths))
        self._add_path_row(grid1, 1, "Medal DB (Read-Only):", self.medal_db_var, self._browse_medal_db)
        self._add_path_row(grid1, 2, "Echo Output Folder:", self.output_dir_var, self._browse_output_dir)

        ttk.Label(grid1, text="FFmpeg / FFprobe:", style="Card.TLabel", width=21).grid(row=3, column=0, sticky="w", pady=(6, 2))
        ttk.Entry(grid1, textvariable=self.ff_path_var, state="readonly").grid(row=3, column=1, sticky="ew", padx=(4, 6), pady=(6, 2))
        ttk.Button(grid1, text="Locate…", command=self._locate_ffmpeg).grid(row=3, column=2, pady=(6, 2))

        # Card 2: Migration Mode
        c2 = _make_card(inner, padding=12)
        c2.pack(fill="x", pady=(0, 10))
        f2 = c2.inner  # type: ignore[attr-defined]
        tk.Label(f2, text="Migration Mode", bg=SURFACE, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(0, 6))

        ttk.Radiobutton(f2, text="Space-Saver / In-Place + Hardlink (Default)", variable=self.mode_var, value="inplace").pack(anchor="w")
        tk.Label(
            f2,
            text="Atomically remuxes 4/5-track Medal MP4s in-place (close Medal & Echo first) and hardlinks every clip into the Echo output folder — ~0 GB extra once backups are removed.",
            bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), wraplength=680, justify="left", anchor="w",
        ).pack(fill="x", padx=(22, 0), pady=(0, 4))
        self.chk_backup = ttk.Checkbutton(
            f2,
            text="Keep .medal_bak backups of original MP4s (Recommended — enabled by default; delete after testing to free space)",
            variable=self.keep_backup_var,
        )
        self.chk_backup.pack(anchor="w", padx=(22, 0), pady=(0, 8))

        ttk.Radiobutton(f2, text="Safe / Read-Only (Medal folder 100% untouched)", variable=self.mode_var, value="safe").pack(anchor="w")
        tk.Label(
            f2,
            text="Never modifies files inside Medal's folder. 1/3-track clips use NTFS hardlinks (0 GB); 4/5-track clips are written as separate remuxed copies in the Echo output folder.",
            bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), wraplength=680, justify="left", anchor="w",
        ).pack(fill="x", padx=(22, 0))

        # Card 3: Naming, Metadata & Performance
        c3 = _make_card(inner, padding=12)
        c3.pack(fill="x", pady=(0, 10))
        f3 = c3.inner  # type: ignore[attr-defined]
        tk.Label(f3, text="Naming, Metadata & Performance", bg=SURFACE, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(0, 6))

        opts = tk.Frame(f3, bg=SURFACE)
        opts.pack(fill="x")
        ttk.Checkbutton(opts, text="Keep emojis in titles (♠️Ace, 👊3K)", variable=self.keep_emojis_var).grid(row=0, column=0, sticky="w", padx=(0, 20), pady=2)
        ttk.Checkbutton(opts, text="Append date to custom titles", variable=self.append_date_var).grid(row=0, column=1, sticky="w", pady=2)
        ttk.Checkbutton(opts, text="Export event bookmarks (.marks.json)", variable=self.write_marks_var).grid(row=1, column=0, sticky="w", padx=(0, 20), pady=2)
        ttk.Checkbutton(opts, text="Export tags, collections & favorites", variable=self.write_meta_var).grid(row=1, column=1, sticky="w", pady=2)
        ttk.Checkbutton(opts, text="Reuse Medal thumbnails (instant Echo load)", variable=self.copy_thumbs_var).grid(row=2, column=0, sticky="w", padx=(0, 20), pady=2)
        ttk.Checkbutton(opts, text="Include unindexed video files", variable=self.include_unindexed_var).grid(row=2, column=1, sticky="w", pady=2)
        ttk.Checkbutton(opts, text="Web-streaming +faststart (slower)", variable=self.faststart_var).grid(row=3, column=0, sticky="w", padx=(0, 20), pady=2)

        w_row = tk.Frame(opts, bg=SURFACE)
        w_row.grid(row=3, column=1, sticky="w", pady=2)
        tk.Label(w_row, text="Parallel workers (1–8):", bg=SURFACE, fg=TEXT, font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))
        ttk.Spinbox(w_row, from_=1, to=8, width=4, textvariable=self.workers_var).pack(side="left")

        ttk.Checkbutton(
            opts,
            text="Include existing Echo clips (merge from Echo folder)",
            variable=self.include_existing_echo_var,
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 0))

        preview_box = tk.Frame(f3, bg=SURFACE_ALT, padx=10, pady=6)
        preview_box.pack(fill="x", pady=(8, 0))
        tk.Label(preview_box, text="Filename preview:", bg=SURFACE_ALT, fg=MUTED, font=("Segoe UI", 8)).pack(side="left", padx=(0, 8))
        tk.Label(preview_box, textvariable=self.title_preview_var, bg=SURFACE_ALT, fg=CYAN, font=("Consolas", 9, "bold")).pack(side="left")

        # Card 4: Backup & Cleanup Manager
        c4 = _make_card(inner, padding=12)
        c4.pack(fill="x", pady=(0, 10))
        f4 = c4.inner  # type: ignore[attr-defined]
        tk.Label(f4, text="Backup & Temp File Manager", bg=SURFACE, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(0, 4))
        tk.Label(f4, textvariable=self.backup_info_var, bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(fill="x", pady=(0, 8))

        bb = tk.Frame(f4, bg=SURFACE)
        bb.pack(fill="x")
        self.btn_restore_baks = ttk.Button(bb, text="Restore Originals (.medal_bak)", command=self._restore_baks)
        self.btn_restore_baks.pack(side="left", padx=(0, 8))
        self.btn_delete_baks = ttk.Button(bb, text="Delete Backups (Free Space)", style="Danger.TButton", command=self._delete_baks)
        self.btn_delete_baks.pack(side="left", padx=(0, 8))
        ttk.Button(bb, text="Clean Temp Files", command=self._clean_temps).pack(side="left")

        # Card 5: Echo Integration
        c5 = _make_card(inner, padding=12)
        c5.pack(fill="x", pady=(0, 4))
        f5 = c5.inner  # type: ignore[attr-defined]
        tk.Label(f5, text="Echo Integration", bg=SURFACE, fg=TEXT, font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(0, 4))
        tk.Label(f5, textvariable=self.echo_dir_display_var, bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(fill="x", pady=(0, 8))

        eb = tk.Frame(f5, bg=SURFACE)
        eb.pack(fill="x")
        ttk.Button(eb, text="Switch Echo Folder to Output", style="Primary.TButton", command=self._switch_echo_dir).pack(side="left", padx=(0, 8))
        self.btn_echo_restore = ttk.Button(eb, text="Restore Original Echo Folder", command=self._restore_echo_dir)
        self.btn_echo_restore.pack(side="left")

        return page

    def _build_log_page(self, parent: tk.Frame) -> tk.Frame:
        page = tk.Frame(parent, bg=BG, padx=12, pady=10)

        steps_row = tk.Frame(page, bg=BG)
        steps_row.pack(fill="x", pady=(0, 10))
        for i in range(4):
            steps_row.columnconfigure(i, weight=1, uniform="step")

        guide_steps = [
            ("1. Scan", "Sub-second MP4 box scan reads titles, tracks, bitrates & bookmarks (read-only)."),
            ("2. Test 1 Clip", "Verifies all 7 Echo handler tags & checks duration before converting everything."),
            ("3. Convert All", "Stream-copies video, audio & reusable silent AAC tracks for maximum speed."),
            ("4. Switch & Press U", "Click 'Switch Echo' at the top, open Echo's Editor & press U for tracks."),
        ]
        for idx, (title, desc) in enumerate(guide_steps):
            outer = _make_card(steps_row, padding=8)
            padx = (0, 4) if idx == 0 else ((4, 0) if idx == 3 else (4, 4))
            outer.grid(row=0, column=idx, sticky="nsew", padx=padx)
            sc = outer.inner  # type: ignore[attr-defined]
            tk.Label(sc, text=title, bg=SURFACE, fg=CYAN, font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x")
            tk.Label(sc, text=desc, bg=SURFACE, fg=MUTED, font=("Segoe UI", 8), wraplength=190, justify="left", anchor="w").pack(fill="x", pady=(2, 0))

        log_outer = _make_card(page, padding=10)
        log_outer.pack(fill="both", expand=True)
        lf = log_outer.inner  # type: ignore[attr-defined]

        log_hdr = tk.Frame(lf, bg=SURFACE)
        log_hdr.pack(fill="x", pady=(0, 6))
        tk.Label(log_hdr, text="Activity Log", bg=SURFACE, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(log_hdr, text="Clear Log", style="Small.TButton", command=self._clear_log).pack(side="right")
        ttk.Button(log_hdr, text="Copy Log", style="Small.TButton", command=self._copy_log).pack(side="right", padx=(0, 6))

        body = tk.Frame(lf, bg=SURFACE)
        body.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            body,
            height=10,
            bg=SURFACE_ALT,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Consolas", 8),
            wrap="word",
            padx=8,
            pady=6,
        )
        l_scroll = ttk.Scrollbar(body, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=l_scroll.set, state="disabled")
        self.log_text.pack(side="left", fill="both", expand=True)
        l_scroll.pack(side="right", fill="y")

        return page

    def _add_path_row(
        self,
        parent: tk.Frame,
        row: int,
        label: str,
        var: tk.StringVar,
        cmd,
        extra_btn: tuple[str, object] | None = None,
    ) -> None:
        ttk.Label(parent, text=label, style="Card.TLabel", width=21).grid(row=row, column=0, sticky="w", pady=3)
        ttk.Entry(parent, textvariable=var).grid(row=row, column=1, sticky="ew", padx=(4, 6), pady=3)
        ttk.Button(parent, text="Browse…", command=cmd).grid(row=row, column=2, pady=3)
        if extra_btn:
            ttk.Button(parent, text=extra_btn[0], command=extra_btn[1]).grid(row=row, column=3, padx=(6, 0), pady=3)  # type: ignore[arg-type]

    def _on_mode_change(self, replan: bool = True) -> None:
        state = "normal" if self.mode_var.get() == "inplace" else "disabled"
        self.chk_backup.configure(state=state)
        self.chk_backup_quick.configure(state=state)
        if replan:
            self._replan_live()

    def _on_replan_option_changed(self, preview: bool = False) -> None:
        if preview:
            self._update_title_preview()
        self._replan_live()

    def _mark_rescan_needed(self) -> None:
        if self._records:
            self.dirty_hint_var.set("Folder option changed — click Scan to refresh")

    def _replan_live(self) -> None:
        if self._busy or not self._records:
            return
        options = self._build_options(silent=True)
        if not options:
            return
        self.plans, self.summary = replan_records(self._records, options, self._db_stats)
        self.dirty_hint_var.set("")
        self._refresh_table()
        self._update_stat_cards()

    def _update_title_preview(self) -> None:
        base = "♠️Ace" if self.keep_emojis_var.get() else strip_emojis("♠️Ace")
        suffix = " 2026-12-24 01-12-42" if self.append_date_var.get() else ""
        self.title_preview_var.set(f"{base}{suffix}.mp4")

    def _auto_detect_paths(self) -> None:
        medal_dir = find_default_medal_dir()
        db = find_medal_db(medal_dir)
        self.medal_dir_var.set(str(medal_dir))
        self.medal_db_var.set(str(db) if db else "")
        self.output_dir_var.set(str(default_output_dir(medal_dir)))
        self._log(f"Auto-detected Medal folder: {medal_dir}")
        self._update_status_indicators()
        self._mark_rescan_needed()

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
        self._update_status_indicators()

    def _browse_medal_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.medal_dir_var.get() or str(Path.home()), title="Select Medal Clips Folder")
        if d:
            self.medal_dir_var.set(d)
            if not self.medal_db_var.get():
                found = find_medal_db(Path(d))
                if found:
                    self.medal_db_var.set(str(found))
            self._update_status_indicators()
            self._mark_rescan_needed()

    def _browse_medal_db(self) -> None:
        f = filedialog.askopenfilename(
            title="Select Medal SQLite Database",
            filetypes=[("SQLite database", "*.db"), ("All files", "*.*")],
        )
        if f:
            self.medal_db_var.set(f)
            self._update_status_indicators()
            self._mark_rescan_needed()

    def _browse_output_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.output_dir_var.get() or str(Path.home()), title="Select Echo Output Folder")
        if d:
            self.output_dir_var.set(d)
            self._update_status_indicators()
            self._replan_live()

    def _build_options(self, silent: bool = False) -> ConvertOptions | None:
        if not self.ffmpeg_path or not self.ffprobe_path:
            if not silent:
                messagebox.showerror(
                    "FFmpeg Not Found",
                    "Echo's ffmpeg.exe / ffprobe.exe was not found automatically.\n"
                    "Open 'Settings & Paths' or click 'Locate FFmpeg…' in the sidebar.",
                )
            return None
        medal_dir = Path(self.medal_dir_var.get().strip())
        if not medal_dir.is_dir():
            if not silent:
                messagebox.showerror("Medal Folder Missing", f"Directory does not exist:\n{medal_dir}")
                self._show_page("settings")
            return None
        db_str = self.medal_db_var.get().strip()
        medal_db = Path(db_str) if db_str else None
        if medal_db and not medal_db.is_file():
            if not silent:
                messagebox.showerror("Medal Database Missing", f"Database file does not exist:\n{medal_db}")
                self._show_page("settings")
            return None
        out_str = self.output_dir_var.get().strip()
        if not out_str:
            if not silent:
                messagebox.showerror("Output Folder Missing", "Please choose a valid Echo output folder.")
                self._show_page("settings")
            return None
        output_dir = Path(out_str)
        if _norm_path_str(str(output_dir)) == _norm_path_str(str(medal_dir)):
            if not silent:
                messagebox.showerror(
                    "Invalid Output Folder",
                    "Echo output folder cannot be the same as the Medal clips folder.\n"
                    "Please choose a separate folder (e.g. Echo_Clips).",
                )
                self._show_page("settings")
            return None
        return ConvertOptions(
            medal_dir=medal_dir,
            medal_db=medal_db,
            output_dir=output_dir,
            ffmpeg_path=self.ffmpeg_path,
            ffprobe_path=self.ffprobe_path,
            mode=self.mode_var.get(),
            keep_emojis=self.keep_emojis_var.get(),
            append_date=self.append_date_var.get(),
            write_marks=self.write_marks_var.get(),
            write_meta=self.write_meta_var.get(),
            copy_thumbnails=self.copy_thumbs_var.get(),
            include_unindexed=self.include_unindexed_var.get(),
            include_existing_echo=self.include_existing_echo_var.get(),
            keep_inplace_backup=self.keep_backup_var.get(),
            faststart=self.faststart_var.get(),
            max_workers=max(1, min(8, int(self.workers_var.get() or default_worker_count()))),
            echo_settings_path=self.echo_settings_path,
        )

    def _update_echo_banner(self) -> None:
        echo_cfg = read_echo_settings(self.echo_settings_path)
        cur_clips = str(echo_cfg.get("clips_dir") or "")
        out_str = self.output_dir_var.get().strip()
        out_name = Path(out_str).name if out_str else "Output"
        has_bak = settings_backup_path(self.echo_settings_path).is_file()

        connected = bool(cur_clips and out_str and _norm_path_str(cur_clips) == _norm_path_str(out_str))
        total = int(self.summary.get("total", 0)) if self.summary else 0
        pending = int(self.summary.get("pending", max(0, total - int(self.summary.get("synced", 0))))) if self.summary else 0

        if total > 0 and pending == 0 and connected:
            bg, border = SUCCESS_BG, SUCCESS_BORDER
            self.echo_banner_dot.configure(text="✓", fg=SUCCESS, bg=bg)
            self.echo_banner_var.set(f"All {total} clips migrated & synced  ·  Echo connected to {cur_clips}")
            self.echo_banner_lbl.configure(bg=bg, fg="#bbf7d0")
            self.btn_echo_banner.pack_forget()
            if has_bak:
                self.btn_echo_banner_restore.pack(side="right")
            else:
                self.btn_echo_banner_restore.pack_forget()
        elif total > 0 and pending == 0 and not connected:
            bg, border = "#102333", "#225073"
            self.echo_banner_dot.configure(text="✓", fg=CYAN, bg=bg)
            self.echo_banner_var.set(f"All {total} clips ready  ·  Switch Echo to {out_str}")
            self.echo_banner_lbl.configure(bg=bg, fg=TEXT)
            self.btn_echo_banner.configure(text=f"Switch Echo → {out_name}")
            if has_bak:
                self.btn_echo_banner_restore.pack(side="right", padx=(5, 0))
            else:
                self.btn_echo_banner_restore.pack_forget()
            self.btn_echo_banner.pack(side="right", padx=(6, 0))
        elif connected:
            bg, border = "#152036", "#2b416b"
            self.echo_banner_dot.configure(text="●", fg=WARNING if pending > 0 else SUCCESS, bg=bg)
            if pending > 0:
                self.echo_banner_var.set(f"{pending} new clip(s) pending  ·  Echo connected to {cur_clips}")
                self.echo_banner_lbl.configure(bg=bg, fg=TEXT)
            else:
                self.echo_banner_var.set(f"Echo connected to: {cur_clips}")
                self.echo_banner_lbl.configure(bg=bg, fg=SUCCESS)
            self.btn_echo_banner.pack_forget()
            if has_bak:
                self.btn_echo_banner_restore.pack(side="right")
            else:
                self.btn_echo_banner_restore.pack_forget()
        else:
            bg, border = "#152036", "#2b416b"
            cur_display = cur_clips if cur_clips else "Not configured"
            self.echo_banner_dot.configure(text="●", fg=WARNING, bg=bg)
            if pending > 0:
                self.echo_banner_var.set(f"{pending} clip(s) ready to migrate  ·  Echo reads: {cur_display}")
            else:
                self.echo_banner_var.set(f"Echo currently reads: {cur_display}")
            self.echo_banner_lbl.configure(bg=bg, fg=TEXT)
            self.btn_echo_banner.configure(text=f"Switch Echo → {out_name}")
            if has_bak:
                self.btn_echo_banner_restore.pack(side="right", padx=(5, 0))
            else:
                self.btn_echo_banner_restore.pack_forget()
            self.btn_echo_banner.pack(side="right", padx=(6, 0))

        self.echo_banner_outer.configure(bg=border)
        self.echo_banner_inner.configure(bg=bg)

    def _refresh_backup_status(self) -> None:
        medal_dir = Path(self.medal_dir_var.get().strip())
        if not medal_dir.is_dir():
            self.backup_info_var.set("No Medal folder selected.")
            self.dot_bak.configure(fg=MUTED)
            self.lbl_bak.configure(text="—", fg=MUTED)
            self.btn_restore_baks.configure(state="disabled")
            self.btn_delete_baks.configure(state="disabled")
            return
        baks = list_inplace_backups(medal_dir)
        if not baks:
            self.backup_info_var.set("No .medal_bak backup files found (0 B).")
            self.dot_bak.configure(fg=SUCCESS)
            self.lbl_bak.configure(text="None", fg=SUCCESS)
            self.btn_restore_baks.configure(state="disabled")
            self.btn_delete_baks.configure(state="disabled")
        else:
            total_sz = sum(p.stat().st_size for p in baks if p.is_file())
            self.backup_info_var.set(f"{len(baks)} .medal_bak backup file(s) using {format_bytes(total_sz)} in Medal folder.")
            self.dot_bak.configure(fg=WARNING)
            self.lbl_bak.configure(text=format_bytes(total_sz), fg=WARNING)
            st = "disabled" if self._busy else "normal"
            self.btn_restore_baks.configure(state=st)
            self.btn_delete_baks.configure(state=st)

    def _update_status_indicators(self) -> None:
        db_p = Path(self.medal_db_var.get()) if self.medal_db_var.get().strip() else None
        if db_p and db_p.is_file():
            self.dot_db.configure(fg=SUCCESS)
            self.lbl_db.configure(text="Ready", fg=SUCCESS)
        else:
            self.dot_db.configure(fg=WARNING)
            self.lbl_db.configure(text="Fallback", fg=WARNING)

        if self.ffmpeg_path and self.ffprobe_path:
            self.dot_ff.configure(fg=SUCCESS)
            self.lbl_ff.configure(text="Ready", fg=SUCCESS)
            self.ff_path_var.set(str(self.ffmpeg_path))
            self.btn_locate_ff_side.pack_forget()
        else:
            self.dot_ff.configure(fg=DANGER)
            self.lbl_ff.configure(text="Missing", fg=DANGER)
            self.ff_path_var.set("Not found")
            self.btn_locate_ff_side.pack(fill="x", pady=(2, 4))

        echo_cfg = read_echo_settings(self.echo_settings_path)
        cur_clips = str(echo_cfg.get("clips_dir") or "")
        if cur_clips:
            self.dot_echo.configure(fg=SUCCESS)
            self.lbl_echo.configure(text="Ready", fg=SUCCESS)
            self.echo_dir_display_var.set(f"Current Echo clips folder: {cur_clips}")
        else:
            self.dot_echo.configure(fg=MUTED)
            self.lbl_echo.configure(text="Not set", fg=MUTED)
            self.echo_dir_display_var.set(f"Echo settings file: {self.echo_settings_path}")

        has_bak = settings_backup_path(self.echo_settings_path).is_file()
        self.btn_echo_restore.configure(state="normal" if (has_bak and not self._busy) else "disabled")
        self._update_echo_banner()
        self._refresh_backup_status()

    def _draw_sync_meter(self) -> None:
        w = max(1, self.sync_canvas.winfo_width())
        h = max(1, self.sync_canvas.winfo_height())
        self.sync_canvas.delete("all")
        self.sync_canvas.create_rectangle(0, 0, w, h, fill=SURFACE_ALT, outline="")
        if not self.summary:
            return
        total = int(self.summary.get("total", 0))
        synced = int(self.summary.get("synced", 0))
        if total <= 0:
            return
        ratio = min(1.0, max(0.0, synced / total))
        col = SUCCESS if synced >= total else ACCENT
        bar_w = max(3 if synced > 0 else 0, int(w * ratio))
        if bar_w > 0:
            self.sync_canvas.create_rectangle(0, 0, bar_w, h, fill=col, outline="")

    def _draw_disk_meter(self) -> None:
        w = max(1, self.disk_canvas.winfo_width())
        h = max(1, self.disk_canvas.winfo_height())
        self.disk_canvas.delete("all")
        self.disk_canvas.create_rectangle(0, 0, w, h, fill=SURFACE_ALT, outline="")

        if not self.summary:
            return
        s = self.summary
        total = int(s.get("total", 0))
        pending = int(s.get("pending", max(0, total - int(s.get("synced", 0)))))
        free = int(s.get("free_bytes", 0))

        if pending == 0:
            used_extra = int(s.get("actual_extra_bytes", 0))
            lib_bytes = int(s.get("library_bytes", 0))
            if used_extra == 0:
                self.stat_space_val.configure(text="0 B extra", fg=SUCCESS)
                self.stat_space_accent.configure(bg=SUCCESS)
                if total > 0:
                    self.disk_canvas.create_rectangle(0, 0, w, h, fill=SUCCESS, outline="")
            else:
                ratio = min(1.0, used_extra / max(1, free)) if free > 0 else 0.0
                col = WARNING if used_extra <= free or free <= 0 else DANGER
                self.stat_space_val.configure(text=f"{format_bytes(used_extra)} copies", fg=col)
                self.stat_space_accent.configure(bg=col)
                bar_w = max(3, int(w * ratio))
                self.disk_canvas.create_rectangle(0, 0, bar_w, h, fill=col, outline="")
            free_txt = format_bytes(free) if free > 0 else "unknown"
            self.stat_space_sub.configure(text=f"{format_bytes(lib_bytes)} library · {free_txt} free")
            return

        extra = int(s.get("estimated_extra_bytes", 0))
        if free <= 0:
            self.stat_space_val.configure(text=f"+{format_bytes(extra)}" if extra > 0 else "0 B", fg=MUTED)
            self.stat_space_sub.configure(text="Free: unknown")
            self.stat_space_accent.configure(bg=CYAN)
            return

        ratio = min(1.0, extra / max(1, free))
        col = DANGER if extra > free else (WARNING if ratio > 0.75 else SUCCESS)
        self.stat_space_val.configure(text=f"+{format_bytes(extra)}" if extra > 0 else "0 B", fg=col)
        self.stat_space_sub.configure(text=f"Free: {format_bytes(free)} ({ratio * 100:.0f}%)")
        self.stat_space_accent.configure(bg=col)
        bar_w = max(3 if extra > 0 else 0, int(w * ratio))
        if bar_w > 0:
            self.disk_canvas.create_rectangle(0, 0, bar_w, h, fill=col, outline="")

    def _update_stat_cards(self) -> None:
        if not self.summary:
            return
        s = self.summary
        total = int(s.get("total", 0))
        synced = int(s.get("synced", 0))
        pending = int(s.get("pending", max(0, total - synced)))
        games_n = len(s.get("games") or [])
        marks_n = int(s.get("with_bookmarks", 0))
        echo_n = int(s.get("echo_existing", 0))
        remux_n = int(s.get("remux", 0))
        e7_synced = int(s.get("echo_7track_synced", 0))
        e7_total = int(s.get("echo_7track_total", remux_n))
        hl_total = int(s.get("hardlink_total", s.get("hardlink", 0)))
        saved_bytes = int(s.get("saved_bytes", 0))
        planned_saved = int(s.get("planned_saved_bytes", 0))
        copy_n = int(s.get("copy", 0))

        # Card 1: MIGRATION
        self.stat_total_val.configure(text=f"{synced} / {total}", fg=SUCCESS if (total > 0 and pending == 0) else TEXT)
        self.stat_total_accent.configure(bg=SUCCESS if (total > 0 and pending == 0) else ACCENT)
        if total > 0 and pending == 0:
            self.stat_total_sub.configure(text=f"✓ All synced · {games_n} games · {marks_n} marks", fg=SUCCESS)
        elif echo_n > 0:
            medal_n = max(0, total - echo_n)
            self.stat_total_sub.configure(text=f"{pending} pending · {medal_n} Medal + {echo_n} Echo", fg=MUTED)
        else:
            self.stat_total_sub.configure(text=f"{pending} pending · {games_n} games", fg=MUTED)
        self._draw_sync_meter()

        # Card 2: 7-TRACK AUDIO
        if remux_n > 0:
            self.stat_remux_val.configure(text=f"{remux_n} to remux", fg=WARNING)
            self.stat_remux_sub.configure(text=f"{e7_synced} already 7-track", fg=MUTED)
            if self.stat_remux_accent is not None:
                self.stat_remux_accent.configure(bg=WARNING)
        else:
            native_other = max(0, total - e7_total)
            self.stat_remux_val.configure(text=f"{e7_total} ready", fg=CYAN)
            self.stat_remux_sub.configure(text=f"0 pending · {native_other} native 1/3-track", fg=MUTED)
            if self.stat_remux_accent is not None:
                self.stat_remux_accent.configure(bg=CYAN)

        # Card 3: HARDLINKS
        self.stat_link_val.configure(text=str(hl_total), fg=SUCCESS if hl_total > 0 else MUTED)
        if saved_bytes > 0:
            self.stat_link_sub.configure(text=f"{format_bytes(saved_bytes)} shared (0 B dupes)", fg=MUTED)
        elif planned_saved > 0:
            self.stat_link_sub.configure(text=f"{format_bytes(planned_saved)} saved via links", fg=MUTED)
        elif copy_n > 0:
            self.stat_link_sub.configure(text=f"{copy_n} cross-drive copy", fg=MUTED)
        else:
            self.stat_link_sub.configure(text="0 GB extra space", fg=MUTED)

        # Card 4: EXTRA SPACE
        self._draw_disk_meter()

        # Sidebar Library Status Line
        if total > 0 and pending == 0:
            self.dot_sync.configure(fg=SUCCESS)
            self.lbl_sync.configure(text="All Synced", fg=SUCCESS)
            self.btn_convert.configure(text="✓ All Synced", style="Success.TButton")
            self.progress.configure(style="Success.Horizontal.TProgressbar", maximum=1, value=1)
            self.footer_right_var.set(f"✓ {total} / {total} synced")
        else:
            self.dot_sync.configure(fg=WARNING if pending > 0 else MUTED)
            self.lbl_sync.configure(text=f"{pending} pending" if total > 0 else "—", fg=WARNING if pending > 0 else MUTED)
            self.btn_convert.configure(text=f"Convert All ({pending})" if pending > 0 else "Convert All", style="Primary.TButton")
            if not self._busy:
                self.progress.configure(style="Accent.Horizontal.TProgressbar", value=0)
            self.footer_right_var.set(f"{synced}/{total} synced · {pending} pending")

        self._update_echo_banner()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_scan.configure(state=state)
        self.btn_test.configure(state=state)
        self.btn_convert.configure(state=state)
        self.btn_echo_banner.configure(state=state)
        self.btn_echo_banner_restore.configure(state=state)
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        has_bak = settings_backup_path(self.echo_settings_path).is_file()
        self.btn_echo_restore.configure(state="normal" if (has_bak and not busy) else "disabled")
        self._refresh_backup_status()

    def _log(self, msg: str) -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _copy_log(self) -> None:
        txt = self.log_text.get("1.0", "end").strip()
        if txt:
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self.status_text_var.set("Log copied to clipboard.")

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
                    self.plans, self.summary, scan_s = item[1], item[2], item[3]
                    self._records = [p.clip for p in self.plans]
                    self._db_stats = {
                        k: self.summary.get(k, 0)
                        for k in ("db_rows", "db_existing", "db_missing", "unindexed", "db_errors", "echo_existing")
                    }
                    self.dirty_hint_var.set("")
                    self._refresh_table()
                    self._update_status_indicators()
                    self._update_stat_cards()
                    self._set_busy(False)
                    self._log(
                        f"Scan complete in {scan_s:.2f}s: {self.summary['total']} clips "
                        f"({self.summary['remux']} remux, {self.summary['hardlink']} hardlink, "
                        f"{self.summary['synced']} synced, {self.summary['with_bookmarks']} with bookmarks)."
                    )
                    self.status_text_var.set(
                        f"Scan complete ({scan_s:.2f}s) — all {self.summary['total']} clips synced & ready."
                        if self.summary.get("pending", 0) == 0 and self.summary.get("total", 0) > 0
                        else f"Scan complete ({scan_s:.2f}s) — preview ready."
                    )
                elif kind == "convert_done":
                    results, is_test, test_info, elapsed_s = item[1], item[2], item[3], item[4]
                    self._set_busy(False)
                    ok = sum(1 for r in results if r.status == "ok")
                    skip = sum(1 for r in results if r.status == "skipped")
                    err = sum(1 for r in results if r.status == "error")
                    self.status_text_var.set(f"Done in {elapsed_s:.1f}s: {ok} succeeded, {skip} skipped, {err} failed.")
                    self._log(f"Finished in {elapsed_s:.1f}s: {ok} succeeded, {skip} skipped, {err} failed.")
                    if is_test and test_info:
                        messagebox.showinfo("1-Clip Test Result", test_info)
                    elif not is_test:
                        bak_note = ""
                        if self.mode_var.get() == "inplace" and self.keep_backup_var.get() and ok > 0:
                            bak_note = (
                                "\n\nBackups (.medal_bak) were kept for safety. Once you verify your clips in Echo, "
                                "you can delete them anytime under Settings & Paths → Backup & Temp File Manager "
                                "to reclaim disk space."
                            )
                        messagebox.showinfo(
                            "Migration Complete",
                            f"Completed in {elapsed_s:.1f}s\nSucceeded: {ok}\nSkipped: {skip}\nFailed: {err}\n\n"
                            "Next step: click 'Switch Echo' at the top, then press U ('Separate audio') in Echo's Editor."
                            f"{bak_note}",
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
        self.status_text_var.set("Starting fast MP4 scan...")
        self._log(f"Scanning {options.medal_dir} (mode: {options.mode})...")

        def worker() -> None:
            import time

            t0 = time.perf_counter()
            try:
                plans, summary = scan_and_plan(
                    options,
                    progress_cb=lambda d, t, m: self._ui_queue.put(("progress", d, t, m)),
                    cancel_event=self._cancel_event,
                    do_probe=True,
                )
                self._ui_queue.put(("scan_done", plans, summary, time.perf_counter() - t0))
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
            elif flt == "Existing Echo clips" and p.clip.source_kind != "echo":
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
            elif p.clip.source_kind == "echo":
                tag = f"echo_{parity}"
            elif p.action in ("remux_copy", "remux_inplace_hardlink"):
                tag = f"remux_{parity}"
            else:
                tag = f"hardlink_{parity}"

            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    _action_label(p),
                    p.target_folder,
                    p.target_stem,
                    p.track_summary,
                    len(p.clip.bookmarks) or "",
                    format_bytes(p.clip.size_bytes),
                ),
                tags=(tag,),
            )

        if self.summary:
            self.summary_lbl.configure(text=f"Showing {len(items)} / {self.summary['total']}")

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
        if not self._details_open:
            self._toggle_details()
        c = plan.clip
        self.drawer_hint.configure(text=f"{c.source_path.name}  ·  {_fmt_duration(c.duration)}  ·  {format_bytes(c.size_bytes)}")

        lines = [f"Original: {c.source_path}", f"Target:   {plan.target_path}"]
        if c.source_kind == "echo":
            lines.append("Source:   Existing Echo clip (preserved natively with sidecars)")
        if c.collections or c.tags:
            lines.append(f"Tags:     {', '.join([*c.collections, *c.tags])}")
        if c.note:
            lines.append(f"Note:     {c.note}")
        if plan.warnings:
            lines.append(f"WARNING:  {'; '.join(plan.warnings)}")
        if plan.slots:
            mapped = ", ".join(f"{sl.slot}:{sl.label}" for sl in plan.slots if not sl.is_silence)
            lines.append(f"Tracks:   {mapped}")
        else:
            lines.append(f"Tracks:   {plan.track_summary}")
        if c.bookmarks:
            bm_str = ", ".join(f"{_fmt_duration(b.time)} {b.name}" for b in c.bookmarks[:10])
            more = f" (+{len(c.bookmarks) - 10})" if len(c.bookmarks) > 10 else ""
            lines.append(f"Marks:    {bm_str}{more}")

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
                "There may not be enough free space.\n"
                "Tip: Use Space-Saver (In-Place) without backups for ~0 GB extra space.\n\nStart anyway?",
            )
        return True

    def start_test_one(self) -> None:
        if self._busy:
            return
        options = self._build_options()
        if not options:
            return
        if not self.plans:
            messagebox.showinfo("No Scan Yet", "Please click 'Scan' first.")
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
        self._log(f"Running 1-clip test: {chosen.target_rel} ({_action_label(chosen)})")

        def worker() -> None:
            import time

            t0 = time.perf_counter()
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
                self._ui_queue.put(("convert_done", results, True, info_txt, time.perf_counter() - t0))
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
            messagebox.showinfo("No Scan Yet", "Please click 'Scan' first.")
            return

        pending = [p for p in self.plans if p.action != "skip_synced"]
        if not pending:
            messagebox.showinfo(
                "All Synced",
                f"All {len(self.plans)} clips are already converted and synced in Echo!",
            )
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
            f"Mode: {'Space-Saver (~0 GB extra)' if options.mode == 'inplace' else 'Safe / Read-Only'}\n"
            f"Workers: {options.max_workers}  |  Backups: {'On (.medal_bak)' if (options.mode == 'inplace' and options.keep_inplace_backup) else 'Off'}\n"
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
        self._log(f"Starting fast migration of {len(pending)} clips ({options.max_workers} workers, mode={options.mode})...")

        def worker() -> None:
            import time

            t0 = time.perf_counter()
            try:
                results = execute_plans(
                    pending,
                    options,
                    progress_cb=lambda d, t, m: self._ui_queue.put(("progress", d, t, m)),
                    log_cb=lambda m: self._ui_queue.put(("log", m)),
                    cancel_event=self._cancel_event,
                )
                self._ui_queue.put(("convert_done", results, False, None, time.perf_counter() - t0))
            except Exception as exc:  # noqa: BLE001
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def cancel_work(self) -> None:
        if self._busy:
            self._cancel_event.set()
            self.status_text_var.set("Cancelling active jobs...")

    def _restore_baks(self) -> None:
        medal_dir = Path(self.medal_dir_var.get().strip())
        baks = list_inplace_backups(medal_dir)
        if not baks:
            return
        if not messagebox.askyesno(
            "Restore Original MP4s?",
            f"Restore all {len(baks)} .medal_bak backup file(s) back to their original Medal filenames?\n"
            "(This replaces the remuxed MP4 files in Medal's folder.)",
        ):
            return
        restored, errs = restore_inplace_backups(medal_dir)
        self._log(f"Restored {restored} backup(s), {errs} error(s).")
        self._update_status_indicators()
        messagebox.showinfo("Restore Complete", f"Restored: {restored}\nErrors: {errs}")
        if restored > 0:
            self.start_scan()

    def _delete_baks(self) -> None:
        medal_dir = Path(self.medal_dir_var.get().strip())
        baks = list_inplace_backups(medal_dir)
        if not baks:
            return
        total_sz = sum(p.stat().st_size for p in baks if p.is_file())
        if not messagebox.askyesno(
            "Delete Backup Files?",
            f"Permanently delete {len(baks)} .medal_bak backup file(s) to free {format_bytes(total_sz)}?\n\n"
            "Your converted clips in Medal and Echo will remain intact.",
        ):
            return
        deleted, freed = delete_inplace_backups(medal_dir)
        self._log(f"Deleted {deleted} backup(s), freed {format_bytes(freed)}.")
        self._update_status_indicators()
        messagebox.showinfo("Backups Deleted", f"Deleted: {deleted} file(s)\nFreed: {format_bytes(freed)}")

    def _clean_temps(self) -> None:
        medal_dir = Path(self.medal_dir_var.get().strip())
        out_dir = Path(self.output_dir_var.get().strip())
        removed = cleanup_orphan_temps(medal_dir, out_dir)
        self._log(f"Cleaned {removed} temporary .echo_tmp file(s).")
        messagebox.showinfo("Temp Files Cleaned", f"Removed {removed} leftover temporary file(s).")

    def _open_output_dir(self) -> None:
        out_str = self.output_dir_var.get().strip()
        if out_str:
            _open_folder(Path(out_str))

    def _switch_echo_dir(self) -> None:
        out_dir = Path(self.output_dir_var.get().strip())
        if not out_dir.is_dir():
            messagebox.showwarning("Output Folder Missing", f"Convert at least one clip or create this folder first:\n{out_dir}")
            return
        if running_target_processes(("EchoClip.exe", "Echo.exe")):
            if not messagebox.askyesno(
                "Echo Is Running",
                "EchoClip.exe is currently running and may overwrite settings.json on exit.\n"
                "Please close Echo completely (including the system tray icon) first.\n\nSwitch folder anyway?",
            ):
                return

        # Warn if Echo currently points to a separate folder containing unported video clips
        echo_cfg = read_echo_settings(self.echo_settings_path)
        cur_clips = str(echo_cfg.get("clips_dir") or "").strip()
        medal_str = self.medal_dir_var.get().strip()
        unported_msg = ""
        if (
            cur_clips
            and _norm_path_str(cur_clips) != _norm_path_str(str(out_dir))
            and _norm_path_str(cur_clips) != _norm_path_str(medal_str)
        ):
            cur_dir = Path(cur_clips)
            if cur_dir.is_dir():
                sync_state = load_sync_state(out_dir)
                synced_srcs = {
                    _norm_path_str(str(v.get("source_path") or ""))
                    for v in sync_state.values()
                    if isinstance(v, dict)
                }
                unported = 0
                for root, dirs, files in os.walk(cur_dir):
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    for fname in files:
                        fp = Path(root) / fname
                        if fp.suffix.lower() not in (".mp4", ".mkv", ".mov", ".webm"):
                            continue
                        if _norm_path_str(str(fp)) not in synced_srcs:
                            unported += 1
                if unported > 0:
                    unported_msg = (
                        f"\n\nWARNING: {unported} clip(s) in Echo's current folder have not been ported to "
                        f"{out_dir.name} yet. Click 'Scan' + 'Convert All' first if you want to keep seeing them in Echo."
                    )

        if not messagebox.askyesno(
            "Switch Echo Clips Folder",
            f"Update Echo's 'clips_dir' in settings.json to:\n\n{out_dir}\n\n"
            f"A one-time backup will be created automatically so you can restore anytime.{unported_msg}",
        ):
            return
        try:
            bak = update_echo_clips_dir(self.echo_settings_path, out_dir)
            self._log(f"Switched Echo clips_dir to {out_dir} (backup: {bak.name})")
            self._update_status_indicators()
            messagebox.showinfo("Echo Updated", f"Echo now points to:\n{out_dir}\n\nBackup saved at:\n{bak}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Failed to Switch Echo Folder", str(exc))

    def _restore_echo_dir(self) -> None:
        try:
            orig = restore_echo_clips_dir(self.echo_settings_path)
            if orig:
                self._log(f"Restored Echo clips_dir to {orig}")
                self._update_status_indicators()
                messagebox.showinfo("Echo Restored", f"Echo now points back to:\n{orig}")
            else:
                messagebox.showinfo("No Backup Found", "No settings backup was found to restore.")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Failed to Restore Echo Folder", str(exc))


def _set_windows_app_id() -> None:
    """Assign an explicit AppUserModelID so the EXE gets its own taskbar icon."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Zeyrox77.MedalToEcho")
    except Exception:  # noqa: BLE001
        pass


def launch_gui(auto_scan: bool = True) -> None:
    _set_windows_app_id()
    _enable_dpi_awareness()
    root = tk.Tk()
    MedalConverterApp(root, auto_scan=auto_scan)
    root.mainloop()
