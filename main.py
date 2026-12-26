from __future__ import annotations

import ctypes
import os
import sys

CLI_FLAGS = {
    "--cli",
    "--scan",
    "--convert",
    "--test-one",
    "--restore-backups",
    "--clean-backups",
    "--help",
    "-h",
}


def _prepare_cli_streams() -> None:
    """Ensure stdout/stderr exist and use UTF-8 when running as a frozen windowed EXE."""
    if os.name == "nt" and getattr(sys, "frozen", False) and (sys.stdout is None or sys.stderr is None):
        attached = False
        try:
            attached = bool(ctypes.windll.kernel32.AttachConsole(-1))
        except Exception:  # noqa: BLE001
            attached = False
        target = "CONOUT$" if attached else os.devnull
        if sys.stdout is None:
            sys.stdout = open(target, "w", encoding="utf-8", errors="replace")  # noqa: SIM115
        if sys.stderr is None:
            sys.stderr = open(target, "w", encoding="utf-8", errors="replace")  # noqa: SIM115

    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def main() -> int:
    if any(arg in CLI_FLAGS for arg in sys.argv[1:]):
        _prepare_cli_streams()
        from medal_converter.cli import run_cli

        return run_cli(sys.argv[1:])

    from medal_converter.gui import launch_gui

    launch_gui(auto_scan=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
