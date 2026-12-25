from __future__ import annotations

import sys

CLI_FLAGS = {"--cli", "--scan", "--convert", "--test-one", "--help", "-h"}


def main() -> int:
    if any(arg in CLI_FLAGS for arg in sys.argv[1:]):
        from medal_converter.cli import run_cli

        return run_cli(sys.argv[1:])

    from medal_converter.gui import launch_gui

    launch_gui(auto_scan=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
