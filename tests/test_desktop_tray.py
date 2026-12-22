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
        ):
            self.assertIn(marker, html)


if __name__ == "__main__":
    unittest.main()
