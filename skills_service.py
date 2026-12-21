"""Dispatch local skills requests without coupling the library to HTTP."""
from __future__ import annotations

from datetime import datetime, timezone
import argparse
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
from typing import Any, Callable, Mapping
from weakref import WeakValueDictionary


_locks = WeakValueDictionary()
_locks_guard = threading.Lock()
AGENTS = ("codex", "hermes", "antigravity", "shared")
_MANAGED_STORAGE_ENTRIES = (
    "skills-library",
    "skills-backup",
    "skills-autosync",
    "skill_data",
    "skill-translations.sqlite3",
)
MAX_BODY = 1024 * 1024
ACTIVITY_LIMIT = 500
_ACTIVITY_BYTES = 128 * 1024
_SOURCE_OPS = frozenset({"local_preview", "archive_preview", "github_preview", "market", "import_selected",
                         "check_updates", "update_preview", "apply_update", "export"})
_BACKUP_OPS = frozenset({"backup_create", "backup_list", "backup_restore", "sync_status", "sync_connect",
                         "sync_push", "sync_pull", "sync_resolve"})
_GITHUB_OPS = frozenset({
    "github_status", "github_connect",
    "github_auth_status", "github_auth_start", "github_auth_poll", "github_auth_logout",
})
_AUTOSYNC_OPS = frozenset({"autosync_status", "autosync_set", "autosync_resume"})
_AUTOMATION_OPS = frozenset({"skill_automation", "github_source", "github_link", "github_discover",
                             "github_link_discovered", "translate_descriptions"})
_CORE_OPS = frozenset({"detail", "history", "root", "install", "disable", "delete", "tags", "rollback",
                       "update", "preset_save", "preset_apply", "preset_delete"})
_READ_OPS = frozenset({"state", "detail", "history", "backup_list", "sync_status", "activity", "activity_export",
                       "autosync_status", "github_source", "github_discover", "skill_automation", "github_auth_status"})
_SHARED_OPS = {"distribute", "migration_preview", "migration_apply"}
OPS = _SHARED_OPS | (_CORE_OPS | _SOURCE_OPS | _BACKUP_OPS | _GITHUB_OPS | _AUTOSYNC_OPS |
       _AUTOMATION_OPS | _READ_OPS | {"install_manager"})
_AUDITED_OPS = OPS - _READ_OPS - {"migration_preview", "local_preview", "archive_preview", "github_preview", "market",
                                  "check_updates", "update_preview", "github_status", "github_auth_start",
                                  "github_auth_poll", "translate_descriptions"}
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_SYNC_OPS_WITH_CONFLICT = frozenset({"sync_push", "sync_pull", "sync_resolve"})
_CONFLICT_CODES = frozenset({"sync_conflict", "sync_conflict_stale"})
_CONFLICT_CHOICES = ("keep_local", "use_remote", "keep_both")
_DISPLAY_NAME = re.compile(r"\w[\w .-]{0,119}\Z")

