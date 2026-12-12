#!/usr/bin/env python3
"""Local Codex token dashboard backend.

The backend deliberately stores only usage metadata.  It never persists or
returns rollout prompts, response text, environment variables, or secrets.
It is a single-file, Python 3.9+ standard-library application so it can be
copied next to the dashboard web assets and run without a package manager.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import sqlite3
import stat as stat_mode
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import webbrowser
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pricing import PricingCatalog, canonical_model, validate_pricing_rules
from skills_service import MAX_BODY, InvalidSkillsRequest, SkillsService, SkillsSyncConflict, local_data_dir


APP_DIR = Path(__file__).resolve().parent
DEFAULT_DB = local_data_dir() / "usage.sqlite3"
DEFAULT_PROVIDER_CONFIG = APP_DIR / "providers.json"
PARSER_SCHEMA_VERSION = 8
DEFAULT_SCAN_INTERVAL_SECONDS = 60.0
APP_VERSION = (Path(__file__).resolve().parent / "VERSION").read_text(encoding="utf-8").strip()

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass


def safe_csv_row(row):
    """Keep text cells from being interpreted as spreadsheet formulas."""
    if row.get('date_attribution') == 'undated_interval' and 'date' in row:
        row = dict(row, date='未分日')
    return {key: ("'" + value if isinstance(value, str)
            and value.lstrip().startswith(("=", "+", "-", "@")) else value)
            for key, value in row.items()}


def _request_weight(row) -> int:
    return int(row['api_call_count']) if 'api_call_count' in row.keys() else 1


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return None


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(float(value.strip())))
        except (TypeError, ValueError):
            return None
    return None


def _nonnegative_integer(value: Any) -> Optional[int]:
    """Parse a context token count without turning invalid values into zero."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except (TypeError, ValueError):
            return None
        return parsed if parsed >= 0 else None
    return None


def _resolve_timezone(name: Optional[str]) -> _dt.tzinfo:
    if name:
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError as exc:
            # The python.org Windows build does not bundle the IANA tzdata
            # database. Keep the zero-dependency launcher useful for the two
            # zones used by the app and its Windows-first audience. Shanghai
            # has had a fixed UTC+08:00 offset since 1991, which covers all
            # Codex rollout timestamps.
            fixed_timezones = {
                "UTC": _dt.timezone.utc,
                "Etc/UTC": _dt.timezone.utc,
                "Asia/Shanghai": _dt.timezone(_dt.timedelta(hours=8), "Asia/Shanghai"),
            }
            if name in fixed_timezones:
                return fixed_timezones[name]
            raise ValueError(f"unknown timezone: {name}") from exc
    return _dt.datetime.now().astimezone().tzinfo or _dt.timezone.utc


def _parse_timestamp(
    value: Any,
    fallback: Optional[float] = None,
    timezone: Optional[_dt.tzinfo] = None,
) -> Tuple[str, str, int]:
    """Return a UTC ISO timestamp plus day/hour in the selected timezone."""

    display_timezone = timezone or _resolve_timezone(None)
    dt: Optional[_dt.datetime] = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            dt = _dt.datetime.fromtimestamp(float(value), tz=_dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            dt = None
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = _dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                dt = None
    if dt is None:
        dt = _dt.datetime.fromtimestamp(fallback or time.time(), tz=display_timezone)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=display_timezone)
    local_dt = dt.astimezone(display_timezone)
    return dt.astimezone(_dt.timezone.utc).isoformat(), local_dt.date().isoformat(), local_dt.hour


def _safe_workspace(value: Any) -> str:
    if value is None:
        return "Unknown"
    text = str(value).strip()
    return text or "Unknown"


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    reasoning_output_tokens: int
    total_tokens: int
    cache_read_available: bool = False
    cache_write_available: bool = False


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _input_includes_cache(row: Mapping[str, Any]) -> bool:
    """该行记录的 input_tokens 是否已包含 cache_read 部分。

    Codex 的 rollout 语义是「Input 已包含缓存读取」，Hermes 的
    session_model_usage 则是 input_tokens 与 cache_read_tokens 两个并列独立量。
    取错这个前提会把缓存命中率、未缓存输入和缓存省费一起算歪。
    """
    try:
        keys = row.keys()
    except AttributeError:
        keys = ()
    if 'source_kind' in keys:
        return row['source_kind'] != 'hermes'
    return True


def _cache_input_tokens(row: Mapping[str, Any]) -> int:
    total = int(row['input_tokens'] or 0)
    if not _input_includes_cache(row):
        total += int(row['cached_input_tokens'] or 0) + int(row['cache_write_input_tokens'] or 0)
    return total


def _fresh_input_tokens(input_tokens: Any, cached_input_tokens: Any, cache_write_input_tokens: Any,
                        input_includes_cache: bool = True) -> int:
    """Estimate uncached input without letting counters subtract below zero.

    ``input_includes_cache=False`` (Hermes) 时 input_tokens 本身就是未缓存输入，
    缓存量不再从中扣除。
    """
    total = max(0, int(input_tokens or 0))
    if not input_includes_cache:
        return total
    cached = min(total, max(0, int(cached_input_tokens or 0)))
    cache_write = min(total - cached, max(0, int(cache_write_input_tokens or 0)))
    return total - cached - cache_write


def parse_usage(value: Any) -> Optional[Usage]:
    """Parse a single request's usage object.

    ``reasoning_output_tokens`` is an output subset in Codex telemetry.  It is
    kept as a separate column but is intentionally never added to output or
    total a second time.
    """

    usage = _as_dict(value)
    if not usage:
        return None
    input_tokens = _as_int(_first(usage, "input_tokens", "prompt_tokens", "prompt_token_count"))
    output_tokens = _as_int(_first(usage, "output_tokens", "completion_tokens", "completion_token_count"))
    cache_read_names = (
        "cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens", "cached_tokens",
    )
    cache_write_names = (
        "cache_write_input_tokens", "cache_creation_input_tokens", "cache_write_tokens",
    )
    cached_value = _first(usage, *cache_read_names)
    cache_write_value = _first(usage, *cache_write_names)
    cached = _as_int(cached_value)
    cache_write = _as_int(cache_write_value)
    reasoning = _as_int(_first(usage, "reasoning_output_tokens", "reasoning_tokens"))
    total = _as_int(_first(usage, "total_tokens", "total_token_count", "tokens"))

    fields = (input_tokens, output_tokens, cached, cache_write, reasoning, total)
    if not any(value is not None for value in fields):
        return None
    input_tokens = input_tokens or 0
    output_tokens = output_tokens or 0
    cached = cached or 0
    cache_write = cache_write or 0
    reasoning = reasoning or 0
    # The service reports the provider's total when available.  Legacy
    # records occasionally omit it; input + output is the least surprising
    # fallback because cache/reasoning fields are subsets.
    total = total if total is not None else input_tokens + output_tokens
    return Usage(input_tokens, output_tokens, cached, cache_write, reasoning, total,
                 cached_value is not None, cache_write_value is not None)


class ProviderCatalog:
    """Resolve provider ids to safe display labels and filter aliases."""

    def __init__(self, config_path: Optional[Path] = None) -> None:
        self.labels: Dict[str, str] = {}
        self.alias_to_provider: Dict[str, str] = {}
        self.config_path = Path(config_path) if config_path else DEFAULT_PROVIDER_CONFIG
        self.reload()

    def reload(self) -> None:
        # Rebuild aliases from disk on every dashboard query.  This makes a
        # providers.json rename visible immediately and prevents labels that
        # were removed from the file from lingering in a long-running app.
        self.labels = {"openai": "OpenAI 官方"}
        self.alias_to_provider = {"openai": "openai", "OpenAI 官方".casefold(): "openai"}
        path = self.config_path
        if not path or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        aliases = data.get("aliases") if isinstance(data.get("aliases"), dict) else {}
        providers = data.get("providers") if isinstance(data.get("providers"), dict) else {}
        # Both {"provider-id": "Display name"} and a nested providers map
        # are accepted, making providers.json easy to edit by hand.
        merged: Dict[str, Any] = {}
        merged.update(providers)
        merged.update(aliases)
        for provider, value in merged.items():
            provider_id = str(provider).strip()
            if not provider_id:
                continue
            label: Optional[str] = None
            if isinstance(value, str):
                label = value.strip()
            elif isinstance(value, dict):
                label_value = _first(value, "display_name", "displayName", "label", "name")
                if label_value is not None:
                    label = str(label_value).strip()
            if label:
                self.labels[provider_id] = label
                self.alias_to_provider[provider_id.casefold()] = provider_id
                self.alias_to_provider[label.casefold()] = provider_id

    def label(self, provider: Any) -> str:
        provider_id = str(provider or "unknown").strip() or "unknown"
        if provider_id.casefold() == "openai":
            return "OpenAI 官方"
        return self.labels.get(provider_id, provider_id)

    def resolve(self, value: Optional[str]) -> Optional[List[str]]:
        if value is None or not str(value).strip():
            return None
        text = str(value).strip()
        resolved = self.alias_to_provider.get(text.casefold())
        return [resolved or text]


@dataclass(frozen=True)
class ParsedRecord:
    source_path: str
    source_line: int
    timestamp: str
    day: str
    hour: int
    response_id: Optional[str]
    thread_id: Optional[str]
    provider: str
    provider_label: str
    model: str
    workspace: str
    usage: Usage
    turn_id: Optional[str] = None
    speed_group_key: Optional[str] = None
    speed_output_tokens: int = 0
    speed_duration_ms: float = 0.0
    ttft_ms: Optional[float] = None
    parent_thread_id: Optional[str] = None
    speed_exclusion_reason: Optional[str] = None
    request_duration_estimate_ms: Optional[float] = None
    request_output_tokens_per_second_estimate: Optional[float] = None
    request_timing_source: Optional[str] = None
    request_speed_exclusion_reason: Optional[str] = "unmatched_token_count"
    context_window_tokens: Optional[int] = None
    context_input_tokens: Optional[int] = None
    context_observed_at: Optional[str] = None


class _RequestTimer:
    """Metadata-only RequestTimer estimates, separate from whole-turn metrics.

    Freeze the last boundary at first model output. A modern usage timestamp
    is useful only after a token_count proves the input/cache/output signature.
    No response text, tool content or local path is retained by this timer.
    """

    def __init__(self, modern: bool = False) -> None:
        self.modern = modern
        self.owner = ""
        self.windows: Dict[str, Dict[str, Any]] = {}
        self.timings: Dict[int, Dict[str, Any]] = {}
        self.matched: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        self.pending: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        self.responses: Dict[Tuple[str, str], Tuple[Any, ...]] = {}
        self.totals: Dict[str, Usage] = {}
        self.last_snapshot: Dict[str, str] = {}
        self.contexts: Dict[int, Dict[str, Any]] = {}

    def _window(self, owner: str) -> Dict[str, Any]:
        return self.windows.setdefault(owner, {
            "boundary": None, "last_count": None, "start": None,
            "has_output": False, "last_output": None, "tool_after": None,
            "compaction": False, "last_usage": None, "legacy_overlap": False,
        })

    @staticmethod
    def _reset_output(window) -> None:
        window.update(start=None, has_output=False, last_output=None, tool_after=None,
                      compaction=False, legacy_overlap=False)

    @staticmethod
    def _timestamp(value: Any) -> Optional[float]:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value) * 1000 if math.isfinite(value) else None
        if isinstance(value, str):
            try:
                instant = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
                if instant.tzinfo is not None:
                    return round(instant.timestamp() * 1000, 3)
            except (ValueError, OverflowError, OSError):
                pass
        return None

    @staticmethod
    def _signature(usage: Usage) -> Tuple[int, int, int]:
        return usage.input_tokens, usage.cached_input_tokens, usage.output_tokens

    @staticmethod
    def _excluded(reason: str) -> Dict[str, Any]:
        return {"request_duration_estimate_ms": None,
                "request_output_tokens_per_second_estimate": None,
                "request_timing_source": None,
                "request_speed_exclusion_reason": reason}

    def _estimate(self, start, end, output, source, has_output, reason=None):
        if reason is None:
            reason = ("missing_model_output" if not has_output else
                      "missing_start" if start is None else
                      "missing_timestamp" if end is None else None)
        duration = end - start if reason is None else None
        if duration is not None and not 0 < duration <= 3600000:
            reason, duration = "invalid_duration", None
        result = self._excluded(reason) if reason else self._excluded("")
        if duration is not None:
            reason = ("output_below_200" if output < 200 else
                      "duration_below_1000ms" if duration < 1000 else None)
            result.update(request_duration_estimate_ms=duration,
                          request_timing_source=source,
                          request_speed_exclusion_reason=reason,
                          request_output_tokens_per_second_estimate=(
                              round(output * 1000 / duration, 6) if reason is None else None))
        return result

    def observe(self, line: int, event: Mapping[str, Any]) -> None:
        kind = event.get("type")
        payload = _as_dict(event.get("payload"))
        sub = str(payload.get("type") or "")
        at = self._timestamp(event.get("timestamp"))
        if kind == "session_meta":
            self.owner = str(_first(payload, "id", "thread_id", "session_id") or "")
            self.windows.pop(self.owner, None)
            return
        if kind == "turn_context" or (kind == "event_msg" and sub == "thread_settings_applied"):
            self.owner = str(_first(payload, "thread_id", "threadId") or self.owner)
        owner = str(_first(payload, "thread_id", "threadId") or self.owner)
        if not self.owner and owner:
            # A truncated log can still explicitly identify its stream owner.
            self.windows.setdefault(owner, self._window(self.owner))
            self.owner = owner
        window = self._window(owner)
        if kind == "compacted" or (kind == "event_msg" and sub in ("context_compacted", "compacted")):
            self._abandon("compaction", owner)
            self._reset_output(window)
            window.update(compaction=True, boundary=None)
        elif kind == "event_msg" and sub in ("task_started", "turn_aborted"):
            if sub == "turn_aborted":
                self._abandon("interrupted_request", owner)
            self._reset_output(window)
            if at is not None:
                window["boundary"] = max(window["boundary"] if window["boundary"] is not None else at, at)
        elif kind == "turn_context" or (kind == "response_item" and sub == "message"
                                         and payload.get("role") in ("user", "developer")):
            if at is not None:
                window["boundary"] = max(window["boundary"] if window["boundary"] is not None else at, at)
        elif kind == "response_item" and sub.endswith("_output"):
            if at is not None:
                window["boundary"] = max(window["boundary"] if window["boundary"] is not None else at, at)
                if window["has_output"]:
                    window["tool_after"] = at
        elif kind == "response_item" and (sub == "reasoning" or sub.endswith("_call")
                or (sub == "message" and payload.get("role") == "assistant")):
            # Final response items can trail their token_count in one flush.
            if not window["has_output"] and at is not None and window["last_count"] is not None \
                    and 0 <= at - window["last_count"] <= 100:
                return
            if not window["has_output"] and at is not None and window["last_usage"] is not None \
                    and 0 <= at - window["last_usage"] <= 100:
                return
            if not self.modern and window["has_output"] and window["tool_after"] is not None:
                # Two model calls preceded one delayed legacy counter. Their
                # usage cannot be assigned safely; never include the tool wait.
                window["legacy_overlap"] = True
            if not window["has_output"]:
                window["start"] = window["boundary"]
            window.update(has_output=True, last_output=at, tool_after=None)
        elif kind == "token_usage_record":
            self.modern = True
            usage = parse_usage(payload.get("usage") or event.get("usage"))
            if usage is None:
                return
            response = _first(payload, "response_id", "responseId") or event.get("response_id")
            identity = (owner, str(response or ""), self._signature(usage))
            response_key = (owner, str(response or ""))
            if response and response_key in self.responses and self.responses[response_key] != identity:
                # A replayed/corrected snapshot is still the same request.
                # An altered signature cannot consume a later output window.
                self.timings[line] = self._excluded("usage_signature_mismatch")
                return
            if response:
                self.responses[response_key] = identity
            if response and identity in self.matched:
                self.timings[line] = self.matched[identity]
            else:
                # Duplicate response snapshots cannot move a request's end.
                identity = identity if response else (*identity, line)
                candidate = self.pending.get(identity)
                if candidate is None:
                    candidate = self.pending[identity] = {
                        "lines": [], "start": window["start"], "end": at,
                        "has_output": window["has_output"], "usage": usage,
                        "compaction": window["compaction"],
                    }
                    # Usage completes this model output window. Its delayed
                    # token_count must not reset a later request's outputs.
                    self._reset_output(window)
                    window["last_usage"] = at
                candidate["lines"].append(line)
        elif kind == "event_msg" and sub == "token_count":
            self._finish(line, at, payload)

    def _abandon(self, reason: str, owner: str) -> None:
        for identity, candidate in list(self.pending.items()):
            if identity[0] != owner:
                continue
            for line in candidate["lines"]:
                self.timings[line] = self._excluded(reason)
            del self.pending[identity]

    def _finish(self, line: int, at: Optional[float], payload: Mapping[str, Any]) -> None:
        info = _as_dict(payload.get("info"))
        last_usage_value = info.get("last_token_usage")
        last_usage = parse_usage(last_usage_value)
        usage = last_usage or parse_usage(info.get("usage"))
        total = parse_usage(info.get("total_token_usage"))
        if usage is None and total is None:
            return
        # Context values are useful only when this event includes the
        # per-request usage snapshot. A cumulative fallback cannot identify
        # which request occupied the window.
        context_snapshot = None
        context_input = _nonnegative_integer(_as_dict(last_usage_value).get("input_tokens"))
        context_window = _nonnegative_integer(info.get("model_context_window"))
        if last_usage is not None and context_input is not None:
            observed_at = None
            if at is not None:
                try:
                    observed_at = _dt.datetime.fromtimestamp(
                        at / 1000, tz=_dt.timezone.utc).isoformat()
                except (OverflowError, OSError, ValueError):
                    pass
            context_snapshot = {
                "context_window_tokens": context_window,
                "context_input_tokens": context_input,
                "context_observed_at": observed_at,
            }
        owner = str(_first(payload, "thread_id", "threadId") or self.owner)
        window = self._window(owner)
        # Identical cumulative snapshots are telemetry duplicates, not requests.
        snapshot = json.dumps([info.get("last_token_usage"), info.get("total_token_usage")], sort_keys=True)
        if total is not None and self.last_snapshot.get(owner) == snapshot:
            return
        self.last_snapshot[owner] = snapshot
        previous = self.totals.get(owner)
        if total is not None:
            self.totals[owner] = total
        reason = None
        if usage is None:
            if previous is None or total.total_tokens <= previous.total_tokens:
                reason = "missing_cumulative_baseline"
            else:
                usage = Usage(*(max(0, getattr(total, key) - getattr(previous, key))
                                for key in ("input_tokens", "output_tokens", "cached_input_tokens",
                                            "cache_write_input_tokens", "reasoning_output_tokens", "total_tokens")))
        matches = [(identity, candidate) for identity, candidate in self.pending.items()
                   if identity[0] == owner and usage is not None
                   and self._signature(candidate["usage"]) == self._signature(usage)]
        if len(matches) == 1 and reason is None:
            identity, candidate = matches[0]
            timing = self._estimate(candidate["start"], candidate["end"], usage.output_tokens,
                                    "token_usage_record", candidate["has_output"],
                                    "compaction" if candidate["compaction"] else None)
            self.matched[identity] = timing
            for usage_line in candidate["lines"]:
                self.timings[usage_line] = timing
                if context_snapshot is not None:
                    self.contexts[usage_line] = context_snapshot
            del self.pending[identity]
        for identity, candidate in self.pending.items():
            if identity[0] != owner:
                continue
            if len(matches) == 1 and identity == matches[0][0] and reason is None:
                continue
            exclusion = reason or ("ambiguous_usage_match" if len(matches) > 1 else "usage_signature_mismatch")
            for usage_line in candidate["lines"]:
                self.timings[usage_line] = self._excluded(exclusion)
        if not self.modern:
            if context_snapshot is not None:
                self.contexts[line] = context_snapshot
            source = "last_model_output" if window["tool_after"] is not None else "token_count"
            end = window["last_output"] if window["tool_after"] is not None else at
            self.timings[line] = self._estimate(
                window["start"], end, usage.output_tokens if usage else 0, source, window["has_output"],
                "compaction" if window["compaction"] else
                "interrupted_request" if window["legacy_overlap"] else reason)
            self._reset_output(window)
        if at is not None:
            window["boundary"] = max(window["boundary"] if window["boundary"] is not None else at, at)
        window["last_count"] = at


@dataclass
class ScanResult:
    files_seen: int = 0
    files_scanned: int = 0
    files_unchanged: int = 0
    files_removed: int = 0
    records_added: int = 0
    records_skipped: int = 0
    parse_errors: int = 0
    incomplete_files: int = 0
    unavailable_roots: int = 0
    hermes_rows_read: int = 0
    hermes_unavailable: int = 0
    hermes_source_errors: int = 0
    source_paths: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, int]:
        return {
            "files_seen": self.files_seen,
            "files_scanned": self.files_scanned,
            "files_unchanged": self.files_unchanged,
            "files_removed": self.files_removed,
            "records_added": self.records_added,
            "records_skipped": self.records_skipped,
            "parse_errors": self.parse_errors,
            "incomplete_files": self.incomplete_files,
            "unavailable_roots": self.unavailable_roots,
            "hermes_rows_read": self.hermes_rows_read,
            "hermes_unavailable": self.hermes_unavailable,
            "hermes_source_errors": self.hermes_source_errors,
        }


_APPEND_MAX_FILES = 16
_APPEND_MAX_RECORDS = 4096  # per file, including duplicate snapshots
_APPEND_MAX_BYTES = 32 * 1024 * 1024
_APPEND_MAX_FAST_TAIL = 2 * 1024 * 1024


class _RolloutPrefix:
    """Hash committed input; retain only whitelisted parser header metadata."""

    def __init__(self, compare_size=0):
        self.digest = hashlib.sha256()
        self.compare_size = compare_size
        self.compared_digest = None
        self.lines = 0
        self.headers = []
        self.simple = True
        self.saw_usage = False

    @staticmethod
    def simple_usage(event):
        if not isinstance(event, dict) or event.get('type') != 'token_usage_record':
            return False
        if event.keys() - {'type', 'timestamp', 'payload'}:
            return False
        payload = event.get('payload')
        if not isinstance(payload, dict) or payload.keys() - {'thread_id', 'response_id', 'turn_id', 'usage'}:
            return False
        if not isinstance(payload.get('response_id'), str) or not payload['response_id'].strip():
            return False
        if any(not isinstance(payload[key], str) for key in ('thread_id', 'turn_id') if key in payload):
            return False
        usage = payload.get('usage')
        if not isinstance(usage, dict) or any(key in usage for key in
                ('time_to_first_token_ms', 'ttft_ms', 'first_token_latency_ms')):
            return False
        timestamp = event.get('timestamp')
        if not isinstance(timestamp, str):
            return False
        try:
            return _dt.datetime.fromisoformat(timestamp.strip().replace('Z', '+00:00')).tzinfo is not None
        except ValueError:
            return False

    def observe(self, line, event):
        if not self.simple:
            return
        kind = event.get('type') if isinstance(event, dict) else None
        if self.headers and self.simple_usage(event):
            self.saw_usage = True
            return
        header_keys = {'session_meta': {'id', 'cwd', 'model_provider'},
                       'turn_context': {'turn_id', 'model', 'cwd', 'thread_id'}}
        expected = 'session_meta' if not self.headers else 'turn_context' if len(self.headers) == 1 else None
        if kind == expected and kind in header_keys and not self.saw_usage:
            payload = event.get('payload')
            if (not (event.keys() - {'type', 'timestamp', 'payload'}) and isinstance(payload, dict)
                    and not (payload.keys() - header_keys[kind])
                    and all(isinstance(value, str) and len(value) <= 4096 for value in payload.values())):
                # No timing events are permitted, so a header timestamp is unnecessary.
                self.headers.append((line, {'type': kind, 'payload': payload}))
                return
        self.simple = False
        self.headers.clear()


@dataclass(frozen=True)
class _AppendCheckpoint:
    signature: tuple
    identity: tuple
    digest: bytes
    lines: int
    headers: tuple
    groups: Dict[bytes, List[ParsedRecord]]


