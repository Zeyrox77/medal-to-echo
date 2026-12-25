from __future__ import annotations

import tkinter as tk
import unittest

from medal_converter.gui import MedalConverterApp


class TestGuiLayout(unittest.TestCase):
    def _assert_buttons_visible_inside_window(self, root: tk.Tk, app: MedalConverterApp, label: str) -> None:
        root.update()
        win_w = root.winfo_width()
        win_h = root.winfo_height()
        rx = root.winfo_rootx()
        ry = root.winfo_rooty()

        for name in ("btn_scan", "btn_test", "btn_convert", "btn_cancel", "btn_echo_switch", "btn_open_out"):
            btn = getattr(app, name)
            self.assertTrue(btn.winfo_ismapped(), f"{label}: {name} is not mapped/visible")
            bx = btn.winfo_rootx() - rx
            by = btn.winfo_rooty() - ry
            bw = btn.winfo_width()
            bh = btn.winfo_height()
            self.assertGreater(bw, 20, f"{label}: {name} width too small ({bw})")
            self.assertGreater(bh, 15, f"{label}: {name} height too small ({bh})")
            self.assertGreaterEqual(bx, 0, f"{label}: {name} clipped left (x={bx})")
            self.assertGreaterEqual(by, 0, f"{label}: {name} clipped top (y={by})")
            self.assertLessEqual(bx + bw, win_w, f"{label}: {name} clipped right ({bx + bw} > {win_w})")
            self.assertLessEqual(by + bh, win_h, f"{label}: {name} clipped bottom ({by + bh} > {win_h})")

    def test_footer_buttons_visible_default_and_minimum_size(self) -> None:
        root = tk.Tk()
        try:
            # Keep window offscreen so tests don't flash, yet still mapped for real geometry calculation
            root.attributes("-alpha", 0.0)
            app = MedalConverterApp(root, auto_scan=False)
            root.update()

            self._assert_buttons_visible_inside_window(root, app, "default-size")

            # Test minimum unmaximized size (840x540) across ALL 3 navigation pages
            root.geometry("840x540+0+0")
            for page in ("clips", "settings", "log", "clips"):
                app._show_page(page)
                self._assert_buttons_visible_inside_window(root, app, f"840x540-{page}")

            # Verify live filename preview updates immediately when toggling emoji / date options
            app.keep_emojis_var.set(True)
            app.append_date_var.set(True)
            self.assertIn("♠️Ace", app.title_preview_var.get())
            self.assertIn("2026-12-24", app.title_preview_var.get())

            app.keep_emojis_var.set(False)
            self.assertNotIn("♠️", app.title_preview_var.get())
            self.assertTrue(app.title_preview_var.get().startswith("Ace "))

            app.append_date_var.set(False)
            self.assertEqual(app.title_preview_var.get(), "Ace.mp4")

            # Verify collapsible details drawer toggles cleanly without hiding footer buttons
            app._toggle_details()
            self._assert_buttons_visible_inside_window(root, app, "840x540-drawer-collapsed")
            app._toggle_details()
            self._assert_buttons_visible_inside_window(root, app, "840x540-drawer-open")
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