# Only these trusted codes are used to select public text. Neither str(error)
# nor structured details from handlers are safe to serialize indiscriminately.
_PUBLIC_ERRORS = {
    "cc_invalid": "未找到可读取的 CC Switch 技能记录。请核对 skills 目录及旁边的 cc-switch.db。",
    "shared_conflict": "目标目录已有同名技能或受保护文件。请刷新并核对安装位置。",
    "shared_stale": "技能版本、目录或部署状态已变化，请刷新后重试。",
    "unsafe_path": "Choose a regular local path without links, network drives, or device names.",
    "unsafe_root": "Choose an independent local skill root outside protected directories.",
    "invalid_input": "Check the selected skill and enter a valid local path where requested.",
    "invalid_payload": "Check the action fields and try again.",
    "invalid_request": "Check the action fields and try again.",
    "invalid_skill": "Check that the skill contains a readable UTF-8 SKILL.md.",
    "invalid_url": "Use a supported HTTPS GitHub repository or skill URL.",
    "not_found": "Refresh the library and select an existing skill, preset, or version.",
    "duplicate_id": "Choose a unique skill ID or use the explicit update action.",
    "target_exists": "Check the install root for an existing skill. It was not overwritten.",
    "install_conflict": "A Codex skill with the same name already exists in the global skills directory. Refresh and check the conflicting paths in the skill details.",
    "deployments_active": "Disable affected managed deployments before retrying.",
    "modified": "Local skill files have changed. Preserve your edits before retrying.",
    "external_skill": "External installations are read-only. Import the skill to manage a separate copy.",
    "link_unavailable": "Directory links are unavailable here. Choose copy mode.",
    "recovery_required": "Review pending library recovery before applying another change.",
    "io_error": "Check library directory permissions and available disk space.",
    "source_changed": "The source changed during inspection. Preview it again.",
    "no_skill": "Choose a folder or archive containing a SKILL.md.",
    "limit": "The package exceeds a safety limit. Choose a smaller package.",
    "unsafe_archive": "Choose a valid ZIP archive without links, encryption, or conflicting paths.",
    "invalid_archive": "Choose a valid backup created by the Skill Library.",
    "foreign_backup": "Choose a backup from this agent's library.",
    "foreign_snapshot": "Choose a remote snapshot for this agent's library.",
    "invalid_backup_id": "Select a valid backup from this library.",
    "backup_not_found": "Refresh the backup list and select an existing backup.",
    "invalid_remote": "Use a credential-free Git URL or an absolute local Git repository path.",
    "invalid_sync_config": "Check the saved Git sync settings and reconnect the repository.",
    "confirmation_required": "Confirm this action before continuing.",
    "sync_not_connected": "Connect a Git remote before syncing.",
    "git_unavailable": "Install Git before enabling sync.",
    "git_failed": "Check Git connectivity and repository permissions before retrying.",
    "git_timeout": "Check the Git remote connectivity before retrying.",
    "backup_busy": "Wait for the current backup or sync to finish and retry.",
    "backup_io_failed": "Check available space and backup directory permissions.",
    "sync_conflict": "Local and remote changes conflict. Review both snapshots before retrying.",
    "sync_conflict_stale": "A library changed after confirmation. Review the updated conflict before retrying.",
    "remote_ahead": "Pull the remote snapshot before pushing.",
    "remote_changed": "Fetch the remote changes before pushing again.",
    "remote_missing": "Check that the configured Git branch still exists.",
    "invalid_remote_snapshot": "The remote branch does not contain a usable Skill Library snapshot.",
    "library_changed": "Refresh the current library and retry.",
    "sync_state_not_saved": "The snapshot transferred; check local permissions and verify sync status before retrying.",
    "github_no_gh": "Install the official GitHub CLI, or connect a private repository via SSH.",
    "github_auth_required": "Run gh auth login --hostname github.com, then retry.",
    "github_request_failed": "Check GitHub connectivity and repository access, then retry.",
    "github_create_failed": "Check whether the private repository was created before retrying.",
    "github_not_private": "Select a private GitHub repository.",
    "github_repo_mismatch": "Enter the current GitHub OWNER/REPO and confirm again.",
    "github_no_write": "Select a writable private repository that is not archived or disabled.",
    "github_invalid_repo": "Enter a GitHub repository as OWNER/REPO.",
    "github_account_changed": "Refresh the active GitHub CLI account and confirm the operation again.",
    "github_helper_unavailable": "Update the official GitHub CLI or choose SSH.",
    "github_rate_limited": "GitHub API 配额已用完。请点击右上角「绑定 GitHub」将配额从 60 次/小时提升至 5,000 次/小时，或稍后重试。",
    "network": "无法连接远端服务或请求超时，请检查网络或代理设置后重试。",
    "provider_format": "远端服务暂未返回可读取的数据，可切换榜单或改用关键词搜索后重试。",
    "github_oauth_failed": "GitHub 授权请求失败，请检查网络连接后重试。",
    "github_oauth_expired": "本次授权验证码已过期，请重新发起绑定。",
    "github_oauth_denied": "已取消 GitHub 授权。",
    "github_oauth_unavailable": "未配置 GitHub OAuth 客户端标识，暂无法发起设备码授权。",
    "autosync_busy": "Wait for automatic sync to finish or restart the desktop app.",
    "autosync_io": "Check the automatic sync settings directory and its permissions.",
    "github_version_mismatch": "The local files differ from this GitHub version. Check the branch and skill folder.",
}