class RolloutParser:
    """Parse only metadata and usage from a rollout JSONL file."""

    def __init__(self, catalog: ProviderCatalog, timezone: Optional[_dt.tzinfo] = None) -> None:
        self.catalog = catalog
        self.timezone = timezone or _resolve_timezone(None)
        self._parse_errors = 0
        self._prefix = None
        self._compare_prefix_size = 0

    def _iter_json(self, path: Path) -> Iterator[Tuple[int, Dict[str, Any]]]:
        prefix = self._prefix
        try:
            # Both schema detection and parsing read the same byte prefix.
            # A writer may append indefinitely; committed lines in this prefix
            # must remain usable without chasing a moving EOF.
            with path.open("rb") as handle:
                opened = os.fstat(handle.fileno())
                if (opened.st_dev, opened.st_ino) != self._read_identity:
                    self._read_failed = True
                    return
                remaining = self._read_limit
                line_number = 0
                while remaining > 0:
                    raw = handle.readline(remaining)
                    if not raw:
                        self._read_failed = True
                        break
                    remaining -= len(raw)
                    line_number += 1
                    if prefix is not None:
                        prefix.digest.update(raw)
                        prefix.lines = line_number
                        if self._read_limit - remaining == prefix.compare_size:
                            prefix.compared_digest = prefix.digest.digest()
                    if not raw.endswith(b"\n"):
                        self._unterminated_line = line_number
                    line = raw.decode("utf-8", errors="replace")
                    if not line.strip():
                        continue
                    try:
                        value = json.loads(line)
                    except (ValueError, TypeError):
                        # A non-newline-terminated tail is commonly a record
                        # still being written; retry it on the next scan.
                        if line.endswith(("\n", "\r")):
                            self._parse_errors += 1
                        else:
                            self._incomplete_tail = True
                        continue
                    if prefix is not None:
                        prefix.observe(line_number, value)
                    if isinstance(value, dict) and not (self._parse_errors and self._unterminated_line == line_number):
                        yield line_number, value
        except (OSError, UnicodeError):
            self._read_failed = True
            self._parse_errors += 1
            return

    @staticmethod
    def _event_type(event: Mapping[str, Any]) -> str:
        return str(event.get("type") or "").strip()

    @staticmethod
    def _payload(event: Mapping[str, Any]) -> Dict[str, Any]:
        payload = event.get("payload")
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _thread_id(event: Mapping[str, Any], payload: Mapping[str, Any]) -> Optional[str]:
        value = _first(payload, "thread_id", "threadId") or _first(event, "thread_id", "threadId")
        return str(value).strip() if value is not None and str(value).strip() else None

    def _parse_with_checkpoint(self, path, size):
        # The scanner serializes parser access. Keep the ordinary parse/I/O
        # entry points intact for full reads, including their failure paths.
        self._compare_prefix_size = size
        try:
            return self.parse(path)
        finally:
            self._compare_prefix_size = 0

    def parse(self, path: Path, *, simple_events=None) -> Tuple[List[ParsedRecord], int]:
        # Detect a modern record before parsing old token_count events.  A
        # rollout can contain both during migration; modern usage is the
        # single-request source of truth and old totals would double count it.
        self._parse_errors = 0
        self._read_failed = False
        self._incomplete_tail = False
        self._unterminated_line = None
        try:
            info = path.stat()
            self._read_limit = info.st_size
            self._read_identity = (info.st_dev, info.st_ino)
        except OSError:
            self._read_limit = 0
            self._read_identity = None
            self._read_failed = True
        self._prefix = None
        has_modern = simple_events is not None
        if simple_events is None:
            try:
                for _, event in self._iter_json(path):
                    if self._event_type(event) == "token_usage_record":
                        has_modern = True
                        break
            except Exception:
                pass
            if 0 < self._read_limit <= _APPEND_MAX_BYTES:
                self._prefix = _RolloutPrefix(self._compare_prefix_size)

        # Reset errors from the lightweight schema-detection pass; report
        # malformed lines exactly once from the real parse below.
        self._has_modern = has_modern
        self._parse_errors = 0
        session_provider = "unknown"
        session_workspace = "Unknown"
        session_thread_id: Optional[str] = None
        timing_thread_id: Optional[str] = None
        current_model = "unknown"
        current_workspace = session_workspace
        current_provider = session_provider
        current_turn_id: Optional[str] = None
        turn_sequence = 0
        # A thread can switch model/provider several times.  Settings are
        # keyed by thread id, while turn_context is a stream-level event.
        thread_states: Dict[str, Dict[str, str]] = {}
        # Very old token_count telemetry can contain only a session-wide
        # cumulative counter.  Keep its state per inherited thread/session;
        # a model switch changes attribution, not the counter's baseline.
        cumulative_usage: Dict[str, Usage] = {}
        cumulative_snapshot_index: Dict[str, int] = {}
        legacy_request_index: Dict[str, int] = {}
        records: List[ParsedRecord] = []
        turn_starts: Dict[Tuple[str, str], Mapping[str, Any]] = {}
        turn_timings: Dict[Tuple[str, str], float] = {}
        turn_output_totals: Dict[Tuple[str, str], int] = {}
        turn_ttft: Dict[Tuple[str, str], float] = {}
        parent_by_thread: Dict[str, str] = {}
        request_timer = _RequestTimer(modern=has_modern)
        parse_errors = 0
        try:
            fallback_mtime = path.stat().st_mtime
        except OSError:
            fallback_mtime = time.time()

        events = simple_events if simple_events is not None else self._iter_json(path)
        for line_number, event in events:
            event_type = self._event_type(event)
            payload = self._payload(event)
            payload_type = str(payload.get("type") or "").strip()
            request_timer.observe(line_number, event)

            if event_type == "session_meta":
                session_provider = str(
                    _first(payload, "model_provider", "model_provider_id", "provider") or session_provider
                ).strip() or session_provider
                session_workspace = _safe_workspace(_first(payload, "cwd", "workspace"))
                current_provider = session_provider
                current_workspace = session_workspace
                thread_value = _first(payload, "id", "thread_id", "threadId", "session_id")
                if thread_value is not None and str(thread_value).strip():
                    session_thread_id = str(thread_value).strip()
                    timing_thread_id = session_thread_id
                    state = thread_states.setdefault(session_thread_id, {})
                    state["provider"] = session_provider
                    state["workspace"] = session_workspace
                    source = _as_dict(payload.get("source"))
                    subagent = _as_dict(source.get("subagent"))
                    thread_spawn = _as_dict(subagent.get("thread_spawn"))
                    parent_value = (
                        _first(thread_spawn, "parent_thread_id", "parentThreadId")
                        or _first(payload, "forked_from_id", "forkedFromId")
                    )
                    if parent_value is not None and str(parent_value).strip():
                        parent_by_thread[session_thread_id] = str(parent_value).strip()
                continue

            if event_type == "event_msg" and payload_type in ("task_started", "task_complete"):
                timing_thread = self._thread_id(event, payload) or timing_thread_id or session_thread_id
                timing_turn = payload.get("turn_id")
                if timing_thread and timing_turn:
                    timing_key = (timing_thread, str(timing_turn))
                    reported_ttft = _as_float(_first(
                        payload, "time_to_first_token_ms", "ttft_ms", "first_token_latency_ms"))
                    if reported_ttft is not None and reported_ttft > 0:
                        turn_ttft[timing_key] = reported_ttft
                    if payload_type == "task_started":
                        turn_starts[timing_key] = event
                        current_turn_id = str(timing_turn)
                    else:
                        duration = self._turn_duration(turn_starts.get(timing_key), event)
                        if duration is not None:
                            turn_timings[timing_key] = duration
                continue

            if event_type == "turn_context":
                turn_sequence += 1
                turn_value = _first(payload, "turn_id", "turnId", "id") or _first(
                    event, "turn_id", "turnId", "id"
                )
                current_turn_id = (
                    str(turn_value).strip()
                    if turn_value is not None and str(turn_value).strip()
                    else "stream-%d" % turn_sequence
                )
                model_value = _first(payload, "model", "model_id")
                if model_value is not None and str(model_value).strip():
                    current_model = str(model_value).strip()
                cwd = _first(payload, "cwd", "workspace")
                if cwd is not None:
                    current_workspace = _safe_workspace(cwd)
                thread_id = self._thread_id(event, payload) or session_thread_id
                if thread_id:
                    state = thread_states.setdefault(thread_id, {})
                    if model_value is not None and str(model_value).strip():
                        state["model"] = current_model
                    if cwd is not None:
                        state["workspace"] = current_workspace
                    state["turn_id"] = current_turn_id
                continue

            # Current Codex uses event_msg/thread_settings_applied.  Accept a
            # top-level settings object too for older snapshots and fixtures.
            if event_type == "event_msg" and payload_type == "thread_settings_applied":
                settings = payload.get("thread_settings")
                settings = settings if isinstance(settings, dict) else payload
                thread_id = self._thread_id(event, payload) or session_thread_id
                # Forked logs replay the parent's session_meta, then apply
                # the child's settings. Lifecycle events omit thread_id;
                # their owner is the active stream thread, not that parent.
                if thread_id:
                    timing_thread_id = thread_id
                state = thread_states.setdefault(thread_id, {}) if thread_id else None
                model_value = _first(settings, "model", "model_id")
                provider_value = _first(settings, "model_provider_id", "model_provider", "provider")
                cwd = _first(settings, "cwd", "workspace")
                if model_value is not None and str(model_value).strip():
                    current_model = str(model_value).strip()
                    if state is not None:
                        state["model"] = current_model
                if provider_value is not None and str(provider_value).strip():
                    current_provider = str(provider_value).strip()
                    if state is not None:
                        state["provider"] = current_provider
                if cwd is not None:
                    current_workspace = _safe_workspace(cwd)
                    if state is not None:
                        state["workspace"] = current_workspace
                continue

            if event_type == "token_usage_record":
                usage_container = payload.get("usage")
                if not isinstance(usage_container, dict):
                    usage_container = event.get("usage")
                usage = parse_usage(usage_container)
                if usage is None:
                    continue
                # Most old and some current records omit thread_id.  The
                # session metadata is their stable ownership context.
                thread_id = self._thread_id(event, payload) or session_thread_id
                state = thread_states.get(thread_id or "", {})
                provider = str(
                    _first(payload, "model_provider_id", "model_provider", "provider")
                    or state.get("provider")
                    or current_provider
                    or session_provider
                    or "unknown"
                ).strip() or "unknown"
                model = str(
                    _first(payload, "model", "model_id")
                    or state.get("model")
                    or current_model
                    or "unknown"
                ).strip() or "unknown"
                workspace = _safe_workspace(
                    _first(payload, "cwd", "workspace") or state.get("workspace") or current_workspace
                )
                response_value = _first(payload, "response_id", "responseId") or _first(event, "response_id")
                response_id = str(response_value).strip() if response_value is not None else None
                response_id = response_id or None
                record_turn = str(payload.get("turn_id") or state.get("turn_id") or current_turn_id or "") or None
                parent_value = (
                    parent_by_thread.get(thread_id or "")
                    or _first(payload, "parent_thread_id", "parentThreadId", "forked_from_id", "forkedFromId")
                )
                session_value = payload.get("session_id")
                if parent_value is None and session_value is not None and str(session_value).strip() != str(thread_id or ""):
                    parent_value = str(session_value).strip()
                usage_ttft = _as_float(_first(
                    payload, "time_to_first_token_ms", "ttft_ms", "first_token_latency_ms"))
                if usage_ttft is None:
                    usage_ttft = _as_float(_first(
                        _as_dict(usage_container),
                        "time_to_first_token_ms", "ttft_ms", "first_token_latency_ms"))
                if usage_ttft is None and thread_id and record_turn:
                    usage_ttft = turn_ttft.get((thread_id, record_turn))
                turn_usage = _as_dict(payload.get("turn_token_usage"))
                turn_output = _as_int(turn_usage.get("output_tokens"))
                if thread_id and record_turn and turn_output is not None:
                    turn_output_totals[(thread_id, record_turn)] = turn_output
                timestamp, day, hour = _parse_timestamp(event.get("timestamp"), fallback_mtime, self.timezone)
                records.append(
                    ParsedRecord(
                        str(path),
                        line_number,
                        timestamp,
                        day,
                        hour,
                        response_id,
                        thread_id,
                        provider,
                        self.catalog.label(provider),
                        model,
                        workspace,
                        usage,
                        record_turn,
                        ttft_ms=usage_ttft if usage_ttft and usage_ttft > 0 else None,
                        parent_thread_id=str(parent_value) if parent_value is not None else None,
                    )
                )
                continue

            if (
                not has_modern
                and event_type == "event_msg"
                and payload_type == "token_count"
            ):
                info = _as_dict(payload.get("info"))
                # last_token_usage is per request.  total_token_usage is only
                # a compatibility fallback for very old files without it.
                usage = parse_usage(info.get("last_token_usage"))
                if usage is None:
                    usage = parse_usage(info.get("usage"))
                is_cumulative = usage is None
                total_snapshot = parse_usage(info.get("total_token_usage"))
                if usage is None:
                    usage = total_snapshot
                if usage is None:
                    continue
                thread_id = self._thread_id(event, payload) or session_thread_id
                state = thread_states.get(thread_id or "", {})
                parent_value = (
                    parent_by_thread.get(thread_id or "")
                    or _first(payload, "parent_thread_id", "parentThreadId", "forked_from_id", "forkedFromId")
                )
                session_value = _first(payload, "session_id", "sessionId")
                if parent_value is None and session_value is not None and str(session_value).strip() != str(thread_id or ""):
                    parent_value = str(session_value).strip()
                provider = str(state.get("provider") or current_provider or session_provider or "unknown").strip()
                model = str(state.get("model") or current_model or "unknown").strip()
                workspace = _safe_workspace(state.get("workspace") or current_workspace)
                context_id = thread_id or session_thread_id or "session"
                if is_cumulative:
                    previous = cumulative_usage.get(context_id)
                    cumulative_usage[context_id] = usage
                    if previous is not None and usage.total_tokens == previous.total_tokens:
                        # Repeated snapshots report no new request usage.
                        continue
                    if previous is not None and usage.total_tokens > previous.total_tokens:
                        usage = Usage(
                            max(0, usage.input_tokens - previous.input_tokens),
                            max(0, usage.output_tokens - previous.output_tokens),
                            max(0, usage.cached_input_tokens - previous.cached_input_tokens),
                            max(0, usage.cache_write_input_tokens - previous.cache_write_input_tokens),
                            max(0, usage.reasoning_output_tokens - previous.reasoning_output_tokens),
                            usage.total_tokens - previous.total_tokens,
                            usage.cache_read_available,
                            usage.cache_write_available,
                        )
                    # A lower cumulative value means Codex reset the counter.
                    # Count the new baseline once instead of emitting a
                    # negative delta.  Model changes intentionally do not
                    # reset this per-session counter.
                    cumulative_snapshot_index[context_id] = cumulative_snapshot_index.get(context_id, 0) + 1
                    response_id = "legacy:%s:cumulative:%d" % (
                        context_id,
                        cumulative_snapshot_index[context_id],
                    )
                else:
                    response_value = _first(payload, "response_id", "responseId") or _first(info, "response_id")
                    response_id = str(response_value).strip() if response_value is not None else None
                    if not response_id:
                        turn_value = (
                            _first(payload, "turn_id", "turnId")
                            or _first(event, "turn_id", "turnId")
                            or state.get("turn_id")
                            or current_turn_id
                        )
                        # A total snapshot alongside last_token_usage gives us
                        # the missing request boundary for old logs. Identical
                        # snapshots keep the same key; a changed cumulative
                        # total becomes a second request even in one turn.
                        request_index: Optional[int] = None
                        if total_snapshot is not None:
                            previous_total = cumulative_usage.get(context_id)
                            cumulative_usage[context_id] = total_snapshot
                            if (
                                previous_total is None
                                or total_snapshot.total_tokens != previous_total.total_tokens
                            ):
                                legacy_request_index[context_id] = legacy_request_index.get(context_id, 0) + 1
                            request_index = legacy_request_index.get(context_id, 1)
                        if request_index is not None:
                            response_id = "legacy:%s:request:%d" % (context_id, request_index)
                        else:
                            # Without a request id or cumulative counter there
                            # is no reliable boundary. Preserve the historical
                            # conservative dedupe rule, but include the
                            # inherited session and turn so separate sessions
                            # cannot collide. Different usage in the same turn
                            # remains distinct.
                            fingerprint = "|".join(
                                str(value or "")
                                for value in (
                                    context_id, turn_value, provider, model,
                                    usage.input_tokens, usage.output_tokens,
                                    usage.cached_input_tokens, usage.cache_write_input_tokens,
                                    usage.reasoning_output_tokens, usage.total_tokens,
                                )
                            )
                            response_id = "legacy:" + hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
                timestamp, day, hour = _parse_timestamp(event.get("timestamp"), fallback_mtime, self.timezone)
                records.append(
                    ParsedRecord(
                        str(path),
                        line_number,
                        timestamp,
                        day,
                        hour,
                        response_id or None,
                        thread_id,
                        provider or "unknown",
                        self.catalog.label(provider or "unknown"),
                        model or "unknown",
                        workspace,
                        usage,
                        str(payload.get("turn_id") or current_turn_id or "") or None,
                        parent_thread_id=str(parent_value) if parent_value is not None else None,
                    )
                )
        for index, record in enumerate(records):
            timing = request_timer.timings.get(record.source_line)
            updates = dict(timing or {})
            updates.update(request_timer.contexts.get(record.source_line, {}))
            if updates:
                records[index] = replace(record, **updates)
        # A whole turn includes waits and tools. Never invent API-request or
        # streaming timings from adjacent usage timestamps. Carry the same
        # sample on its requests; aggregation deduplicates the hashed turn id.
        # Mixed-attribution turns cannot be split into reliable model speeds.
        groups: Dict[Tuple[str, str], List[int]] = {}
        for index, record in enumerate(records):
            if not record.thread_id:
                records[index] = replace(record, speed_exclusion_reason="missing_thread_id")
            elif not record.turn_id:
                records[index] = replace(record, speed_exclusion_reason="missing_turn_id")
        for index, record in enumerate(records):
            if record.thread_id and record.turn_id:
                groups.setdefault((record.thread_id, record.turn_id), []).append(index)
        for key, indices in groups.items():
            duration = turn_timings.get(key)
            group_key = hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()
            reason = None
            if len({(records[i].provider, records[i].model, records[i].workspace)
                    for i in indices}) != 1:
                reason = "mixed_attribution"
            elif any(not records[i].response_id for i in indices):
                reason = "missing_request_id"
            elif duration is None:
                reason = "missing_or_invalid_duration"
            unique: Dict[str, ParsedRecord] = {}
            # Require stable request ids to avoid overcounting duplicate usage.
            for index in indices:
                candidate = records[index]
                if not candidate.response_id:
                    continue
                prior = unique.get(candidate.response_id)
                if prior is None or (candidate.usage.total_tokens, candidate.timestamp) > (
                        prior.usage.total_tokens, prior.timestamp):
                    unique[candidate.response_id] = candidate
            output = sum(record.usage.output_tokens for record in unique.values())
            # When a cumulative turn counter is present, prove we saw all
            # output rather than silently computing from an incomplete copy.
            if reason is None and key in turn_output_totals and turn_output_totals[key] != output:
                reason = "inconsistent_turn_output"
            if reason is not None:
                for index in indices:
                    records[index] = replace(records[index], speed_group_key=group_key,
                                             speed_exclusion_reason=reason)
                continue
            sample_day = max(unique.values(), key=lambda record: record.timestamp).day
            for index in indices:
                if records[index].day == sample_day:
                    records[index] = replace(records[index], speed_group_key=group_key,
                                             speed_output_tokens=output, speed_duration_ms=duration,
                                             speed_exclusion_reason=None)
                else:
                    records[index] = replace(records[index], speed_group_key=group_key,
                                             speed_exclusion_reason="outside_sample_day")
        # A TTFT attached to a turn completion is one turn-level sample. Carry
        # it on one request only so aggregate counts remain stable.
        for key, indices in groups.items():
            reported = turn_ttft.get(key)
            if reported is None:
                candidates = [records[index].ttft_ms for index in indices if records[index].ttft_ms]
                reported = candidates[0] if candidates else None
            if reported is not None and reported > 0:
                first_index = min(indices, key=lambda i: records[i].timestamp)
                for index in indices:
                    records[index] = replace(records[index], ttft_ms=reported if index == first_index else None)
        return records, self._parse_errors

    @staticmethod
    def _turn_duration(start: Optional[Mapping[str, Any]], end: Mapping[str, Any]) -> Optional[float]:
        # Require the start marker so a truncated tail cannot masquerade as
        # all output for a completed turn. Never use filesystem timestamps.
        if start is None:
            return None
        payload = _as_dict(end.get("payload"))
        if "duration_ms" in payload:
            value = payload["duration_ms"]
            if isinstance(value, bool):
                return None
            try:
                duration = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
            return duration if math.isfinite(duration) and duration > 0 else None
        start_payload = _as_dict(start.get("payload")) if start else {}
        first = _first(payload, "started_at", "started_at_ms")
        first_ms = payload.get("started_at") is None and payload.get("started_at_ms") is not None
        if first is None:
            first = _first(start_payload, "started_at", "started_at_ms")
            first_ms = start_payload.get("started_at") is None and start_payload.get("started_at_ms") is not None
        if first is None and start:
            first = start.get("timestamp")
        last = _first(payload, "completed_at", "completed_at_ms")
        last_ms = payload.get("completed_at") is None and payload.get("completed_at_ms") is not None
        if last is None:
            last = end.get("timestamp")
        def instant(value, milliseconds=False):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value) / (1000 if milliseconds else 1) if math.isfinite(value) else None
            if isinstance(value, str):
                try:
                    dt = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
                    return dt.timestamp() if dt.tzinfo is not None else None
                except (ValueError, OverflowError, OSError):
                    pass
            return None
        first, last = instant(first, first_ms), instant(last, last_ms)
        if first is None or last is None:
            return None
        duration = (last - first) * 1000
        return duration if math.isfinite(duration) and duration > 0 else None


