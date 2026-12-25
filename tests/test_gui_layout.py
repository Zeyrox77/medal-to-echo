from __future__ import annotations

import tkinter as tk
import unittest

from medal_converter.gui import MedalConverterApp


class TestGuiLayout(unittest.TestCase):
    def _assert_inside_window(self, root: tk.Tk, widget: tk.Misc, name: str, label: str) -> None:
        win_w = root.winfo_width()
        win_h = root.winfo_height()
        rx = root.winfo_rootx()
        ry = root.winfo_rooty()

        self.assertTrue(widget.winfo_ismapped(), f"{label}: {name} is not mapped/visible")
        bx = widget.winfo_rootx() - rx
        by = widget.winfo_rooty() - ry
        bw = widget.winfo_width()
        bh = widget.winfo_height()
        self.assertGreater(bw, 20, f"{label}: {name} width too small ({bw})")
        self.assertGreater(bh, 15, f"{label}: {name} height too small ({bh})")
        self.assertGreaterEqual(bx, 0, f"{label}: {name} clipped left (x={bx})")
        self.assertGreaterEqual(by, 0, f"{label}: {name} clipped top (y={by})")
        self.assertLessEqual(bx + bw, win_w, f"{label}: {name} clipped right ({bx + bw} > {win_w})")
        self.assertLessEqual(by + bh, win_h, f"{label}: {name} clipped bottom ({by + bh} > {win_h})")

    def _assert_footer_buttons_visible(self, root: tk.Tk, app: MedalConverterApp, label: str) -> None:
        root.update()
        for name in ("btn_scan", "btn_test", "btn_convert", "btn_cancel", "btn_open_out"):
            self._assert_inside_window(root, getattr(app, name), name, label)

    def test_defaults_banner_and_footer_visibility(self) -> None:
        root = tk.Tk()
        try:
            root.attributes("-alpha", 0.0)
            app = MedalConverterApp(root, auto_scan=False)
            root.update()

            # Verify optimal 0-GB fast defaults
            self.assertEqual(app.mode_var.get(), "inplace")
            self.assertFalse(app.keep_backup_var.get())
            self.assertTrue(app.copy_thumbs_var.get())
            self.assertFalse(app.faststart_var.get())

            self._assert_footer_buttons_visible(root, app, "default-size")
            if app.btn_echo_banner.winfo_ismapped():
                self._assert_inside_window(root, app.btn_echo_banner, "btn_echo_banner", "default-size")

            # Test minimum unmaximized size (840x540) across ALL 3 navigation pages
            root.geometry("840x540+0+0")
            for page in ("clips", "settings", "log", "clips"):
                app._show_page(page)
                self._assert_footer_buttons_visible(root, app, f"840x540-{page}")
                if page == "clips" and app.btn_echo_banner.winfo_ismapped():
                    self._assert_inside_window(root, app.btn_echo_banner, "btn_echo_banner", "840x540-clips")

            # Verify live filename preview updates immediately
            app.keep_emojis_var.set(True)
            app.append_date_var.set(True)
            self.assertIn("♠️Ace", app.title_preview_var.get())
            self.assertIn("2026-12-24", app.title_preview_var.get())

            app.keep_emojis_var.set(False)
            self.assertNotIn("♠️", app.title_preview_var.get())
            self.assertTrue(app.title_preview_var.get().startswith("Ace "))

            app.append_date_var.set(False)
            self.assertEqual(app.title_preview_var.get(), "Ace.mp4")

            # Verify collapsible details drawer keeps footer buttons visible
            app._toggle_details()
            self._assert_footer_buttons_visible(root, app, "840x540-drawer-collapsed")
            app._toggle_details()
            self._assert_footer_buttons_visible(root, app, "840x540-drawer-open")
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