class InvalidSkillsRequest(ValueError):
    """Invalid API envelope, or operation/payload rejected by the library."""


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _conflict_details(value: Mapping[str, Any], agent: str) -> dict[str, Any]:
    details = {}
    conflict = value.get("conflict")
    if isinstance(conflict, dict):
        revision, digest, choices = (conflict.get(key) for key in ("remote_revision", "local_digest", "choices"))
        if (_matches(_REVISION, revision) and _matches(_DIGEST, digest) and isinstance(choices, list)
                and 1 <= len(choices) <= len(_CONFLICT_CHOICES) and all(choice in _CONFLICT_CHOICES for choice in choices)
                and len(set(choices)) == len(choices)):
            safe_conflict = {"remote_revision": revision, "local_digest": digest, "choices": list(choices)}
            for key in ("skill_ids", "preset_names"):
                values = conflict.get(key)
                if isinstance(values, list):
                    safe_conflict[key] = [item for item in values[:128] if _matches(_DISPLAY_NAME, item)]
            if type(conflict.get("baseline_available")) is bool:
                safe_conflict["baseline_available"] = conflict["baseline_available"]
            details["conflict"] = safe_conflict
    status = value.get("status")
    if isinstance(status, dict) and status.get("state") == "conflict":
        safe_status: dict[str, Any] = {"state": "conflict"}
        if status.get("branch") == f"skills-{agent}":
            safe_status["branch"] = status["branch"]
        for key in ("connected", "git_available", "remote_checked", "local_changed"):
            data = status.get(key)
            if type(data) is bool or (key == "local_changed" and key in status and data is None):
                safe_status[key] = data
        for key in ("revision", "remote_revision"):
            data = status.get(key)
            if key == "remote_revision" and "conflict" in details and data != details["conflict"][key]:
                continue
            if _matches(_REVISION, data) or (key in status and data is None):
                safe_status[key] = data
        data = status.get("last_synced_at")
        if (isinstance(data, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", data)
                or "last_synced_at" in status and data is None):
            safe_status["last_synced_at"] = data
        details["status"] = safe_status
    return details


class SkillsSyncConflict(InvalidSkillsRequest):
    def __init__(self, code: str, details: dict[str, Any]) -> None:
        super().__init__(_PUBLIC_ERRORS[code])
        self.response = {"ok": False, "error": str(self), "code": code, **details}


def _cli_envelope(value: Any, http_status: int, op: str, agent: str) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("ok") is True:
        return http_status == 200 and value.keys() == {"ok", "result"}
    if value.get("ok") is not False or not isinstance(value.get("error"), str) or not 400 <= http_status < 600:
        return False
    if value.keys() == {"ok", "error"}:
        return True
    code = value.get("code")
    if http_status != 409 or op not in _SYNC_OPS_WITH_CONFLICT or not isinstance(code, str) or code not in _CONFLICT_CODES:
        return False
    return value == {"ok": False, "error": _PUBLIC_ERRORS[code], "code": code, **_conflict_details(value, agent)}


def _public_error(op: str, code: Any = None) -> str:
    if isinstance(code, str) and code in _PUBLIC_ERRORS:
        return _PUBLIC_ERRORS[code]
    if op in _SOURCE_OPS:
        return "Check the skill source and create a new preview before retrying."
    if op in _BACKUP_OPS:
        return "Check the backup or sync settings and retry from the current library state."
    if op in _GITHUB_OPS:
        return "Check the GitHub CLI login and private repository settings before retrying."
    if op in _AUTOSYNC_OPS:
        return "Check the automatic sync settings and current connection before retrying."
    return "Check the selected skill, input, and library permissions before retrying."


def local_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "CodexTokenDashboard"
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CodexTokenDashboard"


def publish_endpoint(data_dir: Path, port: int) -> None:
    """Publish only an ephemeral IPv4 loopback port, never user paths in the record."""
    destination = data_dir / "skills-endpoint.json"
    with tempfile.NamedTemporaryFile(dir=data_dir, mode="w", encoding="utf-8", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump({"port": port}, handle)
            handle.close()
            temporary.replace(destination)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def _local_port(data_dir: Path) -> int | None:
    try:
        path = data_dir / "skills-endpoint.json"
        _plain(path, directory=False)
        with path.open("rb") as file:
            value = json.loads(file.read(128)).get("port")
        if type(value) is int and 1 <= value <= 65535:
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return None


def forget_endpoint(data_dir: Path, port: int) -> None:
    if _local_port(data_dir) == port:
        (data_dir / "skills-endpoint.json").unlink(missing_ok=True)


def _plain(path: Path, *, directory: bool) -> None:
    entry = path.lstat()
    valid_type = stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISREG(entry.st_mode)
    if not valid_type or getattr(entry, "st_file_attributes", 0) & 0x400:
        raise OSError("Activity storage is not a regular local entry")


def activity_file(data_dir: Path, agent: str, *, create: bool = False) -> Path:
    folder = data_dir
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    _plain(folder, directory=True)
    for name in ("skill_data", "activity"):
        folder /= name
        if create:
            folder.mkdir(exist_ok=True)
        _plain(folder, directory=True)
    return folder / f"{agent}.jsonl"


def _read_activity(data_dir: Path, agent: str) -> list[dict[str, str]]:
    try:
        path = activity_file(data_dir, agent)
        _plain(path, directory=False)
        with path.open("rb") as handle:
            raw = handle.read(_ACTIVITY_BYTES + 1)
    except FileNotFoundError:
        return []
    if len(raw) > _ACTIVITY_BYTES:
        return []
    entries = []
    for line in raw.splitlines()[-ACTIVITY_LIMIT:]:
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(item, dict) and item.keys() == {"time", "agent", "op", "result"}
                and all(isinstance(value, str) for value in item.values())
                and item["agent"] == agent and item["op"] in _AUDITED_OPS
                and item["result"] in {"ok", "error"} and _TIME.fullmatch(item["time"])):
            entries.append(item)
    return entries


def _activity_jsonl(entries: list[dict[str, str]]) -> str:
    return "".join(json.dumps(item, separators=(",", ":")) + "\n" for item in entries)


def _record_activity(data_dir: Path, agent: str, op: str, result: str) -> None:
    try:
        path = activity_file(data_dir, agent, create=True)
        entries = _read_activity(data_dir, agent)
        entries.append({"time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "agent": agent, "op": op, "result": result})
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", newline="\n", delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(_activity_jsonl(entries[-ACTIVITY_LIMIT:]))
                handle.close()
                temporary.replace(path)
            finally:
                handle.close()
                temporary.unlink(missing_ok=True)
    except OSError:
        # A log failure must not turn an already applied mutation into a retry.
        pass


def check_dependencies() -> None:
    """Check frozen imports without accessing a live skills workspace."""
    from skills_core import SkillLibrary
    from skills_shared import SharedLibrary
    from skills_sources import handle as handle_sources
    from skills_backup import handle as handle_backup
    from skills_github import handle as handle_github, credential_helper
    from skills_autosync import AutoSyncManager, get_autosync, OPS as autosync_ops
    from skills_translation import TranslationCache
    from skills_upstream import UpstreamWorker

    if autosync_ops != _AUTOSYNC_OPS or not all(callable(value) for value in (
            SkillLibrary, SharedLibrary, handle_sources, handle_backup, handle_github, credential_helper, get_autosync,
            AutoSyncManager.action, AutoSyncManager.start, AutoSyncManager.stop, TranslationCache.translate,
            UpstreamWorker.start, UpstreamWorker.stop)):
        raise RuntimeError("Invalid skills module interfaces")


def _storage_entry_bytes(path: Path) -> int:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return 0
    if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
        return 0
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if not stat.S_ISDIR(st.st_mode):
        return 0
    total = 0
    pending = [path]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(est.st_mode) or bool(getattr(est, "st_file_attributes", 0) & 0x400):
                        continue
                    if stat.S_ISREG(est.st_mode):
                        total += est.st_size
                    elif stat.S_ISDIR(est.st_mode):
                        pending.append(Path(entry.path))
        except OSError:
            continue
    return total


def _remove_storage_entry(path: Path) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        path.unlink()
        return
    if stat.S_ISDIR(st.st_mode) and bool(getattr(st, "st_file_attributes", 0) & 0x400):
        path.rmdir()
        return
    if stat.S_ISREG(st.st_mode):
        try:
            path.unlink()
        except PermissionError:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            path.unlink()
        return

    def _on_exc(func: Any, target: str, exc: BaseException) -> None:
        if isinstance(exc, PermissionError):
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
            return
        raise exc

    shutil.rmtree(path, onexc=_on_exc)


def _swap_directory_link(deploy_path: Path, new_target: Path) -> None:
    from skills_core import link_directory

    stage = Path(tempfile.mkdtemp(prefix=".skill-relocate-", dir=deploy_path.parent))
    staged_old = stage / "old"
    staged_new = stage / "new"
    moved_old = False
    moved_new = False
    try:
        link_directory(new_target, staged_new)
        os.rename(deploy_path, staged_old)
        moved_old = True
        os.rename(staged_new, deploy_path)
        moved_new = True
        if os.name == "nt":
            staged_old.rmdir()
        else:
            staged_old.unlink()
    except BaseException:
        if moved_old and not moved_new:
            try:
                os.rename(staged_old, deploy_path)
            except OSError:
                pass
        if staged_new.exists() or staged_new.is_symlink():
            try:
                if os.name == "nt" and staged_new.is_dir():
                    staged_new.rmdir()
                else:
                    staged_new.unlink()
            except OSError:
                pass
        raise
    finally:
        try:
            stage.rmdir()
        except OSError:
            pass


def _backup_sqlite(source: Path, destination: Path) -> None:
    src = sqlite3.connect(str(source), timeout=10.0)
    try:
        dst = sqlite3.connect(str(destination), timeout=10.0)
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA quick_check(1)").fetchone()
            if not check or str(check[0]).casefold() != "ok":
                raise sqlite3.DatabaseError(f"Database verification failed: {destination}")
        finally:
            dst.close()
    finally:
        src.close()


class SkillsService:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.expanduser().resolve()
        self._autosync = None
        self._upstream = None
        self._translations = None
        key = os.path.normcase(str(self.data_dir))
        with _locks_guard:
            self._lock = _locks.get(key)
            if self._lock is None:
                self._lock = _locks[key] = threading.RLock()

    def storage_settings(self) -> dict[str, Any]:
        with self._lock:
            storage_bytes = sum(_storage_entry_bytes(self.data_dir / name) for name in _MANAGED_STORAGE_ENTRIES)
            shared_skill_count = 0
            linked_deployments = 0
            db_path = self.data_dir / "skills-library" / "library.sqlite3"
            if db_path.is_file():
                try:
                    conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5.0)
                    try:
                        rows = conn.execute("SELECT agent, data FROM agent_state").fetchall()
                    finally:
                        conn.close()
                    for ws_name, raw_data in rows:
                        data = json.loads(raw_data)
                        for rec in (data.get("skills") or {}).values():
                            if rec.get("deleted"):
                                continue
                            if ws_name == "shared":
                                shared_skill_count += 1
                                for dep in (rec.get("targets") or {}).values():
                                    if isinstance(dep, dict) and dep.get("mode") == "link":
                                        linked_deployments += 1
                            else:
                                dep = rec.get("deploy")
                                if isinstance(dep, dict) and dep.get("mode") == "link":
                                    linked_deployments += 1
                except (sqlite3.Error, ValueError, OSError):
                    pass
            return {
                "directory": str(self.data_dir),
                "library_path": str(self.data_dir / "skills-library"),
                "storage_bytes": storage_bytes,
                "shared_skill_count": shared_skill_count,
                "linked_deployments": linked_deployments,
                "is_default": os.path.normcase(str(self.data_dir)) == os.path.normcase(
                    str(local_data_dir().expanduser().resolve())
                ),
            }

    def relocate(
        self,
        directory: Path | str,
        *,
        persist: Callable[[str], Any] | None = None,
        remove_old: bool = True,
    ) -> dict[str, Any]:
        from skills_core import (
            TARGETS,
            SkillLibrary,
            absolute,
            digest,
            encode,
            identity,
            info,
            inside,
            key as path_key,
            linked,
            overlap,
            plain,
        )

        if not isinstance(directory, (Path, str)) or not str(directory).strip():
            raise ValueError("保存目录必须是绝对路径")
        raw_path = Path(directory).expanduser()
        if not raw_path.is_absolute():
            raise ValueError("保存目录必须是绝对路径")
        new_dir = absolute(raw_path)
        plain(new_dir)
        home = absolute(Path.home())
        if new_dir == Path(new_dir.anchor) or inside(home, new_dir):
            raise ValueError("请选择独立的数据目录，不能使用磁盘根目录或用户目录上级")
        for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)") if os.name == "nt" else ():
            if os.environ.get(var) and overlap(new_dir, absolute(os.environ[var])):
                raise ValueError(f"不能使用系统受保护目录：{new_dir}")
        if os.name != "nt":
            for system in ("/etc", "/usr", "/proc", "/dev", "/sys", "/bin", "/sbin", "/lib", "/boot", "/System"):
                if inside(new_dir, Path(system)):
                    raise ValueError(f"不能使用系统受保护目录：{new_dir}")

        probe = new_dir / f".codex-token-skills-write-test-{os.getpid()}-{threading.get_ident()}.tmp"
        try:
            fd = os.open(str(probe), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            probe.unlink()
        except OSError as error:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass
            raise ValueError("保存目录不可写") from error

        with self._lock:
            old_dir = self.data_dir
            if path_key(new_dir) == path_key(old_dir):
                return {
                    "ok": True,
                    "settings": self.storage_settings(),
                    "previous_directory": str(old_dir),
                    "relinked": 0,
                    "skipped_links": [],
                    "old_removed": False,
                    "cleanup_warning": "",
                }
            if overlap(old_dir, new_dir):
                raise ValueError("新目录不能与当前技能库目录重叠")

            old_lib_base = old_dir / "skills-library"
            new_lib_base = new_dir / "skills-library"
            for ws in AGENTS:
                if info(old_lib_base / ws / "pending.jsonl") is not None:
                    raise ValueError(f"存在未完成的技能库事务，请先处理：{ws}")

            forbidden_roots = [
                *(SkillLibrary._default(a) for a in TARGETS),
                *(SkillLibrary._default_home_skills(a) for a in TARGETS),
            ]
            old_db = old_lib_base / "library.sqlite3"
            if old_db.is_file():
                conn = sqlite3.connect(str(old_db), timeout=10.0)
                try:
                    for _, raw_data in conn.execute("SELECT agent, data FROM agent_state").fetchall():
                        data = json.loads(raw_data)
                        if data.get("root"):
                            forbidden_roots.append(absolute(data["root"]))
                        for rec in (data.get("skills") or {}).values():
                            if isinstance(rec.get("deploy"), dict) and rec["deploy"].get("root"):
                                forbidden_roots.append(absolute(rec["deploy"]["root"]))
                            for dep in (rec.get("targets") or {}).values():
                                if isinstance(dep, dict) and dep.get("root"):
                                    forbidden_roots.append(absolute(dep["root"]))
                finally:
                    conn.close()
            if any(overlap(new_lib_base, root) for root in forbidden_roots):
                raise ValueError("新目录不能与任何工具的技能安装目录重叠")

            for name in _MANAGED_STORAGE_ENTRIES:
                if info(new_dir / name) is not None:
                    raise ValueError(f"目标文件夹中已存在 {name}，请选择不含旧技能库的目录")

            autosync = self._autosync
            autosync_was_running = bool(
                autosync is not None and autosync._worker is not None and autosync._worker.is_alive()
            )
            if autosync is not None:
                if not autosync.stop(wait=10):
                    raise RuntimeError("自动同步正在运行，请稍后重试")

            upstream = self._upstream
            upstream_was_running = bool(
                upstream is not None and upstream._thread is not None and upstream._thread.is_alive()
            )
            if upstream is not None:
                upstream.stop()
                if upstream._thread is not None and upstream._thread is not threading.current_thread():
                    upstream._thread.join(timeout=5)

            created_targets: list[Path] = []
            relinked_ops: list[tuple[Path, str]] = []
            skipped_links: list[str] = []
            relinked_count = 0

            translations = self._translations
            trans_lock = translations._lock if translations is not None else None
            if trans_lock is not None:
                trans_lock.acquire()
            try:
                try:
                    # 1. Copy managed entries to new_dir
                    if old_lib_base.exists():
                        new_lib_base.mkdir()
                        created_targets.append(new_lib_base)
                        for child in sorted(old_lib_base.iterdir(), key=lambda p: p.name):
                            if child.name == "library.sqlite3" or child.name.startswith("library.sqlite3-"):
                                continue
                            dest_child = new_lib_base / child.name
                            if child.is_dir():
                                shutil.copytree(child, dest_child, symlinks=False)
                            elif child.is_file():
                                shutil.copy2(child, dest_child)
                        if old_db.is_file():
                            _backup_sqlite(old_db, new_lib_base / "library.sqlite3")

                    for name in ("skills-backup", "skills-autosync", "skill_data"):
                        src_entry = old_dir / name
                        if src_entry.exists():
                            dst_entry = new_dir / name
                            shutil.copytree(src_entry, dst_entry, symlinks=False)
                            created_targets.append(dst_entry)

                    old_trans = old_dir / "skill-translations.sqlite3"
                    if old_trans.is_file():
                        dst_trans = new_dir / "skill-translations.sqlite3"
                        _backup_sqlite(old_trans, dst_trans)
                        created_targets.append(dst_trans)

                    # 2. Repair identities and re-point verified directory links
                    new_db = new_lib_base / "library.sqlite3"
                    if new_db.is_file():
                        conn = sqlite3.connect(str(new_db), isolation_level=None, timeout=10.0)
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            rows = conn.execute("SELECT agent, data FROM agent_state").fetchall()
                            for ws_name, raw_data in rows:
                                data = json.loads(raw_data)
                                changed = False
                                old_files = old_lib_base / ws_name / "files"
                                new_files = new_lib_base / ws_name / "files"
                                for sid, rec in (data.get("skills") or {}).items():
                                    if rec.get("deleted"):
                                        continue
                                    new_skill_dir = new_files / sid
                                    old_skill_dir = old_files / sid
                                    st_new = info(new_skill_dir)
                                    if st_new is not None and stat.S_ISDIR(st_new.st_mode) and not linked(st_new):
                                        if digest(new_skill_dir) == rec.get("digest"):
                                            new_ident = identity(st_new)
                                            if rec.get("identity") != new_ident:
                                                rec["identity"] = new_ident
                                                changed = True

                                    if ws_name == "shared":
                                        deps = list((rec.get("targets") or {}).values())
                                    else:
                                        deps = [rec["deploy"]] if isinstance(rec.get("deploy"), dict) else []

                                    for dep in deps:
                                        if not isinstance(dep, dict) or dep.get("mode") != "link":
                                            continue
                                        deploy_path = Path(dep["root"]) / sid
                                        st_dep = info(deploy_path)
                                        try:
                                            if st_dep is None or not linked(st_dep):
                                                skipped_links.append(str(deploy_path))
                                                continue
                                            actual_target = os.readlink(deploy_path)
                                            if identity(st_dep) != dep.get("identity") or actual_target != dep.get("target"):
                                                skipped_links.append(str(deploy_path))
                                                continue
                                            norm_actual = actual_target.removeprefix("\\\\?\\") if os.name == "nt" else actual_target
                                            if path_key(absolute(norm_actual)) != path_key(old_skill_dir):
                                                skipped_links.append(str(deploy_path))
                                                continue
                                        except (OSError, ValueError):
                                            skipped_links.append(str(deploy_path))
                                            continue

                                        _swap_directory_link(deploy_path, new_skill_dir)
                                        relinked_ops.append((deploy_path, actual_target))
                                        dep["target"] = os.readlink(deploy_path)
                                        dep["identity"] = identity(deploy_path.lstat())
                                        changed = True
                                        relinked_count += 1

                                if changed:
                                    conn.execute(
                                        "INSERT OR REPLACE INTO agent_state VALUES (?, ?)",
                                        (ws_name, encode(data)),
                                    )
                            conn.commit()
                        except BaseException:
                            try:
                                conn.rollback()
                            except sqlite3.Error:
                                pass
                            raise
                        finally:
                            conn.close()

                    # 3. Persist preference before committing in-memory swap
                    if persist is not None:
                        persisted = persist(str(new_dir))
                        if persisted is False:
                            raise RuntimeError("未能保存技能库位置设置")
                except BaseException:
                    for deploy_path, old_raw_target in reversed(relinked_ops):
                        try:
                            restore_target = Path(
                                old_raw_target.removeprefix("\\\\?\\") if os.name == "nt" else old_raw_target
                            )
                            _swap_directory_link(deploy_path, restore_target)
                        except OSError:
                            pass
                    for target in reversed(created_targets):
                        try:
                            _remove_storage_entry(target)
                        except OSError:
                            pass
                    if autosync is not None and autosync_was_running:
                        autosync.start()
                    if upstream is not None and upstream_was_running:
                        upstream.start()
                    raise
            finally:
                if trans_lock is not None:
                    trans_lock.release()

            # 4. Hot-swap in-memory service state
            self.data_dir = new_dir
            self._translations = None
            self._autosync = None
            self._upstream = None
            new_key = os.path.normcase(str(self.data_dir))
            with _locks_guard:
                existing_lock = _locks.get(new_key)
                if existing_lock is None:
                    _locks[new_key] = self._lock
            if autosync_was_running:
                self.autosync.start()
            if upstream_was_running:
                self.upstream.start()

            # 5. Best-effort cleanup of old managed storage entries
            old_removed = False
            cleanup_warning = ""
            if remove_old:
                cleanup_errors: list[str] = []
                removed_any = False
                for name in _MANAGED_STORAGE_ENTRIES:
                    if name == "skills-library" and skipped_links:
                        cleanup_errors.append("存在未验证的旧目录联接，已保留旧 skills-library 目录以免链接失效")
                        continue
                    old_entry = old_dir / name
                    if info(old_entry) is None:
                        continue
                    try:
                        _remove_storage_entry(old_entry)
                        removed_any = True
                    except OSError as error:
                        cleanup_errors.append(f"{name}: {error}")
                if cleanup_errors:
                    cleanup_warning = "部分旧位置文件未能自动清理，请手动删除：" + "；".join(cleanup_errors)
                else:
                    old_removed = removed_any

            return {
                "ok": True,
                "settings": self.storage_settings(),
                "previous_directory": str(old_dir),
                "relinked": relinked_count,
                "skipped_links": skipped_links,
                "old_removed": old_removed,
                "cleanup_warning": cleanup_warning,
            }

    @property
    def autosync(self):
        with self._lock:
            if self._autosync is None:
                from skills_autosync import get_autosync

                self._autosync = get_autosync(self.data_dir)
            return self._autosync

    @property
    def upstream(self):
        with self._lock:
            if self._upstream is None:
                from skills_upstream import UpstreamWorker

                self._upstream = UpstreamWorker(self.data_dir)
            return self._upstream

    def dispatch(self, request: Mapping[str, Any]) -> Any:
        if set(request) != {"agent", "op", "payload"}:
            raise InvalidSkillsRequest("invalid_body")
        agent, op, payload = request["agent"], request["op"], request["payload"]
        if agent not in AGENTS:
            raise InvalidSkillsRequest("invalid_agent")
        if not isinstance(op, str) or op not in OPS:
            raise InvalidSkillsRequest("invalid_operation")
        if not isinstance(payload, dict) or (op in {"state", "activity", "activity_export"} and payload):
            raise InvalidSkillsRequest("invalid_payload")

        if agent == "shared":
            if op not in (_SHARED_OPS | _SOURCE_OPS | _BACKUP_OPS | _GITHUB_OPS | {
                    "state", "distribute", "detail", "history", "rollback", "delete", "tags",
                    "github_source", "github_link", "github_discover", "github_link_discovered",
                    "activity", "activity_export"}):
                raise InvalidSkillsRequest("invalid_operation")
        elif op in _SHARED_OPS:
            raise InvalidSkillsRequest("invalid_operation")

        if op == "translate_descriptions":
            from skills_core import SkillLibrary
            from skills_translation import TranslationCache

            with self._lock:
                if self._translations is None:
                    self._translations = TranslationCache(self.data_dir)
            try:
                return self._translations.translate(SkillLibrary(self.data_dir, agent), payload)
            except (ValueError, OSError) as error:
                raise InvalidSkillsRequest(_public_error(op, getattr(error, "code", None))) from None

        # Source discovery can block on public network requests. The library
        # snapshots its state separately, and confirmation rechecks local bytes
        # and the previous association inside the write transaction.
        if (
            op in {"github_discover", "github_auth_status", "github_auth_start", "github_auth_poll"}
            or (agent == "shared" and op in {"check_updates", "update_preview"})
        ):
            try:
                result = self._dispatch(agent, op, payload)
                if isinstance(result, dict) and result.get("ok") is False:
                    raise InvalidSkillsRequest(_public_error(op, result.get("code")))
                return result
            except InvalidSkillsRequest:
                raise
            except (ValueError, OSError) as error:
                raise InvalidSkillsRequest(_public_error(op, getattr(error, "code", None))) from None

        # Other reads can inspect several files, so they share the write lock too.
        # The lock covers construction and both agents, across server instances.
        with self._lock:
            if op in {"activity", "activity_export"}:
                try:
                    entries = list(reversed(_read_activity(self.data_dir, agent)))
                except OSError:
                    raise InvalidSkillsRequest("Check that the activity directory is a readable local directory.") from None
                if op == "activity":
                    return {"entries": entries}
                return {"filename": f"skills-activity-{agent}.jsonl", "mime_type": "application/x-ndjson",
                        "content": _activity_jsonl(entries)}
            outcome = "error"
            try:
                result = self._dispatch(agent, op, payload)
                if isinstance(result, dict) and result.get("ok") is False:
                    error = result.get("error")
                    code = error.get("code") if isinstance(error, dict) else result.get("code", error)
                    if op in _SYNC_OPS_WITH_CONFLICT and isinstance(code, str) and code in _CONFLICT_CODES:
                        raise SkillsSyncConflict(code, _conflict_details(result, agent))
                    raise InvalidSkillsRequest(_public_error(op, code))
                outcome = "ok"
                return result
            except InvalidSkillsRequest:
                raise
            except (ValueError, OSError) as error:
                raise InvalidSkillsRequest(_public_error(op, getattr(error, "code", None))) from None
            finally:
                if op in _AUDITED_OPS and (op != "root" or "path" in payload):
                    _record_activity(self.data_dir, agent, op, outcome)

    def _dispatch(self, agent: str, op: str, payload: dict[str, Any]) -> Any:
        if op in _AUTOSYNC_OPS:
            return self.autosync.action(agent, op, payload)
        if op in _GITHUB_OPS:
            from skills_github import handle
            return handle(None, op, payload)

        from skills_core import SkillLibrary

        if agent == "shared":
            from skills_shared import SharedLibrary
            lib = SharedLibrary(self.data_dir)
        else:
            lib = SkillLibrary(self.data_dir, agent)
        if op == "state":
            return lib.state()
        if op == "skill_automation":
            from skills_translation import auth_key

            settings = lib.automation(payload or None)
            if payload.get("github_auto") is True:
                self.upstream.request_check(agent)
            return {"settings": settings, "key_available": bool(auth_key()), "upstream": self.upstream.status(agent)}
        if op in {"github_discover", "github_link_discovered"}:
            from skills_upstream import discover_github

            return discover_github(lib, payload, confirm=op == "github_link_discovered")
        if op in {"github_source", "github_link"}:
            from skills_upstream import skill_source

            return skill_source(lib, payload, link=op == "github_link")
        if op in _SOURCE_OPS:
            from skills_sources import handle
            return handle(lib, op, payload)
        if op in _BACKUP_OPS:
            from skills_backup import handle
            return handle(lib, op, payload)
        if op == "install_manager":
            if payload != {"confirm": True} or payload.get("confirm") is not True:
                raise InvalidSkillsRequest(_PUBLIC_ERRORS["confirmation_required"])
            bundled = Path(__file__).resolve().parent / "assets" / "codex-token-skill-manager"
            lib.import_path(bundled, source={"type": "builtin"})
            return lib.action("install", {"id": bundled.name, "mode": "copy"})
        return lib.action(op, payload)


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Call a local Skill Library server; no remote hosts are accepted.")
    parser.add_argument("--port", type=int, help="local HTTP port (default: discovered desktop port, or 8765)")
    parser.add_argument("--agent", required=True, choices=AGENTS)
    parser.add_argument("--op", required=True, choices=sorted(OPS))
    parser.add_argument("--payload-stdin", action="store_true", help="read the JSON object from stdin, not shell arguments")
    parser.add_argument("--apply", action="store_true", help="explicitly allow actions outside the read-only whitelist")
    args = parser.parse_args(argv)

    def emit(value: dict[str, Any]) -> int:
        print(json.dumps(value, separators=(",", ":")))
        return 0 if value.get("ok") is True else 1

    port = args.port if args.port is not None else (_local_port(local_data_dir()) or 8765)
    if not 1 <= port <= 65535:
        return emit({"ok": False, "error": "invalid_port"})
    if args.op not in _READ_OPS and not args.apply:
        return emit({"ok": False, "error": "explicit_apply_required"})
    try:
        raw = sys.stdin.buffer.read(MAX_BODY + 1) if args.payload_stdin else b"{}"
        if len(raw) > MAX_BODY:
            raise ValueError
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError
        if args.op == "skill_automation" and payload and not args.apply:
            return emit({"ok": False, "error": "explicit_apply_required"})
        body = json.dumps({"agent": args.agent, "op": args.op, "payload": payload},
                          ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(body) > MAX_BODY:
            raise ValueError
    except (ValueError, OSError, RecursionError):
        return emit({"ok": False, "error": "invalid_payload"})
    connection = HTTPConnection("127.0.0.1", port, timeout=180)
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        health = json.loads(response.read(256 * 1024))
        if response.status != 200 or not isinstance(health, dict) or health.get("skills_api") != 1:
            raise ValueError
        origin = "http://127.0.0.1" if port == 80 else f"http://127.0.0.1:{port}"
        connection.request("POST", "/api/skills", body=body,
                           headers={"Origin": origin,
                                    "Content-Type": "application/json", "X-Dashboard-Request": "1"})
        response = connection.getresponse()
        if not response.getheader("Content-Type", "").startswith("application/json"):
            raise ValueError
        raw_response = response.read(16 * 1024 * 1024 + 1)
        if len(raw_response) > 16 * 1024 * 1024:
            raise ValueError
        result = json.loads(raw_response)
        if not _cli_envelope(result, response.status, args.op, args.agent):
            raise ValueError
    except (ValueError, OSError, HTTPException, RecursionError):
        return emit({"ok": False, "error": "local_skills_service_unavailable"})
    finally:
        connection.close()
    return emit(result)


if __name__ == "__main__":
    raise SystemExit(cli())