class DashboardDB:
    """Durable local usage history and dashboard aggregations."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB,
        roots: Optional[Sequence[Path | str]] = None,
        providers_path: Optional[Path | str] = None,
        timezone_name: Optional[str] = None,
        clock: Optional[Callable[[], _dt.datetime]] = None,
        hermes_db: Optional[Path | str] = None,
        hermes_explicit: Optional[bool] = None,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.roots = [Path(root).expanduser() for root in roots] if roots else default_roots()
        self._codex_autodiscover = not roots
        self.timezone_name = timezone_name or str(_resolve_timezone(None))
        self.timezone = _resolve_timezone(timezone_name)
        self._clock = clock or (lambda: _dt.datetime.now(self.timezone))
        self.catalog = ProviderCatalog(Path(providers_path).expanduser() if providers_path else None)
        self.parser = RolloutParser(self.catalog, self.timezone)
        # Direct library callers opt in; executable entry points resolve defaults.
        self.hermes_db = Path(hermes_db) if hermes_db is not None else None
        self._hermes_explicit = hermes_db is not None if hermes_explicit is None else hermes_explicit
        self.pricing = PricingCatalog()
        self.database_recovery: Optional[Dict[str, Any]] = None
        self.database_migration: Optional[Dict[str, Any]] = None
        self._query_lock = threading.RLock()
        self._dashboard_cache = {}
        self._data_version = 0
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._append_cache: Dict[str, _AppendCheckpoint] = {}
        self._append_epoch = 0
        self._append_storage_version = None
        self._connection = self._open_connection()
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._connection.execute("PRAGMA foreign_keys=ON")
                self._connection.execute("PRAGMA journal_mode=WAL")
                self._connection.execute("PRAGMA synchronous=FULL")
                self._create_schema()
            except Exception:
                self._connection.close()
                raise
        self._load_pricing_catalog()
        self._backfill_pricing_snapshots()
        self._fill_missing_openai_prices()

    def _fill_missing_openai_prices(self) -> None:
        """Repair only missing catalog quotes. Keep priced and free snapshots frozen."""
        with self._lock, self._connection:
            rows = self._connection.execute("""
                SELECT s.id, c.model, c.provider, s.timestamp, s.input_tokens,
                       s.cached_input_tokens, s.cache_write_input_tokens, s.output_tokens
                FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id
                JOIN history_contexts c ON c.id=s.context_id
                JOIN pricing_snapshots p ON p.id=s.rate_snapshot_id
                WHERE s.pricing_status='unpriced' AND s.source_kind='codex'
                  AND c.model IN ('gpt-6.1-terra','gpt-6.3-astra')
                  AND json_extract(p.snapshot_json,'$.note')='No official price is configured for this model.'
            """).fetchall()
            for row in rows:
                quote = self._quote_for_usage(
                    row["model"], row["provider"], row["timestamp"], row["input_tokens"],
                    row["cached_input_tokens"], row["cache_write_input_tokens"], row["output_tokens"])
                if quote["pricing_status"] == "priced":
                    self._save_quote_on_snapshot(row["id"], quote)


    def _open_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), check_same_thread=False)
        try:
            check = connection.execute("PRAGMA quick_check(1)").fetchone()
            healthy = bool(check and str(check[0]).casefold() == "ok")
        except sqlite3.DatabaseError as error:
            connection.close()
            if "malformed" not in str(error).casefold():
                raise
            healthy = False
        if healthy:
            return connection

        connection.close()
        backups: List[str] = []
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.db_path) + suffix)
            if not candidate.exists():
                continue
            backup = Path(f"{candidate}.corrupt-{stamp}.bak")
            candidate.replace(backup)
            backups.append(str(backup))
        self.database_recovery = {
            "status": "rebuilt",
            "reason": "database failed SQLite quick_check",
            "backups": backups,
        }
        return sqlite3.connect(str(self.db_path), check_same_thread=False)

    def close(self) -> None:
        with self._scan_lock, self._lock:
            self._maintain_storage(force=True)
            self._connection.close()

    @staticmethod
    def _json_object(value: Any) -> Dict[str, Any]:
        try:
            result = json.loads(value) if isinstance(value, str) else value
        except (ValueError, TypeError):
            result = None
        return result if isinstance(result, dict) else {}

    def _pricing_snapshot_id(self, snapshot: Mapping[str, Any]) -> int:
        encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode("utf-8")).digest()
        self._connection.execute(
            "INSERT OR IGNORE INTO pricing_snapshots(snapshot_hash,snapshot_json) VALUES (?,?)",
            (digest, encoded))
        return int(self._connection.execute(
            "SELECT id FROM pricing_snapshots WHERE snapshot_hash=?", (digest,)).fetchone()[0])

    def _stored_pricing_rules(self) -> List[Dict[str, Any]]:
        with self._lock:
            try:
                row = self._connection.execute("SELECT rules_json FROM pricing_config WHERE id=1").fetchone()
            except sqlite3.DatabaseError:
                row = None
        if not row:
            return []
        try:
            value = json.loads(row[0])
        except (ValueError, TypeError):
            return []
        return value if isinstance(value, list) else []

    def _load_pricing_catalog(self) -> None:
        self.pricing = PricingCatalog(rules=self._stored_pricing_rules())

    def _quote_for_usage(
        self, model: str, provider: str, timestamp: str,
        input_tokens: int, cached_input_tokens: int,
        cache_write_input_tokens: int, output_tokens: int,
        rate_snapshot: Optional[Mapping[str, Any]] = None,
        aggregate=False, hermes_metadata=None,
    ) -> Dict[str, Any]:
        usage = {
            "timestamp": timestamp,
            "input_tokens": int(input_tokens or 0),
            "cached_input_tokens": int(cached_input_tokens or 0),
            "cache_write_input_tokens": int(cache_write_input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "provider": provider,
        }
        quote = None
        if aggregate:
            # Hermes reports disjoint input/read/write buckets; the pricing
            # catalog expects input inclusive of both cache buckets. Convert
            # only at this boundary, including when replaying frozen rates.
            usage['input_tokens'] = sum(max(0, usage[key]) for key in (
                'input_tokens', 'cached_input_tokens', 'cache_write_input_tokens'))
            usage['aggregate'] = True
            if rate_snapshot and rate_snapshot.get('cost_origin') == 'hermes_reported':
                rate_snapshot = None
        if rate_snapshot:
            frozen = getattr(self.pricing, "quote_from_snapshot", None)
            if callable(frozen):
                quote = frozen(dict(rate_snapshot), model=model, **{k: v for k, v in usage.items() if k != 'aggregate'})
        if quote is None:
            try:
                quote = self.pricing.quote(model, **usage)
            except TypeError:
                usage.pop("provider", None)
                quote = self.pricing.quote(model, **usage)
        status = str(getattr(quote, "status", "unpriced"))
        rate = getattr(quote, "rate_snapshot", None)
        rate = dict(rate) if isinstance(rate, Mapping) else {}
        snapshot_status = str(rate.get("status") or status)
        is_priced = bool(getattr(quote, "is_priced", status in ("priced", "free")))
        if status == "unpriced" or snapshot_status == "unpriced":
            is_priced = False
        elif snapshot_status == "free":
            is_priced = True
        if not rate:
            rate = {
                "status": status,
                "pricing_model": getattr(quote, "pricing_model", None),
                "rate_band": getattr(quote, "rate_band", None),
                "source": getattr(quote, "source_url", None),
                "note": getattr(quote, "note", None),
            }
        multiplier = _as_float(getattr(quote, "cost_multiplier", 1.0))
        if multiplier is None:
            multiplier = 1.0
        before = getattr(quote, "cost_before_discount_usd", None)
        after = getattr(quote, "cost_after_discount_usd", None)
        if before is None and is_priced:
            before = getattr(quote, "estimated_cost_usd", None)
        if after is None and is_priced:
            after = getattr(quote, "estimated_cost_usd", None)
        before = _as_float(before) if is_priced else None
        after = _as_float(after) if is_priced else None
        breakdown = getattr(quote, "cost_breakdown_before_discount", None)
        if not isinstance(breakdown, Mapping):
            breakdown = {}
        saving_before = getattr(quote, "cache_savings_before_discount_usd", None)
        saving_after = getattr(quote, "cache_savings_after_discount_usd", None)
        result = {
            "pricing_status": snapshot_status if is_priced else "unpriced",
            "rate_snapshot": dict(rate),
            "cost_multiplier": multiplier,
            "cost_before_discount_usd": before,
            "cost_after_discount_usd": after,
            "cost_breakdown_before_discount": dict(breakdown),
            "cache_savings_before_discount_usd": _as_float(saving_before),
            "cache_savings_after_discount_usd": _as_float(saving_after),
        }
        if aggregate:
            metadata = hermes_metadata or {}
            rate = result['rate_snapshot']
            rate['cost_origin'] = 'reference_estimate' if is_priced else 'unpriced'
            limitation = 'Hermes 聚合用量按普通档参考价估算；无法判断是否触发长上下文阶梯价。'
            if limitation not in str(rate.get('note') or ''):
                rate['note'] = ((str(rate.get('note') or '') + ' ') if rate.get('note') else '') + limitation
            if not is_priced and str(metadata.get('cost_status')).lower() in (
                    'estimated', 'actual', 'known', 'confirmed', 'reported', 'priced'):
                amount = _as_float(metadata.get('hermes_actual_cost_usd'))
                if amount is None or amount <= 0:
                    amount = _as_float(metadata.get('hermes_estimated_cost_usd'))
                if amount is not None and amount > 0:
                    result.update(pricing_status='priced', cost_before_discount_usd=amount,
                                  cost_after_discount_usd=amount, cost_multiplier=1.0)
                    rate.update(status='priced', cost_origin='hermes_reported',
                                source=metadata.get('cost_source'), note='Hermes 自报费用；未找到模型参考价。')
        return result

    def _backfill_pricing_snapshots(self) -> None:
        with self._lock:
            rows = self._connection.execute("""SELECT s.*, c.provider, c.model
                FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id
                JOIN history_contexts c ON c.id=s.context_id
                WHERE s.rate_snapshot_id IS NULL AND (s.rate_snapshot='{}' OR s.rate_snapshot='')""").fetchall()
            if not rows:
                return
            self._connection.execute("BEGIN")
            try:
                for row in rows:
                    quote = self._quote_for_usage(
                        row["model"], row["provider"], row["timestamp"], row["input_tokens"],
                        row["cached_input_tokens"], row["cache_write_input_tokens"], row["output_tokens"])
                    self._save_quote_on_snapshot(row["id"], quote)
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise

    def _save_quote_on_snapshot(self, snapshot_id: int, quote: Mapping[str, Any]) -> None:
        rate_snapshot_id = self._pricing_snapshot_id(quote["rate_snapshot"])
        self._connection.execute("""UPDATE history_snapshots SET pricing_status=?, rate_snapshot=?,
            rate_snapshot_id=?, cost_multiplier=?, cost_before_discount_usd=?, cost_after_discount_usd=?,
            cost_breakdown_before_discount=?, cache_savings_before_discount_usd=?,
            cache_savings_after_discount_usd=? WHERE id=?""", (
            quote["pricing_status"], "{}", rate_snapshot_id,
            quote["cost_multiplier"], quote["cost_before_discount_usd"],
            quote["cost_after_discount_usd"], json.dumps(quote["cost_breakdown_before_discount"],
                ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            quote["cache_savings_before_discount_usd"], quote["cache_savings_after_discount_usd"],
            snapshot_id))

    @staticmethod
    def _validate_cleanup_days(days: Any) -> int:
        if type(days) is not int or not 1 <= days <= 36500:
            raise ValueError("清理天数必须是 1 到 36500 之间的整数")
        return days

    def _cleanup_meta_locked(self) -> Tuple[int, Optional[_dt.date]]:
        values = {row["key"]: row["value"] for row in self._connection.execute(
            "SELECT key, value FROM history_meta WHERE key IN ('cleanup_days','cleanup_before')")}
        cleanup_days = 30
        try:
            stored_days = int(values.get("cleanup_days", "30"))
            if 1 <= stored_days <= 36500:
                cleanup_days = stored_days
        except (TypeError, ValueError):
            pass
        raw_before = values.get("cleanup_before")
        if not raw_before:
            return cleanup_days, None
        try:
            cleanup_before = _dt.date.fromisoformat(raw_before)
        except (TypeError, ValueError) as error:
            raise sqlite3.DatabaseError("数据库中的清理边界日期无效") from error
        if cleanup_before.isoformat() != raw_before:
            raise sqlite3.DatabaseError("数据库中的清理边界日期无效")
        return cleanup_days, cleanup_before

    def _effective_cleanup_cutoff_locked(self, days: int) -> _dt.date:
        _stored_days, previous = self._cleanup_meta_locked()
        requested = self._local_now().date() - _dt.timedelta(days=days)
        return max(requested, previous) if previous else requested

    @staticmethod
    def _database_size(db_path: Path) -> int:
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += Path(str(db_path) + suffix).stat().st_size
            except FileNotFoundError:
                pass
        return size

    def _data_settings_locked(self) -> Dict[str, Any]:
        cleanup_days, cleanup_before = self._cleanup_meta_locked()
        row = self._connection.execute("""SELECT COALESCE(SUM(s.api_call_count),0) AS request_count,
                MIN(s.day) AS earliest_day, MAX(s.day) AS latest_day
            FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id""").fetchone()
        return {
            "database_path": str(self.db_path),
            "directory": str(self.db_path.parent),
            "database_bytes": self._database_size(self.db_path),
            "request_count": int(row["request_count"]),
            "earliest_day": row["earliest_day"],
            "latest_day": row["latest_day"],
            "cleanup_days": cleanup_days,
            "cleanup_before": cleanup_before.isoformat() if cleanup_before else None,
        }

    def data_settings(self) -> Dict[str, Any]:
        with self._lock:
            return self._data_settings_locked()

    def _cleanup_preview_locked(self, days: int, cutoff: _dt.date) -> Dict[str, Any]:
        cutoff_day = cutoff.isoformat()
        snapshots = self._connection.execute(
            "SELECT COUNT(*) FROM history_snapshots WHERE day < ?", (cutoff_day,)
        ).fetchone()[0]
        requests = self._connection.execute("""WITH candidates(logical_key, snapshot_id) AS (
                SELECT logical_key, snapshot_id FROM history_requests
                UNION SELECT logical_key, retained_snapshot_id FROM history_requests
                    WHERE retained_snapshot_id IS NOT NULL
                UNION SELECT logical_key, snapshot_id FROM history_sources
            )
            SELECT COALESCE(SUM(current.api_call_count),0) FROM history_requests r
            JOIN history_snapshots current ON current.id=r.snapshot_id
            WHERE EXISTS (
                SELECT 1 FROM candidates c JOIN history_snapshots s ON s.id=c.snapshot_id
                WHERE c.logical_key=r.logical_key AND s.day < ?
            ) AND NOT EXISTS (
                SELECT 1 FROM candidates c JOIN history_snapshots s ON s.id=c.snapshot_id
                WHERE c.logical_key=r.logical_key AND s.day >= ?
            )""", (cutoff_day, cutoff_day)).fetchone()[0]
        return {
            "days": days,
            "cutoff_day": cutoff_day,
            "request_count": int(requests),
            "snapshot_count": int(snapshots),
        }

    def preview_cleanup(self, days: int) -> Dict[str, Any]:
        days = self._validate_cleanup_days(days)
        with self._lock:
            cutoff = self._effective_cleanup_cutoff_locked(days)
            return self._cleanup_preview_locked(days, cutoff)

    def _cleanup_backup_locked(self) -> Path:
        backup_directory = self.db_path.parent / "backups"
        backup_directory.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup_path = backup_directory / ("usage-cleanup-%s-%s.sqlite3" % (stamp, uuid.uuid4().hex))
        target = None
        try:
            target = sqlite3.connect(str(backup_path), timeout=5.0)
            self._connection.backup(target)
            check = target.execute("PRAGMA quick_check(1)").fetchone()
            if not check or str(check[0]).casefold() != "ok":
                raise sqlite3.DatabaseError("SQLite 备份未通过完整性检查")
            target.close()
            target = None
            return backup_path
        except Exception:
            if target is not None:
                try:
                    target.close()
                except sqlite3.Error:
                    pass
            for suffix in ("", "-wal", "-shm"):
                try:
                    Path(str(backup_path) + suffix).unlink()
                except OSError:
                    pass
            raise

    def cleanup_history(self, days: int, expected_cutoff: Optional[str] = None) -> Dict[str, Any]:
        days = self._validate_cleanup_days(days)
        if expected_cutoff is not None:
            if not isinstance(expected_cutoff, str):
                raise ValueError("预览截止日期必须是 ISO 日期")
            try:
                parsed_expected = _dt.date.fromisoformat(expected_cutoff)
            except ValueError as error:
                raise ValueError("预览截止日期必须是 ISO 日期") from error
            if parsed_expected.isoformat() != expected_cutoff:
                raise ValueError("预览截止日期必须是 ISO 日期")

        # Dashboard reads take _query_lock before they open a reader; scanner
        # writes take only _lock.  This order blocks cache fills during a
        # destructive change without introducing a lock inversion.
        with self._query_lock:
            with self._lock:
                cutoff = self._effective_cleanup_cutoff_locked(days)
                cutoff_day = cutoff.isoformat()
                if expected_cutoff is not None and expected_cutoff != cutoff_day:
                    raise ValueError("清理截止日期已变化，请重新预览")

                # A verified online copy exists before any deletion or marker
                # change.  If copying/checking fails, the live DB is untouched.
                backup_path = self._cleanup_backup_locked()
                before_requests = int(self._connection.execute(
                    "SELECT COALESCE(SUM(s.api_call_count),0) FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id").fetchone()[0])
                before_snapshots = int(self._connection.execute(
                    "SELECT COUNT(*) FROM history_snapshots WHERE day < ?", (cutoff_day,)
                ).fetchone()[0])
                try:
                    self._connection.execute("BEGIN")
                    affected = {row[0] for row in self._connection.execute("""SELECT logical_key
                        FROM history_sources src JOIN history_snapshots s ON s.id=src.snapshot_id
                        WHERE s.day < ?
                        UNION SELECT logical_key FROM history_requests r
                            JOIN history_snapshots s ON s.id=r.snapshot_id WHERE s.day < ?
                        UNION SELECT logical_key FROM history_requests r
                            JOIN history_snapshots s ON s.id=r.retained_snapshot_id WHERE s.day < ?""",
                        (cutoff_day, cutoff_day, cutoff_day)).fetchall()}
                    self._connection.execute("""DELETE FROM history_sources WHERE snapshot_id IN (
                        SELECT id FROM history_snapshots WHERE day < ?)""", (cutoff_day,))
                    self._connection.execute("""UPDATE history_requests SET retained_snapshot_id=NULL
                        WHERE retained_snapshot_id IN (
                            SELECT id FROM history_snapshots WHERE day < ?)""", (cutoff_day,))
                    # Preserve a surviving current winner if a damaged or old
                    # ledger has no source/retained reference for that row.
                    self._connection.execute("""UPDATE history_requests SET retained_snapshot_id=snapshot_id
                        WHERE retained_snapshot_id IS NULL
                        AND logical_key IN (SELECT logical_key FROM history_requests
                            WHERE snapshot_id IN (SELECT id FROM history_snapshots WHERE day < ?))
                        AND snapshot_id IN (SELECT id FROM history_snapshots WHERE day >= ?)
                        AND NOT EXISTS (SELECT 1 FROM history_sources src
                            WHERE src.logical_key=history_requests.logical_key
                            AND src.snapshot_id=history_requests.snapshot_id)""", (cutoff_day, cutoff_day))
                    self._rebuild_logical_records(affected)
                    self._connection.execute("DELETE FROM history_snapshots WHERE day < ?", (cutoff_day,))
                    self._collect_unused_snapshots()
                    self._connection.execute("""UPDATE source_files SET record_count=(
                        SELECT COUNT(*) FROM history_sources WHERE history_sources.file_id=source_files.id)""")
                    self._connection.execute("INSERT OR REPLACE INTO history_meta(key,value) VALUES (?,?)",
                                             ("cleanup_before", cutoff_day))
                    self._connection.execute("INSERT OR REPLACE INTO history_meta(key,value) VALUES (?,?)",
                                             ("cleanup_days", str(days)))
                    self._connection.commit()
                except Exception:
                    self._connection.rollback()
                    raise

                # Cleanup is committed and recoverable from backup_path even
                # if physical compaction fails; report that limitation without
                # pretending the logical cleanup failed.
                space_reclaimed = True
                try:
                    self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    self._connection.execute("VACUUM")
                    checkpoint = self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if checkpoint and checkpoint[0]:
                        space_reclaimed = False
                    self._last_maintenance = time.monotonic()
                except sqlite3.DatabaseError:
                    space_reclaimed = False
                after_requests = int(self._connection.execute(
                    "SELECT COALESCE(SUM(s.api_call_count),0) FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id").fetchone()[0])
                after_old_snapshots = int(self._connection.execute(
                    "SELECT COUNT(*) FROM history_snapshots WHERE day < ?", (cutoff_day,)
                ).fetchone()[0])
                self._invalidate_append_cache()
                self._data_version += 1
                self._dashboard_cache.clear()
                settings = self._data_settings_locked()
                result = {
                    "ok": True,
                    "cutoff_day": cutoff_day,
                    "deleted_requests": max(0, before_requests - after_requests),
                    "deleted_snapshots": max(0, before_snapshots - after_old_snapshots),
                    "backup_path": str(backup_path),
                    "settings": settings,
                }
                if not space_reclaimed:
                    result["space_reclaimed"] = False
                return result

    def relocate_database(
        self,
        directory: Path | str,
        persist: Optional[Callable[[str], Any]] = None,
    ) -> Dict[str, Any]:
        if not isinstance(directory, (Path, str)):
            raise ValueError("保存目录必须是绝对路径")
        requested_directory = Path(directory).expanduser()
        if not requested_directory.is_absolute():
            raise ValueError("保存目录必须是绝对路径")
        try:
            destination_directory = requested_directory.resolve(strict=True)
        except OSError as error:
            raise ValueError("保存目录不存在或无法访问") from error
        if not destination_directory.is_dir():
            raise ValueError("保存路径必须是已存在的文件夹")
        destination = destination_directory / "usage.sqlite3"

        # Check the selected folder is writable before locking the live store.
        probe = destination_directory / (".codex-token-dashboard-write-test-%s.tmp" % uuid.uuid4().hex)
        try:
            descriptor = os.open(str(probe), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            probe.unlink()
        except OSError as error:
            try:
                probe.unlink()
            except OSError:
                pass
            raise ValueError("保存目录不可写") from error

        with self._query_lock:
            with self._lock:
                previous_path = self.db_path
                current_settings = self._data_settings_locked()
                current_path = previous_path.resolve()
                try:
                    requested_target = destination.resolve(strict=False)
                except OSError as error:
                    raise ValueError("数据库目标路径无效") from error
                if requested_target == current_path:
                    return {"ok": True, "settings": current_settings,
                            "previous_path": str(previous_path)}
                if destination.exists() or destination.is_symlink():
                    raise FileExistsError("目标文件夹中已存在 usage.sqlite3，拒绝覆盖")

                token = uuid.uuid4().hex
                temporary = destination_directory / (".usage.sqlite3-relocate-%s.tmp" % token)
                new_connection: Optional[sqlite3.Connection] = None
                final_created = False
                try:
                    target = sqlite3.connect(str(temporary), timeout=5.0)
                    try:
                        self._connection.backup(target)
                        check = target.execute("PRAGMA quick_check(1)").fetchone()
                        if not check or str(check[0]).casefold() != "ok":
                            raise sqlite3.DatabaseError("迁移后的数据库未通过完整性检查")
                    finally:
                        target.close()

                    # Reserve the destination without overwriting a database
                    # that appeared after the initial check, then atomically
                    # replace the empty reservation with the verified copy.
                    descriptor = os.open(str(destination), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    final_created = True
                    os.close(descriptor)
                    os.replace(str(temporary), str(destination))
                    new_connection = sqlite3.connect(str(destination), timeout=5.0, check_same_thread=False)
                    new_connection.row_factory = sqlite3.Row
                    new_connection.execute("PRAGMA foreign_keys=ON")
                    check = new_connection.execute("PRAGMA quick_check(1)").fetchone()
                    if not check or str(check[0]).casefold() != "ok":
                        raise sqlite3.DatabaseError("迁移后的数据库未通过完整性检查")
                    new_connection.execute("PRAGMA journal_mode=WAL")
                    new_connection.execute("PRAGMA synchronous=FULL")
                    new_settings = dict(current_settings)
                    new_settings["database_path"] = str(destination)
                    new_settings["directory"] = str(destination_directory)
                    new_settings["database_bytes"] = self._database_size(destination)
                    if persist is not None:
                        persisted = persist(str(destination))
                        if persisted is False:
                            raise RuntimeError("未能保存数据库位置设置")

                    old_connection = self._connection
                    self.db_path = destination
                    self._connection = new_connection
                    new_connection = None
                    self._invalidate_append_cache()
                    self._data_version += 1
                    self._dashboard_cache.clear()
                    try:
                        old_connection.close()
                    except sqlite3.Error:
                        pass
                    return {"ok": True, "settings": new_settings,
                            "previous_path": str(previous_path)}
                except Exception:
                    if new_connection is not None:
                        try:
                            new_connection.close()
                        except sqlite3.Error:
                            pass
                    cleanup_paths = [temporary]
                    if final_created:
                        cleanup_paths.append(destination)
                    for path in cleanup_paths:
                        for suffix in ("", "-wal", "-shm"):
                            try:
                                Path(str(path) + suffix).unlink()
                            except OSError:
                                pass
                    raise

    def _create_schema(self) -> None:
        # The history is authoritative, not a disposable copy of source files.
        # A request points at one coherent snapshot; source references share it.
        tables = {row[0] for row in self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        migrating = "usage_records" in tables
        timing_upgrade = ("history_snapshots" in tables and "speed_group_key" not in
                          {row[1] for row in self._connection.execute("PRAGMA table_info(history_snapshots)")})
        snapshot_columns = ({row[1] for row in self._connection.execute(
            "PRAGMA table_info(history_snapshots)")} if "history_snapshots" in tables else set())
        hermes_columns = {
            "source_kind": "TEXT NOT NULL DEFAULT 'codex'",
            "api_call_count": "INTEGER NOT NULL DEFAULT 1",
            "hermes_metadata": "TEXT NOT NULL DEFAULT '{}'",
        }
        if snapshot_columns and not set(hermes_columns).issubset(snapshot_columns):
            hermes_backup = Path(str(self.db_path) + '.pre-hermes.bak')
            if not hermes_backup.exists():
                target = sqlite3.connect(str(hermes_backup))
                try:
                    self._connection.backup(target)
                finally:
                    target.close()
        analytics_columns = {
            "cache_read_available", "cache_write_available", "ttft_ms", "thread_key",
            "parent_thread_key", "task_id", "agent_role", "speed_exclusion_reason",
            "pricing_status", "rate_snapshot", "cost_multiplier", "cost_before_discount_usd",
            "cost_after_discount_usd", "cost_breakdown_before_discount",
            "cache_savings_before_discount_usd", "cache_savings_after_discount_usd",
            "rate_snapshot_id",
        }
        analytics_upgrade = bool(tables.intersection({"history_snapshots", "usage_records", "source_files"})) \
            and not analytics_columns.issubset(snapshot_columns)
        request_timing_columns = {
            "request_duration_estimate_ms": "REAL",
            "request_output_tokens_per_second_estimate": "REAL",
            "request_timing_source": "TEXT",
            "request_speed_exclusion_reason": "TEXT",
        }
        request_timing_upgrade = bool(snapshot_columns) and not set(request_timing_columns).issubset(snapshot_columns)
        if request_timing_upgrade:
            request_backup = Path(str(self.db_path) + ".pre-request-speed.bak")
            if not request_backup.exists():
                target = sqlite3.connect(str(request_backup))
                try:
                    self._connection.backup(target)
                finally:
                    target.close()
        analytics_backup = None
        if analytics_upgrade:
            analytics_backup = Path(str(self.db_path) + ".pre-analytics.bak")
            if not analytics_backup.exists():
                target = sqlite3.connect(str(analytics_backup))
                try:
                    self._connection.backup(target)
                finally:
                    target.close()
        if timing_upgrade:
            timing_backup = Path(str(self.db_path) + ".pre-speed.bak")
            if not timing_backup.exists():
                target = sqlite3.connect(str(timing_backup))
                try:
                    self._connection.backup(target)
                finally:
                    target.close()
        backup = None
        if migrating:
            # The analytics backup already captures the exact pre-migration
            # database. Avoid creating a second full copy for legacy-ledger
            # migrations; keep the historical backup name for upgrades that
            # do not need the analytics schema backup.
            backup = analytics_backup or Path(str(self.db_path) + ".pre-history.bak")
            if not backup.exists():
                target = sqlite3.connect(str(backup))
                try:
                    self._connection.backup(target)
                finally:
                    target.close()
        try:
            self._connection.execute("BEGIN")
            if migrating:
                for table in ("source_files", "usage_records", "usage_sources"):
                    if table in tables:
                        self._connection.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
            statements = [
                """CREATE TABLE IF NOT EXISTS history_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID""",
                """CREATE TABLE IF NOT EXISTS source_files (
                    id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE,
                    mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
                    scanned_at TEXT NOT NULL, record_count INTEGER NOT NULL DEFAULT 0,
                    timezone TEXT NOT NULL DEFAULT '', parser_version INTEGER NOT NULL DEFAULT 0,
                    usage_format TEXT NOT NULL DEFAULT '')""",
                """CREATE TABLE IF NOT EXISTS hermes_sources (
                    path TEXT PRIMARY KEY, last_seen REAL, row_count INTEGER NOT NULL,
                    timezone TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS history_contexts (
                    id INTEGER PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
                    workspace TEXT NOT NULL, UNIQUE(provider, model, workspace))""",
                """CREATE TABLE IF NOT EXISTS pricing_snapshots (
                    id INTEGER PRIMARY KEY, snapshot_hash BLOB NOT NULL UNIQUE,
                    snapshot_json TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS history_snapshots (
                    id INTEGER PRIMARY KEY, fingerprint BLOB NOT NULL UNIQUE,
                    context_id INTEGER NOT NULL REFERENCES history_contexts(id), timestamp TEXT NOT NULL,
                    day TEXT NOT NULL, hour INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                    cached_input_tokens INTEGER NOT NULL, cache_write_input_tokens INTEGER NOT NULL,
                    reasoning_output_tokens INTEGER NOT NULL, total_tokens INTEGER NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'codex',
                    api_call_count INTEGER NOT NULL DEFAULT 1,
                    hermes_metadata TEXT NOT NULL DEFAULT '{}',
                    speed_group_key TEXT, speed_output_tokens INTEGER NOT NULL DEFAULT 0,
                    speed_duration_ms REAL NOT NULL DEFAULT 0,
                    request_duration_estimate_ms REAL,
                    request_output_tokens_per_second_estimate REAL,
                    request_timing_source TEXT, request_speed_exclusion_reason TEXT,
                    context_window_tokens INTEGER, context_input_tokens INTEGER,
                    context_observed_at TEXT,
                    cache_read_available INTEGER NOT NULL DEFAULT 0,
                    cache_write_available INTEGER NOT NULL DEFAULT 0,
                    ttft_ms REAL, thread_key TEXT, parent_thread_key TEXT, task_id TEXT,
                    agent_role TEXT NOT NULL DEFAULT 'unknown', speed_exclusion_reason TEXT,
                    pricing_status TEXT NOT NULL DEFAULT 'unpriced',
                    rate_snapshot TEXT NOT NULL DEFAULT '{}', rate_snapshot_id INTEGER,
                    cost_multiplier REAL NOT NULL DEFAULT 1,
                    cost_before_discount_usd REAL, cost_after_discount_usd REAL,
                    cost_breakdown_before_discount TEXT NOT NULL DEFAULT '{}',
                    cache_savings_before_discount_usd REAL,
                    cache_savings_after_discount_usd REAL)""",
                """CREATE TABLE IF NOT EXISTS history_requests (
                    logical_key BLOB PRIMARY KEY, snapshot_id INTEGER NOT NULL REFERENCES history_snapshots(id),
                    retained_snapshot_id INTEGER REFERENCES history_snapshots(id)) WITHOUT ROWID""",
                """CREATE TABLE IF NOT EXISTS history_sources (
                    file_id INTEGER NOT NULL REFERENCES source_files(id), logical_key BLOB NOT NULL,
                    snapshot_id INTEGER NOT NULL REFERENCES history_snapshots(id), source_line INTEGER NOT NULL,
                    PRIMARY KEY(file_id, logical_key)) WITHOUT ROWID""",
                "CREATE INDEX IF NOT EXISTS idx_history_logical ON history_sources(logical_key)",
                "CREATE INDEX IF NOT EXISTS idx_history_day ON history_snapshots(day)",
                # Only Hermes filters task_id directly. Codex resolves task members
                # by thread, retaining the full equality check after prefix lookup.
                """CREATE INDEX IF NOT EXISTS idx_history_hermes_task
                    ON history_snapshots(task_id) WHERE source_kind='hermes'""",
                """CREATE INDEX IF NOT EXISTS idx_history_thread_prefix
                    ON history_snapshots(substr(thread_key,1,10))""",
                "CREATE INDEX IF NOT EXISTS idx_history_timestamp ON history_snapshots(timestamp DESC)",
                "CREATE INDEX IF NOT EXISTS idx_history_tokens ON history_snapshots(total_tokens DESC, timestamp DESC)",
                """CREATE TABLE IF NOT EXISTS thread_relationships (
                    thread_key TEXT PRIMARY KEY, parent_thread_key TEXT,
                    agent_role TEXT NOT NULL DEFAULT 'main', updated_at TEXT NOT NULL) WITHOUT ROWID""",
                """CREATE TABLE IF NOT EXISTS pricing_config (
                    id INTEGER PRIMARY KEY CHECK (id=1), rules_json TEXT NOT NULL DEFAULT '[]',
                    rules_hash TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS reprice_previews (
                    token TEXT PRIMARY KEY, filters_json TEXT NOT NULL, rules_hash TEXT NOT NULL,
                    data_hash TEXT NOT NULL, request_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL) WITHOUT ROWID""",
                """CREATE VIEW IF NOT EXISTS usage_records AS
                    SELECT r.logical_key AS record_key, lower(hex(r.logical_key)) AS request_id,
                        '' AS source_path, 0 AS source_line, NULL AS response_id,
                        s.thread_key AS thread_id, s.timestamp, s.day, s.hour,
                        c.provider, c.provider AS provider_label, c.model, c.workspace,
                        s.input_tokens, s.output_tokens, s.cached_input_tokens,
                        s.cache_write_input_tokens, s.reasoning_output_tokens, s.total_tokens,
                        s.source_kind, s.api_call_count, s.hermes_metadata,
                        s.speed_group_key, s.speed_output_tokens, s.speed_duration_ms,
                        s.request_duration_estimate_ms, s.request_output_tokens_per_second_estimate,
                        s.request_timing_source, s.request_speed_exclusion_reason,
                        s.context_window_tokens, s.context_input_tokens, s.context_observed_at,
                        s.cache_read_available, s.cache_write_available, s.ttft_ms,
                        s.thread_key, s.parent_thread_key, s.task_id, s.agent_role,
                        s.speed_exclusion_reason, s.pricing_status,
                        COALESCE(p.snapshot_json,s.rate_snapshot) AS rate_snapshot,
                        s.cost_multiplier, s.cost_before_discount_usd, s.cost_after_discount_usd,
                        s.cost_breakdown_before_discount, s.cache_savings_before_discount_usd,
                        s.cache_savings_after_discount_usd
                    FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id
                    JOIN history_contexts c ON c.id=s.context_id
                    LEFT JOIN pricing_snapshots p ON p.id=s.rate_snapshot_id""",
            ]
            # Existing ledgers are preserved. Changed parser version makes
            # available logs rescan once, filling timing without clearing use.
            if timing_upgrade:
                self._connection.execute("ALTER TABLE history_snapshots ADD COLUMN speed_group_key TEXT")
                self._connection.execute("ALTER TABLE history_snapshots ADD COLUMN speed_output_tokens INTEGER NOT NULL DEFAULT 0")
                self._connection.execute("ALTER TABLE history_snapshots ADD COLUMN speed_duration_ms REAL NOT NULL DEFAULT 0")
            if "history_snapshots" in tables:
                migrations = {
                    **hermes_columns,
                    **request_timing_columns,
                    "context_window_tokens": "INTEGER",
                    "context_input_tokens": "INTEGER",
                    "context_observed_at": "TEXT",
                    "cache_read_available": "INTEGER NOT NULL DEFAULT 0",
                    "cache_write_available": "INTEGER NOT NULL DEFAULT 0",
                    "ttft_ms": "REAL",
                    "thread_key": "TEXT",
                    "parent_thread_key": "TEXT",
                    "task_id": "TEXT",
                    "agent_role": "TEXT NOT NULL DEFAULT 'unknown'",
                    "speed_exclusion_reason": "TEXT",
                    "pricing_status": "TEXT NOT NULL DEFAULT 'unpriced'",
                    "rate_snapshot": "TEXT NOT NULL DEFAULT '{}'",
                    "rate_snapshot_id": "INTEGER",
                    "cost_multiplier": "REAL NOT NULL DEFAULT 1",
                    "cost_before_discount_usd": "REAL",
                    "cost_after_discount_usd": "REAL",
                    "cost_breakdown_before_discount": "TEXT NOT NULL DEFAULT '{}'",
                    "cache_savings_before_discount_usd": "REAL",
                    "cache_savings_after_discount_usd": "REAL",
                }
                present = {row[1] for row in self._connection.execute(
                    "PRAGMA table_info(history_snapshots)")}
                for column, definition in migrations.items():
                    if column not in present:
                        self._connection.execute(
                            "ALTER TABLE history_snapshots ADD COLUMN %s %s" % (column, definition))
            self._connection.execute("DROP VIEW IF EXISTS usage_records")
            compact_indexes = self._connection.execute("""
                SELECT 1 FROM sqlite_master WHERE type='index' AND tbl_name='history_snapshots'
                AND name IN ('idx_history_task','idx_history_thread') LIMIT 1
            """).fetchone()
            if compact_indexes:
                self._connection.execute("DROP INDEX IF EXISTS idx_history_task")
                self._connection.execute("DROP INDEX IF EXISTS idx_history_thread")
            for statement in statements:
                self._connection.execute(statement)
            if not self._connection.execute(
                    "SELECT 1 FROM history_meta WHERE key='scan_defaults_60s_v1'").fetchone():
                # Apply this release's requested default once. Later explicit
                # user choices survive all subsequent starts and upgrades.
                self._connection.executemany("INSERT OR REPLACE INTO history_meta(key,value) VALUES (?,?)", [
                    ("auto_scan", "1"), ("scan_interval_seconds", str(DEFAULT_SCAN_INTERVAL_SECONDS)),
                    ("scan_defaults_60s_v1", "1"),
                ])
            # Deduplicate immutable rate objects while keeping the full JSON
            # available through usage_records and the request APIs.
            if "history_snapshots" in tables:
                for snapshot_row in self._connection.execute("""SELECT id,rate_snapshot
                    FROM history_snapshots WHERE rate_snapshot_id IS NULL
                    AND rate_snapshot NOT IN ('', '{}')""").fetchall():
                    snapshot_data = self._json_object(snapshot_row["rate_snapshot"])
                    if not snapshot_data:
                        continue
                    rate_id = self._pricing_snapshot_id(snapshot_data)
                    self._connection.execute("""UPDATE history_snapshots
                        SET rate_snapshot='{}',rate_snapshot_id=? WHERE id=?""",
                        (rate_id, snapshot_row["id"]))
            if migrating:
                if "source_files" in tables:
                    for row in self._connection.execute("SELECT * FROM legacy_source_files").fetchall():
                        self._connection.execute("""INSERT INTO source_files
                            (path, mtime_ns, size, scanned_at, record_count, timezone, parser_version)
                            VALUES (?, ?, ?, ?, ?, ?, 0)""", (
                            row["path"], row["mtime_ns"], row["size"], row["scanned_at"],
                            row["record_count"], row["timezone"] if "timezone" in row.keys() else ""))
                keys = set()
                # Seed canonical rows even if an old per-source ledger is partial.
                for row in self._connection.execute("SELECT * FROM legacy_usage_records").fetchall():
                    key = self._history_key(row)
                    snapshot = self._store_snapshot(key, row)
                    self._retain_snapshot(key, snapshot)
                    file_row = self._connection.execute(
                        "SELECT id FROM source_files WHERE path=?", (row["source_path"],)).fetchone()
                    if file_row:
                        self._store_source(file_row[0], key, snapshot, row["source_line"])
                    keys.add(key)
                if "usage_sources" in tables:
                    for row in self._connection.execute("SELECT * FROM legacy_usage_sources").fetchall():
                        key = self._history_key(row)
                        snapshot = self._store_snapshot(key, row)
                        file_row = self._connection.execute(
                            "SELECT id FROM source_files WHERE path=?", (row["source_path"],)).fetchone()
                        if file_row:
                            self._store_source(file_row[0], key, snapshot, row["source_line"])
                        else:
                            self._retain_snapshot(key, snapshot)
                        keys.add(key)
                # Legacy synthetic response ids identify cumulative-format files.
                for old_table in ("legacy_usage_records", "legacy_usage_sources"):
                    if old_table.removeprefix("legacy_") not in tables:
                        continue
                    for row in self._connection.execute(
                            f"SELECT source_path, response_id FROM {old_table}"):
                        self._connection.execute("UPDATE source_files SET usage_format=? WHERE path=?",
                            ("legacy" if str(row["response_id"] or "").startswith("legacy:") else "modern",
                             row["source_path"]))
                self._connection.execute("""UPDATE history_requests SET retained_snapshot_id=NULL
                    WHERE EXISTS (SELECT 1 FROM history_sources src
                        WHERE src.logical_key=history_requests.logical_key
                        AND src.snapshot_id=history_requests.retained_snapshot_id)""")
                self._rebuild_logical_records(keys)
                for table in ("usage_records", "usage_sources", "source_files"):
                    if table in tables:
                        self._connection.execute(f"DROP TABLE legacy_{table}")
                self.database_migration = {"status": "durable_history", "backup": str(backup),
                                           "records": len(keys)}
            stored_timezone = self._connection.execute(
                "SELECT value FROM history_meta WHERE key='timezone'").fetchone()
            if not stored_timezone or stored_timezone[0] != self.timezone_name:
                # Reproject retained timestamps too, even after all logs are gone.
                for row in self._connection.execute("SELECT id, timestamp FROM history_snapshots").fetchall():
                    _, day, hour = _parse_timestamp(row["timestamp"], timezone=self.timezone)
                    self._connection.execute("UPDATE history_snapshots SET day=?, hour=? WHERE id=?",
                                             (day, hour, row["id"]))
                self._connection.execute("INSERT OR REPLACE INTO history_meta VALUES ('timezone', ?)",
                                         (self.timezone_name,))
            self._repair_hermes_token_totals()
            self._collect_unused_snapshots()
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            raise
        # One-time physical compaction also enables automatic page reclamation.
        if self._connection.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            self._connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self._connection.execute("VACUUM")
        elif compact_indexes:
            # Repack only once on upgrade. A busy disk or a second connection
            # must not block startup; incremental vacuum will reclaim free pages.
            try:
                self._connection.execute("VACUUM")
            except sqlite3.OperationalError:
                pass
        self._connection.execute("PRAGMA journal_size_limit=1048576")
        self._connection.execute("PRAGMA wal_autocheckpoint=256")
        self._last_maintenance = time.monotonic()
        self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    @staticmethod
    def _logical_key(thread_id, response_id, source_path, source_line) -> str:
        if response_id:
            identity = "response\0%s\0%s" % (thread_id or "", response_id)
        else:
            identity = "source\0%s\0%d" % (source_path, source_line)
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _repair_hermes_token_totals(self) -> None:
        # Repair retained history too, even if the source disappeared or its
        # watermark has not changed. Rebuild snapshots through the normal
        # fingerprint path, preserving logical identities and frozen rates.
        rows = self._connection.execute("""SELECT u.*, r.snapshot_id
            FROM usage_records u JOIN history_requests r ON r.logical_key=u.record_key
            WHERE u.source_kind='hermes' AND u.total_tokens !=
                u.input_tokens+u.cached_input_tokens+u.cache_write_input_tokens+u.output_tokens""").fetchall()
        for old in rows:
            row = dict(old)
            row['total_tokens'] = _cache_input_tokens(row) + row['output_tokens']
            key = row['record_key']
            replacement = self._store_snapshot(key, row, preserve_pricing=True)
            self._connection.execute("""UPDATE history_sources SET snapshot_id=?
                WHERE logical_key=? AND snapshot_id=?""", (replacement, key, old['snapshot_id']))
            self._connection.execute("""UPDATE history_requests SET snapshot_id=?,
                retained_snapshot_id=CASE WHEN retained_snapshot_id=? THEN ? ELSE retained_snapshot_id END
                WHERE logical_key=?""", (replacement, old['snapshot_id'], replacement, key))

    def _history_key(self, row) -> bytes:
        if row["response_id"]:
            return bytes.fromhex(self._logical_key(row["thread_id"], row["response_id"],
                                                   row["source_path"], row["source_line"]))
        # Old telemetry without request ids has no perfect identity. Use the
        # session (or original filename), timestamp and usage rather than the
        # absolute location so moving an identical log cannot count it again.
        values = [row["thread_id"] or Path(row["source_path"]).name, row["timestamp"],
                  row["provider"], row["model"], row["workspace"]]
        values.extend(row[key] for key in self._token_columns())
        return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).digest()

    @staticmethod
    def _token_columns():
        return ("input_tokens", "output_tokens", "cached_input_tokens",
                "cache_write_input_tokens", "reasoning_output_tokens", "total_tokens")

    @staticmethod
    def _snapshot_rank(row):
        if 'source_kind' in row.keys() and row['source_kind'] == 'hermes':
            return (row['timestamp'], row['id'])
        return (row["total_tokens"], sum(bool(row[key]) for key in
                ("cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens")),
                sum(row[key] not in (None, "", "unknown", "Unknown") for key in
                    ("model", "provider", "workspace")),
                bool(row["speed_group_key"]) if "speed_group_key" in row.keys() else False,
                row["request_duration_estimate_ms"] is not None
                    if "request_duration_estimate_ms" in row.keys() else False,
                sum(row[key] is not None for key in
                    ("context_window_tokens", "context_input_tokens", "context_observed_at")
                    if key in row.keys()),
                row["timestamp"],
                row["source_line"] if "source_line" in row.keys() else 0,
                row["source_path"] if "source_path" in row.keys() else "")

    def _store_snapshot(self, key, row, force_reprice=False, preserve_pricing=False):
        if 'hermes_metadata' in row.keys() and row['source_kind'] == 'hermes':
            row = dict(self._json_object(row['hermes_metadata']), **dict(row))
        context = (row["provider"], row["model"], row["workspace"])
        self._connection.execute("INSERT OR IGNORE INTO history_contexts(provider,model,workspace) VALUES (?,?,?)",
                                 context)
        context_id = self._connection.execute(
            "SELECT id FROM history_contexts WHERE provider=? AND model=? AND workspace=?", context).fetchone()[0]
        tokens = tuple(int(row[name]) for name in self._token_columns())
        columns = set(row.keys())
        source_kind = row['source_kind'] if 'source_kind' in columns else 'codex'
        api_call_count = int(row['api_call_count']) if source_kind == 'hermes' else 1
        hermes_metadata = json.dumps({name: row.get(name) for name in (
            'session_id', 'task', 'profile_name', 'workspace_source', 'billing_provider',
            'billing_base_url', 'billing_mode', 'cost_status', 'cost_source',
            'hermes_estimated_cost_usd', 'hermes_actual_cost_usd', 'first_seen', 'last_seen',
            'source_identity')}, ensure_ascii=False, sort_keys=True) if source_kind == 'hermes' else '{}'
        speed = (row["speed_group_key"], row["speed_output_tokens"], row["speed_duration_ms"]) \
            if "speed_group_key" in columns else (None, 0, 0.0)
        request_timing = tuple(row[name] if name in columns else None for name in (
            "request_duration_estimate_ms", "request_output_tokens_per_second_estimate",
            "request_timing_source", "request_speed_exclusion_reason"))
        context_fields = tuple(row[name] if name in columns else None for name in (
            "context_window_tokens", "context_input_tokens", "context_observed_at"))
        raw_thread = row["thread_id"] if "thread_id" in columns else None
        raw_parent = row["parent_thread_id"] if "parent_thread_id" in columns else None
        thread_key = row["thread_key"] if "thread_key" in columns else None
        parent_thread_key = row["parent_thread_key"] if "parent_thread_key" in columns else None
        if thread_key is None and raw_thread:
            thread_key = hashlib.sha256(str(raw_thread).encode("utf-8")).hexdigest()
        if parent_thread_key is None and raw_parent:
            parent_thread_key = hashlib.sha256(str(raw_parent).encode("utf-8")).hexdigest()
        if source_kind == 'hermes':
            agent_role = row['agent_role']
            task_id = row['task_id']
        elif thread_key:
            agent_role = "subagent" if parent_thread_key else "main"
            task_id = row["task_id"] if "task_id" in columns and row["task_id"] else (parent_thread_key or thread_key)
            self._connection.execute("""INSERT INTO thread_relationships
                (thread_key,parent_thread_key,agent_role,updated_at) VALUES (?,?,?,?)
                ON CONFLICT(thread_key) DO UPDATE SET
                    parent_thread_key=COALESCE(excluded.parent_thread_key,thread_relationships.parent_thread_key),
                    agent_role=CASE WHEN excluded.agent_role='unknown' THEN thread_relationships.agent_role
                                    ELSE excluded.agent_role END,
                    updated_at=excluded.updated_at""",
                (thread_key, parent_thread_key, agent_role, _now_iso()))
        else:
            agent_role = "unknown"
            task_id = None
        cache_read_available = int(bool(row["cache_read_available"])) if "cache_read_available" in columns else 0
        cache_write_available = int(bool(row["cache_write_available"])) if "cache_write_available" in columns else 0
        ttft_ms = row["ttft_ms"] if "ttft_ms" in columns else None
        exclusion = row["speed_exclusion_reason"] if "speed_exclusion_reason" in columns else None
        previous = self._connection.execute("""SELECT s.*,
            COALESCE(p.snapshot_json,s.rate_snapshot) AS effective_rate_snapshot
            FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id
            LEFT JOIN pricing_snapshots p ON p.id=s.rate_snapshot_id
            WHERE r.logical_key=?""", (key,)).fetchone()
        frozen_snapshot = self._json_object(previous["effective_rate_snapshot"]) if previous else {}
        if force_reprice:
            frozen_snapshot = {}
        if preserve_pricing:
            # A derived-token migration must not reprice old self-reported
            # amounts, even if this release newly recognizes their model.
            quote = {name: row[name] for name in (
                'pricing_status', 'cost_multiplier', 'cost_before_discount_usd',
                'cost_after_discount_usd', 'cache_savings_before_discount_usd',
                'cache_savings_after_discount_usd')}
            quote['rate_snapshot'] = self._json_object(row['rate_snapshot'])
            quote['cost_breakdown_before_discount'] = self._json_object(row['cost_breakdown_before_discount'])
        else:
            quote = self._quote_for_usage(
                row["model"], row["provider"], row["timestamp"], tokens[0], tokens[2], tokens[3], tokens[1],
                rate_snapshot=frozen_snapshot or None, aggregate=source_kind == 'hermes',
                hermes_metadata=self._json_object(hermes_metadata))
        pricing_fields = (
            quote["pricing_status"],
            json.dumps(quote["rate_snapshot"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            quote["cost_multiplier"], quote["cost_before_discount_usd"], quote["cost_after_discount_usd"],
            json.dumps(quote["cost_breakdown_before_discount"], ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")), quote["cache_savings_before_discount_usd"],
            quote["cache_savings_after_discount_usd"],
        )
        rate_snapshot_id = self._pricing_snapshot_id(quote["rate_snapshot"])
        fingerprint = hashlib.sha256(key + json.dumps(
            [*context, row["timestamp"], *tokens, *([*speed] if speed[0] else []),
             cache_read_available, cache_write_available, ttft_ms, thread_key, parent_thread_key,
             task_id, agent_role, exclusion, *request_timing, *context_fields, *pricing_fields,
             source_kind, api_call_count, hermes_metadata], ensure_ascii=False, sort_keys=True,
             separators=(",", ":")).encode("utf-8")).digest()
        _, day, hour = _parse_timestamp(row["timestamp"], timezone=self.timezone)
        self._connection.execute("""INSERT OR IGNORE INTO history_snapshots
            (fingerprint,context_id,timestamp,day,hour,input_tokens,output_tokens,cached_input_tokens,
             cache_write_input_tokens,reasoning_output_tokens,total_tokens,
             speed_group_key,speed_output_tokens,speed_duration_ms,cache_read_available,
             cache_write_available,ttft_ms,thread_key,parent_thread_key,task_id,agent_role,
             speed_exclusion_reason,pricing_status,rate_snapshot,rate_snapshot_id,cost_multiplier,
             cost_before_discount_usd,cost_after_discount_usd,cost_breakdown_before_discount,
             cache_savings_before_discount_usd,cache_savings_after_discount_usd,
             request_duration_estimate_ms,request_output_tokens_per_second_estimate,
             request_timing_source,request_speed_exclusion_reason,
             context_window_tokens,context_input_tokens,context_observed_at,
             source_kind,api_call_count,hermes_metadata)
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (fingerprint, context_id, row["timestamp"], day, hour, *tokens, speed[0], speed[1], speed[2] or 0,
             cache_read_available, cache_write_available, ttft_ms, thread_key, parent_thread_key,
             task_id, agent_role, exclusion, pricing_fields[0], "{}", rate_snapshot_id,
             *pricing_fields[2:], *request_timing, *context_fields,
             source_kind, api_call_count, hermes_metadata))
        return self._connection.execute(
            "SELECT id FROM history_snapshots WHERE fingerprint=?", (fingerprint,)).fetchone()[0]

    def _snapshot(self, snapshot_id):
        return self._connection.execute("""SELECT s.*, c.provider,c.model,c.workspace
            FROM history_snapshots s JOIN history_contexts c ON c.id=s.context_id WHERE s.id=?""",
            (snapshot_id,)).fetchone()

    def _store_source(self, file_id, key, snapshot_id, line):
        previous = self._connection.execute("""SELECT snapshot_id, source_line FROM history_sources
            WHERE file_id=? AND logical_key=?""", (file_id, key)).fetchone()
        candidate = dict(self._snapshot(snapshot_id), source_line=line)
        if previous:
            prior = dict(self._snapshot(previous[0]), source_line=previous[1])
            if self._snapshot_rank(prior) > self._snapshot_rank(candidate):
                return
        self._connection.execute("INSERT OR REPLACE INTO history_sources VALUES (?,?,?,?)",
                                 (file_id, key, snapshot_id, line))

    def _retain_snapshot(self, key, snapshot_id):
        previous = self._connection.execute("SELECT retained_snapshot_id FROM history_requests WHERE logical_key=?",
                                            (key,)).fetchone()
        if previous and previous[0]:
            if self._snapshot_rank(self._snapshot(previous[0])) > self._snapshot_rank(self._snapshot(snapshot_id)):
                snapshot_id = previous[0]
        self._connection.execute("""INSERT INTO history_requests VALUES (?,?,?)
            ON CONFLICT(logical_key) DO UPDATE SET retained_snapshot_id=excluded.retained_snapshot_id""",
            (key, snapshot_id, snapshot_id))

    def _detach_source(self, file_id, keep_keys=(), retire_missing=False):
        # A missing request means source cleanup, not negative usage. Keep one
        # representative, not every deleted file, path, line or old snapshot.
        keys = set()
        for row in self._connection.execute("SELECT * FROM history_sources WHERE file_id=?", (file_id,)).fetchall():
            key = row["logical_key"]
            keys.add(key)
            if key not in keep_keys and not retire_missing:
                self._retain_snapshot(key, row["snapshot_id"])
        self._connection.execute("DELETE FROM history_sources WHERE file_id=?", (file_id,))
        return keys

    def _rebuild_logical_records(self, logical_keys) -> None:
        for key in set(logical_keys):
            candidates = self._connection.execute("""SELECT s.*, c.provider,c.model,c.workspace,
                refs.source_line, f.path AS source_path FROM history_sources refs
                JOIN history_snapshots s ON s.id=refs.snapshot_id
                JOIN history_contexts c ON c.id=s.context_id JOIN source_files f ON f.id=refs.file_id
                WHERE refs.logical_key=?""", (key,)).fetchall()
            retained = self._connection.execute(
                "SELECT retained_snapshot_id FROM history_requests WHERE logical_key=?", (key,)).fetchone()
            retained_id = retained[0] if retained else None
            if retained_id:
                candidates.append(self._snapshot(retained_id))
            if not candidates:
                self._connection.execute("DELETE FROM history_requests WHERE logical_key=?", (key,))
                continue
            winner = max(candidates, key=self._snapshot_rank)
            self._connection.execute("""INSERT INTO history_requests VALUES (?,?,?)
                ON CONFLICT(logical_key) DO UPDATE SET snapshot_id=excluded.snapshot_id""",
                (key, winner["id"], retained_id))

    def _collect_unused_snapshots(self):
        self._connection.execute("""DELETE FROM history_snapshots WHERE id NOT IN (
            SELECT snapshot_id FROM history_requests UNION SELECT retained_snapshot_id FROM history_requests
            WHERE retained_snapshot_id IS NOT NULL UNION SELECT snapshot_id FROM history_sources)""")
        self._connection.execute("DELETE FROM history_contexts WHERE id NOT IN (SELECT context_id FROM history_snapshots)")
        self._connection.execute("""DELETE FROM pricing_snapshots WHERE id NOT IN (
            SELECT rate_snapshot_id FROM history_snapshots WHERE rate_snapshot_id IS NOT NULL)""")

    def _maintain_storage(self, force=False):
        # Limit WAL and reclaim free pages without rewriting history each poll.
        if not force and time.monotonic() - self._last_maintenance < 60:
            return
        self._connection.execute("PRAGMA incremental_vacuum(256)").fetchall()
        self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self._last_maintenance = time.monotonic()

    def _files(self) -> List[Path]:
        found: Dict[str, Path] = {}
        self._complete_roots = []
        self._unavailable_roots = 0
        self._codex_path_status = []
        for index, root in enumerate(self.roots):
            archive = self._codex_autodiscover and index == 1
            item = {"path": str(root), "role": "archive" if archive else "sessions"}
            self._codex_path_status.append(item)
            try:
                mode = root.stat().st_mode
            except FileNotFoundError:
                # The default archive does not exist until Codex archives a
                # session. An auto-detected primary source can also be absent
                # on first run. A user-supplied --root must be reachable.
                item["status"] = ("optional_missing" if archive else "not_configured"
                                  if self._codex_autodiscover else "missing")
                if not self._codex_autodiscover:
                    self._unavailable_roots += 1
                # Definitely deleted roots can shed indexes, not durable data.
                self._complete_roots.append(root)
                continue
            except OSError as error:
                item["status"] = "invalid" if isinstance(error, NotADirectoryError) else "unreadable"
                self._unavailable_roots += 1
                continue
            if not stat_mode.S_ISDIR(mode):
                self._unavailable_roots += 1
                item["status"] = "invalid"
                continue
            try:
                errors = []
                files_seen = 0
                # os.walk reports enumeration failures; rglob can suppress them.
                for directory, _, filenames in os.walk(root, onerror=errors.append):
                    for name in filenames:
                        if name.lower().endswith(".jsonl"):
                            path = (Path(directory) / name).resolve()
                            found[str(path)] = path
                            files_seen += 1
                item.update(status="unreadable" if errors else "readable", files_seen=files_seen)
                if errors:
                    self._unavailable_roots += 1
                else:
                    self._complete_roots.append(root)
            except OSError:
                item["status"] = "unreadable"
                self._unavailable_roots += 1
        return sorted(found.values(), key=lambda path: str(path).casefold())

    def _local_now(self) -> _dt.datetime:
        value = self._clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=self.timezone)
        return value.astimezone(self.timezone)

    def scan(self, force: bool = False) -> ScanResult:
        # Manual refreshes and the poller share parser state and source indexes.
        # Serialize scans, while leaving the database writer free during I/O.
        with self._scan_lock:
            try:
                result = self._scan_files(force=True) if force else self._scan_files()
                if force:
                    self._scan_hermes(result, force=True)
                else:
                    self._scan_hermes(result)
                return result
            except Exception:
                with self._lock:
                    self._invalidate_append_cache()
                raise

    def _scan_hermes(self, result, force=False):
        path_status = result.source_paths["hermes"] = []
        if self.hermes_db is None:
            return
        from hermes_source import HermesSource, resolve_hermes_paths
        for index, path in enumerate(resolve_hermes_paths(self.hermes_db)):
            item = {"path": str(path), "role": "profile" if index else "state_db"}
            path_status.append(item)
            result.files_seen += 1
            try:
                if not stat_mode.S_ISREG(path.stat().st_mode):
                    item["status"] = "invalid"
                    result.hermes_source_errors += 1
                    result.hermes_unavailable += 1
                    continue
            except FileNotFoundError:
                required = index != 0 or self._hermes_explicit
                item["status"] = "missing" if required else "not_configured"
                result.hermes_source_errors += int(required)
                result.hermes_unavailable += 1
                continue
            except OSError as error:
                item["status"] = "invalid" if isinstance(error, NotADirectoryError) else "unreadable"
                result.hermes_source_errors += 1
                result.hermes_unavailable += 1
                continue
            with self._lock:
                previous = self._connection.execute('SELECT * FROM hermes_sources WHERE path=?', (str(path),)).fetchone()
                signature_key = 'hermes_signature:' + hashlib.sha256(str(path).encode('utf-8')).hexdigest()
                previous_signature = self._connection.execute('SELECT value FROM history_meta WHERE key=?', (signature_key,)).fetchone()
            watermark = ((previous['last_seen'], previous['row_count'])
                         if not force and previous and previous['timezone'] == self.timezone_name else None)
            try:
                source = HermesSource(path, self.timezone)
                rows, watermark = source.read(watermark, previous_signature[0] if previous_signature else None)
            except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError) as error:
                item["status"] = "unreadable" if isinstance(error, OSError) else "invalid"
                result.hermes_source_errors += 1
                result.hermes_unavailable += 1
                continue
            item.update(status="readable", records_seen=watermark[1])
            if rows is None:
                result.files_unchanged += 1
                continue
            with self._lock:
                try:
                    self._connection.execute('BEGIN')
                    self._connection.execute('''INSERT INTO source_files
                        (path,mtime_ns,size,scanned_at,usage_format) VALUES (?,0,0,?,'hermes')
                        ON CONFLICT(path) DO UPDATE SET scanned_at=excluded.scanned_at''', (str(path), _now_iso()))
                    file_id = self._connection.execute('SELECT id FROM source_files WHERE path=?', (str(path),)).fetchone()[0]
                    affected = self._detach_source(file_id, retire_missing=True)
                    _, cleanup_before = self._cleanup_meta_locked()
                    for row in rows:
                        if cleanup_before and row['day'] < cleanup_before.isoformat():
                            continue
                        identity = [str(path), row['session_id'], row['model'], row['billing_provider'], row['task'] or '']
                        key = hashlib.sha256(('hermes\0' + json.dumps(identity)).encode('utf-8')).digest()
                        row['source_identity'] = hashlib.sha256(str(path).encode('utf-8')).hexdigest()
                        self._store_source(file_id, key, self._store_snapshot(key, row), row['source_line'])
                        affected.add(key)
                    self._connection.execute('''UPDATE source_files SET record_count=(
                        SELECT COUNT(*) FROM history_sources WHERE file_id=?) WHERE id=?''', (file_id, file_id))
                    self._connection.execute('INSERT OR REPLACE INTO hermes_sources VALUES (?,?,?,?)',
                        (str(path), watermark[0], watermark[1], self.timezone_name))
                    self._connection.execute('INSERT OR REPLACE INTO history_meta VALUES (?,?)', (signature_key, source.read_signature))
                    self._rebuild_logical_records(affected)
                    self._collect_unused_snapshots()
                    self._connection.commit()
                    self._data_version += 1
                except Exception:
                    self._connection.rollback()
                    raise
            result.files_scanned += 1
            result.hermes_rows_read += len(rows)
            result.records_added += len(rows)

    def _invalidate_append_cache(self):
        self._append_cache.clear()
        self._append_epoch += 1

    @staticmethod
    def _simple_attribution(record):
        return (record.thread_id, record.turn_id, record.provider, record.model, record.workspace)

    def _append_groups(self, records):
        groups = {}
        for record in records:
            row = dict(vars(record), **vars(record.usage))
            groups.setdefault(self._history_key(row), []).append(record)
        return groups

    def _simple_append(self, path, stat, checkpoint):
        previous_size = checkpoint.signature[1]
        tail_size = stat.st_size - previous_size
        if not checkpoint.headers or tail_size > _APPEND_MAX_FAST_TAIL:
            return None
        try:
            digest = hashlib.sha256()
            with path.open('rb') as handle:
                opened = os.fstat(handle.fileno())
                if (opened.st_dev, opened.st_ino) != checkpoint.identity:
                    return None
                remaining = previous_size
                while remaining:
                    block = handle.read(min(remaining, 256 * 1024))
                    if not block:
                        return None
                    digest.update(block)
                    remaining -= len(block)
                if digest.digest() != checkpoint.digest:
                    return None
                tail = handle.read(tail_size)
            if len(tail) != tail_size or not tail.endswith(b'\n'):
                return None
            events = list(checkpoint.headers)
            # Split only on LF, exactly as the authoritative binary readline does.
            lines = tail[:-1].split(b'\n')
            for line, raw in enumerate(lines, checkpoint.lines + 1):
                text = raw.decode('utf-8', errors='replace')
                if text.strip():
                    event = json.loads(text)
                    if not _RolloutPrefix.simple_usage(event):
                        return None
                    events.append((line, event))
            if len(events) == len(checkpoint.headers):
                return None
            records, errors = self.parser.parse(path, simple_events=events)
            if errors or self.parser._read_failed or self.parser._read_limit != stat.st_size:
                return None
        except (OSError, ValueError, TypeError):
            return None
        groups = self._append_groups(records)
        attribution = self._simple_attribution(next(iter(checkpoint.groups.values()))[0])
        if (len(records) != len(events) - len(checkpoint.headers) or len(groups) != len(records)
                or any(key in checkpoint.groups for key in groups)
                or any(self._simple_attribution(record) != attribution for record in records)):
            return None
        digest.update(tail)
        return {**checkpoint.groups, **groups}, digest.digest(), checkpoint.lines + len(lines)

    def _scan_files(self, force=False) -> ScanResult:
        result = ScanResult()
        files = self._files()
        complete_roots = tuple(self._complete_roots)
        result.unavailable_roots = self._unavailable_roots
        result.source_paths["codex"] = self._codex_path_status
        result.files_seen = len(files)
        seen = {str(path) for path in files}
        with self._lock:
            storage_version = self._connection.execute('PRAGMA data_version').fetchone()[0]
            if force or storage_version != self._append_storage_version:
                self._invalidate_append_cache()
                self._append_storage_version = storage_version
            append_epoch = self._append_epoch
            checkpoints = dict(self._append_cache)
            existing = {row["path"]: row for row in self._connection.execute("SELECT * FROM source_files")}
        prepared = []
        attempted = set()
        for path in files:
            key = str(path)
            try:
                stat = path.stat()
            except OSError:
                attempted.add(key)
                result.incomplete_files += 1
                continue
            signature = (stat.st_mtime_ns, stat.st_size, self.timezone_name, PARSER_SCHEMA_VERSION)
            previous = existing.get(key)
            if not force and previous and tuple(previous[name] for name in
                    ("mtime_ns", "size", "timezone", "parser_version")) == signature:
                result.files_unchanged += 1
                continue
            result.files_scanned += 1
            attempted.add(key)
            identity = (stat.st_dev, stat.st_ino)
            checkpoint = checkpoints.get(key)
            if (checkpoint is not None and (not previous or checkpoint.identity != identity
                    or not (checkpoint.signature[1] < stat.st_size <= _APPEND_MAX_BYTES)
                    or checkpoint.signature != tuple(previous[name] for name in
                        ('mtime_ns', 'size', 'timezone', 'parser_version')))):
                checkpoint = None
            fast = self._simple_append(path, stat, checkpoint) if checkpoint else None
            if fast is not None:
                # A moving tail must go through the normal growth/retry path.
                try:
                    fast_after = path.stat()
                except OSError:
                    fast = None
                else:
                    if (fast_after.st_dev, fast_after.st_ino, fast_after.st_size,
                            fast_after.st_mtime_ns, fast_after.st_ctime_ns) != (
                            *identity, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns):
                        fast = None
            if fast is None:
                if checkpoint:
                    records, parse_errors = self.parser._parse_with_checkpoint(path, checkpoint.signature[1])
                else:
                    records, parse_errors = self.parser.parse(path)
            else:
                parse_errors = 0
            result.parse_errors += parse_errors
            try:
                after = path.stat()
                same_file = (after.st_dev, after.st_ino) == (stat.st_dev, stat.st_ino)
                stable = same_file and (after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
                    stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                grew = after.st_size > stat.st_size and after.st_size >= self.parser._read_limit \
                    and same_file
            except OSError:
                stable = grew = False
            complete = stable and not self.parser._incomplete_tail
            invalid_read = self.parser._read_failed or self.parser._read_identity != identity
            if invalid_read or not complete:
                result.incomplete_files += 1
            # A growing append-only log has usable committed JSONL records.
            # Replacements/truncations/read failures need a clean retry.
            if invalid_read or not (stable or (grew and fast is None)):
                continue
            usage_format = 'modern' if self.parser._has_modern else 'legacy'
            prefix = self.parser._prefix
            clean = complete and not parse_errors and self.parser._unterminated_line is None
            candidate = None
            prior = None
            groups = fast[0] if fast is not None else self._append_groups(records)
            if clean and self.parser._read_limit == stat.st_size:
                if fast is not None:
                    prior = checkpoint
                    _, digest, lines = fast
                    headers = checkpoint.headers
                elif prefix is not None:
                    if checkpoint and prefix.compared_digest == checkpoint.digest:
                        prior = checkpoint
                    digest, lines = prefix.digest.digest(), prefix.lines
                    headers = ()
                    if prefix.simple and prefix.saw_usage and groups:
                        attribution = self._simple_attribution(records[0])
                        # One attribution and one stable response per key ensure
                        # a new usage event cannot revise an old group or sample.
                        owner = prefix.headers[0][1]['payload'].get('id', '').strip()
                        context_owner = prefix.headers[-1][1]['payload'].get('thread_id', owner).strip()
                        if owner and owner == context_owner == attribution[0] and len(groups) == len(records) and all(
                                self._simple_attribution(record) == attribution and record.response_id
                                for record in records):
                            headers = tuple(prefix.headers)
                if not force and (fast is not None or prefix is not None) and len(groups) <= _APPEND_MAX_RECORDS \
                        and (fast is not None or len(records) <= _APPEND_MAX_RECORDS):
                    candidate = _AppendCheckpoint(signature, identity, digest, lines, headers, groups)
            prepared.append((key, signature, groups, parse_errors, complete, usage_format, prior, candidate))
        with self._lock:
            try:
                self._connection.execute("BEGIN")
                _cleanup_days, cleanup_before = self._cleanup_meta_locked()
                cutoff = cleanup_before.isoformat() if cleanup_before else None
                cache_valid = (append_epoch == self._append_epoch and storage_version ==
                               self._connection.execute('PRAGMA data_version').fetchone()[0])
                # A user cleanup/relocation may have committed while parsing.
                existing = {row["path"]: row for row in self._connection.execute("SELECT * FROM source_files")}
                affected = set()
                for key, signature, groups, parse_errors, complete, usage_format, prior, candidate in prepared:
                    previous = existing.get(key)
                    if cutoff:
                        eligible = {logical: [record for record in group if record.day >= cutoff]
                                    for logical, group in groups.items()}
                        result.records_skipped += sum(len(group) - len(eligible[logical])
                                                      for logical, group in groups.items())
                        groups = {logical: group for logical, group in eligible.items() if group}
                    new_keys = groups.keys()
                    superseded = previous and previous['usage_format'] == 'legacy' and usage_format == 'modern'
                    delta = (cache_valid and prior is not None and previous is not None
                             and previous['usage_format'] == usage_format)
                    if delta:
                        old = prior.groups
                        if cutoff:
                            old = {logical: [record for record in group if record.day >= cutoff]
                                   for logical, group in old.items()}
                            old = {logical: group for logical, group in old.items() if group}
                        changed = {logical for logical, group in groups.items() if old.get(logical) != group}
                        removed = old.keys() - new_keys
                        file_id = previous['id']
                        for logical in (changed & old.keys()) | removed:
                            if logical in removed:
                                link = self._connection.execute('''SELECT snapshot_id FROM history_sources
                                    WHERE file_id=? AND logical_key=?''', (file_id, logical)).fetchone()
                                if link:
                                    self._retain_snapshot(logical, link[0])
                            self._connection.execute('DELETE FROM history_sources WHERE file_id=? AND logical_key=?',
                                                     (file_id, logical))
                        affected.update(removed)
                    else:
                        changed = new_keys
                    writes = ((logical, record) for logical in changed for record in groups[logical])
                    parsed = [(logical, dict(vars(record), **vars(record.usage)))
                              for logical, record in sorted(writes, key=lambda item: item[1].source_line)]
                    if previous and parse_errors:
                        # A damaged rescan cannot prove corrections or legacy retirement.
                        file_id = previous["id"]
                        self._connection.execute("UPDATE source_files SET parser_version=0 WHERE id=?", (file_id,))
                        for logical, row in parsed:
                            if (previous["usage_format"] != "modern" or usage_format != "modern"
                                or not row["thread_id"] or not row["response_id"]
                                or logical in affected or self._connection.execute(
                                    "SELECT 1 FROM history_requests WHERE logical_key=?", (logical,)).fetchone()):
                                result.records_skipped += 1
                                continue
                            self._store_source(file_id, logical, self._store_snapshot(logical, row), row["source_line"])
                            affected.add(logical)
                            result.records_added += 1
                        self._connection.execute("""UPDATE source_files SET record_count=(
                            SELECT COUNT(*) FROM history_sources WHERE file_id=?) WHERE id=?""", (file_id, file_id))
                        continue
                    if not delta and previous and (complete or superseded):
                        # Old cumulative telemetry superseded by modern usage
                        # must not survive as a second copy of the same calls.
                        retire = bool(superseded)
                        affected.update(self._detach_source(previous["id"], new_keys, retire))
                    self._connection.execute("""INSERT INTO source_files
                        (path,mtime_ns,size,scanned_at,record_count,timezone,parser_version,usage_format)
                        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                        mtime_ns=excluded.mtime_ns,size=excluded.size,scanned_at=excluded.scanned_at,
                        record_count=excluded.record_count,timezone=excluded.timezone,
                        parser_version=excluded.parser_version,usage_format=excluded.usage_format""",
                        (key, signature[0], signature[1], _now_iso(), len(new_keys),
                         self.timezone_name, PARSER_SCHEMA_VERSION if complete and not parse_errors else 0,
                         usage_format))
                    file_id = self._connection.execute("SELECT id FROM source_files WHERE path=?", (key,)).fetchone()[0]
                    for logical, row in parsed:
                        self._store_source(file_id, logical, self._store_snapshot(logical, row), row["source_line"])
                    if not complete:
                        self._connection.execute("""UPDATE source_files SET record_count=(
                            SELECT COUNT(*) FROM history_sources WHERE file_id=?) WHERE id=?""",
                            (file_id, file_id))
                    affected.update(changed)
                    result.records_added += len(changed)
                    result.records_skipped += len(parsed) - len(changed)
                for path, previous in existing.items():
                    if previous['usage_format'] == 'hermes':
                        continue
                    if path not in seen and any(_is_within(Path(path), root) for root in complete_roots):
                        affected.update(self._detach_source(previous["id"]))
                        self._connection.execute("DELETE FROM source_files WHERE id=?", (previous["id"],))
                        result.files_removed += 1
                if affected or result.files_removed:
                    self._rebuild_logical_records(affected)
                    self._collect_unused_snapshots()
                self._connection.commit()
                # Publish only after a successful commit. Do not resurrect a
                # checkpoint invalidated by concurrent storage maintenance.
                if not cache_valid:
                    self._invalidate_append_cache()
                else:
                    for path in attempted | (self._append_cache.keys() - seen):
                        self._append_cache.pop(path, None)
                    for path, _, _, _, _, _, _, candidate in prepared:
                        if candidate is not None:
                            self._append_cache[path] = candidate
                            if len(self._append_cache) > _APPEND_MAX_FILES:
                                self._append_cache.pop(next(iter(self._append_cache)))
                if affected or result.files_removed:
                    self._data_version += 1
                self._maintain_storage()
            except Exception:
                self._connection.rollback()
                raise
        return result

    def _hermes_interval(self, row):
        if row['source_kind'] != 'hermes':
            return None
        metadata = self._json_object(row['hermes_metadata'])
        try:
            first = _dt.datetime.fromtimestamp(float(metadata['first_seen']), self.timezone).date()
            last = _dt.datetime.fromtimestamp(float(metadata['last_seen']), self.timezone).date()
            return first, last
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return (None, None)

    def _hermes_undated(self, row):
        interval = self._hermes_interval(row)
        return interval is not None and (interval[0] is None or interval[0] != interval[1])

    def _limit_hermes_interval(self, where, params, start):
        # last_seen is already bounded by the existing day predicate. A
        # cumulative row is usable for a range only if its beginning fits too.
        where.append("(source_kind <> 'hermes' OR CAST(json_extract(hermes_metadata, '$.first_seen') AS REAL) >= ?)")
        params.append(_dt.datetime.combine(start, _dt.time.min, tzinfo=self.timezone).timestamp())

    def _fetch_rows(
        self,
        days: Optional[int],
        provider: Optional[str],
        workspace: Optional[str],
        model: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        source_kind=None,
    ) -> List[sqlite3.Row]:
        where: List[str] = []
        params: List[Any] = []
        if source_kind not in (None, '', 'all', 'codex', 'hermes'):
            raise ValueError('source_kind must be codex or hermes')
        if source_kind in ('codex', 'hermes'):
            where.append('source_kind = ?')
            params.append(source_kind)
        if start_date is not None or end_date is not None:
            if not start_date or not end_date:
                raise ValueError("start_date and end_date must be supplied together")
            start = self._parse_local_date(start_date)
            end = self._parse_local_date(end_date)
            if start > end:
                raise ValueError("start_date must not be after end_date")
            where.append("day >= ? AND day <= ?")
            params.extend((start.isoformat(), end.isoformat()))
            self._limit_hermes_interval(where, params, start)
        elif days is not None and days > 0:
            today = self._local_now().date()
            cutoff = today - _dt.timedelta(days=days - 1)
            # day is an ISO date and is indexed, so this bounds the SQLite
            # read before Python builds dashboard aggregates.
            where.append("day >= ? AND day <= ?")
            params.extend((cutoff.isoformat(), today.isoformat()))
            self._limit_hermes_interval(where, params, cutoff)
        providers = self.catalog.resolve(provider)
        if providers:
            where.append("provider IN (%s)" % ",".join("?" for _ in providers))
            params.extend(providers)
        if workspace:
            where.append("workspace = ?")
            params.append(workspace)
        predicate = (" WHERE " + " AND ".join(where)) if where else ""
        # WAL permits a separate read connection while the background scanner
        # is rebuilding a changed rollout.  Keeping dashboard reads off the
        # writer lock prevents the desktop window from appearing frozen when
        # a large active session file changes.
        reader = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            reader.row_factory = sqlite3.Row
            reader.create_function("canonical_model", 1, canonical_model)
            if model:
                where.append("canonical_model(model) = ?")
                params.append(canonical_model(model))
            predicate = (" WHERE " + " AND ".join(where)) if where else ""
            rows = reader.execute(
                """SELECT request_id, timestamp, day, hour, provider, model, workspace,
                          input_tokens, output_tokens, cached_input_tokens, cache_write_input_tokens,
                          reasoning_output_tokens, total_tokens, source_kind, api_call_count, hermes_metadata,
                          speed_group_key, speed_output_tokens, speed_duration_ms, speed_exclusion_reason,
                          cache_read_available, cache_write_available, ttft_ms, pricing_status, rate_snapshot,
                          cost_before_discount_usd, cost_after_discount_usd, cache_savings_before_discount_usd,
                          cache_savings_after_discount_usd FROM usage_records"""
                + predicate + " ORDER BY day, hour, timestamp, request_id",
                params,
            ).fetchall()
        finally:
            reader.close()
        return rows

    @staticmethod
    def _parse_local_date(value: str) -> _dt.date:
        if not isinstance(value, str):
            raise ValueError("date must use YYYY-MM-DD format")
        try:
            parsed = _dt.date.fromisoformat(value)
        except ValueError:
            raise ValueError("date must use YYYY-MM-DD format") from None
        if parsed.isoformat() != value:
            raise ValueError("date must use YYYY-MM-DD format")
        return parsed

    def _thread_relationship_map(self, reader=None) -> Dict[str, Optional[str]]:
        if reader is not None:
            return {row["thread_key"]: row["parent_thread_key"] for row in
                    reader.execute("SELECT thread_key,parent_thread_key FROM thread_relationships")}
        reader = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            reader.row_factory = sqlite3.Row
            return self._thread_relationship_map(reader)
        finally:
            reader.close()

    @staticmethod
    def _root_thread_key(thread_key: Optional[str], relations: Mapping[str, Optional[str]]) -> Optional[str]:
        if not thread_key:
            return None
        current = str(thread_key)
        seen = set()
        while current in relations and relations[current] and current not in seen:
            seen.add(current)
            current = str(relations[current])
        return current

    def _filter_sql(
        self, *, days=0, provider=None, workspace=None, model=None,
        start_date=None, end_date=None, task_id=None, thread_key=None, source_kind=None, source_identity=None,
    ) -> Tuple[str, List[Any]]:
        where: List[str] = []
        params: List[Any] = []
        if source_kind not in (None, '', 'all', 'codex', 'hermes'):
            raise ValueError('source_kind must be codex or hermes')
        if source_kind in ('codex', 'hermes'):
            where.append('source_kind = ?')
            params.append(source_kind)
        if start_date is not None or end_date is not None:
            if not start_date or not end_date:
                raise ValueError("start_date and end_date must be supplied together")
            start, end = self._parse_local_date(start_date), self._parse_local_date(end_date)
            if start > end:
                raise ValueError("start_date must not be after end_date")
            where.append("day >= ? AND day <= ?")
            params.extend((start.isoformat(), end.isoformat()))
            self._limit_hermes_interval(where, params, start)
        elif days is not None and int(days) > 0:
            today = self._local_now().date()
            cutoff = today - _dt.timedelta(days=int(days) - 1)
            where.append("day >= ? AND day <= ?")
            params.extend((cutoff.isoformat(), today.isoformat()))
            self._limit_hermes_interval(where, params, cutoff)
        providers = self.catalog.resolve(provider)
        if providers:
            where.append("provider IN (%s)" % ",".join("?" for _ in providers))
            params.extend(providers)
        if workspace:
            where.append("workspace = ?")
            params.append(workspace)
        if model:
            where.append("canonical_model(model) = ?")
            params.append(canonical_model(model))
        if source_identity is not None:
            self._validate_thread_key(source_identity)
            where.append("json_extract(hermes_metadata, '$.source_identity') = ?")
            params.append(source_identity)
        if thread_key is not None:
            if source_kind == 'hermes':
                if not isinstance(thread_key, str) or not thread_key or len(thread_key) > 512:
                    raise ValueError('invalid Hermes session key')
            else:
                thread_key = self._validate_thread_key(thread_key)
            where.append("substr(thread_key,1,10) = ? AND thread_key = ?")
            params.extend((thread_key[:10], thread_key))
        if task_id and source_kind == 'hermes':
            where.append('task_id = ?')
            params.append('' if task_id == '主对话' else task_id)
        elif task_id:
            relations = self._thread_relationship_map()
            task_root = str(task_id)
            members = {key for key in relations
                       if self._root_thread_key(key, relations) == task_root}
            members.add(task_root)
            if members:
                if len(members) <= 256:
                    prefixes = sorted({key[:10] for key in members})
                    where.append("substr(thread_key,1,10) IN (%s)" % ",".join("?" for _ in prefixes))
                    params.extend(prefixes)
                where.append("thread_key IN (%s)" % ",".join("?" for _ in members))
                params.extend(sorted(members))
            else:
                where.append("0=1")
        predicate = (" WHERE " + " AND ".join(where)) if where else ""
        return predicate, params

    @staticmethod
    def _validate_thread_key(value: Any) -> str:
        if (not isinstance(value, str) or len(value) != 64
                or any(character not in "0123456789abcdef" for character in value)):
            raise ValueError("thread_key must be an existing de-identified thread key")
        return value

    def _query_filtered_rows(
        self, *, days=0, provider=None, workspace=None, model=None,
        start_date=None, end_date=None, task_id=None, source_kind=None,
    ) -> List[sqlite3.Row]:
        predicate, params = self._filter_sql(days=days, provider=provider, workspace=workspace,
            model=model, start_date=start_date, end_date=end_date, task_id=task_id, source_kind=source_kind)
        reader = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            reader.row_factory = sqlite3.Row
            reader.create_function("canonical_model", 1, canonical_model)
            return reader.execute(
                "SELECT * FROM usage_records" + predicate + " ORDER BY day,hour,timestamp,request_id",
                params).fetchall()
        finally:
            reader.close()

    def _provider_label(self, row):
        if row['source_kind'] == 'hermes' and row['provider'] == 'custom':
            return 'Hermes 自定义供应商'
        return self.catalog.label(row['provider'])

    def _request_dict(self, row: Mapping[str, Any], relations=None) -> Dict[str, Any]:
        relations = self._thread_relationship_map() if relations is None else relations
        thread_key = row["thread_key"]
        parent_key = row["parent_thread_key"]
        task_id = (row['task_id'] if row['source_kind'] == 'hermes'
                   else self._root_thread_key(thread_key, relations) or row['task_id'])
        rate_value = (row["effective_rate_snapshot"] if "effective_rate_snapshot" in row.keys()
                      else row["rate_snapshot"])
        rate_snapshot = self._json_object(rate_value)
        breakdown = self._json_object(row["cost_breakdown_before_discount"])
        return {
            "request_id": str(row["request_id"]),
            "source_kind": row['source_kind'], "api_call_count": _request_weight(row),
            "record_kind": 'aggregate' if row['source_kind'] == 'hermes' else 'request',
            "date_attribution": 'undated_interval' if self._hermes_undated(row) else 'day',
            **(self._json_object(row['hermes_metadata']) if row['source_kind'] == 'hermes' else {}),
            "timestamp": str(row["timestamp"]),
            "provider": str(row["provider"]),
            "provider_label": self._provider_label(row),
            "model": str(row["model"]),
            "workspace": str(row["workspace"]),
            "input_tokens": int(row["input_tokens"] or 0),
            "output_tokens": int(row["output_tokens"] or 0),
            "cached_input_tokens": int(row["cached_input_tokens"] or 0),
            "cache_write_input_tokens": int(row["cache_write_input_tokens"] or 0),
            "fresh_input_tokens": _fresh_input_tokens(
                row["input_tokens"], row["cached_input_tokens"], row["cache_write_input_tokens"],
                input_includes_cache=_input_includes_cache(row)),
            "cache_read_input_tokens": _cache_input_tokens(row) if row['cache_read_available'] else None,
            "cache_hit_rate": (int(row['cached_input_tokens'] or 0) / _cache_input_tokens(row)
                               if row['cache_read_available'] and _cache_input_tokens(row) > 0 else None),
            "fresh_input_tokens_estimated": not (
                bool(row["cache_read_available"]) and bool(row["cache_write_available"])),
            "reasoning_output_tokens": int(row["reasoning_output_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "cache_read_available": bool(row["cache_read_available"]),
            "cache_write_available": bool(row["cache_write_available"]),
            "task_id": task_id,
            "thread_key": thread_key,
            "parent_thread_key": parent_key,
            "agent_role": row["agent_role"] or "unknown",
            "cost_before_discount_usd": _as_float(row["cost_before_discount_usd"]),
            "cost_after_discount_usd": _as_float(row["cost_after_discount_usd"]),
            "pricing_status": str(row["pricing_status"] or "unpriced"),
            "rate_snapshot": rate_snapshot,
            "cost_multiplier": _as_float(row["cost_multiplier"]),
            "cost_breakdown_before_discount": breakdown,
            "cache_savings_before_discount_usd": _as_float(row["cache_savings_before_discount_usd"]),
            "cache_savings_after_discount_usd": _as_float(row["cache_savings_after_discount_usd"]),
            "ttft_ms": _as_float(row["ttft_ms"]),
            "speed_duration_ms": float(row["speed_duration_ms"] or 0),
            "speed_group_key": row["speed_group_key"],
            "request_duration_estimate_ms": _as_float(row["request_duration_estimate_ms"]),
            "request_output_tokens_per_second_estimate": _as_float(
                row["request_output_tokens_per_second_estimate"]),
            "request_timing_source": row["request_timing_source"],
            "request_speed_exclusion_reason": row["request_speed_exclusion_reason"],
            "context_window_tokens": (int(row["context_window_tokens"])
                                      if row["context_window_tokens"] is not None else None),
            "context_input_tokens": (int(row["context_input_tokens"])
                                     if row["context_input_tokens"] is not None else None),
            "context_observed_at": row["context_observed_at"],
        }

    def requests(
        self, *, days=30, provider=None, workspace=None, model=None, start_date=None,
        end_date=None, page=1, page_size=50, sort="time_desc", task_id=None, cost_mode="after",
        thread_key=None, source_kind=None, source_identity=None,
    ) -> Dict[str, Any]:
        if type(page) is not int or page < 1:
            raise ValueError("page must be a positive integer")
        if type(page_size) is not int or not 1 <= page_size <= 500:
            raise ValueError("page_size must be between 1 and 500")
        if sort not in ("time_desc", "token_desc", "cost_desc"):
            raise ValueError("sort must be time_desc, token_desc, or cost_desc")
        if cost_mode not in ("before", "after"):
            raise ValueError("cost_mode must be before or after")
        offset = (page - 1) * page_size
        predicate, params = self._filter_sql(
            days=days, provider=provider, workspace=workspace, model=model,
            start_date=start_date, end_date=end_date, task_id=task_id, thread_key=thread_key, source_kind=source_kind, source_identity=source_identity)
        order = {
            "time_desc": "timestamp DESC, request_id DESC",
            "token_desc": "total_tokens DESC, timestamp DESC, request_id DESC",
            "cost_desc": "(cost_%s_discount_usd IS NULL) ASC, cost_%s_discount_usd DESC, timestamp DESC, request_id DESC" % (cost_mode, cost_mode),
        }[sort]
        reader = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            reader.row_factory = sqlite3.Row
            reader.create_function("canonical_model", 1, canonical_model)
            reader.execute("BEGIN")
            totals = reader.execute("SELECT COUNT(*),COALESCE(SUM(api_call_count),0) FROM usage_records" + predicate, params).fetchone()
            total, request_count = int(totals[0]), int(totals[1])
            selected = reader.execute("SELECT * FROM usage_records" + predicate +
                " ORDER BY " + order + " LIMIT ? OFFSET ?", [*params, page_size, offset]).fetchall()
            relations = self._thread_relationship_map(reader)
        finally:
            reader.close()
        self.catalog.reload()
        return {
            "data": [self._request_dict(row, relations) for row in selected],
            "total": total,
            "request_count": request_count,
            "page": page,
            "page_size": page_size,
        }

    def request_detail(self, request_id: str) -> Optional[Dict[str, Any]]:
        if not isinstance(request_id, str) or len(request_id) != 64:
            return None
        try:
            key = bytes.fromhex(request_id)
        except ValueError:
            return None
        reader = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN")
            row = reader.execute("""SELECT lower(hex(r.logical_key)) AS request_id,
                s.*, COALESCE(p.snapshot_json,s.rate_snapshot) AS effective_rate_snapshot,
                c.provider,c.model,c.workspace FROM history_requests r
                JOIN history_snapshots s ON s.id=r.snapshot_id
                JOIN history_contexts c ON c.id=s.context_id
                LEFT JOIN pricing_snapshots p ON p.id=s.rate_snapshot_id
                WHERE r.logical_key=?""", (key,)).fetchone()
            relations = self._thread_relationship_map(reader) if row else {}
        finally:
            reader.close()
        if not row:
            return None
        self.catalog.reload()
        return self._request_dict(row, relations)

    def tasks(
        self, *, days=30, provider=None, workspace=None, model=None, start_date=None, end_date=None, source_kind=None,
    ) -> Dict[str, Any]:
        rows = self._query_filtered_rows(days=days, provider=provider, workspace=workspace,
                                         model=model, start_date=start_date, end_date=end_date, source_kind=source_kind)
        self.catalog.reload()
        relations = self._thread_relationship_map()
        grouped: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            thread_key = row["thread_key"]
            task_id = ((row['task_id'] or '主对话') if row['source_kind'] == 'hermes'
                   else self._root_thread_key(thread_key, relations) or row['task_id'])
            if not task_id:
                continue
            task = grouped.setdefault((row['source_kind'], str(task_id)), {
                'source_kind': row['source_kind'], 'relationship_available': row['source_kind'] == 'codex',
                "task_id": str(task_id), "workspace": str(row["workspace"]),
                "summary": self._empty_metrics(), "agents": {},
            })
            quote = self._stored_quote(row)
            self._add_metrics(task["summary"], row, quote)
            role = str(row["agent_role"] or ("subagent" if row["parent_thread_key"] else "main"))
            agent_key = (self._json_object(row["hermes_metadata"]).get("source_identity"), str(thread_key or "unknown"), str(row["model"]))
            agent = task["agents"].setdefault(agent_key, {
                "thread_key": thread_key, "parent_thread_key": row["parent_thread_key"],
                "agent_role": role, "model": str(row["model"]),
                "summary": self._empty_metrics(),
            })
            self._add_metrics(agent["summary"], row, quote)
            if role == "main":
                task["workspace"] = str(row["workspace"])
        output = []
        for task in grouped.values():
            agents = sorted(task["agents"].values(), key=lambda item: (
                item["agent_role"] != "main", str(item["thread_key"]), item["model"]))
            for agent in agents:
                agent["summary"] = self._metrics_aliases(agent["summary"])
            task["summary"] = self._metrics_aliases(task["summary"])
            task["agents"] = agents
            output.append(task)
        output.sort(key=lambda item: (-item["summary"]["total_tokens"], item["task_id"]))
        return {"data": output}

    def sessions(
        self, *, days=30, provider=None, workspace=None, model=None,
        start_date=None, end_date=None, source_kind=None,
    ) -> Dict[str, Any]:
        rows = self._query_filtered_rows(days=days, provider=provider, workspace=workspace,
                                         model=model, start_date=start_date, end_date=end_date, source_kind=source_kind)
        self.catalog.reload()
        grouped: Dict[str, Dict[str, Any]] = {}
        omitted_request_count = 0
        for row in rows:
            thread_key = row["thread_key"]
            if not thread_key:
                omitted_request_count += _request_weight(row)
                continue
            timestamp = str(row["timestamp"])
            metadata = self._json_object(row['hermes_metadata']) if row['source_kind'] == 'hermes' else {}
            first_seen = _as_float(metadata.get('first_seen'))
            start_timestamp = (_dt.datetime.fromtimestamp(first_seen, _dt.timezone.utc).isoformat()
                               if first_seen is not None else timestamp)
            session_key = (row['source_kind'], metadata.get('source_identity'), str(thread_key))
            session = grouped.setdefault(session_key, {
                'source_kind': row['source_kind'],
                **metadata,
                "thread_key": str(thread_key), "workspace": str(row["workspace"]),
                "models": set(), "request_count": 0, "input_tokens": 0,
                "output_tokens": 0, "total_tokens": 0,
                "cost_before_discount_usd": 0.0, "cost_after_discount_usd": 0.0,
                "unpriced_request_count": 0, "first_seen": start_timestamp,
                "last_seen": timestamp, "agent_role": str(row["agent_role"] or "unknown"),
            })
            session["models"].add(str(row["model"]))
            session["request_count"] += _request_weight(row)
            session["input_tokens"] += int(row["input_tokens"] or 0)
            session["output_tokens"] += int(row["output_tokens"] or 0)
            session["total_tokens"] += int(row["total_tokens"] or 0)
            if start_timestamp < session["first_seen"]:
                session["first_seen"] = start_timestamp
            if timestamp >= session["last_seen"]:
                session["last_seen"] = timestamp
                session["workspace"] = str(row["workspace"])
                session["agent_role"] = str(row["agent_role"] or "unknown")
            quote = self._stored_quote(row)
            if quote["is_priced"]:
                session["cost_before_discount_usd"] += float(quote["cost_before_discount_usd"] or 0)
                session["cost_after_discount_usd"] += float(quote["cost_after_discount_usd"] or 0)
            else:
                session["unpriced_request_count"] += _request_weight(row)

        data = []
        for session in grouped.values():
            session["models"] = sorted(session["models"])
            session["cost_before_discount_usd"] = round(session["cost_before_discount_usd"], 8)
            session["cost_after_discount_usd"] = round(session["cost_after_discount_usd"], 8)
            data.append(session)
        data.sort(key=lambda item: (item["last_seen"], item["thread_key"]), reverse=True)
        return {"data": data, "total": len(data),
                "omitted_request_count": omitted_request_count}

    def scan_options(self) -> Dict[str, Any]:
        with self._lock:
            values = {row["key"]: row["value"] for row in self._connection.execute(
                "SELECT key,value FROM history_meta WHERE key IN ('auto_scan','scan_interval_seconds')")}
        try:
            interval = float(values.get("scan_interval_seconds", str(DEFAULT_SCAN_INTERVAL_SECONDS)))
        except (TypeError, ValueError):
            interval = DEFAULT_SCAN_INTERVAL_SECONDS
        if not math.isfinite(interval):
            interval = DEFAULT_SCAN_INTERVAL_SECONDS
        interval = min(86400.0, max(0.25, interval))
        auto_scan = values.get("auto_scan", "1").strip().casefold() not in ("0", "false", "no")
        return {"auto_scan": auto_scan, "interval_seconds": interval}

    def set_scan_options(self, auto_scan: Any, interval_seconds: Any) -> Dict[str, Any]:
        if type(auto_scan) is not bool:
            raise ValueError("auto_scan must be a boolean")
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)):
            raise ValueError("interval_seconds must be a number")
        interval = float(interval_seconds)
        if not math.isfinite(interval) or not 0.25 <= interval <= 86400:
            raise ValueError("interval_seconds must be between 0.25 and 86400")
        with self._lock:
            self._connection.execute("INSERT OR REPLACE INTO history_meta(key,value) VALUES ('auto_scan',?)",
                                     ("1" if auto_scan else "0",))
            self._connection.execute("INSERT OR REPLACE INTO history_meta(key,value) VALUES ('scan_interval_seconds',?)",
                                     (str(interval),))
            self._connection.commit()
        return {"auto_scan": auto_scan, "interval_seconds": interval}

    def pricing_settings(self) -> Dict[str, Any]:
        with self._lock:
            return {"rules": self._stored_pricing_rules(), "catalog": self.pricing.metadata()}

    def set_pricing_rules(self, rules: Any) -> Dict[str, Any]:
        normalized = validate_pricing_rules(rules)
        encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        rules_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        with self._lock:
            self._connection.execute("""INSERT OR REPLACE INTO pricing_config
                (id,rules_json,rules_hash,updated_at) VALUES (1,?,?,?)""",
                (encoded, rules_hash, _now_iso()))
            self._connection.commit()
            self.pricing = PricingCatalog(rules=normalized)
        with self._query_lock:
            self._dashboard_cache.clear()
        return self.pricing_settings()

    def _pricing_rules_hash(self) -> str:
        rules = validate_pricing_rules(getattr(self.pricing, "rules", []))
        encoded = json.dumps(rules, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _reprice_data_hash(rows: Sequence[Mapping[str, Any]]) -> str:
        data = []
        for row in sorted(rows, key=lambda item: str(item["request_id"])):
            data.append([
                row["request_id"], row["timestamp"], row["provider"], row["model"], row["workspace"],
                row['source_kind'], row['api_call_count'], row['hermes_metadata'],
                *(int(row[name] or 0) for name in DashboardDB._token_columns()),
                row["rate_snapshot"], row["cost_before_discount_usd"],
                row["cost_after_discount_usd"],
            ])
        return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                              .encode("utf-8")).hexdigest()

    @staticmethod
    def _quote_totals(rows: Sequence[Mapping[str, Any]], quotes: Sequence[Mapping[str, Any]]) -> Tuple[float, float, int]:
        before = 0.0
        after = 0.0
        unpriced = 0
        for row, quote in zip(rows, quotes):
            if quote["pricing_status"] == "unpriced":
                unpriced += _request_weight(row)
                continue
            before += float(quote["cost_before_discount_usd"] or 0)
            after += float(quote["cost_after_discount_usd"] or 0)
        return round(before, 8), round(after, 8), unpriced

    def reprice_preview(
        self, *, days=0, provider=None, workspace=None, model=None,
        start_date=None, end_date=None, source_kind=None,
    ) -> Dict[str, Any]:
        filters = {"days": int(days or 0), "provider": provider, "workspace": workspace,
                   "model": model, "start_date": start_date, "end_date": end_date,
                   "source_kind": source_kind}
        # Match scan/dashboard lock order and hold a stable view through quote,
        # data hashing, and preview persistence. A concurrent scan or price edit
        # must invalidate this preview rather than mix two generations.
        with self._query_lock, self._lock:
            rows = self._query_filtered_rows(**filters)
            new_quotes = [self._quote_for_usage(
                row["model"], row["provider"], row["timestamp"], row["input_tokens"],
                row["cached_input_tokens"], row["cache_write_input_tokens"], row["output_tokens"],
                aggregate=row["source_kind"] == "hermes", hermes_metadata=self._json_object(row["hermes_metadata"]))
                for row in rows]
            old_quotes = [self._stored_quote(row) for row in rows]
            old_before, old_after, _old_unpriced = self._quote_totals(rows, old_quotes)
            new_before, new_after, unpriced = self._quote_totals(rows, new_quotes)
            token = uuid.uuid4().hex
            now = _dt.datetime.now(_dt.timezone.utc)
            expires = now + _dt.timedelta(minutes=15)
            rules_hash = self._pricing_rules_hash()
            data_hash = self._reprice_data_hash(rows)
            self._connection.execute("DELETE FROM reprice_previews WHERE expires_at < ?", (now.isoformat(),))
            self._connection.execute("""INSERT INTO reprice_previews
                (token,filters_json,rules_hash,data_hash,request_count,created_at,expires_at)
                VALUES (?,?,?,?,?,?,?)""", (
                token, json.dumps(filters, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                rules_hash, data_hash, len(rows), now.isoformat(), expires.isoformat()))
            self._connection.commit()
        return {
            "request_count": sum(_request_weight(row) for row in rows),
            "record_count": len(rows),
            "cost_before_discount_usd": new_before,
            "cost_after_discount_usd": new_after,
            "previous_cost_before_discount_usd": old_before,
            "previous_cost_after_discount_usd": old_after,
            "unpriced_request_count": unpriced,
            "preview_token": token,
        }

    def _reprice_backup_locked(self) -> Path:
        """Publish a verified ZIP beside the database before changing any prices."""
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = self.db_path.parent / f"usage-reprice-{stamp}-{uuid.uuid4().hex}.zip"
        with tempfile.TemporaryDirectory(dir=self.db_path.parent, prefix=".reprice-") as folder:
            copy = Path(folder) / "usage.sqlite3"
            backup = sqlite3.connect(str(copy), timeout=5.0)
            try:
                self._connection.backup(backup)
                check = backup.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise sqlite3.DatabaseError("reprice backup integrity check failed")
            finally:
                backup.close()
            archive = Path(folder) / "backup.zip"
            with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=3) as handle:
                handle.write(copy, copy.name)
            with zipfile.ZipFile(archive) as handle:
                if handle.namelist() != [copy.name] or handle.testzip() is not None:
                    raise sqlite3.DatabaseError("reprice archive integrity check failed")
            archive.replace(destination)
        return destination

    def reprice_apply(self, preview_token: str) -> Dict[str, Any]:
        if not isinstance(preview_token, str) or len(preview_token) != 32:
            raise ValueError("invalid or expired preview")
        with self._lock:
            preview = self._connection.execute(
                "SELECT * FROM reprice_previews WHERE token=?", (preview_token,)).fetchone()
            if not preview:
                raise ValueError("invalid or expired preview")
            try:
                expires = _dt.datetime.fromisoformat(preview["expires_at"])
                filters = json.loads(preview["filters_json"])
            except (ValueError, TypeError):
                raise ValueError("invalid or expired preview") from None
            if expires <= _dt.datetime.now(_dt.timezone.utc):
                self._connection.execute("DELETE FROM reprice_previews WHERE token=?", (preview_token,))
                self._connection.commit()
                raise ValueError("invalid or expired preview")
            if preview["rules_hash"] != self._pricing_rules_hash():
                self._connection.execute("DELETE FROM reprice_previews WHERE token=?", (preview_token,))
                self._connection.commit()
                raise ValueError("pricing settings changed after preview")
            rows = self._query_filtered_rows(**filters)
            if len(rows) != int(preview["request_count"]) or self._reprice_data_hash(rows) != preview["data_hash"]:
                self._connection.execute("DELETE FROM reprice_previews WHERE token=?", (preview_token,))
                self._connection.commit()
                raise ValueError("usage data changed after preview")
            backup_path = self._reprice_backup_locked()
            updated = 0
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                for row in rows:
                    key = bytes.fromhex(str(row["request_id"]))
                    stored = self._connection.execute("""SELECT r.snapshot_id,r.retained_snapshot_id,s.*,
                        c.provider,c.model,c.workspace FROM history_requests r
                        JOIN history_snapshots s ON s.id=r.snapshot_id
                        JOIN history_contexts c ON c.id=s.context_id WHERE r.logical_key=?""", (key,)).fetchone()
                    if not stored:
                        raise ValueError("usage data changed after preview")
                    new_snapshot = self._store_snapshot(key, dict(stored), force_reprice=True)
                    self._connection.execute("""UPDATE history_requests SET snapshot_id=?,
                        retained_snapshot_id=CASE WHEN retained_snapshot_id IS NULL THEN NULL ELSE ? END
                        WHERE logical_key=?""", (new_snapshot, new_snapshot, key))
                    self._connection.execute("UPDATE history_sources SET snapshot_id=? WHERE logical_key=?",
                                             (new_snapshot, key))
                    updated += _request_weight(row)
                self._connection.execute("DELETE FROM reprice_previews WHERE token=?", (preview_token,))
                self._rebuild_logical_records([bytes.fromhex(str(row["request_id"])) for row in rows])
                self._collect_unused_snapshots()
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise
            self._data_version += 1
            self._dashboard_cache.clear()
        return {"updated_count": updated, "backup_path": str(backup_path)}

    @staticmethod
    def _empty_metrics() -> Dict[str, Any]:
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "reasoning_output_tokens": 0,
            "total_tokens": 0,
            "request_count": 0,
            "request_metric_count": 0,
            "estimated_cost_usd": 0.0,
            "cost_before_discount_usd": 0.0,
            "cost_after_discount_usd": 0.0,
            "cache_savings_before_discount_usd": 0.0,
            "cache_savings_after_discount_usd": 0.0,
            "fresh_input_tokens": 0,
            "cache_read_available_count": 0,
            "cache_write_available_count": 0,
            "cache_read_input_tokens": 0,
            "_cache_read_cached_tokens": 0,
            "priced_tokens": 0,
            "unpriced_tokens": 0,
            "priced_request_count": 0,
            "unpriced_request_count": 0,
            "speed_output_tokens": 0,
            "speed_duration_ms": 0.0,
            "speed_sample_count": 0,
            "ttft_sample_count": 0,
            "_ttft_keys": set(),
            "_ttft_values": [],
            "_speed_keys": set(),
            "_speed_candidate_keys": set(),
            "_speed_exclusion_keys": set(),
            "_speed_exclusions": {},
        }

    @staticmethod
    def _add_metrics(target: Dict[str, Any], row: Mapping[str, Any], quote: Any) -> None:
        DashboardDB._accumulate_metrics((target,), row, quote)

    @staticmethod
    def _accumulate_metrics(targets, row, quote):
        # Compute request contributions once. Sample deduplication is group-specific.
        weight = _request_weight(row)
        codex = row["source_kind"] == "codex"
        speed_key = row["speed_group_key"]
        sample = str(speed_key or row["request_id"])
        candidate = sample if codex else ""
        duration = float(row["speed_duration_ms"] or 0)
        exclusion = row["speed_exclusion_reason"]
        ttft = _as_float(row["ttft_ms"])
        fresh = _fresh_input_tokens(row["input_tokens"], row["cached_input_tokens"],
                                    row["cache_write_input_tokens"], _input_includes_cache(row))
        read = bool(row["cache_read_available"])
        cache_input = _cache_input_tokens(row) if read else 0
        priced = quote["is_priced"]
        for target in targets:
            for key in ("input_tokens", "output_tokens", "cached_input_tokens",
                        "cache_write_input_tokens", "reasoning_output_tokens", "total_tokens"):
                target[key] += row[key] or 0
            target["request_metric_count"] += codex
            target["request_count"] += weight
            if candidate:
                target["_speed_candidate_keys"].add(candidate)
            if speed_key and duration > 0 and speed_key not in target["_speed_keys"]:
                target["_speed_keys"].add(speed_key)
                target["speed_sample_count"] += 1
                target["speed_output_tokens"] += int(row["speed_output_tokens"] or 0)
                target["speed_duration_ms"] += duration
            if (exclusion and exclusion != "outside_sample_day" and candidate
                    and candidate not in target["_speed_exclusion_keys"]):
                target["_speed_exclusion_keys"].add(candidate)
                counts = target["_speed_exclusions"]
                counts[str(exclusion)] = counts.get(str(exclusion), 0) + 1
            if ttft and ttft > 0 and sample and sample not in target["_ttft_keys"]:
                target["_ttft_keys"].add(sample)
                target["_ttft_values"].append(ttft)
                target["ttft_sample_count"] += 1
            target["fresh_input_tokens"] += fresh
            if read:
                target["cache_read_available_count"] += weight
                target["cache_read_input_tokens"] += cache_input
                target["_cache_read_cached_tokens"] += row["cached_input_tokens"] or 0
            if row["cache_write_available"]:
                target["cache_write_available_count"] += weight
            if priced:
                target["cost_before_discount_usd"] += quote["cost_before_discount_usd"] or 0
                target["cost_after_discount_usd"] += quote["cost_after_discount_usd"] or 0
                target["estimated_cost_usd"] += quote["cost_after_discount_usd"] or 0
                target["cache_savings_before_discount_usd"] += quote["cache_savings_before_discount_usd"] or 0
                target["cache_savings_after_discount_usd"] += quote["cache_savings_after_discount_usd"] or 0
                target["priced_tokens"] += row["total_tokens"] or 0
                target["priced_request_count"] += weight
            else:
                target["unpriced_tokens"] += row["total_tokens"] or 0
                target["unpriced_request_count"] += weight

    def _stored_quote(self, row: Mapping[str, Any], *, dashboard_rates=None) -> Dict[str, Any]:
        status = str(row["pricing_status"] or "unpriced")
        before = _as_float(row["cost_before_discount_usd"])
        after = _as_float(row["cost_after_discount_usd"])
        raw = row["rate_snapshot"]
        if dashboard_rates is None:
            rate_snapshot = self._json_object(raw)
        else:
            if raw not in dashboard_rates:
                dashboard_rates[raw] = self._json_object(raw)
            rate_snapshot = dashboard_rates[raw]
        is_priced = status in ("priced", "free")
        if is_priced and (before is None or after is None):
            result = self._quote_for_usage(
                row["model"], row["provider"], row["timestamp"], row["input_tokens"],
                row["cached_input_tokens"], row["cache_write_input_tokens"], row["output_tokens"],
                rate_snapshot=rate_snapshot or None)
            before = result["cost_before_discount_usd"]
            after = result["cost_after_discount_usd"]
            status = result["pricing_status"]
        return {
            "is_priced": is_priced,
            "pricing_status": status,
            "cost_before_discount_usd": before,
            "cost_after_discount_usd": after,
            "estimated_cost_usd": after,
            **({"cost_multiplier": (_as_float(row["cost_multiplier"])
                                    if row["cost_multiplier"] is not None else 1.0),
                "cost_breakdown_before_discount": self._json_object(row["cost_breakdown_before_discount"])}
               if dashboard_rates is None else {}),
            "rate_snapshot": rate_snapshot,
            "cache_savings_before_discount_usd": _as_float(row["cache_savings_before_discount_usd"]),
            "cache_savings_after_discount_usd": _as_float(row["cache_savings_after_discount_usd"]),
            "pricing_model": rate_snapshot.get("model"),
            "rate_band": rate_snapshot.get("rate_band"),
            "source_url": rate_snapshot.get("source"),
            "note": rate_snapshot.get("note"),
        }

    @staticmethod
    def _metrics_aliases(metrics: Mapping[str, Any]) -> Dict[str, Any]:
        # Short names make the JSON convenient for small charts while the
        # *_tokens names remain canonical and unambiguous.
        aliases = {
            **{key: int(value) for key, value in metrics.items()
               if key not in ("estimated_cost_usd", "cost_before_discount_usd",
                              "cost_after_discount_usd", "cache_savings_before_discount_usd",
                              "cache_savings_after_discount_usd", "speed_duration_ms",
                              "_speed_keys", "_ttft_keys", "_ttft_values",
                              "_speed_candidate_keys", "_speed_exclusion_keys", "_speed_exclusions",
                              "_cache_read_cached_tokens")},
            "speed_duration_ms": float(metrics["speed_duration_ms"]),
            "output_tokens_per_second": (round(metrics["speed_output_tokens"] * 1000 / metrics["speed_duration_ms"], 4)
                                        if metrics["speed_duration_ms"] > 0 else None),
            "estimated_cost_usd": round(float(metrics.get("cost_after_discount_usd", 0.0)), 8),
            "cost_before_discount_usd": round(float(metrics.get("cost_before_discount_usd", 0.0)), 8),
            "cost_after_discount_usd": round(float(metrics.get("cost_after_discount_usd", 0.0)), 8),
            "cache_savings_before_discount_usd": round(float(metrics.get("cache_savings_before_discount_usd", 0.0)), 8),
            "cache_savings_after_discount_usd": round(float(metrics.get("cache_savings_after_discount_usd", 0.0)), 8),
            "ttft_median_ms": DashboardDB._percentile_float(metrics.get("_ttft_values", []), 0.50),
            "ttft_p90_ms": DashboardDB._percentile_float(metrics.get("_ttft_values", []), 0.90),
            "ttft_coverage": (int(metrics.get("ttft_sample_count", 0)) / int(metrics.get("request_metric_count", 0))
                              if int(metrics.get("request_metric_count", 0)) else 0.0),
            "cache_hit_rate": (int(metrics.get("_cache_read_cached_tokens", 0)) /
                               int(metrics.get("cache_read_input_tokens", 0))
                               if int(metrics.get("cache_read_input_tokens", 0)) > 0
                               and 0 <= int(metrics.get('_cache_read_cached_tokens', 0)) <= int(metrics.get('cache_read_input_tokens', 0)) else None),
            "speed_coverage": (int(metrics.get("speed_sample_count", 0)) /
                               (int(metrics.get("speed_sample_count", 0)) + len(metrics.get("_speed_exclusion_keys", set())))
                               if (int(metrics.get("speed_sample_count", 0)) + len(metrics.get("_speed_exclusion_keys", set()))) else 0.0),
            "speed_exclusions": dict(metrics.get("_speed_exclusions", {})),
            "input": int(metrics["input_tokens"]),
            "output": int(metrics["output_tokens"]),
            "cache": int(metrics["cached_input_tokens"]),
            "cached": int(metrics["cached_input_tokens"]),
            "cache_write": int(metrics["cache_write_input_tokens"]),
            "reasoning": int(metrics["reasoning_output_tokens"]),
            "total": int(metrics["total_tokens"]),
        }
        aliases["estimated_cost"] = aliases["estimated_cost_usd"]
        coverage_tokens = aliases["priced_tokens"] + aliases["unpriced_tokens"]
        aliases["pricing_coverage"] = (
            aliases["priced_tokens"] / coverage_tokens if coverage_tokens else 0.0
        )
        return aliases

    @staticmethod
    def _percentile(values: Sequence[int], percentile: float) -> int:
        if not values:
            return 0
        ordered = sorted(int(value) for value in values)
        if len(ordered) == 1:
            return ordered[0]
        rank = (len(ordered) - 1) * percentile
        lower = int(rank)
        upper = min(lower + 1, len(ordered) - 1)
        fraction = rank - lower
        return int(round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction))

    @staticmethod
    def _percentile_float(values: Sequence[float], percentile: float) -> Optional[float]:
        if not values:
            return None
        ordered = sorted(float(value) for value in values)
        if len(ordered) == 1:
            return round(ordered[0], 3)
        rank = (len(ordered) - 1) * percentile
        lower = int(rank)
        upper = min(lower + 1, len(ordered) - 1)
        fraction = rank - lower
        return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 3)

    def dashboard(self, days=30, provider=None, workspace=None, model=None,
                  start_date=None, end_date=None, compare=False, source_kind=None):
        # Serialize cache population; repeated SSE/filter requests reuse aggregates.
        with self._query_lock:
            self.catalog.reload()
            key = (self._data_version, self._local_now().date().isoformat(),
                   days, provider, workspace, model, start_date, end_date, bool(compare), source_kind,
                   repr(self.catalog.__dict__), repr(getattr(self.pricing, "rules", [])))
            if key not in self._dashboard_cache:
                if len(self._dashboard_cache) >= 16:
                    self._dashboard_cache.clear()
                self._dashboard_cache[key] = self._build_dashboard(
                    days, provider, workspace, model, start_date, end_date, bool(compare), source_kind)
                self._dashboard_cache[key]["data_version"] = key[0]
            return self._dashboard_cache[key]

    def _build_dashboard(
        self,
        days: Optional[int] = 30,
        provider: Optional[str] = None,
        workspace: Optional[str] = None,
        model: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        compare: bool = False,
        source_kind=None,
    ) -> Dict[str, Any]:
        # Display labels and filter aliases are configuration, not immutable
        # cached data. Reloading here makes provider renames immediately
        # visible for historical rows without rescanning rollout files.
        self.catalog.reload()
        available = self._fetch_rows(days, None, None, start_date=start_date, end_date=end_date, source_kind=source_kind)
        selected_model = model
        providers = self.catalog.resolve(provider)
        # Relay and provider routers report the same model under different
        # names (for example "deepseek/deepseek-flash" next to
        # "deepseek-flash"). Aggregating on the canonical name keeps them in
        # one row instead of splitting the same model across several.
        model_filter = canonical_model(model) if model else None
        rows = [row for row in available
                if (not providers or row["provider"] in providers)
                and (not workspace or row["workspace"] == workspace)
                and (not model_filter or canonical_model(row["model"]) == model_filter)]
        available_providers = {row['provider']: self._provider_label(row) for row in available}
        available_workspaces = sorted({row['workspace'] for row in available})
        summary = self._empty_metrics()
        workspace_groups: Dict[str, Dict[str, Any]] = {}
        active_groups: Dict[Tuple[str, int], Dict[str, Any]] = {}
        daily_groups: Dict[str, Dict[str, Any]] = {}
        model_groups: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
        model_pricing_groups: Dict[Tuple[str, str, str, str], Dict[str, set[str]]] = {}
        model_source_names: Dict[Tuple[str, str, str, str], set[str]] = {}
        unpriced_model_groups: Dict[Tuple[str, str], int] = {}
        request_sizes: List[int] = []
        provider_groups: Dict[str, Dict[str, str]] = {}
        dashboard_rates = {}
        for record in rows:
            row = dict(record)
            quote = self._stored_quote(row, dashboard_rates=dashboard_rates)
            targets = [summary]
            if row['source_kind'] == 'codex':
                request_sizes.append(int(row['total_tokens'] or 0))
            workspace_key = str(row["workspace"])
            if workspace_key not in workspace_groups:
                workspace_groups[workspace_key] = self._empty_metrics()
            targets.append(workspace_groups[workspace_key])
            undated = self._hermes_undated(row)
            day_key = '' if undated else str(row["day"])
            if not undated:
                active_key = (day_key, int(row["hour"]))
                if active_key not in active_groups:
                    active_groups[active_key] = self._empty_metrics()
                targets.append(active_groups[active_key])
                if day_key not in daily_groups:
                    daily_groups[day_key] = self._empty_metrics()
                targets.append(daily_groups[day_key])
            canonical = canonical_model(row["model"])
            model_key = (
                day_key,
                str(row["provider"]),
                self._provider_label(row),
                canonical, str(row["source_kind"]),
            )
            if model_key not in model_groups:
                model_groups[model_key] = self._empty_metrics()
            targets.append(model_groups[model_key])
            self._accumulate_metrics(targets, row, quote)
            model_source_names.setdefault(model_key, set()).add(str(row["model"]))
            pricing_group = model_pricing_groups.setdefault(
                model_key,
                {"models": set(), "bands": set(), "sources": set(), "notes": set(), "statuses": set()},
            )
            pricing_group["statuses"].add(str(quote["pricing_status"]))
            if quote["pricing_model"]:
                pricing_group["models"].add(str(quote["pricing_model"]))
            if quote["rate_band"]:
                pricing_group["bands"].add(str(quote["rate_band"]))
            if quote["source_url"]:
                pricing_group["sources"].add(str(quote["source_url"]))
            if quote["note"]:
                pricing_group["notes"].add(str(quote["note"]))
            if not quote["is_priced"]:
                unpriced_key = (str(row["provider"]), canonical)
                unpriced_model_groups[unpriced_key] = (
                    unpriced_model_groups.get(unpriced_key, 0)
                    + int(row["total_tokens"] or 0)
                )
            provider_groups[str(row["provider"])] = {
                "provider": str(row["provider"]),
                "provider_label": self._provider_label(row),
            }

        workspace_distribution = []
        for name, metrics in sorted(workspace_groups.items(), key=lambda item: (-item[1]["total_tokens"], item[0])):
            workspace_distribution.append({"workspace": name, **self._metrics_aliases(metrics)})

        daily_active = []
        for (day, hour), metrics in sorted(active_groups.items()):
            daily_active.append({"date": day, "hour": hour, **self._metrics_aliases(metrics)})
        daily_activity = [
            {"date": day, **self._metrics_aliases(metrics)}
            for day, metrics in sorted(daily_groups.items())
        ]

        daily_model_distribution = []
        daily_model_usage = []
        for (day, provider_id, provider_label, model, kind), metrics in sorted(model_groups.items()):
            priced_requests = int(metrics["priced_request_count"])
            unpriced_requests = int(metrics["unpriced_request_count"])
            if priced_requests and unpriced_requests:
                pricing_status = "partial"
            elif priced_requests:
                pricing_status = "priced"
            else:
                pricing_status = "unpriced"
            pricing_group = model_pricing_groups.get(
                (day, provider_id, provider_label, model, kind),
                {"models": set(), "bands": set(), "sources": set(), "notes": set(), "statuses": set()},
            )
            item = {
                "date": day,
                "date_attribution": 'day' if day else 'undated_interval',
                "source_kind": kind,
                "provider": provider_id,
                "provider_label": provider_label,
                "model": model,
                "source_models": sorted(
                    model_source_names.get((day, provider_id, provider_label, model, kind), set())
                ),
                **self._metrics_aliases(metrics),
                "pricing_status": pricing_status,
                "pricing_model": ", ".join(sorted(pricing_group["models"])) or None,
                "pricing_rate_band": ", ".join(sorted(pricing_group["bands"])) or None,
                "pricing_source": next(iter(sorted(pricing_group["sources"])), None),
                "pricing_note": " ".join(sorted(pricing_group["notes"])) or None,
            }
            daily_model_distribution.append(
                {
                    "date": day,
                    "source_kind": kind,
                    "provider": provider_id,
                    "provider_label": provider_label,
                    "model": model,
                    "total_tokens": metrics["total_tokens"],
                    "request_count": metrics["request_count"],
                    "estimated_cost_usd": item["estimated_cost_usd"],
                    "pricing_status": pricing_status,
                }
            )
            daily_model_usage.append(item)

        bucket_specs = (
            (0, 1000, "0-999"),
            (1000, 5000, "1K-4.9K"),
            (5000, 10000, "5K-9.9K"),
            (10000, 20000, "10K-19.9K"),
            (20000, 50000, "20K-49.9K"),
            (50000, 100000, "50K-99.9K"),
            (100000, None, "100K+"),
        )
        histogram = []
        for lower, upper, label in bucket_specs:
            count = sum(1 for value in request_sizes if value >= lower and (upper is None or value < upper))
            histogram.append(
                {
                    "bucket": label,
                    "min_tokens": lower,
                    "max_tokens": upper,
                    "request_count": count,
                    "count": count,
                }
            )
        request_token_distribution = {
            "histogram": histogram,
            "p50": self._percentile(request_sizes, 0.50) if request_sizes or not rows else None,
            "p90": self._percentile(request_sizes, 0.90) if request_sizes or not rows else None,
            "p99": self._percentile(request_sizes, 0.99) if request_sizes or not rows else None,
            "request_count": len(request_sizes),
        }

        summary_aliases = self._metrics_aliases(summary)
        pricing_metadata = self.pricing.metadata()
        pricing_metadata["coverage"] = summary_aliases["pricing_coverage"]
        pricing_metadata["unpriced_model_usage"] = [
            {
                "provider": provider_id,
                "model": model,
                "total_tokens": total_tokens,
            }
            for (provider_id, model), total_tokens in sorted(
                unpriced_model_groups.items(),
                key=lambda item: (-item[1], item[0]),
            )
        ]

        effective_start = start_date
        effective_end = end_date
        if not effective_start and days is not None and days > 0:
            effective_end = self._local_now().date().isoformat()
            effective_start = (self._local_now().date() - _dt.timedelta(days=days - 1)).isoformat()
        range_start = self._parse_local_date(effective_start) if effective_start else None
        range_end = self._parse_local_date(effective_end) if effective_end else None
        today = self._local_now().date()
        uncertain = []
        summary_incomplete = today_incomplete = False
        candidates = rows if not range_start else (
            self._fetch_rows(0, provider, workspace, model, source_kind='hermes') if source_kind != 'codex' else [])
        for row in candidates:
            if not self._hermes_undated(row):
                continue
            first, last = self._hermes_interval(row)
            if first is not None and ((range_start and last < range_start) or (range_end and first > range_end)):
                continue
            uncertain.append(row)
            if range_start and (first is None or first < range_start or last > range_end):
                summary_incomplete = True
            if (not range_start or range_start <= today <= range_end) and (first is None or first <= today <= last):
                today_incomplete = True
        time_attribution = {
            'unallocated_records': len(uncertain),
            'unallocated_interval_tokens': sum(int(r['total_tokens']) for r in uncertain),
            'summary_incomplete': summary_incomplete,
            'today_incomplete': today_incomplete,
            'message': ('Hermes 有跨日累计记录，无法精确拆分每日用量；按日图表不计入这些记录。'
                        + (' 当前范围仅显示可确认用量，实际用量未完整。' if summary_incomplete else ' 累计总量保留，明细标为“未分日”。')) if uncertain else '',
        }
        comparison = None
        if compare and effective_start and effective_end:
            current_start = self._parse_local_date(effective_start)
            current_end = self._parse_local_date(effective_end)
            period_days = (current_end - current_start).days + 1
            previous_end = current_start - _dt.timedelta(days=1)
            previous_start = previous_end - _dt.timedelta(days=period_days - 1)
            previous = self._build_dashboard(
                0, provider, workspace, model, previous_start.isoformat(), previous_end.isoformat(), False, source_kind)
            comparison = {
                "summary": previous["summary"],
                "start_date": previous_start.isoformat(),
                "end_date": previous_end.isoformat(),
            }

        return {
            "generated_at": _now_iso(),
            "timezone": self.timezone_name,
            "local_date": self._local_now().date().isoformat(),
            "days": days,
            "start_date": effective_start,
            "end_date": effective_end,
            "filters": {
                "source_kind": source_kind,
                "provider": provider,
                "workspace": workspace,
                "providers": sorted(available_providers),
                "workspaces": available_workspaces,
                "models": sorted({canonical_model(row['model']) for row in available}),
                "model": selected_model,
            },
            "request_metrics": {
                'scope': ('not_applicable' if source_kind == 'hermes'
                          else 'codex_only' if source_kind != 'codex' else 'codex'),
                'reason': ('不适用：Hermes 聚合用量未提供请求边界、速度、TTFT、上下文窗口及父子代理关系。'
                           if source_kind == 'hermes'
                           else '仅含 Codex；Hermes 未提供' if source_kind != 'codex' else ''),
                'sample_request_count': len(request_sizes),
                'excluded_request_count': sum(_request_weight(r) for r in rows if r['source_kind'] == 'hermes'),
            },
            "summary": summary_aliases,
            "time_attribution": time_attribution,
            "speed_exclusions": dict(summary_aliases["speed_exclusions"]),
            "comparison": comparison,
            "pricing": pricing_metadata,
            "providers": [{"provider": key, "provider_label": label} for key, label in sorted(available_providers.items())],
            "workspaces": available_workspaces,
            "workspace_distribution": workspace_distribution,
            "workspace_active_distribution": workspace_distribution,
            "daily_active": daily_active,
            "daily_active_distribution": daily_active,
            "daily_activity": daily_activity,
            "hourly_activity": daily_active,
            "request_token_distribution": request_token_distribution,
            "request_distribution": request_token_distribution,
            "request_token_histogram": histogram,
            "daily_model_distribution": daily_model_distribution,
            "model_daily_distribution": daily_model_distribution,
            "daily_model_usage": daily_model_usage,
            "daily_model_summary": daily_model_usage,
        }

    def storage_status(self) -> Dict[str, Any]:
        with self._lock:
            snapshots = self._connection.execute("SELECT COUNT(*) FROM history_snapshots").fetchone()[0]
            db_path = self.db_path
            size = self._database_size(db_path)
        return {"mode": "durable", "database_path": str(db_path),
                "database_bytes": size, "snapshots": snapshots}

    def counts(self) -> Dict[str, int]:
        # Capture one database generation before opening the read connection.
        # Old DB files are retained after relocation, so this reader stays valid
        # even if a cutover completes immediately afterwards.
        with self._lock:
            db_path = self.db_path
        reader = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            files = reader.execute("SELECT COUNT(*) FROM source_files").fetchone()[0]
            records = reader.execute("SELECT COUNT(*) FROM usage_records").fetchone()[0]
        finally:
            reader.close()
        return {"source_files": int(files), "usage_records": int(records)}


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.expanduser().resolve())
        return True
    except (ValueError, OSError):
        return False


