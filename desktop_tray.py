"""Native system tray and OS startup integration for Windows and macOS.

Uses the native GUI toolkits already loaded by pywebview (WinForms NotifyIcon
on Windows, AppKit NSStatusBar on macOS) and Python stdlib (winreg / plistlib)
so no additional third-party runtime dependencies are introduced.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import plistlib
import sys
import threading
from typing import Any, Callable, Dict, Mapping, Optional

AUTOSTART_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "CodexTokenDashboard"
MACOS_LAUNCH_AGENT_LABEL = "local.codextokendashboard"
WIN_NOTIFY_TOOLTIP_MAX = 63


def autostart_supported(platform_name: Optional[str] = None) -> bool:
    plat = platform_name or sys.platform
    return plat in ("win32", "darwin")


def tray_supported(platform_name: Optional[str] = None) -> bool:
    plat = platform_name or sys.platform
    return plat in ("win32", "darwin")


def _default_desktop_script() -> Path:
    return Path(__file__).resolve().with_name("desktop.py")


def build_autostart_args(
    platform_name: Optional[str] = None,
    *,
    frozen: Optional[bool] = None,
    executable: Optional[Path] = None,
    script_path: Optional[Path] = None,
) -> list[str]:
    plat = platform_name or sys.platform
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    exe = Path(executable).resolve() if executable is not None else Path(sys.executable).resolve()
    if is_frozen:
        return [str(exe), "--autostart"]
    script = Path(script_path).resolve() if script_path is not None else _default_desktop_script()
    if plat == "win32" and exe.name.lower() == "python.exe":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            exe = pythonw
    return [str(exe), str(script), "--autostart"]


def build_autostart_command(
    platform_name: Optional[str] = None,
    *,
    frozen: Optional[bool] = None,
    executable: Optional[Path] = None,
    script_path: Optional[Path] = None,
) -> str:
    args = build_autostart_args(
        platform_name,
        frozen=frozen,
        executable=executable,
        script_path=script_path,
    )
    return " ".join(f'"{part}"' if " " in part or not part.startswith("--") else part for part in args)


def _macos_launch_agent_path(home_dir: Optional[Path] = None) -> Path:
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / "Library" / "LaunchAgents" / f"{MACOS_LAUNCH_AGENT_LABEL}.plist"


def get_autostart_enabled(
    platform_name: Optional[str] = None,
    *,
    home_dir: Optional[Path] = None,
    winreg_module: Any = None,
) -> bool:
    plat = platform_name or sys.platform
    if plat == "win32":
        reg = winreg_module
        if reg is None:
            try:
                import winreg as reg  # type: ignore[no-redef]
            except ImportError:
                return False
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, reg.KEY_READ) as key:
                value, _ = reg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
                return isinstance(value, str) and bool(value.strip())
        except OSError:
            return False
    if plat == "darwin":
        plist_path = _macos_launch_agent_path(home_dir)
        if not plist_path.is_file():
            return False
        try:
            with plist_path.open("rb") as handle:
                data = plistlib.load(handle)
            return isinstance(data, dict) and data.get("Label") == MACOS_LAUNCH_AGENT_LABEL and bool(data.get("ProgramArguments"))
        except (OSError, ValueError, plistlib.InvalidFileException):
            return False
    return False


def set_autostart_enabled(
    enabled: bool,
    platform_name: Optional[str] = None,
    *,
    frozen: Optional[bool] = None,
    executable: Optional[Path] = None,
    script_path: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    winreg_module: Any = None,
) -> Dict[str, Any]:
    plat = platform_name or sys.platform
    flag = bool(enabled)
    if plat == "win32":
        reg = winreg_module
        if reg is None:
            try:
                import winreg as reg  # type: ignore[no-redef]
            except ImportError:
                return {"ok": False, "supported": False, "enabled": False, "error": "当前环境不支持注册表开机自启"}
        try:
            with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
                if flag:
                    cmd = build_autostart_command(
                        plat, frozen=frozen, executable=executable, script_path=script_path
                    )
                    reg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, reg.REG_SZ, cmd)
                else:
                    try:
                        reg.DeleteValue(key, AUTOSTART_VALUE_NAME)
                    except FileNotFoundError:
                        pass
            return {"ok": True, "supported": True, "enabled": flag}
        except OSError as err:
            return {"ok": False, "supported": True, "enabled": get_autostart_enabled(plat, winreg_module=reg), "error": f"设置开机自启失败：{err}"}

    if plat == "darwin":
        plist_path = _macos_launch_agent_path(home_dir)
        try:
            if flag:
                plist_path.parent.mkdir(parents=True, exist_ok=True)
                args = build_autostart_args(
                    plat, frozen=frozen, executable=executable, script_path=script_path
                )
                payload = {
                    "Label": MACOS_LAUNCH_AGENT_LABEL,
                    "ProgramArguments": args,
                    "RunAtLoad": True,
                    "ProcessType": "Interactive",
                }
                tmp_path = plist_path.with_suffix(".plist.tmp")
                try:
                    with tmp_path.open("wb") as handle:
                        plistlib.dump(payload, handle)
                    tmp_path.replace(plist_path)
                finally:
                    tmp_path.unlink(missing_ok=True)
            else:
                plist_path.unlink(missing_ok=True)
            return {"ok": True, "supported": True, "enabled": flag}
        except OSError as err:
            return {"ok": False, "supported": True, "enabled": get_autostart_enabled(plat, home_dir=home_dir), "error": f"设置开机自启失败：{err}"}

    return {"ok": False, "supported": False, "enabled": False, "error": "当前平台暂不支持开机自启"}


def format_compact_tokens(value: Any) -> str:
    try:
        num = max(0, int(value or 0))
    except (TypeError, ValueError):
        return "0"
    if num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.2f}B"
    if num >= 1_000_000:
        return f"{num / 1_000_000:.2f}M"
    if num >= 1_000:
        return f"{num / 1_000:.1f}K"
    return str(num)


def format_tray_cost(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num) or num < 0:
        return "—"
    if 0 < num < 0.01:
        return f"${num:.4f}"
    return f"${num:.2f}"


def format_tray_cache_rate(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num) or num < 0:
        return "—"
    return f"{num * 100:.1f}%"


def build_tray_summary_from_data(summary: Optional[Mapping[str, Any]], *, cost_mode: str = "after") -> Dict[str, str]:
    data = summary if isinstance(summary, Mapping) else {}
    try:
        total_tokens = max(0, int(data.get("total_tokens") or 0))
    except (TypeError, ValueError):
        total_tokens = 0
    if cost_mode == "before":
        cost_val = data.get("cost_before_discount_usd")
        if cost_val is None:
            cost_val = data.get("estimated_cost_usd")
    else:
        cost_val = data.get("cost_after_discount_usd")
        if cost_val is None:
            cost_val = data.get("estimated_cost_usd")
    cache_rate = data.get("cache_hit_rate")

    compact_tok = format_compact_tokens(total_tokens)
    cost_text = format_tray_cost(cost_val)
    cache_text = format_tray_cache_rate(cache_rate)
    tooltip = f"Codex Token\n今日 {compact_tok} · {cost_text} · 缓存 {cache_text}"
    if len(tooltip) > WIN_NOTIFY_TOOLTIP_MAX:
        tooltip = f"Codex Token\n今日 {compact_tok} · {cost_text}"[:WIN_NOTIFY_TOOLTIP_MAX]
    return {
        "tooltip": tooltip,
        "tokens_line": f"今日 Token：{total_tokens:,}",
        "cost_line": f"今日预估费用：{cost_text}",
        "cache_line": f"今日缓存命中率：{cache_text}",
    }


def build_tray_summary(database: Any, *, cost_mode: str = "after") -> Dict[str, str]:
    try:
        payload = database.dashboard(1)
        summary = payload.get("summary") if isinstance(payload, Mapping) else None
    except Exception:
        summary = None
    return build_tray_summary_from_data(summary, cost_mode=cost_mode)


class _WinFormsTrayBackend:
    """Windows system tray powered by WinForms NotifyIcon on the pywebview UI thread."""

    def __init__(
        self,
        window: Any,
        *,
        on_show: Callable[[], None],
        on_refresh: Callable[[], None],
        on_quit: Callable[[], None],
        icon_candidates: tuple[Path, ...] = (),
    ) -> None:
        self._window = window
        self._on_show = on_show
        self._on_refresh = on_refresh
        self._on_quit = on_quit
        self._icon_candidates = icon_candidates
        self._notify_icon: Any = None
        self._menu: Any = None
        self._tokens_item: Any = None
        self._cost_item: Any = None
        self._cache_item: Any = None
        self._active = False

    def _dispatch(self, fn: Callable[[], None]) -> bool:
        native = getattr(self._window, "native", None)
        if native is None:
            return False
        try:
            from System import Action

            if getattr(native, "IsDisposed", False):
                return False
            if getattr(native, "InvokeRequired", False):
                native.BeginInvoke(Action(fn))
            else:
                fn()
            return True
        except Exception:
            return False

    def _load_icon(self) -> Any:
        from System.Drawing import Icon, SystemIcons

        for candidate in self._icon_candidates:
            try:
                if candidate.is_file():
                    return Icon(str(candidate))
            except Exception:
                continue
        try:
            extracted = Icon.ExtractAssociatedIcon(sys.executable)
            if extracted is not None:
                return extracted
        except Exception:
            pass
        return SystemIcons.Application

    def start(self, summary: Dict[str, str]) -> bool:
        if self._active:
            self.update(summary)
            return True

        def _create() -> None:
            if self._notify_icon is not None:
                return
            from System.Windows.Forms import (
                ContextMenuStrip,
                MouseButtons,
                NotifyIcon,
                ToolStripMenuItem,
                ToolStripSeparator,
            )

            menu = ContextMenuStrip()
            tokens_item = ToolStripMenuItem(summary["tokens_line"])
            tokens_item.Enabled = False
            cost_item = ToolStripMenuItem(summary["cost_line"])
            cost_item.Enabled = False
            cache_item = ToolStripMenuItem(summary["cache_line"])
            cache_item.Enabled = False

            open_item = ToolStripMenuItem("打开主窗口")
            open_item.Click += lambda _s, _e: self._on_show()
            refresh_item = ToolStripMenuItem("立即刷新数据")
            refresh_item.Click += lambda _s, _e: self._on_refresh()
            quit_item = ToolStripMenuItem("退出应用")
            quit_item.Click += lambda _s, _e: self._on_quit()

            menu.Items.Add(tokens_item)
            menu.Items.Add(cost_item)
            menu.Items.Add(cache_item)
            menu.Items.Add(ToolStripSeparator())
            menu.Items.Add(open_item)
            menu.Items.Add(refresh_item)
            menu.Items.Add(ToolStripSeparator())
            menu.Items.Add(quit_item)

            icon = NotifyIcon()
            icon.Icon = self._load_icon()
            icon.Text = summary["tooltip"][:WIN_NOTIFY_TOOLTIP_MAX]
            icon.ContextMenuStrip = menu

            def _on_mouse_click(_sender: Any, args: Any) -> None:
                if args.Button == MouseButtons.Left:
                    self._on_show()

            icon.MouseClick += _on_mouse_click
            icon.DoubleClick += lambda _s, _e: self._on_show()
            icon.Visible = True

            self._menu = menu
            self._tokens_item = tokens_item
            self._cost_item = cost_item
            self._cache_item = cache_item
            self._notify_icon = icon
            self._active = True

        ok = self._dispatch(_create)
        if ok:
            self._active = True
        return ok

    def update(self, summary: Dict[str, str]) -> None:
        if not self._active:
            return

        def _apply() -> None:
            if self._notify_icon is None:
                return
            self._notify_icon.Text = summary["tooltip"][:WIN_NOTIFY_TOOLTIP_MAX]
            if self._tokens_item is not None:
                self._tokens_item.Text = summary["tokens_line"]
            if self._cost_item is not None:
                self._cost_item.Text = summary["cost_line"]
            if self._cache_item is not None:
                self._cache_item.Text = summary["cache_line"]

        self._dispatch(_apply)

    def bring_to_front(self) -> None:
        def _activate() -> None:
            native = getattr(self._window, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return
            from System.Windows.Forms import FormWindowState

            if native.WindowState == FormWindowState.Minimized:
                native.WindowState = FormWindowState.Normal
            native.Show()
            native.Activate()
            native.BringToFront()

        self._dispatch(_activate)

    def stop(self) -> None:
        self._active = False

        def _dispose() -> None:
            if self._notify_icon is not None:
                try:
                    self._notify_icon.Visible = False
                    self._notify_icon.Dispose()
                except Exception:
                    pass
                self._notify_icon = None
            if self._menu is not None:
                try:
                    self._menu.Dispose()
                except Exception:
                    pass
                self._menu = None
            self._tokens_item = None
            self._cost_item = None
            self._cache_item = None

        self._dispatch(_dispose)


_COCOA_DELEGATE_CLASS: Any = None


def _get_cocoa_delegate_class() -> Any:
    global _COCOA_DELEGATE_CLASS
    if _COCOA_DELEGATE_CLASS is not None:
        return _COCOA_DELEGATE_CLASS
    import Foundation
    import objc

    class _CodexTokenTrayDelegate(Foundation.NSObject):
        def initWithHandlers_(self, handlers):
            self = objc.super(_CodexTokenTrayDelegate, self).init()
            if self is None:
                return None
            self._handlers = handlers
            return self

        def openWindow_(self, _sender):
            fn = self._handlers.get("show")
            if fn:
                fn()

        def refreshNow_(self, _sender):
            fn = self._handlers.get("refresh")
            if fn:
                fn()

        def quitApp_(self, _sender):
            fn = self._handlers.get("quit")
            if fn:
                fn()

    _COCOA_DELEGATE_CLASS = _CodexTokenTrayDelegate
    return _COCOA_DELEGATE_CLASS


class _CocoaTrayBackend:
    """macOS menu bar status item powered by AppKit NSStatusBar."""

    def __init__(
        self,
        window: Any,
        *,
        on_show: Callable[[], None],
        on_refresh: Callable[[], None],
        on_quit: Callable[[], None],
        icon_candidates: tuple[Path, ...] = (),
    ) -> None:
        self._window = window
        self._on_show = on_show
        self._on_refresh = on_refresh
        self._on_quit = on_quit
        self._icon_candidates = icon_candidates
        self._status_item: Any = None
        self._delegate: Any = None
        self._tokens_item: Any = None
        self._cost_item: Any = None
        self._cache_item: Any = None
        self._active = False

    def _dispatch(self, fn: Callable[[], None]) -> bool:
        try:
            from PyObjCTools import AppHelper

            AppHelper.callAfter(fn)
            return True
        except Exception:
            return False

    def start(self, summary: Dict[str, str]) -> bool:
        if self._active:
            self.update(summary)
            return True

        def _create() -> None:
            if self._status_item is not None:
                return
            import AppKit
            import Foundation

            status_bar = AppKit.NSStatusBar.systemStatusBar()
            status_item = status_bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)
            button = status_item.button()
            if button is not None:
                loaded_icon = False
                for candidate in self._icon_candidates:
                    if candidate.is_file():
                        image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(candidate))
                        if image is not None:
                            image.setSize_(Foundation.NSMakeSize(18.0, 18.0))
                            button.setImage_(image)
                            loaded_icon = True
                            break
                if not loaded_icon:
                    button.setTitle_("CT")
                button.setToolTip_(summary["tooltip"])

            delegate_cls = _get_cocoa_delegate_class()
            delegate = delegate_cls.alloc().initWithHandlers_({
                "show": self._on_show,
                "refresh": self._on_refresh,
                "quit": self._on_quit,
            })

            menu = AppKit.NSMenu.alloc().init()
            menu.setAutoenablesItems_(False)

            tokens_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                summary["tokens_line"], None, ""
            )
            tokens_item.setEnabled_(False)
            cost_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                summary["cost_line"], None, ""
            )
            cost_item.setEnabled_(False)
            cache_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                summary["cache_line"], None, ""
            )
            cache_item.setEnabled_(False)

            open_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "打开主窗口", "openWindow:", ""
            )
            open_item.setTarget_(delegate)
            refresh_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "立即刷新数据", "refreshNow:", ""
            )
            refresh_item.setTarget_(delegate)
            quit_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "退出应用", "quitApp:", ""
            )
            quit_item.setTarget_(delegate)

            menu.addItem_(tokens_item)
            menu.addItem_(cost_item)
            menu.addItem_(cache_item)
            menu.addItem_(AppKit.NSMenuItem.separatorItem())
            menu.addItem_(open_item)
            menu.addItem_(refresh_item)
            menu.addItem_(AppKit.NSMenuItem.separatorItem())
            menu.addItem_(quit_item)

            status_item.setMenu_(menu)
            self._status_item = status_item
            self._delegate = delegate
            self._tokens_item = tokens_item
            self._cost_item = cost_item
            self._cache_item = cache_item
            self._active = True

        ok = self._dispatch(_create)
        if ok:
            self._active = True
        return ok

    def update(self, summary: Dict[str, str]) -> None:
        if not self._active:
            return

        def _apply() -> None:
            if self._status_item is None:
                return
            button = self._status_item.button()
            if button is not None:
                button.setToolTip_(summary["tooltip"])
            if self._tokens_item is not None:
                self._tokens_item.setTitle_(summary["tokens_line"])
            if self._cost_item is not None:
                self._cost_item.setTitle_(summary["cost_line"])
            if self._cache_item is not None:
                self._cache_item.setTitle_(summary["cache_line"])

        self._dispatch(_apply)

    def bring_to_front(self) -> None:
        def _activate() -> None:
            try:
                import AppKit

                AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            except Exception:
                pass

        self._dispatch(_activate)

    def stop(self) -> None:
        self._active = False

        def _dispose() -> None:
            if self._status_item is not None:
                try:
                    import AppKit

                    AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(self._status_item)
                except Exception:
                    pass
                self._status_item = None
            self._delegate = None
            self._tokens_item = None
            self._cost_item = None
            self._cache_item = None

        self._dispatch(_dispose)


class DesktopTrayController:
    """Manage close-to-tray lifecycle, native tray icon, and today usage summary."""

    def __init__(
        self,
        runtime: Any,
        *,
        enabled: bool = False,
        cost_mode_getter: Optional[Callable[[], str]] = None,
        icon_candidates: tuple[Path, ...] = (),
        refresh_interval: float = 30.0,
    ) -> None:
        self._runtime = runtime
        self._window: Any = None
        self._enabled = bool(enabled)
        self._quitting = False
        self._backend: Any = None
        self._cost_mode_getter = cost_mode_getter or (lambda: "after")
        self._icon_candidates = icon_candidates
        self._refresh_interval = max(5.0, float(refresh_interval))
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def quitting(self) -> bool:
        return self._quitting

    @property
    def active(self) -> bool:
        return self._backend is not None and bool(getattr(self._backend, "_active", False))

    def _create_backend(self, window: Any) -> Any:
        if sys.platform == "win32":
            return _WinFormsTrayBackend(
                window,
                on_show=self.show_window,
                on_refresh=self.refresh_now,
                on_quit=self.quit_app,
                icon_candidates=self._icon_candidates,
            )
        if sys.platform == "darwin":
            return _CocoaTrayBackend(
                window,
                on_show=self.show_window,
                on_refresh=self.refresh_now,
                on_quit=self.quit_app,
                icon_candidates=self._icon_candidates,
            )
        return None

    def attach_window(self, window: Any) -> None:
        with self._lock:
            self._window = window
            self._backend = self._create_backend(window)

    def _current_summary(self) -> Dict[str, str]:
        try:
            mode = self._cost_mode_getter() or "after"
        except Exception:
            mode = "after"
        return build_tray_summary(self._runtime.database, cost_mode=mode)

    def _ensure_poller(self) -> None:
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="codex-token-tray-summary",
            daemon=True,
        )
        self._poll_thread.start()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.wait(self._refresh_interval)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            if self._enabled and self.active:
                self.update_summary()

    def start(self) -> bool:
        with self._lock:
            if not self._enabled or self._quitting or self._backend is None:
                return False
            ok = self._backend.start(self._current_summary())
            if ok:
                self._ensure_poller()
            return ok

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._enabled = bool(enabled)
            if self._backend is None or self._quitting:
                return self._enabled
            if self._enabled:
                ok = self._backend.start(self._current_summary())
                if ok:
                    self._ensure_poller()
                return ok
            self._backend.stop()
            return False

    def update_summary(self) -> Dict[str, str]:
        summary = self._current_summary()
        with self._lock:
            if self._backend is not None and self._enabled and self.active:
                self._backend.update(summary)
        return summary

    def notify_stats_changed(self) -> None:
        if self._enabled and self.active:
            self._wake_event.set()

    def should_hide_on_close(self) -> bool:
        with self._lock:
            return self._enabled and self.active and not self._quitting

    def on_window_closing(self) -> Optional[bool]:
        """pywebview window.events.closing handler: return False to cancel close and hide."""
        if self.should_hide_on_close():
            self.update_summary()
            self.hide_window()
            return False
        self.prepare_exit()
        return None

    def show_window(self) -> None:
        window = self._window
        if window is None:
            return
        try:
            window.show()
        except Exception:
            pass
        try:
            window.restore()
        except Exception:
            pass
        if self._backend is not None:
            try:
                self._backend.bring_to_front()
            except Exception:
                pass

    def hide_window(self) -> None:
        window = self._window
        if window is None:
            return
        try:
            window.hide()
        except Exception:
            pass

    def refresh_now(self) -> None:
        def _worker() -> None:
            try:
                self._runtime.service.refresh(force=True)
            except Exception:
                pass
            self.update_summary()

        threading.Thread(target=_worker, name="codex-token-tray-refresh", daemon=True).start()

    def prepare_exit(self) -> None:
        with self._lock:
            self._quitting = True
            self._stop_event.set()
            self._wake_event.set()
            if self._backend is not None:
                try:
                    self._backend.stop()
                except Exception:
                    pass

    def quit_app(self) -> None:
        self.prepare_exit()
        window = self._window
        if window is not None:
            try:
                window.destroy()
            except Exception:
                pass
