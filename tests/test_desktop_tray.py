"""Tests for desktop system tray summary, close-to-tray behavior, and OS autostart."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from backend import DashboardDB
import desktop
import desktop_tray


class _FakeWinRegKey:
    def __init__(self, store: dict[str, str]):
        self._store = store

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeWinReg:
    HKEY_CURRENT_USER = object()
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.store: dict[str, str] = {}

    def OpenKey(self, _root, _subkey, _res, _access):
        return _FakeWinRegKey(self.store)

    def CreateKeyEx(self, _root, _subkey, _res, _access):
        return _FakeWinRegKey(self.store)

    def QueryValueEx(self, _key, name):
        if name not in self.store:
            raise FileNotFoundError(name)
        return self.store[name], self.REG_SZ

    def SetValueEx(self, _key, name, _res, _kind, value):
        self.store[name] = value

    def DeleteValue(self, _key, name):
        if name not in self.store:
            raise FileNotFoundError(name)
        del self.store[name]


class _FakeTrayBackend:
    def __init__(self):
        self._active = False
        self.updates: list[dict[str, str]] = []
        self.front_calls = 0

    def start(self, summary):
        self._active = True
        self.updates.append(summary)
        return True

    def update(self, summary):
        self.updates.append(summary)

    def bring_to_front(self):
        self.front_calls += 1

    def stop(self):
        self._active = False


class _FakeWindow:
    def __init__(self):
        self.hidden = False
        self.shown_count = 0
        self.restored_count = 0
        self.destroyed = False

    def hide(self):
        self.hidden = True

    def show(self):
        self.hidden = False
        self.shown_count += 1

    def restore(self):
        self.restored_count += 1

    def destroy(self):
        self.destroyed = True


class TraySummaryTests(unittest.TestCase):
    def test_summary_formatting_and_windows_tooltip_length_cap(self):
        info = desktop_tray.build_tray_summary_from_data(
            {
                "total_tokens": 1_245_678,
                "cost_after_discount_usd": 1.423,
                "cost_before_discount_usd": 2.846,
                "cache_hit_rate": 0.8642,
            },
            cost_mode="after",
        )
        self.assertLessEqual(len(info["tooltip"]), desktop_tray.WIN_NOTIFY_TOOLTIP_MAX)
        self.assertIn("1.25M", info["tooltip"])
        self.assertIn("$1.42", info["tooltip"])
        self.assertIn("86.4%", info["tooltip"])
        self.assertEqual(info["tokens_line"], "今日 Token：1,245,678")
        self.assertEqual(info["cost_line"], "今日预估费用：$1.42")
        self.assertEqual(info["cache_line"], "今日缓存命中率：86.4%")

        before = desktop_tray.build_tray_summary_from_data(
            {
                "total_tokens": 999_999_999_999,
                "cost_after_discount_usd": 1.42,
                "cost_before_discount_usd": 2.85,
                "cache_hit_rate": None,
            },
            cost_mode="before",
        )
        self.assertLessEqual(len(before["tooltip"]), desktop_tray.WIN_NOTIFY_TOOLTIP_MAX)
        self.assertEqual(before["cost_line"], "今日预估费用：$2.85")
        self.assertEqual(before["cache_line"], "今日缓存命中率：—")

    def test_build_tray_summary_reads_only_today_from_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sessions = root / "sessions"
            sessions.mkdir()
            today_iso = dt.datetime.now(dt.timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0).isoformat()
            old_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)).isoformat()
            rows = [
                {"timestamp": old_iso, "type": "session_meta",
                 "payload": {"id": "old-th", "cwd": "demo", "model_provider": "openai"}},
                {"timestamp": old_iso, "type": "turn_context",
                 "payload": {"turn_id": "t-old", "model": "gpt-6-luna"}},
                {"timestamp": old_iso, "type": "token_usage_record",
                 "payload": {"thread_id": "old-th", "turn_id": "t-old", "response_id": "r-old",
                             "usage": {"input_tokens": 500_000, "cached_input_tokens": 0, "output_tokens": 50_000, "total_tokens": 550_000}}},
                {"timestamp": today_iso, "type": "session_meta",
                 "payload": {"id": "new-th", "cwd": "demo", "model_provider": "openai"}},
                {"timestamp": today_iso, "type": "turn_context",
                 "payload": {"turn_id": "t-new", "model": "gpt-6-luna"}},
                {"timestamp": today_iso, "type": "token_usage_record",
                 "payload": {"thread_id": "new-th", "turn_id": "t-new", "response_id": "r-new",
                             "usage": {"input_tokens": 100_000, "cached_input_tokens": 80_000, "output_tokens": 10_000, "total_tokens": 110_000}}},
            ]
            (sessions / "today.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            db = DashboardDB(root / "usage.sqlite3", roots=[sessions], timezone_name="UTC")
            try:
                db.scan()
                summary = desktop_tray.build_tray_summary(db)
                self.assertEqual(summary["tokens_line"], "今日 Token：110,000")
                self.assertEqual(summary["cache_line"], "今日缓存命中率：80.0%")
            finally:
                db.close()


class AutostartTests(unittest.TestCase):
    def test_windows_registry_autostart_roundtrip(self):
        fake_reg = _FakeWinReg()
        self.assertFalse(desktop_tray.get_autostart_enabled("win32", winreg_module=fake_reg))
        res = desktop_tray.set_autostart_enabled(
            True,
            "win32",
            frozen=True,
            executable=Path("C:/Apps/CodexTokenDesktop/CodexTokenDesktop.exe"),
            winreg_module=fake_reg,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(desktop_tray.get_autostart_enabled("win32", winreg_module=fake_reg))
        self.assertIn("--autostart", fake_reg.store[desktop_tray.AUTOSTART_VALUE_NAME])

        off = desktop_tray.set_autostart_enabled(False, "win32", winreg_module=fake_reg)
        self.assertTrue(off["ok"])
        self.assertFalse(desktop_tray.get_autostart_enabled("win32", winreg_module=fake_reg))
        # Idempotent disable when already missing
        self.assertTrue(desktop_tray.set_autostart_enabled(False, "win32", winreg_module=fake_reg)["ok"])

    def test_macos_launch_agent_plist_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            self.assertFalse(desktop_tray.get_autostart_enabled("darwin", home_dir=home))
            res = desktop_tray.set_autostart_enabled(
                True,
                "darwin",
                frozen=True,
                executable=Path("/Applications/CodexTokenDesktop.app/Contents/MacOS/CodexTokenDesktop"),
                home_dir=home,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(desktop_tray.get_autostart_enabled("darwin", home_dir=home))
            plist_path = home / "Library" / "LaunchAgents" / f"{desktop_tray.MACOS_LAUNCH_AGENT_LABEL}.plist"
            self.assertTrue(plist_path.is_file())
            with plist_path.open("rb") as fh:
                parsed = plistlib.load(fh)
            self.assertEqual(parsed["Label"], desktop_tray.MACOS_LAUNCH_AGENT_LABEL)
            self.assertTrue(parsed["RunAtLoad"])
            self.assertEqual(parsed["ProgramArguments"][-1], "--autostart")

            off = desktop_tray.set_autostart_enabled(False, "darwin", home_dir=home)
            self.assertTrue(off["ok"])
            self.assertFalse(plist_path.exists())
            self.assertFalse(desktop_tray.get_autostart_enabled("darwin", home_dir=home))


class TrayControllerAndBridgeTests(unittest.TestCase):
    def test_close_to_tray_intercepts_close_and_quit_exits_cleanly(self):
        class FakeRuntime:
            class _DB:
                def dashboard(self, _days):
                    return {"summary": {"total_tokens": 5000, "cost_after_discount_usd": 0.05, "cache_hit_rate": 0.5}}

            database = _DB()

        controller = desktop_tray.DesktopTrayController(FakeRuntime(), enabled=True, refresh_interval=60)
        window = _FakeWindow()
        fake_backend = _FakeTrayBackend()
        controller._window = window
        controller._backend = fake_backend
        self.addCleanup(controller.prepare_exit)

        self.assertTrue(controller.start())
        self.assertTrue(controller.active)

        # Closing window hides it and returns False to cancel close
        self.assertIs(controller.on_window_closing(), False)
        self.assertTrue(window.hidden)

        # Clicking tray icon restores window and activates it
        controller.show_window()
        self.assertFalse(window.hidden)
        self.assertEqual(window.shown_count, 1)
        self.assertEqual(fake_backend.front_calls, 1)

        # Disabling minimize_to_tray allows normal close
        controller.set_enabled(False)
        self.assertFalse(controller.active)
        self.assertIsNone(controller.on_window_closing())

        # Re-enabling then invoking quit_app disposes tray and destroys window
        controller._quitting = False
        controller.set_enabled(True)
        controller.quit_app()
        self.assertFalse(controller.active)
        self.assertTrue(window.destroyed)

    def test_bridge_desktop_settings_persistence_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            fake_tray = type("FakeTray", (), {"calls": [], "set_enabled": lambda self, v: self.calls.append(v)})()
            with patch.object(desktop, "local_data_dir", return_value=data_dir), \
                 patch.object(desktop, "get_autostart_enabled", return_value=False), \
                 patch.object(desktop, "set_autostart_enabled", return_value={"ok": True, "supported": True, "enabled": True}) as mock_auto, \
                 patch.object(desktop, "tray_supported", return_value=True), \
                 patch.object(desktop, "autostart_supported", return_value=True):
                bridge = desktop.DesktopBridge()
                bridge.attach_tray(fake_tray)

                bad = bridge.save_desktop_settings({"minimize_to_tray": "yes"})
                self.assertFalse(bad["ok"])
                bad2 = bridge.save_desktop_settings({"unknown_key": True})
                self.assertFalse(bad2["ok"])

                res = bridge.save_desktop_settings({"minimize_to_tray": True, "launch_at_startup": True})
                self.assertTrue(res["ok"])
                self.assertEqual(fake_tray.calls, [True])
                mock_auto.assert_called_once_with(True)
                self.assertTrue(desktop._configured_minimize_to_tray())

    def test_html_contains_pricing_sync_and_tray_settings_controls(self):
        repo = Path(__file__).resolve().parents[1]
        html = (repo / "web" / "index.html").read_text(encoding="utf-8")
        for marker in (
            'id="pricingSyncBar"',
            'id="pricingSyncSource"',
            'id="previewPricingSync"',
            'id="confirmPricingSync"',
            'id="clearPricingSync"',
            'id="desktopBehaviorSection"',
            'id="minimizeToTrayCheckbox"',
            'id="launchAtStartupCheckbox"',
            'id="desktopMemoryStatus"',
            'id="trimMemoryButton"',
        ):
            self.assertIn(marker, html)


class TrayPanelDataAndMemoryTests(unittest.TestCase):
    def test_tray_panel_data_all_ranges_sources_models_and_bucketing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sessions = root / "sessions"
            sessions.mkdir()
            now = dt.datetime.now(dt.timezone.utc).replace(hour=14, minute=0, second=0, microsecond=0)
            rows = []
            # Today's two requests at different hours
            for idx, (hour, model, inp, cached, out) in enumerate([
                (9, "gpt-6-luna", 100_000, 80_000, 10_000),
                (13, "gpt-5.4", 50_000, 30_000, 5_000),
            ], 1):
                ts = now.replace(hour=hour).isoformat()
                rows.extend([
                    {"timestamp": ts, "type": "session_meta",
                     "payload": {"id": f"th-today-{idx}", "cwd": "demo", "model_provider": "openai"}},
                    {"timestamp": ts, "type": "turn_context",
                     "payload": {"turn_id": f"t-today-{idx}", "model": model}},
                    {"timestamp": ts, "type": "token_usage_record",
                     "payload": {"thread_id": f"th-today-{idx}", "turn_id": f"t-today-{idx}", "response_id": f"r-today-{idx}",
                                 "usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out, "total_tokens": inp + out}}},
                ])
            # 35 historical days to verify <= 24 bar bucketing on "all"
            for d_off in range(1, 36):
                ts = (now - dt.timedelta(days=d_off)).isoformat()
                rows.extend([
                    {"timestamp": ts, "type": "session_meta",
                     "payload": {"id": f"th-d-{d_off}", "cwd": "demo", "model_provider": "openai"}},
                    {"timestamp": ts, "type": "turn_context",
                     "payload": {"turn_id": f"t-d-{d_off}", "model": "gpt-6-luna"}},
                    {"timestamp": ts, "type": "token_usage_record",
                     "payload": {"thread_id": f"th-d-{d_off}", "turn_id": f"t-d-{d_off}", "response_id": f"r-d-{d_off}",
                                 "usage": {"input_tokens": 10_000, "cached_input_tokens": 5_000, "output_tokens": 2_000, "total_tokens": 12_000}}},
                ])
            (sessions / "multi.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            db = DashboardDB(root / "usage.sqlite3", roots=[sessions], timezone_name="UTC")
            try:
                db.scan()
                today = db.tray_panel_data("today", cost_mode="after")
                self.assertEqual(today["range"], "today")
                self.assertEqual(today["summary"]["total_tokens"], 165_000)
                self.assertEqual(today["summary"]["request_count"], 2)
                self.assertTrue(len(today["trend"]) >= 14)
                self.assertEqual(sum(p["tokens"] for p in today["trend"]), 165_000)
                self.assertEqual(today["sources"][0]["kind"], "codex")
                self.assertEqual(today["top_models"][0]["model"], "gpt-6-luna")

                week = db.tray_panel_data("7d", cost_mode="after")
                self.assertEqual(week["range"], "7d")
                self.assertEqual(len(week["trend"]), 7)

                all_data = db.tray_panel_data("all", cost_mode="before")
                self.assertEqual(all_data["range"], "all")
                self.assertLessEqual(len(all_data["trend"]), 24)
                self.assertEqual(sum(p["requests"] for p in all_data["trend"]), 37)
            finally:
                db.close()

    def test_db_memory_limits_and_trim_reclaims_readers_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = DashboardDB(root / "usage.sqlite3", roots=[], timezone_name="UTC")
            try:
                self.assertEqual(db._max_readers, 8)
                self.assertEqual(db._max_idle_readers, 1)
                cache_size = db._connection.execute("PRAGMA cache_size").fetchone()[0]
                self.assertEqual(cache_size, -4000)
                # Populate dashboard cache beyond LRU cap of 2
                for days in (1, 7, 14, 30, 90, 0):
                    db.dashboard(days)
                self.assertLessEqual(len(db._dashboard_cache), 2)
                # Ensure at least 1 idle reader exists, then trim
                stats_before = db.memory_stats()
                self.assertGreaterEqual(stats_before["dashboard_cache_entries"], 1)
                self.assertIsNotNone(stats_before["working_set_bytes"])
                self.assertGreater(stats_before["working_set_bytes"], 0)
                if desktop.sys.platform == "win32":
                    self.assertIsNotNone(stats_before["private_bytes"])
                    self.assertGreater(stats_before["private_bytes"], 0)
                trimmed = db.trim_memory(aggressive=True)
                self.assertTrue(trimmed["ok"])
                stats_after = db.memory_stats()
                self.assertEqual(stats_after["idle_readers"], 0)
                self.assertEqual(stats_after["dashboard_cache_entries"], 0)
            finally:
                db.close()

    def test_tray_popup_position_clamping_and_blur_grace(self):
        # Bottom-right Windows taskbar cursor near edge
        x, y = desktop_tray.compute_tray_popup_position(
            1880, 1055, 0, 0, 1920, 1040, panel_w=356, panel_h=456, margin=10
        )
        self.assertEqual(x, 1920 - 356 - 10)
        self.assertEqual(y, 1040 - 456 - 10)
        # Top menu bar cursor
        tx, ty = desktop_tray.compute_tray_popup_position(
            100, 12, 0, 24, 1440, 876, panel_w=356, panel_h=456, margin=10
        )
        self.assertEqual(tx, 10)
        self.assertEqual(ty, 34)
        # Blur click grace window
        self.assertTrue(desktop_tray.should_suppress_reopen_after_blur(10.0, 10.15, grace_seconds=0.30))
        self.assertFalse(desktop_tray.should_suppress_reopen_after_blur(10.0, 10.45, grace_seconds=0.30))
        self.assertFalse(desktop_tray.should_suppress_reopen_after_blur(0.0, 10.0, grace_seconds=0.30))

    def test_tray_popup_hit_rects_bounds_and_proportional_metric_tabs(self):
        rects = desktop_tray._popup_hit_rects()
        w_max = desktop_tray.TRAY_PANEL_WIDTH
        h_max = desktop_tray.TRAY_PANEL_HEIGHT
        for key, (x, y, w, h) in rects.items():
            self.assertGreater(w, 0, key)
            self.assertGreater(h, 0, key)
            self.assertGreaterEqual(x, 0, key)
            self.assertGreaterEqual(y, 0, key)
            self.assertLessEqual(x + w, w_max, key)
            self.assertLessEqual(y + h, h_max, key)

        # Metric tabs: "Token" gets extra width so it never truncates, and tabs do not overlap.
        tok = rects["metric:tokens"]
        req = rects["metric:requests"]
        cost = rects["metric:cost"]
        self.assertGreater(tok[2], req[2])
        self.assertEqual(tok[0] + tok[2], req[0])
        self.assertEqual(req[0] + req[2], cost[0])

        # Footer buttons: non-overlapping with symmetric outer horizontal margins.
        btn_open = rects["btn:open"]
        btn_refresh = rects["btn:refresh"]
        btn_trim = rects["btn:trim"]
        btn_quit = rects["btn:quit"]
        self.assertLess(btn_open[0] + btn_open[2], btn_refresh[0])
        self.assertLess(btn_refresh[0] + btn_refresh[2], btn_trim[0])
        self.assertLess(btn_trim[0] + btn_trim[2], btn_quit[0])
        left_margin = btn_open[0]
        right_margin = w_max - (btn_quit[0] + btn_quit[2])
        self.assertEqual(left_margin, right_margin)

    def test_windows_dpi_helper_fallback_and_bitmap_resolution_lock(self):
        # Non-Windows returns fallback DPI cleanly.
        with patch.object(desktop_tray.sys, "platform", "linux"):
            self.assertEqual(desktop_tray._windows_dpi_for_point(10, 20, fallback_dpi=144.0), 144.0)

        # On Windows with System.Drawing available, verify high-DPI render locks bitmap DPI to 96
        # so ScaleTransform(self._scale, self._scale) is the sole DPI multiplier.
        if desktop_tray.sys.platform == "win32":
            try:
                import clr  # type: ignore[import-not-found]
                clr.AddReference("System.Drawing")
                clr.AddReference("System.Windows.Forms")
            except Exception:
                return
            popup = desktop_tray._WinFormsTrayPopup(
                panel_data_loader=lambda _r: {},
                theme_getter=lambda: "light",
                on_open=lambda: None,
                on_refresh=lambda: None,
                on_trim=lambda: {},
                on_quit=lambda: None,
            )
            try:
                popup._scale = 1.5
                popup._data = {
                    "trend": [
                        {"key": "12-18", "label": "12-18", "tokens": 100, "requests": 1, "cost": 0.1},
                        {"key": "12-19", "label": "12-19", "tokens": 200, "requests": 2, "cost": 0.2},
                        {"key": "12-20", "label": "12-20", "tokens": 150, "requests": 1, "cost": 0.15},
                    ]
                }
                popup._render_bitmap()
                first_bmp = popup._bitmap
                self.assertIsNotNone(first_bmp)
                self.assertEqual(first_bmp.Width, int(round(desktop_tray.TRAY_PANEL_WIDTH * 1.5)))
                self.assertEqual(first_bmp.Height, int(round(desktop_tray.TRAY_PANEL_HEIGHT * 1.5)))
                self.assertAlmostEqual(float(first_bmp.HorizontalResolution), 96.0, places=1)
                self.assertAlmostEqual(float(first_bmp.VerticalResolution), 96.0, places=1)
                # Contiguous bar slots cover the chart horizontally without dead gaps.
                self.assertEqual(len(popup._bar_slots), 3)
                self.assertAlmostEqual(popup._bar_slots[0][1], popup._bar_slots[1][0], places=3)
                self.assertAlmostEqual(popup._bar_slots[1][1], popup._bar_slots[2][0], places=3)
                # Double-buffered flicker-free form class is active.
                form_cls = desktop_tray._get_winforms_popup_form_class()
                form = form_cls()
                try:
                    self.assertTrue(bool(form.DoubleBuffered))
                finally:
                    form.Dispose()
            finally:
                popup.dispose()

    def test_controller_hide_schedules_suspend_and_show_cancels_and_resumes(self):
        class FakeRuntime:
            class _DB:
                def dashboard(self, _days):
                    return {"summary": {"total_tokens": 100}}

                def trim_memory(self, *, aggressive=False):
                    return {"ok": True, "closed_readers": 1, "before": {}, "after": {}}

                def memory_stats(self):
                    return {"working_set_mb": 42.0}

            database = _DB()

        controller = desktop_tray.DesktopTrayController(
            FakeRuntime(), enabled=True, refresh_interval=60, suspend_delay=5.0
        )
        window = _FakeWindow()
        controller._window = window
        controller._backend = _FakeTrayBackend()
        self.addCleanup(controller.prepare_exit)
        controller.start()

        with patch.object(desktop_tray, "set_webview_memory_low") as mock_low, \
             patch.object(desktop_tray, "restore_hibernated_webview", return_value=False) as mock_restore, \
             patch.object(desktop_tray, "resume_webview") as mock_resume:
            controller.hide_window()
            self.assertTrue(window.hidden)
            self.assertIsNotNone(controller._suspend_timer)
            mock_low.assert_called_once_with(window, True)

            controller.show_window()
            self.assertFalse(window.hidden)
            self.assertIsNone(controller._suspend_timer)
            mock_restore.assert_called_once_with(window)
            mock_resume.assert_called_once_with(window)

    def test_controller_hibernate_on_hide_and_fallback_to_suspend(self):
        class FakeRuntime:
            class _DB:
                def dashboard(self, _days):
                    return {"summary": {"total_tokens": 100}}

                def trim_memory(self, *, aggressive=False):
                    return {"ok": True, "closed_readers": 0, "before": {}, "after": {}}

                def memory_stats(self):
                    return {"working_set_mb": 12.0}

            database = _DB()

        controller = desktop_tray.DesktopTrayController(
            FakeRuntime(), enabled=True, refresh_interval=60, suspend_delay=0.0
        )
        window = _FakeWindow()
        controller._window = window
        controller._backend = _FakeTrayBackend()
        self.addCleanup(controller.prepare_exit)
        controller.start()

        with patch.object(desktop_tray.sys, "platform", "win32"), \
             patch.object(desktop_tray, "set_webview_memory_low"), \
             patch.object(desktop_tray, "hibernate_webview", return_value=True) as mock_hib, \
             patch.object(desktop_tray, "suspend_webview") as mock_susp, \
             patch.object(desktop_tray, "trim_process_memory") as mock_trim, \
             patch.object(desktop_tray.time, "sleep"):
            controller.hide_window()
            mock_hib.assert_called_once()
            self.assertIs(mock_hib.call_args.args[0], window)
            self.assertTrue(callable(mock_hib.call_args.kwargs.get("should_proceed")))
            self.assertTrue(mock_hib.call_args.kwargs["should_proceed"]())
            mock_susp.assert_not_called()
            mock_trim.assert_called_once()
            self.assertTrue(mock_trim.call_args.kwargs.get("trim_children"))

        with patch.object(desktop_tray, "restore_hibernated_webview", return_value=True) as mock_restore, \
             patch.object(desktop_tray, "resume_webview") as mock_resume:
            controller.show_window()
            mock_restore.assert_called_once_with(window)
            mock_resume.assert_not_called()

        with patch.object(desktop_tray.sys, "platform", "win32"), \
             patch.object(desktop_tray, "set_webview_memory_low"), \
             patch.object(desktop_tray, "hibernate_webview", return_value=False) as mock_hib, \
             patch.object(desktop_tray, "suspend_webview") as mock_susp, \
             patch.object(desktop_tray, "trim_process_memory") as mock_trim:
            controller.hide_window()
            mock_hib.assert_called_once()
            mock_susp.assert_called_once_with(window)
            mock_trim.assert_called_once()

    def test_hibernate_fast_wake_race_does_not_dispose_restored_webview(self):
        class FakeRuntime:
            database = None

        class _Controls:
            def __init__(self):
                self.removed = False

            def Remove(self, _wv):
                self.removed = True

        class _WebView:
            def __init__(self):
                self.disposed = False
                self.CoreWebView2 = type("_Core", (), {"BrowserProcessId": 12345, "Stop": lambda self: None})()

            def Dispose(self):
                self.disposed = True

        class _Form:
            IsDisposed = False
            InvokeRequired = True

            def __init__(self):
                self.Controls = _Controls()
                self.wv = _WebView()
                self.browser = type("_B", (), {"webview": self.wv, "user_data_folder": "C:/temp/wv"})()

        form = _Form()
        window = _FakeWindow()
        window.native = form

        controller = desktop_tray.DesktopTrayController(
            FakeRuntime(), enabled=True, refresh_interval=60, suspend_delay=0.0
        )
        controller._window = window
        controller._backend = _FakeTrayBackend()
        self.addCleanup(controller.prepare_exit)
        controller.start()

        # Simulate deferred UI-thread execution: wake runs BEFORE queued _dispose runs.
        def _deferred_sync(_win, fn):
            controller.show_window()
            return True, fn()

        with patch.object(desktop_tray.sys, "platform", "win32"), \
             patch.object(desktop_tray, "set_webview_memory_low"), \
             patch.object(desktop_tray, "resume_webview"), \
             patch.object(desktop_tray, "_dispatch_winforms_sync", side_effect=_deferred_sync), \
             patch.object(desktop_tray, "trim_process_memory") as mock_trim:
            controller.hide_window()
            self.assertFalse(form.wv.disposed)
            self.assertFalse(form.Controls.removed)
            self.assertFalse(getattr(form, "_codex_hibernated", False))
            mock_trim.assert_not_called()

    def test_hibernate_cleanup_removes_only_private_temp_dir_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp) / "wv-private"
            temp_dir.mkdir()
            (temp_dir / "lock.dat").write_text("x", encoding="utf-8")

            keep_dir = Path(tmp) / "wv-persistent"
            keep_dir.mkdir()

            class _Controls:
                def Remove(self, _wv):
                    pass

            class _Core:
                BrowserProcessId = 99999
                stopped = False

                def Stop(self):
                    self.stopped = True

            class _WebView:
                def __init__(self):
                    self.CoreWebView2 = _Core()
                    self.disposed = False

                def Dispose(self):
                    self.disposed = True
                    self.CoreWebView2 = None

            class _Browser:
                def __init__(self, folder):
                    self.webview = _WebView()
                    self.user_data_folder = str(folder)
                    self.clear_user_data = lambda: (_ for _ in ()).throw(AssertionError("should be replaced"))

            class _Form:
                IsDisposed = False

                def __init__(self, folder):
                    self.Controls = _Controls()
                    self.browser = _Browser(folder)

            # Private mode: saves PID, stops CoreWebView2, replaces clear_user_data, deletes folder once.
            form = _Form(temp_dir)
            win = _FakeWindow()
            win.native = form
            fake_wv_mod = type("_WVMod", (), {"_state": {"private_mode": True}})()
            with patch.object(desktop_tray.sys, "platform", "win32"), \
                 patch.object(desktop_tray, "_dispatch_winforms_sync", side_effect=lambda _w, fn: (True, fn())), \
                 patch.object(desktop_tray, "_wait_for_pid_exit") as mock_wait, \
                 patch.dict("sys.modules", {"webview": fake_wv_mod}):
                self.assertTrue(desktop_tray.hibernate_webview(win))
                self.assertTrue(form._codex_hibernated)
                self.assertEqual(form._codex_hibernated_browser_pid, 99999)
                self.assertTrue(form.browser.clear_user_data())
                mock_wait.assert_called_once_with(99999, timeout_ms=3000)
                self.assertFalse(temp_dir.exists())
                # Second call (e.g. finally fallback) is idempotent no-op.
                self.assertFalse(desktop_tray.cleanup_hibernated_webview_data(win))

            # Non-private mode: MUST NOT delete persistent user data folder.
            form2 = _Form(keep_dir)
            win2 = _FakeWindow()
            win2.native = form2
            fake_wv_mod_non_priv = type("_WVMod", (), {"_state": {"private_mode": False}})()
            with patch.object(desktop_tray.sys, "platform", "win32"), \
                 patch.object(desktop_tray, "_dispatch_winforms_sync", side_effect=lambda _w, fn: (True, fn())), \
                 patch.dict("sys.modules", {"webview": fake_wv_mod_non_priv}):
                self.assertTrue(desktop_tray.hibernate_webview(win2))
                self.assertFalse(form2.browser.clear_user_data())
                self.assertTrue(keep_dir.exists())

    def test_hibernated_cleanup_retries_after_locked_directory_is_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "private"
            folder.mkdir()
            win = _FakeWindow()
            form = win.native = _FakeWindow()
            form._codex_hibernated = True
            form._codex_hibernated_private_mode = True
            form._codex_hibernated_cache_dir = str(folder)
            form._codex_hibernated_browser_pid = 12345
            with patch.object(desktop_tray, "_wait_for_pid_exit"):
                with patch.object(desktop_tray.shutil, "rmtree", side_effect=PermissionError), patch.object(desktop_tray.time, "sleep"):
                    self.assertFalse(desktop_tray.cleanup_hibernated_webview_data(win))
                self.assertEqual(form._codex_hibernated_cache_dir, str(folder))
                self.assertEqual(form._codex_hibernated_browser_pid, 12345)
                self.assertTrue(form._codex_hibernated_private_mode)
                self.assertTrue(desktop_tray.cleanup_hibernated_webview_data(win))
                self.assertFalse(folder.exists())
                self.assertIsNone(form._codex_hibernated_cache_dir)
                self.assertIsNone(form._codex_hibernated_browser_pid)
                self.assertFalse(form._codex_hibernated_private_mode)
                self.assertFalse(desktop_tray.cleanup_hibernated_webview_data(win))

    def test_trim_memory_preserves_active_pricing_sync_preview_and_expires_old(self):
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = DashboardDB(root / "usage.sqlite3", roots=[], timezone_name="UTC")
            try:
                now = time.monotonic()
                db._pricing_sync_previews["active-tok"] = {"created_mono": now, "payload": {}}
                db._pricing_sync_previews["expired-tok"] = {"created_mono": now - 901.0, "payload": {}}
                res = db.trim_memory(aggressive=True)
                self.assertTrue(res["ok"])
                self.assertIn("active-tok", db._pricing_sync_previews)
                self.assertNotIn("expired-tok", db._pricing_sync_previews)
            finally:
                db.close()

    def test_once_startup_confirmer_runs_only_once(self):
        calls = []
        once = desktop._make_once_startup_confirmer(Path("job.json"), lambda p: calls.append(p))
        once()
        once()
        once()
        self.assertEqual(calls, [Path("job.json")])

    def test_webview2_memory_flags_idempotent_and_bridge_memory_methods(self):
        import os

        with patch.object(desktop.sys, "platform", "win32"), \
             patch.dict(os.environ, {"WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": "--custom-flag=1"}, clear=False):
            os.environ.pop("CODEX_TOKEN_KEEP_GPU", None)
            desktop._configure_webview2_memory_flags()
            first = os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"]
            desktop._configure_webview2_memory_flags()
            second = os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"]
            self.assertEqual(first, second)
            self.assertIn("--custom-flag=1", first)
            self.assertIn("--disable-gpu", first)
            self.assertIn("--in-process-gpu", first)
            self.assertIn("--disable-gpu-shader-disk-cache", first)
            # Converged: risky experimental flags must NOT be injected.
            self.assertNotIn("--renderer-process-limit=1", first)
            self.assertNotIn("--max-old-space-size=96", first)
            self.assertNotIn("--disable-component-update", first)
            self.assertNotIn("--disable-breakpad", first)
            self.assertNotIn("msSmartScreenProtection", first)

        with patch.object(desktop.sys, "platform", "win32"), \
             patch.dict(os.environ, {"CODEX_TOKEN_KEEP_GPU": "1", "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": ""}, clear=False):
            flags = desktop._webview2_memory_flags()
            self.assertNotIn("--disable-gpu", flags)
            self.assertNotIn("--in-process-gpu", flags)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = DashboardDB(root / "usage.sqlite3", roots=[], timezone_name="UTC")
            try:
                fake_runtime = type("FakeRT", (), {"database": db})()
                bridge = desktop.DesktopBridge(fake_runtime)
                stats = bridge.get_memory_stats()
                self.assertTrue(stats["ok"])
                self.assertIn("idle_readers", stats["memory"])
                trimmed = bridge.trim_memory()
                self.assertTrue(trimmed["ok"])
            finally:
                db.close()


class SingleInstanceTests(unittest.TestCase):
    def test_second_instance_wakes_running_instance_and_autostart_ping_stays_quiet(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            primary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(primary.release)
            self.assertTrue(primary.acquire_or_activate(action="activate", timeout=1.0))
            self.assertTrue(primary.owned)
            self.assertTrue(primary.endpoint_path.is_file())

            activations: list[str] = []
            activated_event = threading.Event()

            def _on_activate() -> None:
                activations.append("shown")
                activated_event.set()

            self.assertFalse(primary.attach_activator(_on_activate))

            # Secondary autostart ping should NOT pop open the hidden window.
            autostart_dup = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(autostart_dup.release)
            self.assertFalse(autostart_dup.acquire_or_activate(action="ping", timeout=1.0))
            self.assertFalse(autostart_dup.owned)
            self.assertEqual(activations, [])

            # Secondary normal launch wakes the existing instance.
            secondary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(secondary.release)
            self.assertFalse(secondary.acquire_or_activate(action="activate", timeout=1.0))
            self.assertFalse(secondary.owned)
            self.assertTrue(activated_event.wait(1.0))
            self.assertEqual(activations, ["shown"])

            primary.release()
            self.assertFalse(primary.endpoint_path.exists())

            # After primary exits, a new instance can acquire cleanly.
            replacement = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(replacement.release)
            self.assertTrue(replacement.acquire_or_activate(action="activate", timeout=1.0))
            self.assertTrue(replacement.owned)

    def test_early_activation_before_window_ready_sets_pending_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            primary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(primary.release)
            self.assertTrue(primary.acquire_or_activate(action="activate", timeout=1.0))
            self.assertFalse(primary.has_pending_activation())

            secondary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(secondary.release)
            self.assertFalse(secondary.acquire_or_activate(action="activate", timeout=1.0))
            self.assertTrue(primary.has_pending_activation())

            # Attaching the activator consumes the pending activation atomically.
            self.assertTrue(primary.attach_activator(lambda: None))
            self.assertFalse(primary.has_pending_activation())
            self.assertFalse(primary.attach_activator(lambda: None))

    def test_shutdown_handoff_allows_relaunch_to_become_primary(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            primary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(primary.release)
            self.assertTrue(primary.acquire_or_activate(action="activate", timeout=1.0))
            primary.mark_shutting_down()

            def _delayed_release() -> None:
                time.sleep(0.15)
                primary.release()

            threading.Thread(target=_delayed_release, daemon=True).start()

            next_instance = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(next_instance.release)
            self.assertTrue(next_instance.acquire_or_activate(action="activate", timeout=2.0))
            self.assertTrue(next_instance.owned)

    def test_invalid_token_and_http_probe_are_rejected_without_activation(self):
        import socket

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            primary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(primary.release)
            self.assertTrue(primary.acquire_or_activate(action="activate", timeout=1.0))
            activations: list[int] = []
            primary.attach_activator(lambda: activations.append(1))
            assert primary.port is not None

            for bogus in (
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
                b'{"action":"activate","token":"wrong-token"}\n',
                b'{"action":"quit","token":"' + primary._token.encode("ascii") + b'"}\n',
            ):
                with socket.create_connection(("127.0.0.1", primary.port), timeout=1.0) as sock:
                    sock.settimeout(0.5)
                    sock.sendall(bogus)
                    reply = sock.recv(256)
                self.assertEqual(reply, b"")
            self.assertEqual(activations, [])

    def test_stale_endpoint_without_live_lock_is_overwritten_on_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            stale = {
                "app": desktop_tray.SINGLE_INSTANCE_APP_ID,
                "pid": 999999,
                "port": 1,
                "token": "0" * 64,
            }
            (data_dir / desktop_tray.SINGLE_INSTANCE_ENDPOINT_FILE).write_text(
                json.dumps(stale), encoding="utf-8"
            )
            primary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(primary.release)
            self.assertTrue(primary.acquire_or_activate(action="activate", timeout=1.0))
            current = primary._read_endpoint()
            self.assertIsNotNone(current)
            assert current is not None
            self.assertNotEqual(current["token"], stale["token"])

    def test_desktop_main_second_launch_wakes_existing_without_importing_webview_or_runtime(self):
        import builtins
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            primary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(primary.release)
            self.assertTrue(primary.acquire_or_activate(action="activate", timeout=1.0))
            woke = threading.Event()
            primary.attach_activator(woke.set)

            original_import = builtins.__import__

            def deny_webview(name, *args, **kwargs):
                if name == "webview":
                    raise AssertionError("secondary launch must not import webview")
                return original_import(name, *args, **kwargs)

            with patch.object(desktop.sys, "argv", ["desktop.py"]), \
                 patch.object(desktop, "local_data_dir", return_value=data_dir), \
                 patch.object(desktop, "DesktopRuntime", side_effect=AssertionError("secondary launch created runtime")), \
                 patch.object(desktop, "_wait_for_webview_cleanup", side_effect=AssertionError("secondary launch waited")), \
                 patch.object(desktop, "_record_clean_exit", side_effect=AssertionError("secondary launch recorded exit")), \
                 patch("builtins.__import__", side_effect=deny_webview):
                self.assertEqual(desktop.main(), 0)
            self.assertTrue(woke.wait(1.0))

    def test_desktop_main_autostart_cancels_hide_when_activated_before_shown(self):
        import types
        from unittest.mock import Mock

        class _EventSlot:
            def __init__(self):
                self.handlers = []

            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

            def fire(self):
                for fn in list(self.handlers):
                    fn()

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            shown_slot = _EventSlot()
            fake_window = types.SimpleNamespace(
                events=types.SimpleNamespace(
                    shown=shown_slot,
                    closing=_EventSlot(),
                    minimized=_EventSlot(),
                    restored=_EventSlot(),
                    loaded=_EventSlot(),
                ),
                hide=Mock(),
                show=Mock(),
                restore=Mock(),
                destroy=Mock(),
            )
            webview_mod = types.ModuleType("webview")
            webview_mod.create_window = Mock(return_value=fake_window)
            fake_tray_calls: list[str] = []

            class _FakeTrayController:
                quitting = False

                def __init__(self, *_a, **_kw):
                    pass

                def attach_window(self, _w):
                    pass

                def start(self):
                    return True

                def should_hide_on_close(self):
                    return True

                def hide_window(self):
                    fake_tray_calls.append("hide")

                def show_window(self):
                    fake_tray_calls.append("show")

                def on_window_closing(self):
                    return False

                def on_window_minimized(self):
                    pass

                def on_window_restored(self):
                    pass

                def prepare_exit(self):
                    pass

            def _fake_start(**_kwargs):
                # Simulate user clicking the app icon while autostart is still loading before shown.
                dup = desktop_tray.DesktopSingleInstance(data_dir)
                self.assertFalse(dup.acquire_or_activate(action="activate", timeout=1.0))
                shown_slot.fire()

            webview_mod.start = Mock(side_effect=_fake_start)
            platforms_mod = types.ModuleType("webview.platforms")
            platforms_mod.cocoa = types.SimpleNamespace(BrowserView=types.SimpleNamespace())

            with patch.object(desktop.sys, "argv", ["desktop.py", "--autostart"]), \
                 patch.object(desktop, "local_data_dir", return_value=data_dir), \
                 patch.dict(desktop.sys.modules, {"webview": webview_mod, "webview.platforms": platforms_mod}), \
                 patch.object(desktop, "DesktopRuntime") as mock_runtime, \
                 patch.object(desktop, "DesktopTrayController", _FakeTrayController), \
                 patch.object(desktop, "_wait_for_webview_cleanup"), \
                 patch.object(desktop, "_record_clean_exit"), \
                 patch.object(desktop, "_show_startup_error") as mock_err:
                mock_runtime.return_value.start.return_value = "http://127.0.0.1:12345/?desktop=1"
                self.assertEqual(desktop.main(), 0)
                mock_err.assert_not_called()
            self.assertNotIn("hide", fake_tray_calls)
            self.assertIn("show", fake_tray_calls)

    def test_windows_show_window_preserves_maximized_state_on_native_form(self):
        class FakeRuntime:
            database = None

        controller = desktop_tray.DesktopTrayController(FakeRuntime(), enabled=True, refresh_interval=60)
        window = _FakeWindow()
        window.native = object()
        fake_backend = _FakeTrayBackend()
        controller._window = window
        controller._backend = fake_backend
        self.addCleanup(controller.prepare_exit)

        with patch.object(desktop_tray.sys, "platform", "win32"), \
             patch.object(desktop_tray, "restore_hibernated_webview", return_value=False), \
             patch.object(desktop_tray, "resume_webview"):
            controller.show_window()
        self.assertEqual(window.shown_count, 1)
        self.assertEqual(window.restored_count, 0)
        self.assertEqual(fake_backend.front_calls, 1)

    def test_macos_cocoa_reopen_delegate_invokes_callback_and_restores_on_exit(self):
        import types
        from unittest.mock import Mock

        class _BaseAppDelegate:
            def applicationShouldTerminate_(self, _app):
                return True

        cocoa = types.SimpleNamespace(
            BrowserView=types.SimpleNamespace(AppDelegate=_BaseAppDelegate),
            AppHelper=types.SimpleNamespace(callAfter=lambda fn: fn()),
        )
        reopen_calls: list[str] = []
        webview_mod = types.SimpleNamespace()

        def _fake_start(**_kwargs):
            delegate_cls = cocoa.BrowserView.AppDelegate
            self.assertIsNot(delegate_cls, _BaseAppDelegate)
            instance = delegate_cls()
            self.assertTrue(instance.applicationShouldTerminate_(None))
            self.assertTrue(instance.applicationShouldHandleReopen_hasVisibleWindows_(None, False))

        webview_mod.start = Mock(side_effect=_fake_start)
        with patch.object(desktop.sys, "platform", "darwin"), \
             patch.dict(desktop.sys.modules, {"webview.platforms": types.SimpleNamespace(cocoa=cocoa)}):
            desktop._start_desktop_gui(webview_mod, on_reopen=lambda: reopen_calls.append("reopened"))
        self.assertEqual(reopen_calls, ["reopened"])
        self.assertIs(cocoa.BrowserView.AppDelegate, _BaseAppDelegate)

    def test_real_subprocess_relaunch_activates_primary_instance(self):
        import subprocess
        import sys
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp).resolve()
            primary = desktop_tray.DesktopSingleInstance(data_dir)
            self.addCleanup(primary.release)
            self.assertTrue(primary.acquire_or_activate(action="activate", timeout=1.0))
            woke = threading.Event()
            primary.attach_activator(woke.set)

            repo = Path(__file__).resolve().parents[1]
            script = (
                "from pathlib import Path; import sys; "
                "from desktop_tray import DesktopSingleInstance; "
                "inst = DesktopSingleInstance(Path(sys.argv[1])); "
                "owned = inst.acquire_or_activate(action='activate', timeout=2.0); "
                "inst.release(); "
                "raise SystemExit(2 if owned else 0)"
            )
            completed = subprocess.run(
                [sys.executable, "-c", script, str(data_dir)],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertTrue(woke.wait(1.0))


if __name__ == "__main__":
    unittest.main()