def default_roots() -> List[Path]:
    configured_home = os.environ.get("CODEX_HOME")
    codex_home = Path(configured_home).expanduser() if configured_home else Path.home() / ".codex"
    return [codex_home / "sessions", codex_home / "archived_sessions"]


class DashboardService:
    """Scanner plus a small condition-based change stream for SSE clients."""

    def __init__(self, database: DashboardDB, interval: Optional[float] = None) -> None:
        self.database = database
        stored_options = database.scan_options()
        self.interval = max(0.25, float(interval if interval is not None else stored_options["interval_seconds"]))
        self.auto_scan = bool(stored_options["auto_scan"])
        self._stop = threading.Event()
        self._wake_scan = threading.Event()
        self._refresh_requested = threading.Event()
        self._force_refresh_requested = False
        self._changed = threading.Condition()
        self._version = 0
        self._thread: Optional[threading.Thread] = None
        self.last_scan: Dict[str, int] = {}
        self._last_source_paths: Dict[str, List[Dict[str, Any]]] = {}
        self.last_success_at: Optional[str] = None
        self.last_duration_ms: Optional[int] = None
        self.consecutive_failures = 0
        self.last_error: Optional[Dict[str, str]] = None

    @property
    def version(self) -> int:
        with self._changed:
            return self._version

    def notify_change(self) -> None:
        """Publish a data change made outside the scanner to SSE clients."""
        with self._changed:
            self._version += 1
            self._changed.notify_all()

    def refresh(self, force: bool = False) -> ScanResult:
        started = time.perf_counter()
        try:
            result = self.database.scan(force=True) if force else self.database.scan()
        except Exception as error:
            self._record_failure(error)
            raise
        duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        with self._changed:
            self.last_scan = result.as_dict()
            self._last_source_paths = result.source_paths
            self.last_success_at = _now_iso()
            self.last_duration_ms = duration_ms
            self.consecutive_failures = 0
            self.last_error = None
        changed = bool(result.files_scanned or result.files_removed or result.records_added)
        if changed:
            with self._changed:
                self._version += 1
                self._changed.notify_all()
        return result

    def _record_failure(self, error: BaseException) -> None:
        # Error text could contain a rollout path or other local metadata;
        # expose only the exception category to the local health endpoint.
        with self._changed:
            self.consecutive_failures += 1
            self.last_error = {"category": type(error).__name__, "at": _now_iso()}

    def start(self, initial_refresh: bool = True) -> None:
        if self._thread and self._thread.is_alive():
            return
        if initial_refresh and self.auto_scan:
            try:
                self.refresh()
            except Exception:
                # Keep the API available so health can describe an initial
                # scanner failure and the polling loop can recover later.
                pass
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="codex-token-scan", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            woke = self._wake_scan.wait(self.interval)
            self._wake_scan.clear()
            if self._stop.is_set():
                break
            with self._changed:
                requested = self._refresh_requested.is_set()
                self._refresh_requested.clear()
                force = self._force_refresh_requested
                self._force_refresh_requested = False
            if woke and not requested:
                continue
            if not requested and not self.auto_scan:
                continue
            try:
                if force:
                    self.refresh(force=True)
                else:
                    self.refresh()
            except Exception:
                # A partially-written JSONL is expected while Codex is active;
                # keep the poller alive and let the next pass retry it.
                continue

    def request_refresh(self, force: bool = False) -> None:
        """Queue an immediate background refresh without blocking the UI."""
        with self._changed:
            self._force_refresh_requested |= force
            self._refresh_requested.set()
            self._wake_scan.set()

    def set_scan_options(self, auto_scan: Any, interval_seconds: Any) -> Dict[str, Any]:
        options = self.database.set_scan_options(auto_scan, interval_seconds)
        with self._changed:
            self.auto_scan = options["auto_scan"]
            self.interval = options["interval_seconds"]
            self._wake_scan.set()
        return options

    def stop(self) -> None:
        self._stop.set()
        self._wake_scan.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def wait_for_change(self, version: int, timeout: float = 15.0) -> int:
        with self._changed:
            if self._version <= version:
                self._changed.wait(timeout=max(0.0, timeout))
            return self._version

    def health(self) -> Dict[str, Any]:
        with self._changed:
            if self.consecutive_failures:
                scan_state = "error"
                status = "degraded"
            elif any(self.last_scan.get(key, 0) for key in
                     ("parse_errors", "incomplete_files", "unavailable_roots", "hermes_source_errors")):
                scan_state = "partial"
                status = "degraded"
            elif self.last_success_at is None:
                scan_state = "starting"
                status = "ok"
            else:
                scan_state = "ok"
                status = "ok"
            scan = {
                "state": scan_state,
                "last_success_at": self.last_success_at,
                "last_duration_ms": self.last_duration_ms,
                "consecutive_failures": self.consecutive_failures,
                "last_error": dict(self.last_error) if self.last_error else None,
            }
            last_scan = dict(self.last_scan)
        return {
            "status": status,
            "service": "codex-token-dashboard",
            "app_version": APP_VERSION,
            "version": self.version,
            "last_scan": last_scan,
            "scan": scan,
            "database_recovery": self.database.database_recovery,
            "history": self.database.storage_status(),
            **self.database.counts(),
        }

    def source_diagnostics(self) -> List[Dict[str, Any]]:
        """Report the previous scan and saved record counts, not log contents."""
        database = self.database
        with self._changed:
            scan = dict(self.last_scan)
            paths = {kind: [dict(item) for item in group]
                     for kind, group in self._last_source_paths.items()}
        if not paths:
            paths = {"codex": [{"path": str(path), "status": "pending",
                                "role": "archive" if database._codex_autodiscover and index == 1 else "sessions"}
                               for index, path in enumerate(database.roots)],
                     "hermes": ([{"path": str(database.hermes_db), "status": "pending", "role": "state_db"}]
                                if database.hermes_db is not None else [])}
        with database._lock:
            counts = dict(database._connection.execute("""SELECT s.source_kind, COUNT(*)
                FROM history_requests r JOIN history_snapshots s ON s.id=r.snapshot_id GROUP BY s.source_kind"""))
        sources = []
        for kind in ("codex", "hermes"):
            entries = paths.get(kind, [])
            count = int(counts.get(kind, 0))
            readable = any(entry["status"] == "readable" or entry.get("files_seen", 0) for entry in entries)
            issues = any(entry["status"] in {"invalid", "unreadable", "missing"} for entry in entries)
            errors = (sum(scan.get(key, 0) for key in ("parse_errors", "incomplete_files", "unavailable_roots"))
                      if kind == "codex" else scan.get("hermes_source_errors", 0))
            if issues or errors:
                status = "partial" if readable else "error"
            elif readable:
                inputs = any(entry.get("files_seen", 0) or entry.get("records_seen", 0) for entry in entries)
                status = "loaded" if inputs and count else "empty"
            elif any(entry["status"] == "pending" for entry in entries):
                status = "pending"
            else:
                status = "not_configured"
            sources.append({"kind": kind, "status": status, "available_records": count,
                            "scan_errors": errors, "paths": entries})
        return sources


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "CodexTokenDashboard/1.0"

    @property
    def app(self) -> Tuple[DashboardService, str]:
        http_server = self.server  # type: ignore[assignment]
        return http_server.dashboard_service, http_server.dashboard_host  # type: ignore[attr-defined]

    def log_message(self, _format: str, *_args: Any) -> None:
        # The API must never echo request parameters or rollout data into logs.
        return

    def _write_json(self, value: Mapping[str, Any], status: int = HTTPStatus.OK, *, allow_nan: bool = True) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=allow_nan).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _query(self) -> Dict[str, str]:
        parsed = parse_qs(urlparse(self.path).query, keep_blank_values=False)
        return {key: values[-1] for key, values in parsed.items() if values}

    def _query_bool(self, name: str, default: bool = False) -> bool:
        value = self._query().get(name)
        if value is None:
            return default
        if value.casefold() in ("1", "true", "yes"):
            return True
        if value.casefold() in ("0", "false", "no"):
            return False
        raise ValueError("invalid boolean query parameter")

    def _same_local_origin(self) -> bool:
        if self.headers.get("X-Dashboard-Request") != "1":
            return False
        origin = self.headers.get("Origin")
        host_header = self.headers.get("Host")
        if not origin or not host_header:
            return False
        parsed = urlparse(origin)
        if parsed.scheme != "http" or parsed.path not in ("", "/") \
                or parsed.params or parsed.query or parsed.fragment or parsed.username or parsed.password:
            return False
        if parsed.netloc.casefold() != host_header.casefold():
            return False
        try:
            hostname = parsed.hostname
            port = parsed.port
        except ValueError:
            return False
        if not hostname or port != int(self.server.server_port):
            return False
        if hostname.casefold() == "localhost":
            return True
        try:
            return ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            return False

    def _skills_same_origin(self) -> bool:
        # Use the real socket, never Forwarded/X-Forwarded-Host. A CLI server
        # intentionally exposed to the LAN must not expose the skills workspace.
        try:
            bound = ipaddress.ip_address(self.server.server_address[0])
            local = ipaddress.ip_address(self.connection.getsockname()[0])
            peer = ipaddress.ip_address(self.client_address[0])
        except (ValueError, OSError):
            return False
        if not (bound.is_loopback and local == bound and peer.is_loopback):
            return False
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        fetch_sites = self.headers.get_all("Sec-Fetch-Site", [])
        if (len(hosts) != 1 or len(origins) != 1
                or self.headers.get_all("X-Dashboard-Request", []) != ["1"]
                or fetch_sites not in ([], ["same-origin"])):
            return False
        port = int(self.server.server_port)
        numeric = f"[{local}]" if local.version == 6 else str(local)
        suffix = "" if port == 80 else f":{port}"
        authorities = {f"{host}{suffix}" for host in (numeric, "localhost")}
        if port == 80:
            authorities.update((f"{numeric}:80", "localhost:80"))
        host = hosts[0].lower()
        return host in authorities and origins[0].lower() == f"http://{host.removesuffix(':80') if port == 80 else host}"

    def _local_diagnostics_allowed(self) -> bool:
        # Reads can omit Origin, but filesystem paths must never be published
        # via a LAN-bound listener or a browser request from another site.
        try:
            bound = ipaddress.ip_address(self.server.server_address[0])
            local = ipaddress.ip_address(self.connection.getsockname()[0])
            peer = ipaddress.ip_address(self.client_address[0])
        except (ValueError, OSError):
            return False
        if not (bound.is_loopback and local == bound and peer.is_loopback):
            return False
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if len(hosts) != 1 or self.headers.get_all("Sec-Fetch-Site", []) not in ([], ["same-origin"]):
            return False
        port = int(self.server.server_port)
        numeric = f"[{local}]" if local.version == 6 else str(local)
        authorities = {f"{host}:{port}" for host in (numeric, "localhost")}
        if port == 80:
            authorities.update((numeric, "localhost"))
        host = hosts[0].lower()
        origin = host.removesuffix(":80") if port == 80 else host
        return host in authorities and (not origins or [value.lower() for value in origins] == [f"http://{origin}"])

    def _mutation_error(self, error: str, status: int, *, skills: bool = False) -> None:
        self._write_json({"ok": False, "error": error} if skills else {"error": error}, status)

    def _read_mutation_json(self, *, skills: bool = False) -> Optional[Dict[str, Any]]:
        same_origin = self._skills_same_origin if skills else self._same_local_origin
        if not same_origin():
            # Drain small, bounded bodies before rejecting the request. Closing a
            # TCP connection with unread request bytes can reset the response on
            # Windows, making the intended 403 look like a transport failure.
            if not self.headers.get("Transfer-Encoding"):
                try:
                    rejected_length = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    rejected_length = -1
                if 0 <= rejected_length <= MAX_BODY:
                    previous_timeout = self.connection.gettimeout()
                    try:
                        self.connection.settimeout(1.0)
                        discarded = self.rfile.read(rejected_length)
                        if len(discarded) != rejected_length:
                            self.close_connection = True
                    except OSError:
                        self.close_connection = True
                    finally:
                        self.connection.settimeout(previous_timeout)
            self._mutation_error("forbidden_origin", HTTPStatus.FORBIDDEN, skills=skills)
            return None
        if self.headers.get("Transfer-Encoding") or (skills and self.headers.get_all("Transfer-Encoding")):
            self._mutation_error("invalid_body", HTTPStatus.BAD_REQUEST, skills=skills)
            return None
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().casefold()
        if content_type != "application/json" or (skills and len(self.headers.get_all("Content-Type", [])) != 1):
            self._mutation_error("invalid_content_type", HTTPStatus.UNSUPPORTED_MEDIA_TYPE, skills=skills)
            return None
        try:
            length_header = self.headers.get("Content-Length", "-1")
            if skills and (len(self.headers.get_all("Content-Length", [])) != 1
                           or not (length_header.isascii() and length_header.isdecimal())):
                raise ValueError("invalid length")
            length = int(length_header)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self._mutation_error("invalid_body_size", HTTPStatus.BAD_REQUEST, skills=skills)
            return None
        previous_timeout = self.connection.gettimeout()
        try:
            if skills:
                self.connection.settimeout(5.0)
            raw = self.rfile.read(length)
            if skills and len(raw) != length:
                raise ValueError("incomplete body")
            if skills:
                def unique(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
                    result: Dict[str, Any] = {}
                    for key, item in pairs:
                        if key in result:
                            raise ValueError("duplicate JSON key")
                        result[key] = item
                    return result

                def finite(value: str) -> float:
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError("non-finite JSON number")
                    return number

                value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                                   parse_float=finite, parse_constant=finite)
            else:
                value = json.loads(raw.decode("utf-8"))
        except (ValueError, OSError, RecursionError):
            self._mutation_error("invalid_json", HTTPStatus.BAD_REQUEST, skills=skills)
            return None
        finally:
            if skills:
                self.connection.settimeout(previous_timeout)
        if not isinstance(value, dict):
            self._mutation_error("invalid_body", HTTPStatus.BAD_REQUEST, skills=skills)
            return None
        return value

    def _write_static(self, filename: str) -> None:
        web_root = (APP_DIR / "web").resolve()
        path = (web_root / filename).resolve()
        if path.parent != web_root or not path.is_file():
            self._write_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
            return
        try:
            body = path.read_bytes()
        except OSError:
            self._write_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
            return
        # The dashboard serves a fixed set of assets. Avoid OS MIME database
        # initialization on concurrent requests during the first page load.
        content_type = {".js": "text/javascript", ".css": "text/css", ".html": "text/html"}.get(
            path.suffix, "application/octet-stream")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (stdlib handler API)
        service, _host = self.app
        route = urlparse(self.path).path
        static_routes = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js",
                         "/cache-metrics.js": "cache-metrics.js", "/pricing-status.js": "pricing-status.js",
                         "/layout.js": "layout.js",
                         "/analytics.js": "analytics.js", "/data-settings.js": "data-settings.js",
                         "/skills.js": "skills.js",
                         "/dashboard.css": "dashboard.css",
                         "/styles.css": "styles.css"}
        if route in static_routes:
            self._write_static(static_routes[route])
            return
        if route == "/api/skills":
            self._mutation_error("method_not_allowed", HTTPStatus.METHOD_NOT_ALLOWED, skills=True)
            return
        if route == "/api/health":
            self._write_json({**service.health(), "skills_api": 1})
            return
        if route == "/api/dashboard":
            query = self._query()
            try:
                days = int(query.get("days", "30"))
                compare = self._query_bool("compare", False)
                value = service.database.dashboard(
                    days=days,
                    provider=query.get("provider"),
                    workspace=query.get("workspace"),
                    model=query.get("model"),
                    start_date=query.get("start_date"),
                    end_date=query.get("end_date"),
                    compare=compare, source_kind=query.get("source_kind"),
                )
                self._write_json(value)
            except ValueError:
                self._write_json({"error": "invalid_filters"}, HTTPStatus.BAD_REQUEST)
            except Exception:
                self._write_json({"error": "dashboard_unavailable"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/requests":
            query = self._query()
            try:
                value = service.database.requests(
                    days=int(query.get("days", "30")), provider=query.get("provider"),
                    workspace=query.get("workspace"), model=query.get("model"),
                    start_date=query.get("start_date"), end_date=query.get("end_date"),
                    page=int(query.get("page", "1")), page_size=int(query.get("page_size", "50")),
                    sort=query.get("sort", "time_desc"), task_id=query.get("task_id"),
                    cost_mode=query.get("cost_mode", "after"), thread_key=query.get("thread_key"), source_kind=query.get("source_kind"), source_identity=query.get("source_identity"))
                self._write_json(value)
            except ValueError:
                self._write_json({"error": "invalid_filters"}, HTTPStatus.BAD_REQUEST)
            except Exception:
                self._write_json({"error": "requests_unavailable"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/request":
            request = service.database.request_detail(self._query().get("id", ""))
            if request is None:
                self._write_json({"error": "request_not_found"}, HTTPStatus.NOT_FOUND)
            else:
                self._write_json({"request": request})
            return
        if route == "/api/tasks":
            query = self._query()
            try:
                value = service.database.tasks(
                    days=int(query.get("days", "30")), provider=query.get("provider"),
                    workspace=query.get("workspace"), model=query.get("model"),
                    start_date=query.get("start_date"), end_date=query.get("end_date"), source_kind=query.get("source_kind"))
                self._write_json(value)
            except ValueError:
                self._write_json({"error": "invalid_filters"}, HTTPStatus.BAD_REQUEST)
            except Exception:
                self._write_json({"error": "tasks_unavailable"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/sessions":
            query = self._query()
            try:
                value = service.database.sessions(
                    days=int(query.get("days", "30")), provider=query.get("provider"),
                    workspace=query.get("workspace"), model=query.get("model"),
                    start_date=query.get("start_date"), end_date=query.get("end_date"), source_kind=query.get("source_kind"))
                self._write_json(value)
            except ValueError:
                self._write_json({"error": "invalid_filters"}, HTTPStatus.BAD_REQUEST)
            except Exception:
                self._write_json({"error": "sessions_unavailable"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/diagnostics":
            if not self._local_diagnostics_allowed():
                self._write_json({"error": "diagnostics_local_only"}, HTTPStatus.FORBIDDEN)
                return
            try:
                database = service.database
                with database._query_lock, database._lock:
                    all_history = database.dashboard(days=0)
                    formats = {"modern": 0, "legacy": 0}
                    for row in database._connection.execute(
                            "SELECT usage_format,COUNT(*) AS count FROM source_files GROUP BY usage_format"):
                        if row["usage_format"] in formats:
                            formats[row["usage_format"]] = int(row["count"])
                    sources = service.source_diagnostics()
                    roots = [{"path": item["path"], "available": item["status"] == "readable"}
                             for item in sources[0]["paths"]]
                    scan_options = database.scan_options()
                    storage = database.storage_status()
                    scan_health = service.health()
                    diagnostics = {
                        "scan": scan_health, "sources": sources, "roots": roots, "formats": formats,
                        "unpriced_models": all_history["pricing"].get("unpriced_model_usage", []),
                        "scan_options": scan_options, "storage": storage,
                        "speed_exclusions": all_history.get("speed_exclusions", {}),
                    }
                self._write_json(diagnostics)
            except Exception:
                self._write_json({"error": "diagnostics_unavailable"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/pricing":
            try:
                self._write_json(service.database.pricing_settings())
            except Exception:
                self._write_json({"error": "pricing_unavailable"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/events":
            self._events(service)
            return
        self._write_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._mutation_error("cross_origin_preflight_not_allowed", HTTPStatus.FORBIDDEN,
                             skills=self.path.partition("?")[0] == "/api/skills")

    def _post_skills(self) -> None:
        body = self._read_mutation_json(skills=True)
        if body is None:
            return
        try:
            result = self.server.skills_service.dispatch(body)
            self._write_json({"ok": True, "result": result}, allow_nan=False)
        except SkillsSyncConflict as error:
            self._write_json(error.response, HTTPStatus.CONFLICT)
        except InvalidSkillsRequest as error:
            self._mutation_error(str(error), HTTPStatus.BAD_REQUEST, skills=True)
        except Exception:
            # Module exceptions can contain credentials or local paths.
            self._mutation_error("skills_operation_failed", HTTPStatus.INTERNAL_SERVER_ERROR, skills=True)

    def do_POST(self) -> None:  # noqa: N802
        if self.path.partition("?")[0] == "/api/skills":
            self._post_skills()
            return
        body = self._read_mutation_json()
        if body is None:
            return
        route = urlparse(self.path).path
        service, _host = self.app
        try:
            if route == "/api/pricing":
                if set(body) != {"rules"} or not isinstance(body.get("rules"), list):
                    self._write_json({"error": "invalid_pricing_rules"}, HTTPStatus.BAD_REQUEST)
                    return
                result = service.database.set_pricing_rules(body["rules"])
                service.notify_change()
                self._write_json(result)
                return
            if route == "/api/reprice/preview":
                allowed = {"days", "provider", "workspace", "model", "start_date", "end_date", "source_kind"}
                if set(body).difference(allowed):
                    self._write_json({"error": "invalid_filters"}, HTTPStatus.BAD_REQUEST)
                    return
                result = service.database.reprice_preview(**body)
                self._write_json(result)
                return
            if route == "/api/reprice":
                if set(body) != {"preview_token"}:
                    self._write_json({"error": "invalid_reprice_preview"}, HTTPStatus.BAD_REQUEST)
                    return
                result = service.database.reprice_apply(body["preview_token"])
                service.notify_change()
                self._write_json(result)
                return
            if route == "/api/scan/options":
                if set(body) != {"auto_scan", "interval_seconds"}:
                    self._write_json({"error": "invalid_scan_options"}, HTTPStatus.BAD_REQUEST)
                    return
                result = service.set_scan_options(body["auto_scan"], body["interval_seconds"])
                self._write_json(result)
                return
            if route in ("/api/scan/now", "/api/refresh"):
                if body:
                    self._write_json({"error": "invalid_body"}, HTTPStatus.BAD_REQUEST)
                    return
                result = service.refresh(force=True)
                self._write_json({"health": service.health(), "scan": result.as_dict()})
                return
            self._write_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
        except ValueError:
            if route == "/api/reprice":
                self._write_json({"error": "preview_invalid_or_stale"}, HTTPStatus.CONFLICT)
            elif route == "/api/pricing":
                self._write_json({"error": "invalid_pricing_rules"}, HTTPStatus.BAD_REQUEST)
            elif route == "/api/scan/options":
                self._write_json({"error": "invalid_scan_options"}, HTTPStatus.BAD_REQUEST)
            else:
                self._write_json({"error": "invalid_request"}, HTTPStatus.BAD_REQUEST)
        except Exception:
            self._write_json({"error": "operation_failed"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _events(self, service: DashboardService) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        version = service.version
        try:
            # Send a complete initial snapshot, then only changed snapshots.
            self._write_sse("dashboard", {"version": version})
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                new_version = service.wait_for_change(version, timeout=10.0)
                if new_version != version:
                    version = new_version
                    self._write_sse("dashboard", {"version": version})
                else:
                    self._write_sse("ping", {"version": version})
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _write_sse(self, event: str, data: Mapping[str, Any]) -> None:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        payload = f"event: {event}\ndata: {encoded}\n\n".encode("utf-8")
        self.wfile.write(payload)
        self.wfile.flush()


class DashboardHTTPServer(ThreadingHTTPServer):
    # WebView2 opens parallel connections for scripts, styles and API calls.
    # The default backlog of five can drop assets during a cold start.
    request_queue_size = 64
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, _request: Any, _client_address: Any) -> None:
        # Browsers routinely close SSE/keep-alive sockets during navigation.
        # This is normal and should not print connection tracebacks.
        return

    def __init__(self, address: Tuple[str, int], service: DashboardService, *, skills_data_dir: Optional[Path] = None) -> None:
        self.dashboard_service = service
        self.dashboard_host = address[0]
        self.skills_service = SkillsService(skills_data_dir if skills_data_dir is not None else local_data_dir())
        super().__init__(address, DashboardHandler)

    def serve_forever(self, poll_interval=0.5):
        upstream = self.skills_service.upstream
        upstream.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            upstream.stop()


def create_server(service: DashboardService, host: str = "127.0.0.1", port: int = 8765,
                  *, skills_data_dir: Optional[Path] = None) -> DashboardHTTPServer:
    return DashboardHTTPServer((host, int(port)), service, skills_data_dir=skills_data_dir)


def _common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite cache file")
    parser.add_argument("--hermes-db", type=Path, help="Hermes state.db (read only)")
    parser.add_argument("--root", type=Path, action="append", help="Codex session root; may be repeated")
    parser.add_argument("--providers", type=Path, default=None, help="provider aliases JSON")
    parser.add_argument("--timezone", default=None, help="IANA timezone, default: system local timezone")


def _database_from_args(args: argparse.Namespace) -> DashboardDB:
    roots = args.root if args.root else None
    from hermes_source import resolve_hermes_paths
    return DashboardDB(args.db, roots=roots, providers_path=args.providers, timezone_name=args.timezone,
                       hermes_db=resolve_hermes_paths(args.hermes_db)[0],
                       hermes_explicit=args.hermes_db is not None or bool(os.environ.get("HERMES_HOME")))


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Local Codex token dashboard backend")
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan_parser = subparsers.add_parser("scan", help="scan Codex rollout files into SQLite")
    _common_options(scan_parser)

    summary_parser = subparsers.add_parser("summary", help="scan and print aggregate dashboard JSON")
    _common_options(summary_parser)
    summary_parser.add_argument("--days", type=int, default=30)
    summary_parser.add_argument("--provider")
    summary_parser.add_argument("--workspace")

    serve_parser = subparsers.add_parser("serve", help="run HTTP API with background polling")
    _common_options(serve_parser)
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument("--interval", type=float, default=None)
    serve_parser.add_argument("--skills-data-dir", type=Path, help="override the per-user skills data directory")
    serve_parser.add_argument("--no-open", action="store_true", help="do not open the dashboard in a browser")

    doctor_parser = subparsers.add_parser("doctor", help="check roots, SQLite, and parser availability")
    _common_options(doctor_parser)

    export_parser = subparsers.add_parser("export", help="scan and export aggregate JSON or CSV")
    _common_options(export_parser)
    export_parser.add_argument("--days", type=int, default=30)
    export_parser.add_argument("--provider")
    export_parser.add_argument("--workspace")
    export_parser.add_argument("--format", choices=("json", "csv"), default="json")
    export_parser.add_argument("--output", type=Path)
    export_parser.add_argument("--cost-mode", choices=("before", "after"), default="after")
    for filter_parser in (summary_parser, export_parser):
        filter_parser.add_argument("--source-kind", choices=("all", "codex", "hermes"))
        filter_parser.add_argument("--model")
        filter_parser.add_argument("--start-date")
        filter_parser.add_argument("--end-date")
        filter_parser.add_argument("--compare", action="store_true")

    args = parser.parse_args(argv)
    db = _database_from_args(args)
    try:
        if args.command == "scan":
            _print_json(db.scan(force=True).as_dict())
            return 0
        if args.command == "summary":
            db.scan()
            _print_json(db.dashboard(args.days, args.provider, args.workspace, args.model,
                                     start_date=args.start_date, end_date=args.end_date, compare=args.compare, source_kind=args.source_kind))
            return 0
        if args.command == "doctor":
            roots = []
            for root in db.roots:
                roots.append(
                    {
                        "path": str(root),
                        "exists": root.exists(),
                        "readable": os.access(str(root), os.R_OK) if root.exists() else False,
                    }
                )
            usable = any(item["exists"] and item["readable"] for item in roots)
            _print_json({"status": "ok" if usable else "error", "database": str(db.db_path), "roots": roots, **db.counts()})
            return 0 if usable else 1
        if args.command == "export":
            db.scan()
            dashboard = db.dashboard(args.days, args.provider, args.workspace, args.model,
                                     start_date=args.start_date, end_date=args.end_date, compare=args.compare, source_kind=args.source_kind)
            if args.format == "json":
                output = json.dumps(dashboard, ensure_ascii=False, indent=2, sort_keys=True)
            else:
                rows = []
                for row in dashboard["daily_model_usage"]:
                    cost = row["cost_%s_discount_usd" % args.cost_mode]
                    item = dict(row, cost_display_mode=args.cost_mode,
                                displayed_cost_usd=cost, estimated_cost_usd=cost)
                    if row["pricing_status"] == "unpriced":
                        for field in ("displayed_cost_usd", "estimated_cost_usd",
                                      "cost_before_discount_usd", "cost_after_discount_usd",
                                      "cache_savings_before_discount_usd", "cache_savings_after_discount_usd"):
                            item[field] = None
                    rows.append(item)
                columns = [
                    "date",
                    "source_kind",
                    "provider",
                    "provider_label",
                    "model",
                    "input_tokens",
                    "output_tokens",
                    "cached_input_tokens",
                    "cache_write_input_tokens",
                    "reasoning_output_tokens",
                    "total_tokens",
                    "request_count",
                    "estimated_cost_usd",
                    "pricing_status",
                    "pricing_model",
                    "pricing_rate_band",
                    "speed_output_tokens",
                    "speed_duration_ms",
                    "speed_sample_count",
                    "output_tokens_per_second",
                    "cost_display_mode", "displayed_cost_usd", "cost_before_discount_usd", "cost_after_discount_usd",
                    "fresh_input_tokens", "cache_read_available_count", "cache_write_available_count",
                    "cache_read_input_tokens", "cache_hit_rate",
                    "cache_savings_before_discount_usd", "cache_savings_after_discount_usd",
                    "ttft_median_ms", "ttft_p90_ms", "ttft_sample_count", "ttft_coverage",
                ]
                import io

                buffer = io.StringIO()
                writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(safe_csv_row(row) for row in rows)
                output = buffer.getvalue().rstrip("\r\n")
            if args.output:
                args.output.write_text(output + "\n", encoding="utf-8")
            else:
                print(output)
            return 0
        if args.command == "serve":
            service = DashboardService(db, interval=args.interval)
            server: Optional[DashboardHTTPServer] = None
            try:
                service.start()
                server = create_server(service, args.host, args.port, skills_data_dir=args.skills_data_dir)
                browser_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
                url = f"http://{browser_host}:{server.server_port}"
                print(json.dumps({"status": "ok", "url": url}, ensure_ascii=False))
                if not args.no_open:
                    webbrowser.open(url)
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                if server is not None:
                    server.shutdown()
                    server.server_close()
                service.stop()
                db.close()
            return 0
    finally:
        if args.command != "serve":
            db.close()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
