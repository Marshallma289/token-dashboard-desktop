"""Optional private GitHub backup setup via an existing GitHub CLI login."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import secrets
import shlex
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener


_HOST = "github.com"
_HTTPS = f"https://{_HOST}/"
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_REPO_FIELDS = "{full_name, private, visibility, archived, disabled, permissions: {push: .permissions.push}}"
_GUIDANCE = {
    "login_command": "gh auth login --hostname github.com",
    "ssh_remote": "git@github.com:OWNER/REPO.git",
    "ssh_test_command": "ssh -T git@github.com",
}
_MESSAGES = {
    "github_no_gh": "Install the official GitHub CLI and run gh auth login --hostname github.com, or use a private repository with SSH.",
    "github_auth_required": "Sign in manually with gh auth login --hostname github.com, or use a private repository with SSH.",
    "github_request_failed": "GitHub could not verify the request. Check connectivity and repository access, then retry.",
    "github_create_failed": "GitHub did not confirm creation. Check whether the repository exists before retrying; verify your account can create private repositories.",
    "github_not_private": "Select a private GitHub repository. Public and internal repositories cannot be used here.",
    "github_repo_mismatch": "GitHub returned a different repository. Enter the current OWNER/REPO and confirm again.",
    "github_no_write": "The repository must be writable by the active GitHub account and must not be archived or disabled.",
    "github_invalid_repo": "Enter a GitHub repository as OWNER/REPO.",
    "github_account_changed": "The active GitHub CLI account changed. Refresh the account and confirm the operation again.",
    "github_helper_unavailable": "Update the official GitHub CLI to use its HTTPS credential helper, or choose SSH.",
    "github_oauth_failed": "GitHub authorization failed. Check connectivity and try again.",
    "github_oauth_expired": "The GitHub authorization code expired. Start the sign-in flow again.",
    "github_oauth_denied": "GitHub authorization was canceled.",
    "github_oauth_unavailable": "GitHub OAuth Client ID is not configured.",
    "confirmation_required": "Confirm the exact GitHub repository and operation first.",
    "invalid_request": "Invalid GitHub backup request.",
    "unknown_operation": "Unrecognized GitHub backup operation.",
}

OAUTH_CLIENT_ID = "Ov23liq6J0B55kvqJNb6"
_OAUTH_DEVICE_URL = "https://github.com/login/device/code"
_OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
_OAUTH_USER_URL = "https://api.github.com/user"
_OAUTH_RATE_URL = "https://api.github.com/rate_limit"
_OAUTH_ALLOWED_URLS = frozenset({_OAUTH_DEVICE_URL, _OAUTH_TOKEN_URL, _OAUTH_USER_URL, _OAUTH_RATE_URL})
_OAUTH_FILE = "github-oauth.json"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_oauth_lock = threading.Lock()
_oauth_flows: dict[str, dict] = {}
_oauth_token_cache: str | None = None
_oauth_login_cache: str | None = None
_oauth_loaded = False
_oauth_rate_limit: dict[str, int] | None = None


def _oauth_client_id() -> str:
    return (os.environ.get("CODEX_DASHBOARD_GITHUB_CLIENT_ID") or OAUTH_CLIENT_ID).strip()


def _oauth_path() -> Path:
    from skills_service import local_data_dir

    return local_data_dir() / _OAUTH_FILE


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi_protect(raw: bytes) -> bytes:
    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DataBlob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    out_blob = _DataBlob()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(in_blob), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)
    ):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(blob: bytes) -> bytes:
    buf = ctypes.create_string_buffer(blob, len(blob))
    in_blob = _DataBlob(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    out_blob = _DataBlob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)
    ):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _plain_oauth_file(path: Path) -> bool:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return False
    if getattr(st, "st_file_attributes", 0) & 0x400:
        return False
    return True


def _save_oauth_record(login: str, token: str) -> None:
    global _oauth_token_cache, _oauth_login_cache, _oauth_loaded
    path = _oauth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = token.encode("utf-8")
    if sys.platform == "win32":
        encoded = base64.b64encode(_dpapi_protect(raw)).decode("ascii")
        scheme = "dpapi"
    else:
        encoded = base64.b64encode(raw).decode("ascii")
        scheme = "file0600"
    payload = {
        "version": 1,
        "scheme": scheme,
        "login": login,
        "token_b64": encoded,
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }
    data = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".github-oauth-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            try:
                tmp_path.chmod(0o600)
            except OSError:
                pass
        if path.exists() and not _plain_oauth_file(path):
            raise GitHubError("github_oauth_failed")
        tmp_path.replace(path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise GitHubError("github_oauth_failed") from None
    finally:
        tmp_path.unlink(missing_ok=True)
    with _oauth_lock:
        _oauth_token_cache = token
        _oauth_login_cache = login
        _oauth_loaded = True


def _load_oauth_locked() -> tuple[str | None, str | None]:
    global _oauth_token_cache, _oauth_login_cache, _oauth_loaded
    if _oauth_loaded:
        return _oauth_token_cache, _oauth_login_cache
    _oauth_loaded = True
    _oauth_token_cache = None
    _oauth_login_cache = None
    try:
        path = _oauth_path()
        if not _plain_oauth_file(path):
            return None, None
        raw = path.read_bytes()
        if len(raw) > 16 * 1024:
            return None, None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1:
            return None, None
        login = data.get("login")
        scheme = data.get("scheme")
        token_b64 = data.get("token_b64")
        if not _login_name(login) or not isinstance(token_b64, str) or not token_b64:
            return None, None
        blob = base64.b64decode(token_b64.encode("ascii"), validate=True)
        if scheme == "dpapi":
            if sys.platform != "win32":
                return None, None
            token = _dpapi_unprotect(blob).decode("utf-8")
        elif scheme == "file0600":
            token = blob.decode("utf-8")
        else:
            return None, None
        if not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
            return None, None
        _oauth_token_cache = token
        _oauth_login_cache = login
    except (OSError, ValueError, UnicodeError):
        _oauth_token_cache = None
        _oauth_login_cache = None
    return _oauth_token_cache, _oauth_login_cache


def get_api_token() -> str | None:
    with _oauth_lock:
        token, _ = _load_oauth_locked()
        return token


def invalidate_token(token: str | None = None) -> None:
    global _oauth_token_cache, _oauth_login_cache, _oauth_loaded, _oauth_rate_limit
    with _oauth_lock:
        if token is not None and _oauth_token_cache not in (None, token):
            return
        _oauth_token_cache = None
        _oauth_login_cache = None
        _oauth_rate_limit = None
        _oauth_loaded = True
    try:
        path = _oauth_path()
        if _plain_oauth_file(path):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def clear_oauth_cache() -> None:
    global _oauth_token_cache, _oauth_login_cache, _oauth_loaded, _oauth_rate_limit
    with _oauth_lock:
        _oauth_token_cache = None
        _oauth_login_cache = None
        _oauth_rate_limit = None
        _oauth_loaded = False
        _oauth_flows.clear()


def _parse_int_header(headers, name: str) -> int | None:
    if headers is None:
        return None
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def record_rate_limit(headers) -> dict[str, int] | None:
    global _oauth_rate_limit
    limit = _parse_int_header(headers, "X-RateLimit-Limit")
    remaining = _parse_int_header(headers, "X-RateLimit-Remaining")
    reset = _parse_int_header(headers, "X-RateLimit-Reset")
    if limit is None or remaining is None:
        return None
    info = {"limit": limit, "remaining": remaining, "reset": reset or 0}
    with _oauth_lock:
        _oauth_rate_limit = info
    return dict(info)


class _NoOAuthRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _oauth_http(url: str, *, method: str = "GET", form: dict[str, str] | None = None, token: str | None = None):
    if url not in _OAUTH_ALLOWED_URLS:
        raise GitHubError("github_oauth_failed")
    headers = {"Accept": "application/json", "User-Agent": "SkillLibrary/1.0"}
    data = None
    if form is not None:
        data = urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token and urlsplit(url).hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    opener = build_opener(ProxyHandler(), HTTPSHandler(context=ssl.create_default_context()), _NoOAuthRedirect())
    request = Request(url, data=data, headers=headers, method=method)
    try:
        try:
            response = opener.open(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            status = response.getcode()
            resp_headers = response.headers
            raw = response.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise GitHubError("github_oauth_failed")
            if urlsplit(url).hostname == "api.github.com":
                record_rate_limit(resp_headers)
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeError, RecursionError):
                body = {}
            if not isinstance(body, dict):
                body = {}
            return status, body, resp_headers
    except GitHubError:
        raise
    except (OSError, HTTPException):
        raise GitHubError("github_oauth_failed") from None


def oauth_start() -> dict:
    client_id = _oauth_client_id()
    if not client_id:
        raise GitHubError("github_oauth_unavailable")
    status, body, _ = _oauth_http(_OAUTH_DEVICE_URL, method="POST", form={"client_id": client_id, "scope": ""})
    device_code = body.get("device_code")
    user_code = body.get("user_code")
    verification_uri = body.get("verification_uri")
    expires_in = body.get("expires_in", 900)
    interval = body.get("interval", 5)
    if (
        status != 200
        or not isinstance(device_code, str)
        or not device_code
        or not isinstance(user_code, str)
        or not user_code
        or not isinstance(verification_uri, str)
        or not verification_uri.startswith("https://github.com/")
    ):
        raise GitHubError("github_oauth_failed")
    expires_in = max(60, min(1800, int(expires_in) if isinstance(expires_in, (int, float)) else 900))
    interval = max(1, min(60, int(interval) if isinstance(interval, (int, float)) else 5))
    flow_id = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _oauth_lock:
        for fid, entry in list(_oauth_flows.items()):
            if entry["expires_at"] <= now:
                del _oauth_flows[fid]
        if len(_oauth_flows) >= 8:
            del _oauth_flows[next(iter(_oauth_flows))]
        _oauth_flows[flow_id] = {
            "device_code": device_code,
            "expires_at": now + expires_in,
            "interval": interval,
            "next_poll_at": now + interval,
        }
    return {
        "flow_id": flow_id,
        "user_code": user_code[:32],
        "verification_uri": verification_uri,
        "expires_in": expires_in,
        "interval": interval,
    }


def oauth_poll(payload: dict) -> dict:
    if set(payload) != {"flow_id"} or not isinstance(payload.get("flow_id"), str) or not payload["flow_id"]:
        raise GitHubError("invalid_request")
    flow_id = payload["flow_id"]
    client_id = _oauth_client_id()
    if not client_id:
        raise GitHubError("github_oauth_unavailable")
    now = time.monotonic()
    with _oauth_lock:
        flow = _oauth_flows.get(flow_id)
        if not flow or flow["expires_at"] <= now:
            _oauth_flows.pop(flow_id, None)
            return {"status": "expired"}
        if now < flow["next_poll_at"]:
            return {"status": "pending", "interval": flow["interval"]}
        device_code = flow["device_code"]
        interval = flow["interval"]
        flow["next_poll_at"] = now + interval
    status, body, _ = _oauth_http(
        _OAUTH_TOKEN_URL,
        method="POST",
        form={
            "client_id": client_id,
            "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        },
    )
    if status != 200:
        raise GitHubError("github_oauth_failed")
    err = body.get("error")
    if err == "authorization_pending":
        return {"status": "pending", "interval": interval}
    if err == "slow_down":
        new_interval = body.get("interval")
        bumped = max(interval + 5, int(new_interval) if isinstance(new_interval, (int, float)) else interval + 5)
        bumped = min(60, bumped)
        with _oauth_lock:
            if flow_id in _oauth_flows:
                _oauth_flows[flow_id]["interval"] = bumped
                _oauth_flows[flow_id]["next_poll_at"] = time.monotonic() + bumped
        return {"status": "slow_down", "interval": bumped}
    if err == "expired_token":
        with _oauth_lock:
            _oauth_flows.pop(flow_id, None)
        return {"status": "expired"}
    if err == "access_denied":
        with _oauth_lock:
            _oauth_flows.pop(flow_id, None)
        return {"status": "denied"}
    access_token = body.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise GitHubError("github_oauth_failed")
    with _oauth_lock:
        _oauth_flows.pop(flow_id, None)
    user_status, user_body, user_headers = _oauth_http(_OAUTH_USER_URL, token=access_token)
    login = user_body.get("login") if user_status == 200 else None
    if not _login_name(login):
        raise GitHubError("github_oauth_failed")
    _save_oauth_record(login, access_token)
    rate_limit = record_rate_limit(user_headers)
    if rate_limit is None:
        with _oauth_lock:
            rate_limit = dict(_oauth_rate_limit) if _oauth_rate_limit else None
    return {"status": "authorized", "login": login, "rate_limit": rate_limit}


def oauth_status(payload: dict) -> dict:
    global _oauth_rate_limit
    if set(payload) - {"refresh"} or ("refresh" in payload and type(payload["refresh"]) is not bool):
        raise GitHubError("invalid_request")
    refresh = payload.get("refresh", False)
    with _oauth_lock:
        token, login = _load_oauth_locked()
        rate_limit = dict(_oauth_rate_limit) if _oauth_rate_limit else None
    token_invalid = False
    if refresh:
        try:
            status, body, headers = _oauth_http(_OAUTH_RATE_URL, token=token)
            if status == 401 and token:
                invalidate_token(token)
                token, login = None, None
                token_invalid = True
                status, body, headers = _oauth_http(_OAUTH_RATE_URL)
            if status == 200:
                rl = record_rate_limit(headers)
                if rl is None:
                    core = (body.get("resources") or {}).get("core") if isinstance(body.get("resources"), dict) else None
                    if not isinstance(core, dict):
                        core = body.get("rate") if isinstance(body.get("rate"), dict) else None
                    if isinstance(core, dict) and isinstance(core.get("limit"), int) and isinstance(core.get("remaining"), int):
                        rl = {
                            "limit": core["limit"],
                            "remaining": core["remaining"],
                            "reset": int(core.get("reset") or 0),
                        }
                        with _oauth_lock:
                            _oauth_rate_limit = rl
                if rl is not None:
                    rate_limit = dict(rl)
        except GitHubError:
            pass
    return {
        "authenticated": bool(token and login),
        "login": login if token else None,
        "rate_limit": rate_limit,
        "token_invalid": token_invalid,
        "client_configured": bool(_oauth_client_id()),
    }


def oauth_logout() -> dict:
    invalidate_token(None)
    with _oauth_lock:
        _oauth_flows.clear()
    return {"authenticated": False, "login": None, "rate_limit": None}


class GitHubError(ValueError):
    """A public error containing no gh output, local paths or credentials."""

    def __init__(self, code):
        super().__init__(_MESSAGES[code])
        self.code = code


def _split_repo(value):
    if isinstance(value, str) and len(value) <= 140 and value.count("/") == 1:
        owner, repo = value.split("/")
        if _LOGIN.fullmatch(owner) and _REPO.fullmatch(repo) and repo not in (".", "..") and not repo.lower().endswith(".git"):
            return owner, repo
    raise GitHubError("github_invalid_repo")


def _login_name(value):
    return isinstance(value, str) and _LOGIN.fullmatch(value) is not None


def _find_gh(path):
    # Do not let Windows search the current directory or run .cmd/.bat wrappers.
    name = "gh.exe" if os.name == "nt" else "gh"
    for directory in path.split(os.pathsep):
        directory = Path(directory.strip('"'))
        if not directory.is_absolute() or str(directory).startswith(("\\\\", "//")):
            continue
        candidate = directory / name
        try:
            resolved = candidate.resolve(strict=True)
            if (resolved.is_file() and os.access(resolved, os.X_OK)
                    and not str(resolved).startswith(("\\\\", "//"))
                    and not any(ord(char) < 32 or ord(char) == 127 for char in str(resolved))
                    and (os.name != "nt" or resolved.suffix.lower() == ".exe")):
                return resolved
        except (OSError, RuntimeError):
            continue
    return None


def _environment(base):
    # Keep the user's real gh configuration / keyring. Ignore all env-token and repo overrides.
    allowed_gh = {"GH_CONFIG_DIR"}
    discard = {"BASH_ENV", "ENV", "DEBUG", "SSLKEYLOGFILE", "PAGER", "GIT_ASKPASS", "SSH_ASKPASS",
               "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_SSL_NO_VERIFY", "GIT_CONFIG_PARAMETERS"}
    prefixes = ("GITHUB_", "GIT_TRACE", "GIT_CURL_VERBOSE", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
    env = {str(k): str(v) for k, v in base.items()
           if k.upper() not in discard and not k.upper().startswith(prefixes)
           and (not k.upper().startswith("GH_") or k.upper() in allowed_gh)
           and k.upper() not in {"GIT_CONFIG_COUNT", "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"}}
    env.update({"GH_HOST": _HOST, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
                "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1", "GH_TELEMETRY": "false", "GH_PAGER": "",
                "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_GLOBAL": os.devnull, "GCM_INTERACTIVE": "never"})
    return env


class _CLI:
    def __init__(self, exe, env, cwd):
        self.exe, self.env, self.cwd = exe, env, cwd

    def _run(self, args, *, capture=True, error="github_request_failed"):
        # Only methods below construct argv; all commands are built-ins, never aliases or extensions.
        try:
            result = subprocess.run([str(self.exe), *args], cwd=self.cwd, env=self.env, shell=False,
                                    stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE if capture else subprocess.DEVNULL, timeout=20,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError, ValueError):
            raise GitHubError(error) from None
        if capture and len(result.stdout) > 64 * 1024:
            raise GitHubError(error)
        return result

    def _api(self, method, endpoint, *options, capture=True, error="github_request_failed"):
        return self._run(("api", "--hostname", _HOST, "--method", method, endpoint, *options),
                         capture=capture, error=error)

    def login(self):
        result = self._api("GET", "user", "--jq", ".login")
        if result.returncode == 0:
            login = result.stdout.decode("ascii", "replace").strip()
            if _login_name(login):
                return login
            raise GitHubError("github_request_failed")
        # Keep status output out of Python, even though the standard command masks the token.
        if result.returncode == 4 or self._run(("auth", "status", "--hostname", _HOST), capture=False).returncode == 1:
            raise GitHubError("github_auth_required")
        raise GitHubError("github_request_failed")

    def verify(self, repo):
        owner, name = _split_repo(repo)
        result = self._api("GET", f"repos/{owner}/{name}", "--jq", _REPO_FIELDS)
        if result.returncode != 0:
            raise GitHubError("github_request_failed")
        try:
            data = json.loads(result.stdout)
            full_name = data.get("full_name")
            _split_repo(full_name)
        except (ValueError, AttributeError, RecursionError):
            raise GitHubError("github_request_failed") from None
        if full_name.lower() != repo.lower():
            raise GitHubError("github_repo_mismatch")
        if data.get("private") is not True or data.get("visibility") != "private":
            raise GitHubError("github_not_private")
        permissions = data.get("permissions")
        if (data.get("archived") is not False or data.get("disabled") is not False
                or not isinstance(permissions, dict) or permissions.get("push") is not True):
            raise GitHubError("github_no_write")
        return full_name

    def create(self, repo, login):
        owner, name = _split_repo(repo)
        endpoint = "user/repos" if owner.lower() == login.lower() else f"orgs/{owner}/repos"
        result = self._api("POST", endpoint, "--raw-field", f"name={name}", "--field", "private=true",
                           "--field", "auto_init=false", "--jq", "{full_name, private, visibility}", error="github_create_failed")
        if result.returncode != 0:
            raise GitHubError("github_create_failed")
        try:
            data = json.loads(result.stdout)
            full_name = data.get("full_name")
            _split_repo(full_name)
        except (ValueError, AttributeError, RecursionError):
            raise GitHubError("github_create_failed") from None
        if full_name.lower() != repo.lower():
            raise GitHubError("github_repo_mismatch")
        if data.get("private") is not True or data.get("visibility") != "private":
            raise GitHubError("github_not_private")

    def check_helper(self):
        result = self._run(("auth", "git-credential", "--help"), capture=False, error="github_helper_unavailable")
        if result.returncode != 0:
            raise GitHubError("github_helper_unavailable")


@contextmanager
def _cli(base):
    exe = _find_gh(base.get("PATH", os.defpath))
    if exe is None:
        raise GitHubError("github_no_gh")
    try:
        with tempfile.TemporaryDirectory(prefix="skills-gh-") as cwd:
            yield _CLI(exe, _environment(base), cwd)
    except OSError:
        raise GitHubError("github_request_failed") from None


def _status():
    try:
        with _cli(os.environ) as gh:
            login = gh.login()
    except GitHubError as exc:
        return {"available": exc.code != "github_no_gh", "authenticated": False, "login": None,
                "code": exc.code, "error": str(exc), "guidance": dict(_GUIDANCE)}
    return {"available": True, "authenticated": True, "login": login, "code": "ok", "guidance": dict(_GUIDANCE)}


def _connect(payload):
    if payload.get("confirm") is not True:
        raise GitHubError("confirmation_required")
    if set(payload) - {"confirm", "mode", "protocol", "repo", "login"}:
        raise GitHubError("invalid_request")
    mode, protocol, repo = payload.get("mode"), payload.get("protocol", "https"), payload.get("repo")
    expected = payload.get("login")
    if mode not in ("select", "create") or protocol not in ("https", "ssh") or ("login" in payload and not _login_name(expected)):
        raise GitHubError("invalid_request")
    _split_repo(repo)
    with _cli(os.environ) as gh:
        login = gh.login()
        if expected is not None and login.lower() != expected.lower():
            raise GitHubError("github_account_changed")
        if protocol == "https":
            gh.check_helper()
        if mode == "create":
            gh.create(repo, login)
        canonical = gh.verify(repo)
    https = protocol == "https"
    remote = f"{_HTTPS}{canonical}.git" if https else f"git@{_HOST}:{canonical}.git"
    return {"repo": canonical, "protocol": protocol, "remote": remote, "created": mode == "create",
            "credential_helper": "gh" if https else None}


def credential_helper(remote, env):
    """Return ephemeral Git argv/env for one verified GitHub HTTPS backup remote.

    Use in an isolated Git context. Never persist the helper command or log its
    subprocess output. The application does not invoke `git credential fill`.
    """
    if not isinstance(remote, str) or not remote.startswith(_HTTPS) or not remote.endswith(".git"):
        raise GitHubError("github_invalid_repo")
    repo = remote[len(_HTTPS):-4]
    _split_repo(repo)
    with _cli(env) as gh:
        login = gh.login()
        gh.verify(repo)
        gh.check_helper()
        executable = shlex.quote(gh.exe.as_posix())
        args = ["-c", "credential.helper=", "-c", f"credential.{remote}.useHttpPath=true",
                "-c", f"credential.{remote}.username={login}",
                "-c", f"credential.{remote}.helper=!exec {executable} auth git-credential",
                "-c", "http.followRedirects=false", "-c", "http.sslVerify=true"]
        return args, {**gh.env, "GIT_ALLOW_PROTOCOL": "https"}


def handle(lib, op, payload):
    """GitHub setup has no local library writes or synchronization side effects."""
    try:
        if not isinstance(payload, dict):
            raise GitHubError("invalid_request")
        if op == "github_status":
            if payload:
                raise GitHubError("invalid_request")
            return {"ok": True, **_status()}
        if op == "github_connect":
            return {"ok": True, **_connect(payload)}
        if op == "github_auth_status":
            return {"ok": True, **oauth_status(payload)}
        if op == "github_auth_start":
            if payload:
                raise GitHubError("invalid_request")
            return {"ok": True, **oauth_start()}
        if op == "github_auth_poll":
            return {"ok": True, **oauth_poll(payload)}
        if op == "github_auth_logout":
            if payload:
                raise GitHubError("invalid_request")
            return {"ok": True, **oauth_logout()}
        raise GitHubError("unknown_operation")
    except GitHubError as exc:
        return {"ok": False, "code": exc.code, "error": str(exc)}
