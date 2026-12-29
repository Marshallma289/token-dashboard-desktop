"""Native system tray, floating usage popup panel, memory trimming, and OS startup integration.

Uses the native GUI toolkits already loaded by pywebview (WinForms/GDI+ on Windows,
AppKit NSStatusBar/NSPopover on macOS) and Python stdlib (winreg / plistlib / ctypes)
so no additional third-party runtime dependencies or extra WebView processes are introduced.
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

AUTOSTART_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "CodexTokenDashboard"
MACOS_LAUNCH_AGENT_LABEL = "local.codextokendashboard"
WIN_NOTIFY_TOOLTIP_MAX = 63

SINGLE_INSTANCE_APP_ID = "codex-token-dashboard"
SINGLE_INSTANCE_ENDPOINT_FILE = "desktop-instance.json"
SINGLE_INSTANCE_LOCK_FILE = "desktop-instance.lock"
SINGLE_INSTANCE_MAX_MESSAGE_BYTES = 1024

TRAY_PANEL_WIDTH = 376
TRAY_PANEL_HEIGHT = 484
TRAY_PANEL_MARGIN = 10
TRAY_BLUR_CLICK_GRACE_SECONDS = 0.30

TRAY_RANGES: Tuple[Tuple[str, str], ...] = (
    ("today", "今日"),
    ("7d", "7天"),
    ("30d", "30天"),
    ("all", "全部"),
)
TRAY_RANGE_TITLES: Dict[str, str] = {
    "today": "今日趋势",
    "7d": "近 7 天趋势",
    "30d": "近 30 天趋势",
    "all": "全部趋势",
}
TRAY_METRICS: Tuple[Tuple[str, str], ...] = (
    ("tokens", "Token"),
    ("requests", "请求"),
    ("cost", "费用"),
)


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


def format_compact_count(value: Any) -> str:
    try:
        num = max(0, int(value or 0))
    except (TypeError, ValueError):
        return "0"
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M"
    if num >= 10_000:
        return f"{num / 1_000:.1f}K"
    return f"{num:,}"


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


def format_tray_metric_value(metric: str, value: Any) -> str:
    if metric == "cost":
        return format_tray_cost(value)
    if metric == "requests":
        return f"{format_compact_count(value)} 次"
    return format_compact_tokens(value)


def compute_tray_popup_position(
    cursor_x: int,
    cursor_y: int,
    work_left: int,
    work_top: int,
    work_width: int,
    work_height: int,
    panel_w: int = TRAY_PANEL_WIDTH,
    panel_h: int = TRAY_PANEL_HEIGHT,
    margin: int = TRAY_PANEL_MARGIN,
) -> Tuple[int, int]:
    """Compute a clamped popup top-left coordinate anchored cleanly near the tray icon."""
    min_x = work_left + margin
    max_x = max(min_x, work_left + work_width - panel_w - margin)
    x = max(min_x, min(int(cursor_x - panel_w // 2), max_x))

    min_y = work_top + margin
    max_y = max(min_y, work_top + work_height - panel_h - margin)
    work_mid_y = work_top + work_height // 2
    if cursor_y >= work_mid_y:
        # Bottom taskbar (most common on Windows): sit just above the taskbar / cursor.
        preferred_y = min(cursor_y - panel_h - margin, max_y)
        y = max(min_y, min(preferred_y, max_y))
    else:
        # Top taskbar / menu bar: sit just below the top edge.
        preferred_y = max(cursor_y + margin, min_y)
        y = max(min_y, min(preferred_y, max_y))
    return int(x), int(y)


def should_suppress_reopen_after_blur(
    last_hide_mono: float,
    now_mono: float,
    grace_seconds: float = TRAY_BLUR_CLICK_GRACE_SECONDS,
) -> bool:
    """Prevent clicking the tray icon while popup is open from immediately re-opening it."""
    if last_hide_mono <= 0.0:
        return False
    elapsed = now_mono - last_hide_mono
    return 0.0 <= elapsed < grace_seconds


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


# ---------------------------------------------------------------------------
# WebView2 & Process Memory Management Helpers
# ---------------------------------------------------------------------------

def _dispatch_winforms(window: Any, fn: Callable[[], None]) -> bool:
    native = getattr(window, "native", None)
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


def _dispatch_winforms_sync(
    window: Any,
    fn: Callable[[], Any],
    *,
    timeout: float = 5.0,
) -> Tuple[bool, Any]:
    """Execute fn on the WinForms UI thread and return (dispatched_and_finished, result)."""
    native = getattr(window, "native", None)
    if native is None:
        return False, None
    try:
        from System import Action

        if getattr(native, "IsDisposed", False):
            return False, None
        done = threading.Event()
        box: List[Any] = [None]

        def _run() -> None:
            try:
                box[0] = fn()
            except Exception:
                box[0] = False
            finally:
                done.set()

        if getattr(native, "InvokeRequired", False):
            native.BeginInvoke(Action(_run))
            finished = done.wait(timeout)
            return bool(finished), box[0] if finished else None
        _run()
        return True, box[0]
    except Exception:
        return False, None


def _wait_for_pid_exit(pid: int, timeout_ms: int = 3000) -> None:
    if sys.platform != "win32" or pid <= 0:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        # SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(0x00100000, 0, int(pid))
        if handle:
            try:
                kernel32.WaitForSingleObject(handle, int(timeout_ms))
            finally:
                kernel32.CloseHandle(handle)
    except Exception:
        pass


def cleanup_hibernated_webview_data(window: Any) -> bool:
    """Safely remove a private-mode WebView2 user_data_folder after hibernate/exit."""
    form = getattr(window, "native", None)
    if form is None:
        return False
    cache_dir = getattr(form, "_codex_hibernated_cache_dir", None)
    browser_pid = getattr(form, "_codex_hibernated_browser_pid", None)
    owns_dir = bool(getattr(form, "_codex_hibernated_private_mode", False))
    hibernated = bool(getattr(form, "_codex_hibernated", False))
    if not cache_dir or not owns_dir or not hibernated:
        return False
    try:
        pid_int = int(browser_pid) if browser_pid is not None else 0
    except (TypeError, ValueError):
        pid_int = 0
    if pid_int > 0:
        _wait_for_pid_exit(pid_int, timeout_ms=3000)
    target = Path(str(cache_dir))
    # Keep ownership and PID for the shutdown fallback if WebView2 still holds files.
    for attempt in range(6):
        try:
            shutil.rmtree(target)
            break
        except FileNotFoundError:
            try:
                target.lstat()
            except FileNotFoundError:
                break
            except OSError:
                pass
        except OSError:
            pass
        if attempt < 5:
            time.sleep(0.2)
    else:
        return False

    form._codex_hibernated_cache_dir = None
    form._codex_hibernated_browser_pid = None
    form._codex_hibernated_private_mode = False
    return True


def _find_core_webview2(window: Any) -> Any:
    """Locate CoreWebView2 on a pywebview Windows BrowserForm without failing."""
    native = getattr(window, "native", None)
    if native is None or getattr(native, "IsDisposed", False):
        return None
    # Direct path on pywebview EdgeChrome
    browser = getattr(native, "browser", None)
    if browser is not None:
        wv = getattr(browser, "webview", None)
        core = getattr(wv, "CoreWebView2", None) if wv is not None else None
        if core is not None:
            return core
    # Fallback: walk WinForms Controls hierarchy
    try:
        controls = getattr(native, "Controls", None)
        if controls is not None:
            for ctrl in controls:
                core = getattr(ctrl, "CoreWebView2", None)
                if core is not None:
                    return core
                sub = getattr(ctrl, "Controls", None)
                if sub is not None:
                    for child in sub:
                        core = getattr(child, "CoreWebView2", None)
                        if core is not None:
                            return core
    except Exception:
        pass
    return None


def set_webview_memory_low(window: Any, low: bool) -> bool:
    """Hint WebView2 to enter or exit Low MemoryUsageTargetLevel on Windows."""
    if sys.platform != "win32" or window is None:
        return False

    def _apply() -> None:
        core = _find_core_webview2(window)
        if core is None:
            return
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

            target = (
                CoreWebView2MemoryUsageTargetLevel.Low
                if low
                else CoreWebView2MemoryUsageTargetLevel.Normal
            )
            if getattr(core, "MemoryUsageTargetLevel", None) != target:
                core.MemoryUsageTargetLevel = target
        except Exception:
            pass

    return _dispatch_winforms(window, _apply)


def suspend_webview(window: Any) -> bool:
    """Suspend WebView2 renderer when window is hidden to tray to drop GPU/JS RAM."""
    if sys.platform != "win32" or window is None:
        return False

    def _apply() -> None:
        core = _find_core_webview2(window)
        if core is None:
            return
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

            core.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Low
        except Exception:
            pass
        try:
            if not getattr(core, "IsSuspended", False):
                core.TrySuspendAsync()
        except Exception:
            pass

    return _dispatch_winforms(window, _apply)


def resume_webview(window: Any) -> bool:
    """Resume WebView2 renderer and restore normal memory target when showing window."""
    if sys.platform != "win32" or window is None:
        return False

    def _apply() -> None:
        core = _find_core_webview2(window)
        if core is None:
            return
        try:
            core.Resume()
        except Exception:
            pass
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel

            core.MemoryUsageTargetLevel = CoreWebView2MemoryUsageTargetLevel.Normal
        except Exception:
            pass

    return _dispatch_winforms(window, _apply)


def _trim_descendant_working_sets(root_pid: Optional[int] = None) -> int:
    """Trim OS working set pages for every descendant process (e.g. msedgewebview2.exe)."""
    if sys.platform != "win32":
        return 0
    target_root = os.getpid() if root_pid is None else int(root_pid)
    trimmed = 0
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.c_uint32),
                ("cntUsage", ctypes.c_uint32),
                ("th32ProcessID", ctypes.c_uint32),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", ctypes.c_uint32),
                ("cntThreads", ctypes.c_uint32),
                ("th32ParentProcessID", ctypes.c_uint32),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.c_uint32),
                ("szExeFile", ctypes.c_wchar * 260),
            ]

        kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.Process32FirstW.restype = ctypes.c_int
        kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.Process32NextW.restype = ctypes.c_int
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.SetProcessWorkingSetSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
        kernel32.SetProcessWorkingSetSize.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        hsnap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not hsnap or hsnap == ctypes.c_void_p(-1).value:
            return 0
        parents: Dict[int, int] = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            if kernel32.Process32FirstW(hsnap, ctypes.byref(entry)):
                while True:
                    parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                    if not kernel32.Process32NextW(hsnap, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(hsnap)

        tree = {target_root}
        changed = True
        while changed:
            changed = False
            for pid, ppid in parents.items():
                if ppid in tree and pid not in tree:
                    tree.add(pid)
                    changed = True

        # PROCESS_SET_QUOTA (0x0100) | PROCESS_QUERY_INFORMATION (0x0400)
        for pid in tree:
            if pid == target_root:
                continue
            handle = kernel32.OpenProcess(0x0100 | 0x0400, 0, pid)
            if handle:
                try:
                    if kernel32.SetProcessWorkingSetSize(handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1)):
                        trimmed += 1
                finally:
                    kernel32.CloseHandle(handle)
    except Exception:
        return trimmed
    return trimmed


def hibernate_webview(
    window: Any,
    *,
    should_proceed: Optional[Callable[[], bool]] = None,
) -> bool:
    """Dispose the Windows EdgeChrome WebView2 control when hidden to tray to free all child processes.

    Runs synchronously on the UI thread (with a bounded timeout) and re-checks
    ``should_proceed`` on the UI thread right before disposal to eliminate races
    with rapid wake/show calls.
    """
    if sys.platform != "win32" or window is None:
        return False
    form = getattr(window, "native", None)
    if form is None or getattr(form, "IsDisposed", False):
        return False
    if should_proceed is not None and not should_proceed():
        return False
    if getattr(form, "_codex_hibernated", False):
        return True
    browser = getattr(form, "browser", None)
    wv = getattr(browser, "webview", None) if browser is not None else None
    cache_dir = getattr(browser, "user_data_folder", None) if browser is not None else None
    if wv is None or not cache_dir:
        return False

    def _dispose() -> bool:
        try:
            # Re-check on the UI thread right before disposing to prevent blank-window wake race.
            if should_proceed is not None and not should_proceed():
                return False
            if getattr(form, "IsDisposed", False):
                return False
            if getattr(form, "_codex_hibernated", False):
                return True
            cur_browser = getattr(form, "browser", None)
            cur_wv = getattr(cur_browser, "webview", None) if cur_browser is not None else None
            cur_cache = getattr(cur_browser, "user_data_folder", None) if cur_browser is not None else None
            if cur_wv is None or not cur_cache:
                return False

            browser_pid: Optional[int] = None
            core = getattr(cur_wv, "CoreWebView2", None)
            if core is not None:
                try:
                    browser_pid = int(core.BrowserProcessId)
                except Exception:
                    browser_pid = None
                try:
                    core.Stop()
                except Exception:
                    pass

            private_mode = False
            try:
                import webview as _webview

                private_mode = bool(getattr(_webview, "_state", {}).get("private_mode", False))
            except Exception:
                private_mode = False

            form._codex_hibernated_cache_dir = cur_cache
            form._codex_hibernated_browser_pid = browser_pid
            form._codex_hibernated_private_mode = private_mode
            form._codex_hibernated = True

            # Replace pywebview's clear_user_data() so exiting while hibernated waits for the
            # saved BrowserProcessId and removes the owned temp directory without hitting None.
            try:
                cur_browser.clear_user_data = lambda: cleanup_hibernated_webview_data(window)
            except Exception:
                pass

            form.Controls.Remove(cur_wv)
            try:
                cur_wv.Dispose()
            except Exception:
                pass
            return True
        except Exception:
            return False

    dispatched, result = _dispatch_winforms_sync(window, _dispose)
    return bool(dispatched and result)


def restore_hibernated_webview(window: Any) -> bool:
    """Recreate the EdgeChrome WebView2 control after hibernate_webview when showing the window."""
    if sys.platform != "win32" or window is None:
        return False
    form = getattr(window, "native", None)
    if form is None or getattr(form, "IsDisposed", False):
        return False
    if not getattr(form, "_codex_hibernated", False):
        return False

    def _recreate() -> bool:
        try:
            if getattr(form, "IsDisposed", False) or not getattr(form, "_codex_hibernated", False):
                return False
            from webview.platforms.edgechromium import EdgeChrome

            cache_dir = getattr(form, "_codex_hibernated_cache_dir", None)
            if not cache_dir:
                return False
            new_browser = EdgeChrome(form, window, cache_dir)
            form.browser = new_browser
            form.webview = new_browser.webview
            form._codex_hibernated = False
            form._codex_hibernated_browser_pid = None
            form._codex_hibernated_private_mode = False
            try:
                new_browser.webview.Focus()
            except Exception:
                pass
            return True
        except Exception:
            return False

    dispatched, result = _dispatch_winforms_sync(window, _recreate)
    return bool(dispatched and result)


def trim_process_memory(
    database: Any,
    window: Any = None,
    *,
    aggressive: bool = False,
    lower_webview: bool = False,
    trim_children: bool = False,
) -> Dict[str, Any]:
    """Reclaim SQLite caches, Python GC, .NET heap, and OS working set."""
    result: Dict[str, Any] = {"ok": True, "closed_readers": 0, "before": {}, "after": {}}
    if database is not None and hasattr(database, "trim_memory"):
        try:
            result = dict(database.trim_memory(aggressive=aggressive))
        except Exception as err:
            result = {"ok": False, "error": str(err), "before": {}, "after": {}}

    trimmed_children = 0
    if sys.platform == "win32":
        if aggressive:
            try:
                import System  # type: ignore[import-not-found]

                System.GC.Collect()
                System.GC.WaitForPendingFinalizers()
                System.GC.Collect()
            except Exception:
                pass
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.SetProcessWorkingSetSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
            kernel32.SetProcessWorkingSetSize.restype = ctypes.c_int
            handle = kernel32.GetCurrentProcess()
            # SetProcessWorkingSetSize(hProcess, -1, -1) trims unused working set pages safely.
            kernel32.SetProcessWorkingSetSize(
                handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1)
            )
        except Exception:
            pass
        if trim_children:
            trimmed_children = _trim_descendant_working_sets()
        if lower_webview and window is not None:
            set_webview_memory_low(window, True)

    result["trimmed_child_processes"] = trimmed_children
    if database is not None and hasattr(database, "memory_stats"):
        try:
            result["after"] = database.memory_stats()
        except Exception:
            pass
    return result


# ---------------------------------------------------------------------------
# Shared Layout & Palette Spec for Native Floating Tray Panel
# ---------------------------------------------------------------------------

def _tray_palette(theme: str) -> Dict[str, Tuple[int, int, int, int]]:
    """Return RGBA color tuples matching dark or light dashboard aesthetics."""
    if theme == "light":
        return {
            "bg": (248, 250, 252, 255),
            "border": (203, 213, 225, 255),
            "card": (255, 255, 255, 255),
            "card_border": (226, 232, 240, 255),
            "track": (226, 232, 240, 255),
            "pill_active": (37, 99, 235, 255),
            "pill_active_text": (255, 255, 255, 255),
            "pill_hover": (203, 213, 225, 255),
            "text": (15, 23, 42, 255),
            "subtext": (71, 85, 105, 255),
            "muted": (100, 116, 139, 255),
            "accent_cost": (5, 150, 105, 255),
            "accent_req": (217, 119, 6, 255),
            "accent_tok": (37, 99, 235, 255),
            "accent_cache": (124, 58, 237, 255),
            "bar": (59, 130, 246, 210),
            "bar_hover": (29, 78, 216, 255),
            "bar_zero": (226, 232, 240, 255),
            "grid": (226, 232, 240, 180),
            "btn_primary": (37, 99, 235, 255),
            "btn_primary_hover": (29, 78, 216, 255),
            "btn_primary_text": (255, 255, 255, 255),
            "btn_sec": (238, 242, 247, 255),
            "btn_sec_hover": (226, 232, 240, 255),
            "btn_danger_hover": (254, 226, 226, 255),
            "btn_danger_text": (220, 38, 38, 255),
            "dot_codex": (37, 99, 235, 255),
            "dot_agy": (124, 58, 237, 255),
            "dot_hermes": (5, 150, 105, 255),
        }
    return {
        "bg": (19, 26, 36, 255),
        "border": (43, 56, 76, 255),
        "card": (26, 36, 51, 255),
        "card_border": (39, 53, 74, 255),
        "track": (14, 20, 29, 255),
        "pill_active": (59, 130, 246, 255),
        "pill_active_text": (255, 255, 255, 255),
        "pill_hover": (39, 53, 74, 255),
        "text": (237, 242, 247, 255),
        "subtext": (148, 163, 184, 255),
        "muted": (100, 116, 139, 255),
        "accent_cost": (52, 211, 153, 255),
        "accent_req": (251, 191, 36, 255),
        "accent_tok": (96, 165, 250, 255),
        "accent_cache": (167, 139, 250, 255),
        "bar": (96, 165, 250, 205),
        "bar_hover": (147, 197, 253, 255),
        "bar_zero": (36, 50, 69, 255),
        "grid": (46, 61, 82, 160),
        "btn_primary": (37, 99, 235, 255),
        "btn_primary_hover": (59, 130, 246, 255),
        "btn_primary_text": (255, 255, 255, 255),
        "btn_sec": (30, 41, 59, 255),
        "btn_sec_hover": (45, 59, 82, 255),
        "btn_danger_hover": (127, 29, 29, 220),
        "btn_danger_text": (248, 113, 113, 255),
        "dot_codex": (96, 165, 250, 255),
        "dot_agy": (167, 139, 250, 255),
        "dot_hermes": (52, 211, 153, 255),
    }


def _popup_hit_rects() -> Dict[str, Tuple[int, int, int, int]]:
    """Return logical (x, y, w, h) hit rectangles for the 376x484 floating tray panel."""
    rects: Dict[str, Tuple[int, int, int, int]] = {}
    # Range segmented tabs (4 buttons inside track x=182, y=15, w=180, h=28)
    rx, ry, rh = 184, 17, 24
    tab_w = 44
    for idx, (key, _label) in enumerate(TRAY_RANGES):
        rects[f"range:{key}"] = (rx + idx * tab_w, ry, tab_w, rh)
    # Metric segmented tabs (proportional widths inside track x=206, y=224, w=144, h=24)
    metric_widths = {"tokens": 52, "requests": 44, "cost": 44}
    mx, my, mh = 208, 226, 20
    cursor_x = mx
    for key, _label in TRAY_METRICS:
        mw = metric_widths.get(key, 44)
        rects[f"metric:{key}"] = (cursor_x, my, mw, mh)
        cursor_x += mw
    # Chart plot area
    rects["chart"] = (26, 258, 324, 84)
    # Footer buttons (symmetric 14px left/right margins, 6px gaps)
    rects["btn:open"] = (14, 442, 94, 30)
    rects["btn:refresh"] = (114, 442, 54, 30)
    rects["btn:trim"] = (174, 442, 128, 30)
    rects["btn:quit"] = (308, 442, 54, 30)
    return rects


def _windows_dpi_for_point(x: int, y: int, *, fallback_dpi: float = 96.0) -> float:
    """Return the effective DPI for the monitor containing screen point (x, y) on Windows.

    Automatically respects the current process DPI-awareness context (returns 96 when
    DPI-unaware, and the monitor's physical DPI such as 120/144/192 when DPI-aware).
    """
    if sys.platform != "win32":
        return float(fallback_dpi or 96.0)
    try:
        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        user32 = ctypes.windll.user32
        shcore = ctypes.windll.shcore
        hmon = user32.MonitorFromPoint(_POINT(int(x), int(y)), 2)  # MONITOR_DEFAULTTONEAREST
        if hmon:
            dpi_x = ctypes.c_uint(0)
            dpi_y = ctypes.c_uint(0)
            # MDT_EFFECTIVE_DPI = 0
            if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0 and dpi_x.value >= 96:
                return float(dpi_x.value)
    except Exception:
        pass
    try:
        sys_dpi = int(ctypes.windll.user32.GetDpiForSystem())
        if sys_dpi >= 96:
            return float(sys_dpi)
    except Exception:
        pass
    return max(96.0, float(fallback_dpi or 96.0))


def _point_in_rect(px: float, py: float, rect: Tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    return x <= px <= x + w and y <= py <= y + h


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)] + "…"


# ---------------------------------------------------------------------------
# Windows Native WinForms GDI+ Floating Tray Panel + NotifyIcon
# ---------------------------------------------------------------------------

_WINFORMS_POPUP_FORM_CLASS: Any = None


def _get_winforms_popup_form_class() -> Any:
    """Return a cached flicker-free WinForms Form subclass with double buffering enabled."""
    global _WINFORMS_POPUP_FORM_CLASS
    if _WINFORMS_POPUP_FORM_CLASS is not None:
        return _WINFORMS_POPUP_FORM_CLASS

    from System.Windows.Forms import ControlStyles, Form  # type: ignore[import-not-found]

    class _CodexTrayPopupForm(Form):
        def __init__(self) -> None:
            super().__init__()
            self.DoubleBuffered = True
            self.SetStyle(
                ControlStyles.UserPaint
                | ControlStyles.AllPaintingInWmPaint
                | ControlStyles.OptimizedDoubleBuffer
                | ControlStyles.Opaque,
                True,
            )
            self.UpdateStyles()

        def OnPaintBackground(self, _args: Any) -> None:
            # The offscreen bitmap covers the entire client area; suppressing WM_ERASEBKGND eliminates hover flicker.
            pass

    _WINFORMS_POPUP_FORM_CLASS = _CodexTrayPopupForm
    return _WINFORMS_POPUP_FORM_CLASS


class _WinFormsTrayPopup:
    """Zero-WebView, DPI-aware GDI+ floating usage panel modeled after CC Switch."""

    def __init__(
        self,
        *,
        panel_data_loader: Callable[[str], Dict[str, Any]],
        theme_getter: Callable[[], str],
        on_open: Callable[[], None],
        on_refresh: Callable[[], None],
        on_trim: Callable[[], Dict[str, Any]],
        on_quit: Callable[[], None],
    ) -> None:
        self._load_data = panel_data_loader
        self._theme_getter = theme_getter
        self._on_open = on_open
        self._on_refresh = on_refresh
        self._on_trim = on_trim
        self._on_quit = on_quit

        self._form: Any = None
        self._bitmap: Any = None
        self._scale: float = 1.0
        self._range: str = "today"
        self._metric: str = "tokens"
        self._data: Dict[str, Any] = {}
        self._hover_id: Optional[str] = None
        self._hover_bar: int = -1
        self._bar_slots: List[Tuple[float, float]] = []
        self._is_hand_cursor: bool = False
        self._last_hide_mono: float = 0.0
        self._trim_flash_text: Optional[str] = None
        self._trim_flash_until: float = 0.0
        self._hits = _popup_hit_rects()

    @property
    def visible(self) -> bool:
        try:
            return self._form is not None and not self._form.IsDisposed and bool(self._form.Visible)
        except Exception:
            return False

    def _sync_scale_for_point(self, form: Any, x: int, y: int) -> None:
        from System.Drawing import Region, Size  # type: ignore[import-not-found]

        fallback_dpi = getattr(form, "DeviceDpi", 96) or 96
        dpi = _windows_dpi_for_point(x, y, fallback_dpi=float(fallback_dpi))
        new_scale = max(1.0, float(dpi) / 96.0)
        phys_w = int(round(TRAY_PANEL_WIDTH * new_scale))
        phys_h = int(round(TRAY_PANEL_HEIGHT * new_scale))
        needs_resize = (
            abs(new_scale - self._scale) > 1e-3
            or form.ClientSize.Width != phys_w
            or form.ClientSize.Height != phys_h
            or form.Region is None
        )
        if not needs_resize:
            return
        self._scale = new_scale
        form.ClientSize = Size(phys_w, phys_h)
        path = self._rounded_path(0, 0, phys_w, phys_h, 14.0 * self._scale)
        old_region = form.Region
        try:
            form.Region = Region(path)
        finally:
            path.Dispose()
            if old_region is not None:
                try:
                    old_region.Dispose()
                except Exception:
                    pass

    def _ensure_form(self) -> Any:
        if self._form is not None and not getattr(self._form, "IsDisposed", True):
            return self._form

        from System.Windows.Forms import (
            AutoScaleMode,
            Cursor,
            FormBorderStyle,
            FormStartPosition,
        )

        form_cls = _get_winforms_popup_form_class()
        form = form_cls()
        form.FormBorderStyle = getattr(FormBorderStyle, "None")
        form.StartPosition = FormStartPosition.Manual
        form.ShowInTaskbar = False
        form.TopMost = True
        form.KeyPreview = True
        form.AutoScaleMode = getattr(AutoScaleMode, "None")
        cursor = Cursor.Position
        self._sync_scale_for_point(form, cursor.X, cursor.Y)

        form.Paint += self._on_paint
        form.MouseMove += self._on_mouse_move
        form.MouseLeave += self._on_mouse_leave
        form.MouseClick += self._on_mouse_click
        form.Deactivate += self._on_deactivate
        form.KeyDown += self._on_key_down
        self._form = form
        return form

    @staticmethod
    def _rounded_path(x: float, y: float, w: float, h: float, r: float) -> Any:
        from System.Drawing.Drawing2D import GraphicsPath

        path = GraphicsPath()
        d = max(1.0, min(r * 2.0, w, h))
        path.AddArc(float(x), float(y), d, d, 180.0, 90.0)
        path.AddArc(float(x + w - d), float(y), d, d, 270.0, 90.0)
        path.AddArc(float(x + w - d), float(y + h - d), d, d, 0.0, 90.0)
        path.AddArc(float(x), float(y + h - d), d, d, 90.0, 90.0)
        path.CloseFigure()
        return path

    @staticmethod
    def _color(rgba: Tuple[int, int, int, int]) -> Any:
        from System.Drawing import Color

        return Color.FromArgb(rgba[3], rgba[0], rgba[1], rgba[2])

    def _dispose_bitmap(self) -> None:
        if self._bitmap is not None:
            try:
                self._bitmap.Dispose()
            except Exception:
                pass
            self._bitmap = None

    def _on_deactivate(self, _sender: Any, _args: Any) -> None:
        self.hide()

    def _on_key_down(self, _sender: Any, args: Any) -> None:
        from System.Windows.Forms import Keys

        if args.KeyCode == Keys.Escape:
            self.hide()

    def _on_mouse_leave(self, _sender: Any, _args: Any) -> None:
        if self._form is not None and self._is_hand_cursor:
            from System.Windows.Forms import Cursors

            self._form.Cursor = Cursors.Default
            self._is_hand_cursor = False
        if self._hover_id is not None or self._hover_bar != -1:
            self._hover_id = None
            self._hover_bar = -1
            self._redraw()

    def _on_mouse_move(self, _sender: Any, args: Any) -> None:
        from System.Windows.Forms import Cursors

        lx = args.X / self._scale
        ly = args.Y / self._scale
        new_hover: Optional[str] = None
        for key, rect in self._hits.items():
            if key == "chart":
                continue
            if _point_in_rect(lx, ly, rect):
                new_hover = key
                break

        new_bar = -1
        chart_rect = self._hits["chart"]
        if new_hover is None and self._bar_slots and _point_in_rect(lx, ly, chart_rect):
            for idx, (sx0, sx1) in enumerate(self._bar_slots):
                if sx0 <= lx <= sx1:
                    new_bar = idx
                    break

        want_hand = new_hover is not None or new_bar >= 0
        if self._form is not None and want_hand != self._is_hand_cursor:
            self._form.Cursor = Cursors.Hand if want_hand else Cursors.Default
            self._is_hand_cursor = want_hand

        if new_hover != self._hover_id or new_bar != self._hover_bar:
            self._hover_id = new_hover
            self._hover_bar = new_bar
            self._redraw()

    def _on_mouse_click(self, _sender: Any, args: Any) -> None:
        from System.Windows.Forms import MouseButtons

        if args.Button != MouseButtons.Left:
            return
        lx = args.X / self._scale
        ly = args.Y / self._scale
        for key, rect in self._hits.items():
            if key == "chart" or not _point_in_rect(lx, ly, rect):
                continue
            if key.startswith("range:"):
                new_range = key.split(":", 1)[1]
                if new_range != self._range:
                    self._range = new_range
                    self._hover_bar = -1
                    self.refresh_data_async()
                return
            if key.startswith("metric:"):
                new_metric = key.split(":", 1)[1]
                if new_metric != self._metric:
                    self._metric = new_metric
                    self._redraw()
                return
            if key == "btn:open":
                self.hide()
                self._on_open()
                return
            if key == "btn:refresh":
                self._on_refresh()
                self.refresh_data_async()
                return
            if key == "btn:trim":
                self._run_trim_async()
                return
            if key == "btn:quit":
                self.hide()
                self._on_quit()
                return

    def _run_trim_async(self) -> None:
        def _worker() -> None:
            res = self._on_trim()
            after_mb = (res.get("after") or {}).get("working_set_mb")
            before_mb = (res.get("before") or {}).get("working_set_mb")
            if isinstance(before_mb, (int, float)) and isinstance(after_mb, (int, float)):
                freed = max(0.0, before_mb - after_mb)
                flash = f"已释放 -{freed:.0f}M" if freed >= 1.0 else f"已整理 {after_mb:.0f}M"
            else:
                flash = "已释放内存"
            self._trim_flash_text = flash
            self._trim_flash_until = time.monotonic() + 2.5
            fresh = self._safe_load_data(self._range)
            self._dispatch_on_form(lambda: self._apply_data(fresh))

        threading.Thread(target=_worker, name="codex-token-tray-trim", daemon=True).start()

    def _safe_load_data(self, range_key: str) -> Dict[str, Any]:
        try:
            data = self._load_data(range_key)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _dispatch_on_form(self, fn: Callable[[], None]) -> None:
        form = self._form
        if form is None or getattr(form, "IsDisposed", True):
            return
        try:
            from System import Action

            if getattr(form, "InvokeRequired", False):
                form.BeginInvoke(Action(fn))
            else:
                fn()
        except Exception:
            pass

    def _apply_data(self, data: Dict[str, Any]) -> None:
        if data:
            self._data = data
        if self.visible:
            self._redraw()

    def refresh_data_async(self) -> None:
        target_range = self._range

        def _worker() -> None:
            data = self._safe_load_data(target_range)
            if target_range == self._range:
                self._dispatch_on_form(lambda: self._apply_data(data))

        threading.Thread(target=_worker, name="codex-token-tray-panel-data", daemon=True).start()

    def toggle_at_cursor(self) -> None:
        if self.visible:
            self.hide()
            return
        if should_suppress_reopen_after_blur(self._last_hide_mono, time.monotonic()):
            return
        self.show_at_cursor()

    def show_at_cursor(self) -> None:
        from System.Drawing import Point
        from System.Windows.Forms import Cursor, Screen

        form = self._ensure_form()
        cursor = Cursor.Position
        self._sync_scale_for_point(form, cursor.X, cursor.Y)
        screen = Screen.FromPoint(cursor)
        wa = screen.WorkingArea
        phys_w = form.ClientSize.Width
        phys_h = form.ClientSize.Height
        margin = int(round(TRAY_PANEL_MARGIN * self._scale))
        px, py = compute_tray_popup_position(
            cursor.X, cursor.Y, wa.Left, wa.Top, wa.Width, wa.Height,
            panel_w=phys_w, panel_h=phys_h, margin=margin,
        )
        form.Location = Point(px, py)
        if not self._data or self._data.get("range") != self._range:
            self._data = self._safe_load_data(self._range)
        self._hover_id = None
        self._hover_bar = -1
        self._is_hand_cursor = False
        self._render_bitmap()
        form.Show()
        form.Activate()
        form.Invalidate(False)
        form.Update()
        self.refresh_data_async()

    def hide(self) -> None:
        if self._form is not None and not getattr(self._form, "IsDisposed", True):
            try:
                if self._form.Visible:
                    self._form.Hide()
                    self._last_hide_mono = time.monotonic()
            except Exception:
                pass
        self._dispose_bitmap()

    def notify_changed(self) -> None:
        if self.visible:
            self.refresh_data_async()

    def dispose(self) -> None:
        self._dispose_bitmap()
        if self._form is not None:
            try:
                self._form.Close()
                self._form.Dispose()
            except Exception:
                pass
            self._form = None

    def _redraw(self) -> None:
        if not self.visible:
            return
        self._render_bitmap()
        try:
            self._form.Invalidate(False)
            self._form.Update()
        except Exception:
            pass

    def _on_paint(self, _sender: Any, args: Any) -> None:
        from System.Drawing import Rectangle  # type: ignore[import-not-found]

        if self._bitmap is None:
            self._render_bitmap()
        if self._bitmap is not None:
            # Explicit destination Rectangle prevents GDI+ from rescaling the 96-DPI bitmap on high-DPI displays.
            args.Graphics.DrawImage(self._bitmap, Rectangle(0, 0, self._bitmap.Width, self._bitmap.Height))

    def _render_bitmap(self) -> None:
        from System.Drawing import (
            Bitmap,
            Font,
            FontStyle,
            Graphics,
            GraphicsUnit,
            Pen,
            RectangleF,
            SolidBrush,
            StringAlignment,
            StringFormat,
            StringFormatFlags,
            StringTrimming,
        )
        from System.Drawing.Drawing2D import PixelOffsetMode, SmoothingMode
        from System.Drawing.Text import TextRenderingHint

        phys_w = int(round(TRAY_PANEL_WIDTH * self._scale))
        phys_h = int(round(TRAY_PANEL_HEIGHT * self._scale))
        bmp = Bitmap(phys_w, phys_h)
        # Lock bitmap resolution to 96 DPI so ScaleTransform(self._scale, self._scale) is the sole DPI multiplier.
        bmp.SetResolution(96.0, 96.0)
        g = Graphics.FromImage(bmp)
        try:
            g.SmoothingMode = SmoothingMode.AntiAlias
            g.PixelOffsetMode = PixelOffsetMode.HighQuality
            g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit
            g.ScaleTransform(self._scale, self._scale)

            try:
                theme = self._theme_getter() or "dark"
            except Exception:
                theme = "dark"
            pal = _tray_palette(theme)

            def brush(key: str) -> Any:
                return SolidBrush(self._color(pal[key]))

            def pen(key: str, width: float = 1.0) -> Any:
                return Pen(self._color(pal[key]), float(width))

            def fill_round(x: float, y: float, w: float, h: float, r: float, color_key: str, border_key: Optional[str] = None) -> None:
                path = self._rounded_path(x, y, w, h, r)
                b = brush(color_key)
                g.FillPath(b, path)
                b.Dispose()
                if border_key:
                    p = pen(border_key, 1.0)
                    g.DrawPath(p, path)
                    p.Dispose()
                path.Dispose()

            def _make_sf(align: Any, *, trim: bool = False) -> Any:
                sf = StringFormat(StringFormat.GenericTypographic)
                sf.Alignment = align
                sf.LineAlignment = StringAlignment.Center
                sf.FormatFlags = sf.FormatFlags | StringFormatFlags.NoWrap
                if trim:
                    sf.Trimming = StringTrimming.EllipsisCharacter
                return sf

            sf_left = _make_sf(StringAlignment.Near, trim=True)
            sf_center = _make_sf(StringAlignment.Center, trim=False)
            sf_right = _make_sf(StringAlignment.Far, trim=False)

            font_family = "Microsoft YaHei UI"
            # Explicit GraphicsUnit.Pixel guarantees consistent typography across 100%-200%+ Windows DPI scaling.
            f_title = Font(font_family, 13.5, FontStyle.Bold, GraphicsUnit.Pixel)
            f_sec_title = Font(font_family, 12.0, FontStyle.Bold, GraphicsUnit.Pixel)
            f_small = Font(font_family, 11.0, FontStyle.Regular, GraphicsUnit.Pixel)
            f_small_bold = Font(font_family, 11.0, FontStyle.Bold, GraphicsUnit.Pixel)
            f_tiny = Font(font_family, 10.0, FontStyle.Regular, GraphicsUnit.Pixel)
            f_tiny_bold = Font(font_family, 10.0, FontStyle.Bold, GraphicsUnit.Pixel)
            f_kpi_label = Font(font_family, 11.0, FontStyle.Regular, GraphicsUnit.Pixel)
            f_kpi_val = Font(font_family, 18.0, FontStyle.Bold, GraphicsUnit.Pixel)
            f_btn = Font(font_family, 11.5, FontStyle.Bold, GraphicsUnit.Pixel)
            f_btn_reg = Font(font_family, 11.0, FontStyle.Regular, GraphicsUnit.Pixel)

            def draw_txt(txt: str, font: Any, color_key: str, x: float, y: float, w: float, h: float, sf: Any = sf_left) -> None:
                b = brush(color_key)
                g.DrawString(txt, font, b, RectangleF(float(x), float(y), float(w), float(h)), sf)
                b.Dispose()

            # Background & subtle outer border
            g.Clear(self._color(pal["bg"]))
            fill_round(0.5, 0.5, TRAY_PANEL_WIDTH - 1.0, TRAY_PANEL_HEIGHT - 1.0, 14.0, "bg", "border")

            # --- Header ---
            dot_b = brush("accent_tok")
            g.FillEllipse(dot_b, 14.0, 18.0, 8.0, 8.0)
            dot_b.Dispose()
            draw_txt("Codex Token", f_title, "text", 27, 12, 148, 20)
            updated = str(self._data.get("updated_at") or "--:--:--")
            draw_txt(f"更新 {updated}", f_tiny, "muted", 27, 33, 148, 15)

            # Range segmented pill control
            fill_round(182, 15, 180, 28, 8.0, "track", "card_border")
            for key, label in TRAY_RANGES:
                rx, ry, rw, rh = self._hits[f"range:{key}"]
                active = self._range == key
                hovered = self._hover_id == f"range:{key}"
                if active:
                    fill_round(rx, ry, rw, rh, 6.0, "pill_active")
                elif hovered:
                    fill_round(rx, ry, rw, rh, 6.0, "pill_hover")
                draw_txt(
                    label, f_small_bold if active else f_small,
                    "pill_active_text" if active else "subtext",
                    rx, ry, rw, rh, sf_center,
                )

            # --- 2x2 KPI Summary Cards ---
            summary = self._data.get("summary") if isinstance(self._data.get("summary"), Mapping) else {}
            cost_val = summary.get("cost_usd")
            save_val = float(summary.get("cache_savings_usd") or 0.0)
            cost_mode = str(self._data.get("cost_mode") or "after")
            req_cnt = int(summary.get("request_count") or 0)
            tot_tok = int(summary.get("total_tokens") or 0)
            in_tok = int(summary.get("input_tokens") or 0)
            out_tok = int(summary.get("output_tokens") or 0)
            cache_read = int(summary.get("cached_input_tokens") or 0)
            cache_write = int(summary.get("cache_write_input_tokens") or 0)
            cache_rate = summary.get("cache_hit_rate")

            sources = self._data.get("sources") if isinstance(self._data.get("sources"), list) else []
            src_req_sub = " · ".join(
                f"{s.get('label', '')} {format_compact_count(s.get('request_count', 0))}"
                for s in sources[:2]
            ) or "暂无活跃来源"

            cost_sub = (
                f"缓存省 {format_tray_cost(save_val)}"
                if save_val >= 0.001
                else ("折前估算" if cost_mode == "before" else "折后估算")
            )
            cards = [
                (14, 58, "预估费用", format_tray_cost(cost_val), cost_sub, "accent_cost"),
                (193, 58, "请求次数", format_compact_count(req_cnt), src_req_sub, "accent_req"),
                (14, 136, "总 Token", format_compact_tokens(tot_tok),
                 f"入 {format_compact_tokens(in_tok)} · 出 {format_compact_tokens(out_tok)}", "accent_tok"),
                (193, 136, "缓存命中率", format_tray_cache_rate(cache_rate),
                 f"读 {format_compact_tokens(cache_read)} · 写 {format_compact_tokens(cache_write)}", "accent_cache"),
            ]
            for cx, cy, label, value, sub, accent in cards:
                fill_round(cx, cy, 169, 68, 10.0, "card", "card_border")
                # Accent dot aligned with label row
                ab = brush(accent)
                g.FillEllipse(ab, float(cx + 12), float(cy + 14), 6.0, 6.0)
                ab.Dispose()
                draw_txt(label, f_kpi_label, "subtext", cx + 22, cy + 9, 135, 16)
                draw_txt(value, f_kpi_val, "text", cx + 12, cy + 26, 145, 24)
                draw_txt(_truncate_text(sub, 26), f_tiny, "muted", cx + 12, cy + 50, 145, 14)

            # --- Trend Bar Chart Card ---
            fill_round(14, 214, 348, 154, 10.0, "card", "card_border")
            trend = self._data.get("trend") if isinstance(self._data.get("trend"), list) else []
            title_txt = TRAY_RANGE_TITLES.get(self._range, "用量趋势")

            # If hovering a bar, show exact bucket tooltip in title area!
            if 0 <= self._hover_bar < len(trend):
                hb = trend[self._hover_bar]
                hv = hb.get(self._metric, 0)
                header_left = f"{hb.get('key', '')} · {format_tray_metric_value(self._metric, hv)}"
                draw_txt(_truncate_text(header_left, 28), f_small_bold, "accent_tok", 26, 224, 174, 24)
            else:
                draw_txt(title_txt, f_sec_title, "text", 26, 224, 174, 24)

            # Metric switcher pills (proportional widths so "Token" never truncates)
            fill_round(206, 224, 144, 24, 7.0, "track", "card_border")
            for key, label in TRAY_METRICS:
                mx, my, mw, mh = self._hits[f"metric:{key}"]
                active = self._metric == key
                hovered = self._hover_id == f"metric:{key}"
                if active:
                    fill_round(mx, my, mw, mh, 5.0, "pill_active")
                elif hovered:
                    fill_round(mx, my, mw, mh, 5.0, "pill_hover")
                draw_txt(
                    label, f_tiny_bold if active else f_tiny,
                    "pill_active_text" if active else "subtext",
                    mx, my, mw, mh, sf_center,
                )

            # Plot area
            px0, py0, pw, ph = 26.0, 258.0, 324.0, 84.0
            self._bar_slots = []
            values = [float(item.get(self._metric) or 0.0) for item in trend]
            max_val = max(values) if values else 0.0
            if not trend or max_val <= 0.0:
                grid_pen = pen("grid", 1.0)
                g.DrawLine(grid_pen, px0, py0 + ph, px0 + pw, py0 + ph)
                grid_pen.Dispose()
                draw_txt("当前时间范围暂无用量记录", f_small, "muted", px0, py0 + 28, pw, 24, sf_center)
            else:
                grid_pen = pen("grid", 1.0)
                g.DrawLine(grid_pen, px0, py0 + ph, px0 + pw, py0 + ph)
                g.DrawLine(grid_pen, px0, py0 + ph * 0.5, px0 + pw, py0 + ph * 0.5)
                grid_pen.Dispose()
                # Peak label at top-right of plot
                draw_txt(f"峰值 {format_tray_metric_value(self._metric, max_val)}", f_tiny, "muted", px0, py0 - 2, pw, 14, sf_right)
                n_bars = len(trend)
                slot = pw / max(1, n_bars)
                bar_w = max(3.0, min(18.0, slot * 0.64))
                usable_h = ph - 16.0
                for idx, val in enumerate(values):
                    slot_x0 = px0 + idx * slot
                    slot_x1 = slot_x0 + slot
                    bx = slot_x0 + (slot - bar_w) * 0.5
                    if val > 0.0:
                        bh = max(3.0, (val / max_val) * usable_h)
                        by = py0 + ph - bh
                        ckey = "bar_hover" if idx == self._hover_bar else "bar"
                    else:
                        bh = 2.0
                        by = py0 + ph - bh
                        ckey = "bar_zero"
                    self._bar_slots.append((slot_x0, slot_x1))
                    fill_round(bx, by, bar_w, bh, min(3.0, bar_w * 0.4), ckey)

                # X-axis labels: first, mid, last
                first_lbl = str(trend[0].get("label") or "")
                last_lbl = str(trend[-1].get("label") or "")
                draw_txt(first_lbl, f_tiny, "muted", px0, py0 + ph + 4, 72, 15, sf_left)
                if n_bars >= 4:
                    mid_lbl = str(trend[n_bars // 2].get("label") or "")
                    draw_txt(mid_lbl, f_tiny, "muted", px0 + pw * 0.35, py0 + ph + 4, pw * 0.30, 15, sf_center)
                if n_bars >= 2:
                    draw_txt(last_lbl, f_tiny, "muted", px0 + pw - 72, py0 + ph + 4, 72, 15, sf_right)

            # --- Compact Sources & Top Models Strip ---
            fill_round(14, 378, 348, 56, 10.0, "card", "card_border")
            if sources:
                sx = 26.0
                for s in sources[:3]:
                    sk = str(s.get("kind") or "codex")
                    dot_key = "dot_codex" if sk == "codex" else ("dot_agy" if sk == "antigravity" else "dot_hermes")
                    sb = brush(dot_key)
                    g.FillEllipse(sb, sx, 392.0, 6.0, 6.0)
                    sb.Dispose()
                    pill_txt = f"{s.get('label', sk)} {format_compact_tokens(s.get('total_tokens', 0))}"
                    draw_txt(pill_txt, f_small, "text", sx + 10, 386, 96, 18)
                    sx += 108.0
            else:
                draw_txt("来源分布：暂无记录", f_small, "muted", 26, 386, 324, 18)

            top_models = self._data.get("top_models") if isinstance(self._data.get("top_models"), list) else []
            if top_models:
                model_parts = [
                    f"{_truncate_text(str(m.get('model') or ''), 18)} ({format_compact_tokens(m.get('total_tokens', 0))})"
                    for m in top_models[:2]
                ]
                draw_txt("Top 模型：" + " · ".join(model_parts), f_tiny, "subtext", 26, 408, 324, 18)
            else:
                draw_txt("Top 模型：暂无记录", f_tiny, "muted", 26, 408, 324, 18)

            # --- Footer Action Bar ---
            mem_mb = self._data.get("memory_mb")
            if self._trim_flash_text and time.monotonic() < self._trim_flash_until:
                trim_label = self._trim_flash_text
            elif isinstance(mem_mb, (int, float)):
                trim_label = f"释放内存 {mem_mb:.0f}M"
            else:
                trim_label = "释放内存"

            buttons = [
                ("btn:open", "打开主窗口", True, False),
                ("btn:refresh", "刷新", False, False),
                ("btn:trim", trim_label, False, False),
                ("btn:quit", "退出", False, True),
            ]
            for bid, label, is_primary, is_danger in buttons:
                bx, by, bw, bh = self._hits[bid]
                hovered = self._hover_id == bid
                if is_primary:
                    bg_k = "btn_primary_hover" if hovered else "btn_primary"
                    txt_k = "btn_primary_text"
                    fill_round(bx, by, bw, bh, 7.0, bg_k)
                elif is_danger:
                    bg_k = "btn_danger_hover" if hovered else "btn_sec"
                    txt_k = "btn_danger_text" if hovered else "subtext"
                    fill_round(bx, by, bw, bh, 7.0, bg_k, "card_border")
                else:
                    bg_k = "btn_sec_hover" if hovered else "btn_sec"
                    txt_k = "text"
                    fill_round(bx, by, bw, bh, 7.0, bg_k, "card_border")
                draw_txt(label, f_btn if is_primary else f_btn_reg, txt_k, bx, by, bw, bh, sf_center)

            for f in (f_title, f_sec_title, f_small, f_small_bold, f_tiny, f_tiny_bold, f_kpi_label, f_kpi_val, f_btn, f_btn_reg):
                f.Dispose()
            sf_left.Dispose()
            sf_center.Dispose()
            sf_right.Dispose()
        finally:
            g.Dispose()
        old_bmp = self._bitmap
        self._bitmap = bmp
        if old_bmp is not None:
            try:
                old_bmp.Dispose()
            except Exception:
                pass


class _WinFormsTrayBackend:
    """Windows system tray powered by WinForms NotifyIcon + GDI+ floating usage popup."""

    def __init__(
        self,
        window: Any,
        *,
        on_show: Callable[[], None],
        on_refresh: Callable[[], None],
        on_trim: Callable[[], Dict[str, Any]],
        on_quit: Callable[[], None],
        panel_data_loader: Callable[[str], Dict[str, Any]],
        theme_getter: Callable[[], str],
        icon_candidates: tuple[Path, ...] = (),
    ) -> None:
        self._window = window
        self._on_show = on_show
        self._on_refresh = on_refresh
        self._on_trim = on_trim
        self._on_quit = on_quit
        self._icon_candidates = icon_candidates
        self._notify_icon: Any = None
        self._menu: Any = None
        self._tokens_item: Any = None
        self._cost_item: Any = None
        self._cache_item: Any = None
        self._popup = _WinFormsTrayPopup(
            panel_data_loader=panel_data_loader,
            theme_getter=theme_getter,
            on_open=on_show,
            on_refresh=on_refresh,
            on_trim=on_trim,
            on_quit=on_quit,
        )
        self._active = False

    def _dispatch(self, fn: Callable[[], None]) -> bool:
        return _dispatch_winforms(self._window, fn)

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
            panel_item = ToolStripMenuItem("实时用量面板")
            panel_item.Click += lambda _s, _e: self._popup.show_at_cursor()
            tokens_item = ToolStripMenuItem(summary["tokens_line"])
            tokens_item.Enabled = False
            cost_item = ToolStripMenuItem(summary["cost_line"])
            cost_item.Enabled = False
            cache_item = ToolStripMenuItem(summary["cache_line"])
            cache_item.Enabled = False

            open_item = ToolStripMenuItem("打开主窗口")
            open_item.Click += lambda _s, _e: (self._popup.hide(), self._on_show())
            refresh_item = ToolStripMenuItem("立即刷新数据")
            refresh_item.Click += lambda _s, _e: self._on_refresh()
            trim_item = ToolStripMenuItem("释放内存")
            trim_item.Click += lambda _s, _e: threading.Thread(
                target=self._on_trim, name="codex-token-menu-trim", daemon=True
            ).start()
            quit_item = ToolStripMenuItem("退出应用")
            quit_item.Click += lambda _s, _e: (self._popup.hide(), self._on_quit())

            menu.Items.Add(panel_item)
            menu.Items.Add(ToolStripSeparator())
            menu.Items.Add(tokens_item)
            menu.Items.Add(cost_item)
            menu.Items.Add(cache_item)
            menu.Items.Add(ToolStripSeparator())
            menu.Items.Add(open_item)
            menu.Items.Add(refresh_item)
            menu.Items.Add(trim_item)
            menu.Items.Add(ToolStripSeparator())
            menu.Items.Add(quit_item)
            menu.Opening += lambda _s, _e: self._popup.hide()

            icon = NotifyIcon()
            icon.Icon = self._load_icon()
            icon.Text = summary["tooltip"][:WIN_NOTIFY_TOOLTIP_MAX]
            icon.ContextMenuStrip = menu

            def _on_mouse_click(_sender: Any, args: Any) -> None:
                if args.Button == MouseButtons.Left:
                    self._popup.toggle_at_cursor()

            def _on_double_click(_sender: Any, _args: Any) -> None:
                self._popup.hide()
                self._on_show()

            icon.MouseClick += _on_mouse_click
            icon.DoubleClick += _on_double_click
            icon.Visible = True

            self._menu = menu
            self._tokens_item = tokens_item
            self._cost_item = cost_item
            self._cache_item = cache_item
            self._notify_icon = icon
            self._active = True

        dispatched, created = _dispatch_winforms_sync(self._window, _create)
        return bool(dispatched and (created is not False) and self._active)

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
            self._popup.notify_changed()

        self._dispatch(_apply)

    def bring_to_front(self) -> None:
        def _activate() -> bool:
            self._popup.hide()
            native = getattr(self._window, "native", None)
            if native is None or getattr(native, "IsDisposed", False):
                return False
            from System.Windows.Forms import FormWindowState

            was_minimized = native.WindowState == FormWindowState.Minimized
            native.Show()
            hwnd = _extract_win32_hwnd(native)
            if was_minimized:
                _win32_bring_hwnd_to_front(hwnd, restore_minimized=True)
                if native.WindowState == FormWindowState.Minimized:
                    native.WindowState = FormWindowState.Normal
            prev_topmost = bool(getattr(native, "TopMost", False))
            if not prev_topmost:
                try:
                    native.TopMost = True
                except Exception:
                    pass
            try:
                native.Activate()
                native.BringToFront()
                _win32_bring_hwnd_to_front(hwnd, restore_minimized=False)
            finally:
                if not prev_topmost:
                    try:
                        native.TopMost = False
                    except Exception:
                        pass
            return True

        _dispatch_winforms_sync(self._window, _activate, timeout=2.0)

    def stop(self) -> None:
        self._active = False

        def _dispose() -> None:
            self._popup.dispose()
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


# ---------------------------------------------------------------------------
# macOS Native AppKit NSPopover Floating Tray Panel + NSStatusBar
# ---------------------------------------------------------------------------

_COCOA_DELEGATE_CLASS: Any = None
_COCOA_PANEL_VIEW_CLASS: Any = None


def _get_cocoa_panel_view_class() -> Any:
    global _COCOA_PANEL_VIEW_CLASS
    if _COCOA_PANEL_VIEW_CLASS is not None:
        return _COCOA_PANEL_VIEW_CLASS
    import AppKit
    import Foundation
    import objc

    class _CodexTokenTrayPanelView(AppKit.NSView):
        def initWithController_(self, ctrl):
            frame = Foundation.NSMakeRect(0.0, 0.0, float(TRAY_PANEL_WIDTH), float(TRAY_PANEL_HEIGHT))
            self = objc.super(_CodexTokenTrayPanelView, self).initWithFrame_(frame)
            if self is None:
                return None
            self._ctrl = ctrl
            self._hits = _popup_hit_rects()
            return self

        def isFlipped(self):
            return True

        def acceptsFirstMouse_(self, _event):
            return True

        def mouseDown_(self, event):
            pt = self.convertPoint_fromView_(event.locationInWindow(), None)
            self._ctrl.handle_click(float(pt.x), float(pt.y))

        def drawRect_(self, _dirty):
            self._ctrl.draw_cocoa_view(self)

    _COCOA_PANEL_VIEW_CLASS = _CodexTokenTrayPanelView
    return _COCOA_PANEL_VIEW_CLASS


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

        def togglePopover_(self, _sender):
            fn = self._handlers.get("toggle_popover")
            if fn:
                fn()

        def openWindow_(self, _sender):
            fn = self._handlers.get("show")
            if fn:
                fn()

        def refreshNow_(self, _sender):
            fn = self._handlers.get("refresh")
            if fn:
                fn()

        def trimMemory_(self, _sender):
            fn = self._handlers.get("trim")
            if fn:
                fn()

        def quitApp_(self, _sender):
            fn = self._handlers.get("quit")
            if fn:
                fn()

    _COCOA_DELEGATE_CLASS = _CodexTokenTrayDelegate
    return _COCOA_DELEGATE_CLASS


class _CocoaTrayBackend:
    """macOS menu bar status item with CC Switch-style native NSPopover usage panel."""

    def __init__(
        self,
        window: Any,
        *,
        on_show: Callable[[], None],
        on_refresh: Callable[[], None],
        on_trim: Callable[[], Dict[str, Any]],
        on_quit: Callable[[], None],
        panel_data_loader: Callable[[str], Dict[str, Any]],
        theme_getter: Callable[[], str],
        icon_candidates: tuple[Path, ...] = (),
    ) -> None:
        self._window = window
        self._on_show = on_show
        self._on_refresh = on_refresh
        self._on_trim = on_trim
        self._on_quit = on_quit
        self._load_data = panel_data_loader
        self._theme_getter = theme_getter
        self._icon_candidates = icon_candidates
        self._status_item: Any = None
        self._delegate: Any = None
        self._popover: Any = None
        self._panel_view: Any = None
        self._range: str = "today"
        self._metric: str = "tokens"
        self._data: Dict[str, Any] = {}
        self._hits = _popup_hit_rects()
        self._trim_flash_text: Optional[str] = None
        self._trim_flash_until: float = 0.0
        self._active = False

    def _dispatch(self, fn: Callable[[], None]) -> bool:
        try:
            from PyObjCTools import AppHelper

            AppHelper.callAfter(fn)
            return True
        except Exception:
            return False

    def _safe_load_data(self, range_key: str) -> Dict[str, Any]:
        try:
            data = self._load_data(range_key)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _refresh_popover_async(self) -> None:
        target_range = self._range

        def _worker() -> None:
            data = self._safe_load_data(target_range)
            if target_range == self._range:
                def _apply() -> None:
                    if data:
                        self._data = data
                    if self._panel_view is not None:
                        self._panel_view.setNeedsDisplay_(True)

                self._dispatch(_apply)

        threading.Thread(target=_worker, name="codex-token-cocoa-tray-data", daemon=True).start()

    def _toggle_popover(self) -> None:
        if self._popover is None or self._status_item is None:
            self._on_show()
            return
        if self._popover.isShown():
            self._popover.performClose_(None)
            return
        button = self._status_item.button()
        if button is None:
            self._on_show()
            return
        if self._panel_view is not None:
            self._panel_view.setNeedsDisplay_(True)
        import AppKit

        self._popover.showRelativeToRect_ofView_preferredEdge_(button.bounds(), button, AppKit.NSRectEdgeMinY)
        # Never block the macOS main thread on SQLite queries when opening the popover.
        self._refresh_popover_async()

    def handle_click(self, lx: float, ly: float) -> None:
        for key, rect in self._hits.items():
            if key == "chart" or not _point_in_rect(lx, ly, rect):
                continue
            if key.startswith("range:"):
                new_range = key.split(":", 1)[1]
                if new_range != self._range:
                    self._range = new_range
                    self._refresh_popover_async()
                return
            if key.startswith("metric:"):
                new_metric = key.split(":", 1)[1]
                if new_metric != self._metric:
                    self._metric = new_metric
                    if self._panel_view is not None:
                        self._panel_view.setNeedsDisplay_(True)
                return
            if key == "btn:open":
                if self._popover is not None:
                    self._popover.performClose_(None)
                self._on_show()
                return
            if key == "btn:refresh":
                self._on_refresh()
                self._refresh_popover_async()
                return
            if key == "btn:trim":
                def _worker() -> None:
                    res = self._on_trim()
                    after_mb = (res.get("after") or {}).get("working_set_mb")
                    before_mb = (res.get("before") or {}).get("working_set_mb")
                    if isinstance(before_mb, (int, float)) and isinstance(after_mb, (int, float)):
                        freed = max(0.0, before_mb - after_mb)
                        self._trim_flash_text = f"已释放 -{freed:.0f}M" if freed >= 1.0 else f"已整理 {after_mb:.0f}M"
                    else:
                        self._trim_flash_text = "已释放内存"
                    self._trim_flash_until = time.monotonic() + 2.5
                    self._refresh_popover_async()

                threading.Thread(target=_worker, name="codex-token-cocoa-trim", daemon=True).start()
                return
            if key == "btn:quit":
                if self._popover is not None:
                    self._popover.performClose_(None)
                self._on_quit()
                return

    def draw_cocoa_view(self, _view: Any) -> None:
        import AppKit
        import Foundation

        try:
            theme = self._theme_getter() or "dark"
        except Exception:
            theme = "dark"
        pal = _tray_palette(theme)

        def nscolor(key: str) -> Any:
            r, g, b, a = pal[key]
            return AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                r / 255.0, g / 255.0, b / 255.0, a / 255.0
            )

        def fill_round(x: float, y: float, w: float, h: float, r: float, fill_k: str, border_k: Optional[str] = None) -> None:
            rect = Foundation.NSMakeRect(x, y, w, h)
            path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, r, r)
            nscolor(fill_k).setFill()
            path.fill()
            if border_k:
                nscolor(border_k).setStroke()
                path.setLineWidth_(1.0)
                path.stroke()

        def draw_txt(txt: str, size: float, bold: bool, color_k: str, x: float, y: float, w: float, h: float, align: int = 0) -> None:
            font = AppKit.NSFont.boldSystemFontOfSize_(size) if bold else AppKit.NSFont.systemFontOfSize_(size)
            para = AppKit.NSMutableParagraphStyle.alloc().init()
            para.setAlignment_(align)
            para.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
            attrs = {
                AppKit.NSFontAttributeName: font,
                AppKit.NSForegroundColorAttributeName: nscolor(color_k),
                AppKit.NSParagraphStyleAttributeName: para,
            }
            ns_str = Foundation.NSString.stringWithString_(str(txt))
            text_h = size * 1.35
            ty = y + max(0.0, (h - text_h) * 0.5)
            ns_str.drawInRect_withAttributes_(Foundation.NSMakeRect(x, ty, w, text_h + 2.0), attrs)

        fill_round(0.0, 0.0, float(TRAY_PANEL_WIDTH), float(TRAY_PANEL_HEIGHT), 10.0, "bg")

        # Header
        dot = AppKit.NSBezierPath.bezierPathWithOvalInRect_(Foundation.NSMakeRect(14.0, 18.0, 8.0, 8.0))
        nscolor("accent_tok").setFill()
        dot.fill()
        draw_txt("Codex Token", 13.0, True, "text", 27, 12, 148, 20)
        updated = str(self._data.get("updated_at") or "--:--:--")
        draw_txt(f"更新 {updated}", 10.0, False, "muted", 27, 33, 148, 15)

        # Range tabs
        fill_round(182, 15, 180, 28, 8.0, "track", "card_border")
        for key, label in TRAY_RANGES:
            rx, ry, rw, rh = self._hits[f"range:{key}"]
            active = self._range == key
            if active:
                fill_round(rx, ry, rw, rh, 6.0, "pill_active")
            draw_txt(label, 11.0, active, "pill_active_text" if active else "subtext", rx, ry, rw, rh, AppKit.NSTextAlignmentCenter)

        # KPI cards
        summary = self._data.get("summary") if isinstance(self._data.get("summary"), Mapping) else {}
        cost_val = summary.get("cost_usd")
        save_val = float(summary.get("cache_savings_usd") or 0.0)
        cost_mode = str(self._data.get("cost_mode") or "after")
        req_cnt = int(summary.get("request_count") or 0)
        tot_tok = int(summary.get("total_tokens") or 0)
        in_tok = int(summary.get("input_tokens") or 0)
        out_tok = int(summary.get("output_tokens") or 0)
        cache_read = int(summary.get("cached_input_tokens") or 0)
        cache_write = int(summary.get("cache_write_input_tokens") or 0)
        cache_rate = summary.get("cache_hit_rate")
        sources = self._data.get("sources") if isinstance(self._data.get("sources"), list) else []
        src_req_sub = " · ".join(
            f"{s.get('label', '')} {format_compact_count(s.get('request_count', 0))}" for s in sources[:2]
        ) or "暂无活跃来源"
        cost_sub = f"缓存省 {format_tray_cost(save_val)}" if save_val >= 0.001 else ("折前估算" if cost_mode == "before" else "折后估算")

        cards = [
            (14, 58, "预估费用", format_tray_cost(cost_val), cost_sub, "accent_cost"),
            (193, 58, "请求次数", format_compact_count(req_cnt), src_req_sub, "accent_req"),
            (14, 136, "总 Token", format_compact_tokens(tot_tok),
             f"入 {format_compact_tokens(in_tok)} · 出 {format_compact_tokens(out_tok)}", "accent_tok"),
            (193, 136, "缓存命中率", format_tray_cache_rate(cache_rate),
             f"读 {format_compact_tokens(cache_read)} · 写 {format_compact_tokens(cache_write)}", "accent_cache"),
        ]
        for cx, cy, label, value, sub, accent in cards:
            fill_round(cx, cy, 169, 68, 10.0, "card", "card_border")
            cdot = AppKit.NSBezierPath.bezierPathWithOvalInRect_(Foundation.NSMakeRect(cx + 12.0, cy + 14.0, 6.0, 6.0))
            nscolor(accent).setFill()
            cdot.fill()
            draw_txt(label, 11.0, False, "subtext", cx + 22, cy + 9, 135, 16)
            draw_txt(value, 17.5, True, "text", cx + 12, cy + 26, 145, 24)
            draw_txt(sub, 10.0, False, "muted", cx + 12, cy + 50, 145, 14)

        # Trend card
        fill_round(14, 214, 348, 154, 10.0, "card", "card_border")
        draw_txt(TRAY_RANGE_TITLES.get(self._range, "用量趋势"), 11.5, True, "text", 26, 224, 174, 24)
        fill_round(206, 224, 144, 24, 7.0, "track", "card_border")
        for key, label in TRAY_METRICS:
            mx, my, mw, mh = self._hits[f"metric:{key}"]
            active = self._metric == key
            if active:
                fill_round(mx, my, mw, mh, 5.0, "pill_active")
            draw_txt(label, 10.0, active, "pill_active_text" if active else "subtext", mx, my, mw, mh, AppKit.NSTextAlignmentCenter)

        trend = self._data.get("trend") if isinstance(self._data.get("trend"), list) else []
        values = [float(item.get(self._metric) or 0.0) for item in trend]
        max_val = max(values) if values else 0.0
        px0, py0, pw, ph = 26.0, 258.0, 324.0, 84.0
        if not trend or max_val <= 0.0:
            draw_txt("当前时间范围暂无用量记录", 11.0, False, "muted", px0, py0 + 28, pw, 24, AppKit.NSTextAlignmentCenter)
        else:
            draw_txt(f"峰值 {format_tray_metric_value(self._metric, max_val)}", 10.0, False, "muted", px0, py0 - 2, pw, 14, AppKit.NSTextAlignmentRight)
            n_bars = len(trend)
            slot = pw / max(1, n_bars)
            bar_w = max(3.0, min(18.0, slot * 0.64))
            usable_h = ph - 16.0
            for idx, val in enumerate(values):
                bx = px0 + idx * slot + (slot - bar_w) * 0.5
                bh = max(3.0, (val / max_val) * usable_h) if val > 0.0 else 2.0
                by = py0 + ph - bh
                fill_round(bx, by, bar_w, bh, min(3.0, bar_w * 0.4), "bar" if val > 0.0 else "bar_zero")
            draw_txt(str(trend[0].get("label") or ""), 10.0, False, "muted", px0, py0 + ph + 4, 72, 15)
            if n_bars >= 2:
                draw_txt(str(trend[-1].get("label") or ""), 10.0, False, "muted", px0 + pw - 72, py0 + ph + 4, 72, 15, AppKit.NSTextAlignmentRight)

        # Sources & Top Models
        fill_round(14, 378, 348, 56, 10.0, "card", "card_border")
        if sources:
            sx = 26.0
            for s in sources[:3]:
                sk = str(s.get("kind") or "codex")
                dot_key = "dot_codex" if sk == "codex" else ("dot_agy" if sk == "antigravity" else "dot_hermes")
                sdot = AppKit.NSBezierPath.bezierPathWithOvalInRect_(Foundation.NSMakeRect(sx, 392.0, 6.0, 6.0))
                nscolor(dot_key).setFill()
                sdot.fill()
                draw_txt(f"{s.get('label', sk)} {format_compact_tokens(s.get('total_tokens', 0))}", 11.0, False, "text", sx + 10, 386, 96, 18)
                sx += 108.0
        else:
            draw_txt("来源分布：暂无记录", 11.0, False, "muted", 26, 386, 324, 18)

        top_models = self._data.get("top_models") if isinstance(self._data.get("top_models"), list) else []
        if top_models:
            parts = [f"{_truncate_text(str(m.get('model') or ''), 18)} ({format_compact_tokens(m.get('total_tokens', 0))})" for m in top_models[:2]]
            draw_txt("Top 模型：" + " · ".join(parts), 10.0, False, "subtext", 26, 408, 324, 18)
        else:
            draw_txt("Top 模型：暂无记录", 10.0, False, "muted", 26, 408, 324, 18)

        # Footer buttons
        mem_mb = self._data.get("memory_mb")
        if self._trim_flash_text and time.monotonic() < self._trim_flash_until:
            trim_label = self._trim_flash_text
        elif isinstance(mem_mb, (int, float)):
            trim_label = f"释放内存 {mem_mb:.0f}M"
        else:
            trim_label = "释放内存"
        for bid, label, is_primary in (
            ("btn:open", "打开主窗口", True),
            ("btn:refresh", "刷新", False),
            ("btn:trim", trim_label, False),
            ("btn:quit", "退出", False),
        ):
            bx, by, bw, bh = self._hits[bid]
            fill_round(bx, by, bw, bh, 7.0, "btn_primary" if is_primary else "btn_sec", None if is_primary else "card_border")
            draw_txt(label, 10.5, is_primary, "btn_primary_text" if is_primary else "text", bx, by, bw, bh, AppKit.NSTextAlignmentCenter)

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
            delegate_cls = _get_cocoa_delegate_class()
            delegate = delegate_cls.alloc().initWithHandlers_({
                "toggle_popover": self._toggle_popover,
                "show": self._on_show,
                "refresh": self._on_refresh,
                "trim": self._on_trim,
                "quit": self._on_quit,
            })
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
                button.setTarget_(delegate)
                button.setAction_("togglePopover:")

            panel_view_cls = _get_cocoa_panel_view_class()
            panel_view = panel_view_cls.alloc().initWithController_(self)
            vc = AppKit.NSViewController.alloc().init()
            vc.setView_(panel_view)
            popover = AppKit.NSPopover.alloc().init()
            popover.setContentSize_(Foundation.NSMakeSize(float(TRAY_PANEL_WIDTH), float(TRAY_PANEL_HEIGHT)))
            popover.setBehavior_(AppKit.NSPopoverBehaviorTransient)
            popover.setContentViewController_(vc)

            self._status_item = status_item
            self._delegate = delegate
            self._popover = popover
            self._panel_view = panel_view
            self._active = True

        done = threading.Event()

        def _create_wrapper() -> None:
            try:
                _create()
            except Exception:
                self._active = False
            finally:
                done.set()

        if not self._dispatch(_create_wrapper):
            return False
        done.wait(2.0)
        return bool(self._active)

    def update(self, summary: Dict[str, str]) -> None:
        if not self._active:
            return

        def _apply() -> None:
            if self._status_item is None:
                return
            button = self._status_item.button()
            if button is not None:
                button.setToolTip_(summary["tooltip"])
            if self._popover is not None and self._popover.isShown():
                self._refresh_popover_async()

        self._dispatch(_apply)

    def bring_to_front(self) -> None:
        def _activate() -> None:
            try:
                import AppKit

                if self._popover is not None and self._popover.isShown():
                    self._popover.performClose_(None)
                AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            except Exception:
                pass

        self._dispatch(_activate)

    def stop(self) -> None:
        self._active = False

        def _dispose() -> None:
            if self._popover is not None:
                try:
                    self._popover.performClose_(None)
                except Exception:
                    pass
                self._popover = None
            self._panel_view = None
            if self._status_item is not None:
                try:
                    import AppKit

                    AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(self._status_item)
                except Exception:
                    pass
                self._status_item = None
            self._delegate = None

        self._dispatch(_dispose)


# ---------------------------------------------------------------------------
# Tray Lifecycle & Memory-Aware Window Controller
# ---------------------------------------------------------------------------

class DesktopTrayController:
    """Manage close-to-tray lifecycle, CC Switch-style tray panel, and hide-time memory reclaim."""

    def __init__(
        self,
        runtime: Any,
        *,
        enabled: bool = False,
        cost_mode_getter: Optional[Callable[[], str]] = None,
        theme_getter: Optional[Callable[[], str]] = None,
        icon_candidates: tuple[Path, ...] = (),
        refresh_interval: float = 30.0,
        suspend_delay: float = 1.5,
    ) -> None:
        self._runtime = runtime
        self._window: Any = None
        self._enabled = bool(enabled)
        self._quitting = False
        self._backend: Any = None
        self._cost_mode_getter = cost_mode_getter or (lambda: "after")
        self._theme_getter = theme_getter or (lambda: "dark")
        self._icon_candidates = icon_candidates
        self._refresh_interval = max(5.0, float(refresh_interval))
        self._suspend_delay = max(0.0, float(suspend_delay))
        self._suspend_timer: Optional[threading.Timer] = None
        self._hidden = False
        self._visibility_seq = 0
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

    def _current_cost_mode(self) -> str:
        try:
            mode = self._cost_mode_getter()
            return mode if mode in ("before", "after") else "after"
        except Exception:
            return "after"

    def _current_theme(self) -> str:
        try:
            theme = self._theme_getter()
            return theme if theme in ("light", "dark") else "dark"
        except Exception:
            return "dark"

    def load_panel_data(self, range_key: str = "today") -> Dict[str, Any]:
        db = getattr(self._runtime, "database", None)
        if db is None:
            return {}
        mode = self._current_cost_mode()
        if hasattr(db, "tray_panel_data"):
            return db.tray_panel_data(range_key, cost_mode=mode)
        # Fallback for minimal mock databases in tests
        payload = db.dashboard(1) if hasattr(db, "dashboard") else {}
        summary = payload.get("summary") if isinstance(payload, Mapping) else {}
        return {
            "range": range_key,
            "cost_mode": mode,
            "updated_at": time.strftime("%H:%M:%S"),
            "memory_mb": None,
            "summary": dict(summary or {}),
            "sources": [],
            "top_models": [],
            "trend": [],
        }

    def trim_memory_now(self, *, aggressive: bool = True) -> Dict[str, Any]:
        db = getattr(self._runtime, "database", None)
        return trim_process_memory(
            db,
            self._window,
            aggressive=aggressive,
            lower_webview=self._hidden,
            trim_children=True,
        )

    def _create_backend(self, window: Any) -> Any:
        if sys.platform == "win32":
            return _WinFormsTrayBackend(
                window,
                on_show=self.show_window,
                on_refresh=self.refresh_now,
                on_trim=lambda: self.trim_memory_now(aggressive=True),
                on_quit=self.quit_app,
                panel_data_loader=self.load_panel_data,
                theme_getter=self._current_theme,
                icon_candidates=self._icon_candidates,
            )
        if sys.platform == "darwin":
            return _CocoaTrayBackend(
                window,
                on_show=self.show_window,
                on_refresh=self.refresh_now,
                on_trim=lambda: self.trim_memory_now(aggressive=True),
                on_quit=self.quit_app,
                panel_data_loader=self.load_panel_data,
                theme_getter=self._current_theme,
                icon_candidates=self._icon_candidates,
            )
        return None

    def attach_window(self, window: Any) -> None:
        with self._lock:
            self._window = window
            self._backend = self._create_backend(window)

    def _current_summary(self) -> Dict[str, str]:
        return build_tray_summary(self._runtime.database, cost_mode=self._current_cost_mode())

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

    def _cancel_suspend_timer(self) -> None:
        with self._lock:
            timer = self._suspend_timer
            self._suspend_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _schedule_hidden_suspend(self, expected_seq: int) -> None:
        self._cancel_suspend_timer()
        if self._quitting or not self._hidden:
            return

        def _still_valid() -> bool:
            with self._lock:
                return self._hidden and not self._quitting and self._visibility_seq == expected_seq

        def _do_suspend() -> None:
            with self._lock:
                self._suspend_timer = None
                if not self._hidden or self._quitting or self._visibility_seq != expected_seq:
                    return
                window = self._window
            hibernated = (
                hibernate_webview(window, should_proceed=_still_valid)
                if sys.platform == "win32"
                else False
            )
            if not _still_valid():
                return
            if hibernated:
                # Allow msedgewebview2.exe child processes to exit cleanly before trimming.
                time.sleep(0.6)
                if not _still_valid():
                    return
                trim_process_memory(
                    getattr(self._runtime, "database", None),
                    window,
                    aggressive=True,
                    lower_webview=False,
                    trim_children=True,
                )
            else:
                suspend_webview(window)
                trim_process_memory(
                    getattr(self._runtime, "database", None),
                    window,
                    aggressive=True,
                    lower_webview=True,
                    trim_children=True,
                )

        if self._suspend_delay <= 0:
            _do_suspend()
            return
        timer = threading.Timer(self._suspend_delay, _do_suspend)
        timer.daemon = True
        with self._lock:
            self._suspend_timer = timer
        timer.start()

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

    def on_window_minimized(self) -> None:
        """Hint lower memory footprint when the user minimizes the main window."""
        set_webview_memory_low(self._window, True)
        threading.Thread(
            target=lambda: trim_process_memory(
                getattr(self._runtime, "database", None),
                self._window,
                aggressive=False,
                lower_webview=True,
            ),
            name="codex-token-minimize-trim",
            daemon=True,
        ).start()

    def on_window_restored(self) -> None:
        """Restore normal WebView2 memory target when the window is un-minimized."""
        self._cancel_suspend_timer()
        resume_webview(self._window)

    def show_window(self) -> None:
        with self._lock:
            self._hidden = False
            self._visibility_seq += 1
        self._cancel_suspend_timer()
        window = self._window
        if window is None:
            return
        if not restore_hibernated_webview(window):
            resume_webview(window)
        try:
            window.show()
        except Exception:
            pass
        # On Windows, pywebview's restore() unconditionally forces WindowState = Normal
        # (un-maximizing maximized windows). When our WinForms backend is attached to a real
        # native Form, bring_to_front() restores minimized windows via SW_RESTORE instead.
        if not (
            sys.platform == "win32"
            and self._backend is not None
            and getattr(window, "native", None) is not None
        ):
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
        with self._lock:
            self._hidden = True
            self._visibility_seq += 1
            seq = self._visibility_seq
        window = self._window
        if window is None:
            return
        try:
            window.hide()
        except Exception:
            pass
        set_webview_memory_low(window, True)
        self._schedule_hidden_suspend(seq)

    def refresh_now(self) -> None:
        def _worker() -> None:
            try:
                self._runtime.service.refresh(force=True)
            except Exception:
                pass
            self.update_summary()

        threading.Thread(target=_worker, name="codex-token-tray-refresh", daemon=True).start()

    def prepare_exit(self) -> None:
        self._cancel_suspend_timer()
        with self._lock:
            self._quitting = True
            self._hidden = False
            self._visibility_seq += 1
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


# ---------------------------------------------------------------------------
# Single-Instance Lock & Authenticated Loopback Activation IPC
# ---------------------------------------------------------------------------

def _is_plain_local_entry(path: Path, *, directory: bool) -> bool:
    """Return True only when path is a regular local file/directory (no symlink/reparse point)."""
    try:
        entry = path.lstat()
    except OSError:
        return False
    valid_type = stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISREG(entry.st_mode)
    if not valid_type:
        return False
    if getattr(entry, "st_file_attributes", 0) & 0x400:
        return False
    return True


def _extract_win32_hwnd(native: Any) -> int:
    handle = getattr(native, "Handle", None)
    if handle is None:
        return 0
    for getter in (lambda: int(handle.ToInt64()), lambda: int(handle)):
        try:
            value = getter()
            if value:
                return value
        except Exception:
            continue
    return 0


def _allow_set_foreground_window(pid: int) -> bool:
    """Delegate Windows foreground-activation permission from a newly clicked launcher to the running instance."""
    if os.name != "nt" or pid <= 0:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.AllowSetForegroundWindow.argtypes = [ctypes.c_uint32]
        user32.AllowSetForegroundWindow.restype = ctypes.c_int
        return bool(user32.AllowSetForegroundWindow(int(pid)))
    except Exception:
        return False


def _win32_bring_hwnd_to_front(hwnd: int, *, restore_minimized: bool = False) -> bool:
    """Restore a minimized Win32 window (preserving Maximized state) and/or move it to the foreground."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if restore_minimized:
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.ShowWindow.restype = ctypes.c_int
            # SW_RESTORE = 9 restores minimized windows to their prior Maximized or Normal state.
            user32.ShowWindow(ctypes.c_void_p(int(hwnd)), 9)
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int
        return bool(user32.SetForegroundWindow(ctypes.c_void_p(int(hwnd))))
    except Exception:
        return False


def _single_instance_mutex_name(data_dir: Path) -> str:
    canonical = str(data_dir.resolve())
    if os.name == "nt":
        canonical = canonical.casefold()
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"Local\\CodexTokenDashboard-SingleInstance-{digest}"


class DesktopSingleInstance:
    """Ensure only one desktop instance runs per local data directory and wake it on relaunch."""

    def __init__(self, data_dir: Path, *, app_id: str = SINGLE_INSTANCE_APP_ID) -> None:
        self._data_dir = Path(data_dir)
        self._app_id = app_id
        self._token = secrets.token_hex(32)
        self._win_mutex_handle: Optional[int] = None
        self._posix_lock_fd: Optional[int] = None
        self._server_socket: Optional[socket.socket] = None
        self._server_port: Optional[int] = None
        self._server_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._state_lock = threading.RLock()
        self._activate_lock = threading.Lock()
        self._activate_cb: Optional[Callable[[], None]] = None
        self._pending_activate = False
        self._shutting_down = False
        self._owned = False

    @property
    def owned(self) -> bool:
        return self._owned

    @property
    def endpoint_path(self) -> Path:
        return self._data_dir / SINGLE_INSTANCE_ENDPOINT_FILE

    @property
    def lock_path(self) -> Path:
        return self._data_dir / SINGLE_INSTANCE_LOCK_FILE

    @property
    def port(self) -> Optional[int]:
        return self._server_port

    def _try_acquire_lock(self) -> Optional[bool]:
        """Try to acquire an OS-enforced process lock.

        Returns True on ownership, False if another process holds it, or None on
        unexpected OS errors (fail-open so the user is never locked out).
        """
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None

        if os.name == "nt":
            try:
                mutex_name = _single_instance_mutex_name(self._data_dir)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
                kernel32.CreateMutexW.restype = ctypes.c_void_p
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle.restype = ctypes.c_int
                handle = kernel32.CreateMutexW(None, 0, mutex_name)
                err = ctypes.get_last_error()
                if not handle:
                    return False if err == 5 else None
                if err == 183:  # ERROR_ALREADY_EXISTS
                    kernel32.CloseHandle(handle)
                    return False
                self._win_mutex_handle = int(handle)
                return True
            except Exception:
                return None

        try:
            import fcntl
        except ImportError:
            return None

        if not _is_plain_local_entry(self._data_dir, directory=True):
            return None
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd: Optional[int] = None
        try:
            fd = os.open(str(self.lock_path), flags, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._posix_lock_fd = fd
            return True
        except BlockingIOError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            return False
        except OSError as error:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if error.errno in (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)):
                return False
            return None

    def _release_lock(self) -> None:
        if self._win_mutex_handle is not None:
            handle = self._win_mutex_handle
            self._win_mutex_handle = None
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle.restype = ctypes.c_int
                kernel32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass
        if self._posix_lock_fd is not None:
            fd = self._posix_lock_fd
            self._posix_lock_fd = None
            try:
                os.close(fd)
            except OSError:
                pass

    def _write_endpoint(self, port: int) -> None:
        if not _is_plain_local_entry(self._data_dir, directory=True):
            return
        payload = {
            "app": self._app_id,
            "pid": os.getpid(),
            "port": int(port),
            "token": self._token,
        }
        temporary: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self._data_dir, mode="w", encoding="utf-8", delete=False
            ) as handle:
                temporary = Path(handle.name)
                json.dump(payload, handle, separators=(",", ":"))
                handle.flush()
            if os.name != "nt":
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
            temporary.replace(self.endpoint_path)
        except OSError:
            pass
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _read_endpoint(self) -> Optional[Dict[str, Any]]:
        path = self.endpoint_path
        if not _is_plain_local_entry(path, directory=False):
            return None
        try:
            with path.open("rb") as handle:
                raw = handle.read(SINGLE_INSTANCE_MAX_MESSAGE_BYTES + 1)
            if len(raw) > SINGLE_INSTANCE_MAX_MESSAGE_BYTES:
                return None
            data = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        port = data.get("port")
        token = data.get("token")
        if (
            data.get("app") != self._app_id
            or type(pid) is not int
            or pid <= 0
            or type(port) is not int
            or not (1 <= port <= 65535)
            or not isinstance(token, str)
            or len(token) < 16
        ):
            return None
        return {"app": self._app_id, "pid": pid, "port": port, "token": token}

    def _remove_own_endpoint(self) -> None:
        if self._server_port is None:
            return
        current = self._read_endpoint()
        if (
            current is not None
            and current["pid"] == os.getpid()
            and current["port"] == self._server_port
            and hmac.compare_digest(current["token"], self._token)
        ):
            try:
                self.endpoint_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _start_server(self) -> bool:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except OSError:
                    pass
            sock.bind(("127.0.0.1", 0))
            sock.listen(8)
            sock.settimeout(0.25)
            port = int(sock.getsockname()[1])
        except OSError:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            return False

        self._stop_event.clear()
        self._server_socket = sock
        self._server_port = port
        self._write_endpoint(port)
        self._server_thread = threading.Thread(
            target=self._serve_loop,
            name="codex-token-single-instance",
            daemon=True,
        )
        self._server_thread.start()
        return True

    def _serve_loop(self) -> None:
        while not self._stop_event.is_set():
            sock = self._server_socket
            if sock is None:
                break
            try:
                conn, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle_client(conn)
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _invoke_activator(self, callback: Callable[[], None]) -> None:
        done = threading.Event()

        def _runner() -> None:
            try:
                with self._activate_lock:
                    callback()
            except Exception:
                pass
            finally:
                done.set()

        threading.Thread(
            target=_runner,
            name="codex-token-instance-activate",
            daemon=True,
        ).start()
        # Keep the client connected briefly while restoring/foregrounding the window so
        # Windows foreground activation transfer remains effective without risking a hang.
        done.wait(1.5)

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(1.0)
        chunks: List[bytes] = []
        total = 0
        while total < SINGLE_INSTANCE_MAX_MESSAGE_BYTES:
            chunk = conn.recv(SINGLE_INSTANCE_MAX_MESSAGE_BYTES - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if b"\n" in chunk:
                break
        if not chunks:
            return
        raw = b"".join(chunks).split(b"\n", 1)[0]
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(request, dict):
            return
        token = request.get("token")
        action = request.get("action")
        if (
            not isinstance(token, str)
            or not hmac.compare_digest(token, self._token)
            or action not in ("activate", "ping")
        ):
            return

        callback: Optional[Callable[[], None]] = None
        reply: Dict[str, Any]
        with self._state_lock:
            if self._shutting_down:
                reply = {
                    "ok": False,
                    "state": "shutting_down",
                    "pid": os.getpid(),
                    "app": self._app_id,
                }
            elif action == "ping":
                reply = {
                    "ok": True,
                    "state": "ready" if self._activate_cb is not None else "starting",
                    "pid": os.getpid(),
                    "app": self._app_id,
                }
            elif self._activate_cb is None:
                self._pending_activate = True
                reply = {
                    "ok": True,
                    "state": "starting",
                    "pid": os.getpid(),
                    "app": self._app_id,
                }
            else:
                callback = self._activate_cb
                reply = {
                    "ok": True,
                    "state": "ready",
                    "pid": os.getpid(),
                    "app": self._app_id,
                }

        if callback is not None:
            self._invoke_activator(callback)

        encoded = (json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            conn.sendall(encoded)
        except OSError:
            pass

    def _signal_existing(
        self,
        action: str,
        *,
        connect_timeout: float = 0.75,
        read_timeout: float = 2.5,
    ) -> Tuple[bool, str]:
        endpoint = self._read_endpoint()
        if endpoint is None:
            return False, "unavailable"
        if action == "activate":
            _allow_set_foreground_window(endpoint["pid"])
        payload = (
            json.dumps({"action": action, "token": endpoint["token"]}, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        try:
            with socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=connect_timeout) as sock:
                sock.settimeout(read_timeout)
                sock.sendall(payload)
                chunks: List[bytes] = []
                total = 0
                while total < SINGLE_INSTANCE_MAX_MESSAGE_BYTES:
                    chunk = sock.recv(SINGLE_INSTANCE_MAX_MESSAGE_BYTES - total)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if b"\n" in chunk:
                        break
        except OSError:
            return False, "unavailable"

        if not chunks:
            return False, "unavailable"
        raw = b"".join(chunks).split(b"\n", 1)[0]
        try:
            reply = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False, "unavailable"
        if not isinstance(reply, dict) or reply.get("app") != self._app_id:
            return False, "unavailable"
        state = str(reply.get("state") or "")
        if reply.get("ok") is True:
            return True, state or "ready"
        if state == "shutting_down":
            return False, "shutting_down"
        return False, "unavailable"

    def acquire_or_activate(self, *, action: str = "activate", timeout: float = 3.0) -> bool:
        """Acquire primary ownership or wake the existing running instance.

        Returns True when this process owns the single-instance lock and should
        launch the GUI; returns False when an existing instance is already running
        (having been signaled to activate).
        """
        if action not in ("activate", "ping"):
            action = "activate"
        deadline = time.monotonic() + max(0.2, float(timeout))
        shutdown_extended = False

        while True:
            acquired = self._try_acquire_lock()
            if acquired is True:
                self._owned = True
                self._start_server()
                return True
            if acquired is None:
                # Fail-open only on unexpected OS locking failure.
                return True

            ok, state = self._signal_existing(action)
            if ok:
                return False
            if state == "shutting_down" and not shutdown_extended:
                shutdown_extended = True
                deadline = max(deadline, time.monotonic() + 2.5)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)

        # Final lock check in case the previous instance just finished exiting.
        final_attempt = self._try_acquire_lock()
        if final_attempt is True:
            self._owned = True
            self._start_server()
            return True
        if final_attempt is None:
            return True
        return False

    def has_pending_activation(self) -> bool:
        with self._state_lock:
            return self._pending_activate

    def attach_activator(self, callback: Callable[[], None]) -> bool:
        """Attach the window-activation callback and return whether an early activation arrived."""
        with self._state_lock:
            self._activate_cb = callback
            was_pending = self._pending_activate
            self._pending_activate = False
            return was_pending

    def mark_shutting_down(self) -> None:
        with self._state_lock:
            self._shutting_down = True
            self._activate_cb = None
            self._pending_activate = False

    def release(self) -> None:
        self.mark_shutting_down()
        self._stop_event.set()
        sock = self._server_socket
        self._server_socket = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread = self._server_thread
        self._server_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        if self._owned:
            self._remove_own_endpoint()
        self._server_port = None
        self._owned = False
        self._release_lock()
