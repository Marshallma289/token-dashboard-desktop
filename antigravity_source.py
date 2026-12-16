"""Read Antigravity local transcript JSONL logs without modifying source files."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple


EXCLUSION = 'antigravity_no_turn_boundary'
_UUID_RE = re.compile(r'\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b', re.IGNORECASE)
_CONV_ID_KEY_RE = re.compile(
    r'["\']?(?:conversationId|conversation_id)["\']?\s*[:=]\s*["\']?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})["\']?',
    re.IGNORECASE,
)


def resolve_antigravity_root(path=None) -> Path:
    if path is not None:
        resolved = Path(path).expanduser()
    else:
        home = os.environ.get('ANTIGRAVITY_HOME')
        if home:
            resolved = Path(home).expanduser() / 'brain'
        else:
            resolved = Path.home() / '.gemini' / 'antigravity' / 'brain'
    if not resolved.is_absolute():
        resolved = resolved.resolve()
    return resolved


def _scan_brain_dir(brain_dir: Path) -> Tuple[List[Tuple[str, Path]], int]:
    transcripts: List[Tuple[str, Path]] = []
    errors = 0
    for entry in sorted(brain_dir.iterdir(), key=lambda p: p.name):
        try:
            if not entry.is_dir():
                continue
            candidate = entry / '.system_generated' / 'logs' / 'transcript.jsonl'
            if candidate.is_file():
                transcripts.append((entry.name, candidate))
        except OSError:
            errors += 1
    return transcripts, errors


def discover_transcripts(root: Path) -> Tuple[List[Tuple[str, Path]], int]:
    """Discover (conversation_id, transcript.jsonl) pairs under an Antigravity root."""
    if root.is_file():
        conv_id = root.parent.name or root.stem
        if root.name == 'transcript.jsonl' and root.parent.name == 'logs' and root.parent.parent.name == '.system_generated':
            conv_id = root.parent.parent.parent.name or conv_id
        return [(conv_id, root)], 0
    if not root.exists():
        raise FileNotFoundError(str(root))
    if not root.is_dir():
        raise NotADirectoryError(str(root))

    direct = root / '.system_generated' / 'logs' / 'transcript.jsonl'
    if direct.is_file():
        return [(root.name or 'antigravity', direct)], 0

    transcripts, errors = _scan_brain_dir(root)
    if not transcripts and (root / 'brain').is_dir():
        try:
            brain_transcripts, brain_errors = _scan_brain_dir(root / 'brain')
            transcripts.extend(brain_transcripts)
            errors += brain_errors
        except OSError:
            errors += 1

    transcripts.sort(key=lambda item: (item[0], str(item[1])))
    return transcripts, errors


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return None
        return max(0, int(parsed)) if math.isfinite(parsed) else None
    return None


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _parse_datetime(value: Any, timezone: dt.tzinfo, fallback: Optional[float] = None) -> Optional[dt.datetime]:
    parsed: Optional[dt.datetime] = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            parsed = dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            parsed = None
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00').replace('z', '+00:00'))
        except ValueError:
            try:
                parsed = dt.datetime.strptime(text, '%Y-%m-%d %H:%M:%S')
            except ValueError:
                parsed = None
    if parsed is None:
        if fallback is None:
            return None
        parsed = dt.datetime.fromtimestamp(fallback, tz=timezone)
    elif parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    return parsed


def _workspace_label(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text in ('/', '\\'):
        return text
    normalized = text.replace('\\', '/').rstrip('/')
    name = normalized.rsplit('/', 1)[-1]
    return name or text


def _has_invoke_subagent(obj: Dict[str, Any]) -> bool:
    tool_calls = obj.get('tool_calls')
    if not isinstance(tool_calls, list):
        return False
    for call in tool_calls:
        if isinstance(call, dict) and call.get('name') == 'invoke_subagent':
            return True
    return False


def _extract_child_conversation_ids(obj: Dict[str, Any], self_conv_id: str) -> List[str]:
    found: List[str] = []
    self_cf = self_conv_id.casefold()
    for key in ('conversationId', 'conversation_id', 'child_conversation_id', 'childConversationId'):
        val = obj.get(key)
        if isinstance(val, str) and _UUID_RE.fullmatch(val.strip()) and val.strip().casefold() != self_cf:
            found.append(val.strip().lower())
    content = obj.get('content')
    if isinstance(content, str) and content:
        for match in _CONV_ID_KEY_RE.finditer(content):
            cid = match.group(1).lower()
            if cid != self_cf and cid not in found:
                found.append(cid)
        if not found and ('subagent' in content.lower() or 'conversation' in content.lower()):
            for match in _UUID_RE.finditer(content):
                cid = match.group(1).lower()
                if cid != self_cf and cid not in found:
                    found.append(cid)
    return found


def _token_source(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    token_keys = (
        'input_tokens', 'output_tokens', 'cache_read_tokens',
        'cache_write_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
    )
    if any(_as_int(obj.get(k)) is not None for k in token_keys):
        return obj
    usage = obj.get('usage')
    if isinstance(usage, dict) and any(_as_int(usage.get(k)) is not None for k in token_keys):
        return usage
    return None


def parse_transcript(
    path: Path,
    conversation_id: str,
    timezone: Optional[dt.tzinfo] = None,
) -> Tuple[List[Dict[str, Any]], int, Dict[str, str]]:
    """Parse an Antigravity transcript.jsonl into normalized request records."""
    tz = timezone or dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    fallback_mtime = path.stat().st_mtime
    entries: List[Tuple[int, Dict[str, Any]]] = []
    parse_errors = 0

    with path.open('r', encoding='utf-8', errors='replace') as handle:
        for line_no, raw_line in enumerate(handle, 1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                parse_errors += 1
                continue
            if not isinstance(obj, dict):
                parse_errors += 1
                continue
            entries.append((line_no, obj))

    conv_workspace: Optional[str] = None
    explicit_parent: Optional[str] = None
    parent_links: Dict[str, str] = {}

    for idx, (_, obj) in enumerate(entries):
        if conv_workspace is None:
            for key in ('workspace', 'cwd', 'project_path', 'project_root', 'projectPath', 'projectRoot'):
                ws = _workspace_label(obj.get(key))
                if ws:
                    conv_workspace = ws
                    break
        if explicit_parent is None:
            for key in ('parent_conversation_id', 'parentConversationId'):
                pv = obj.get(key)
                if isinstance(pv, str) and pv.strip():
                    explicit_parent = pv.strip()
                    break
        if obj.get('type') == 'PLANNER_RESPONSE' and _has_invoke_subagent(obj):
            for _, next_obj in entries[idx + 1:]:
                if next_obj.get('type') == 'PLANNER_RESPONSE':
                    break
                if next_obj.get('type') == 'GENERIC':
                    for child_id in _extract_child_conversation_ids(next_obj, conversation_id):
                        parent_links.setdefault(child_id, conversation_id)

    thread_id = f'antigravity:{conversation_id}'
    thread_key = hashlib.sha256(thread_id.encode('utf-8')).hexdigest()
    parent_thread_id = f'antigravity:{explicit_parent}' if explicit_parent else None
    parent_thread_key = hashlib.sha256(parent_thread_id.encode('utf-8')).hexdigest() if parent_thread_id else None
    agent_role = 'subagent' if parent_thread_key else 'main'
    task_id = parent_thread_key or thread_key

    records: List[Dict[str, Any]] = []
    for idx, (line_no, obj) in enumerate(entries):
        src = _token_source(obj)
        if src is None:
            continue

        uncached_input = _as_int(src.get('input_tokens')) or 0
        has_cache_read = 'cache_read_tokens' in src or 'cached_input_tokens' in src
        cached_input = (_as_int(src.get('cache_read_tokens'))
                        if 'cache_read_tokens' in src
                        else _as_int(src.get('cached_input_tokens'))) or 0
        has_cache_write = 'cache_write_tokens' in src or 'cache_write_input_tokens' in src
        cache_write = (_as_int(src.get('cache_write_tokens'))
                       if 'cache_write_tokens' in src
                       else _as_int(src.get('cache_write_input_tokens'))) or 0
        output_tokens = _as_int(src.get('output_tokens')) or 0
        reasoning_tokens = (
            _as_int(src.get('reasoning_tokens'))
            or _as_int(src.get('reasoning_output_tokens'))
            or _as_int(src.get('thought_tokens'))
            or 0
        )

        # Normalize to cache-inclusive input_tokens semantics matching Codex & PricingCatalog.
        total_input = uncached_input + cached_input + cache_write
        total_tokens = total_input + output_tokens
        if total_tokens <= 0:
            continue

        raw_step = obj.get('step_index')
        step_index = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else line_no

        created_raw = obj.get('created_at') if obj.get('created_at') is not None else obj.get('timestamp')
        cur_dt = _parse_datetime(created_raw, tz, fallback=fallback_mtime)
        assert cur_dt is not None
        local_dt = cur_dt.astimezone(tz)
        timestamp_iso = cur_dt.astimezone(dt.timezone.utc).isoformat()

        provider_val = str(obj.get('provider') or 'antigravity').strip() or 'antigravity'
        model_val = str(obj.get('model') or 'unknown').strip() or 'unknown'
        row_ws = None
        for key in ('workspace', 'cwd', 'project_path', 'project_root'):
            row_ws = _workspace_label(obj.get(key))
            if row_ws:
                break
        workspace_val = row_ws or conv_workspace or 'Antigravity'

        # Request-level duration & speed estimation when explicit timing or tool dispatch exists.
        duration_ms: Optional[float] = None
        timing_source: Optional[str] = None
        explicit_dur = _as_float(obj.get('duration_ms'))
        if explicit_dur is not None and 0 < explicit_dur <= 3_600_000:
            duration_ms = explicit_dur
            timing_source = 'antigravity_duration_ms'
        elif obj.get('completed_at') is not None and created_raw is not None:
            comp_dt = _parse_datetime(obj.get('completed_at'), tz)
            raw_cur = _parse_datetime(created_raw, tz)
            if comp_dt is not None and raw_cur is not None:
                diff = (comp_dt - raw_cur).total_seconds() * 1000.0
                if 0 < diff <= 3_600_000:
                    duration_ms = diff
                    timing_source = 'antigravity_completed_at'
        elif isinstance(obj.get('tool_calls'), list) and len(obj['tool_calls']) > 0 and idx + 1 < len(entries):
            _, next_obj = entries[idx + 1]
            if next_obj.get('type') == 'GENERIC' and next_obj.get('source') == 'MODEL':
                next_raw = next_obj.get('created_at') if next_obj.get('created_at') is not None else next_obj.get('timestamp')
                next_dt = _parse_datetime(next_raw, tz)
                raw_cur = _parse_datetime(created_raw, tz)
                if next_dt is not None and raw_cur is not None:
                    diff = (next_dt - raw_cur).total_seconds() * 1000.0
                    if 0 < diff <= 3_600_000:
                        duration_ms = diff
                        timing_source = 'antigravity_tool_dispatch'

        req_speed: Optional[float] = None
        req_excl: Optional[str] = None
        if duration_ms is None:
            req_excl = 'missing_end_timestamp'
        elif output_tokens < 200:
            req_excl = 'output_below_200'
        elif duration_ms < 1000:
            req_excl = 'duration_below_1000ms'
        else:
            req_speed = round(output_tokens * 1000.0 / duration_ms, 6)

        records.append({
            'source_kind': 'antigravity',
            'source_path': str(path),
            'source_line': line_no,
            'step_index': step_index,
            'conversation_id': conversation_id,
            'timestamp': timestamp_iso,
            'day': local_dt.date().isoformat(),
            'hour': local_dt.hour,
            'response_id': f'antigravity:{conversation_id}:step:{step_index}',
            'thread_id': thread_id,
            'thread_key': thread_key,
            'parent_thread_id': parent_thread_id,
            'parent_thread_key': parent_thread_key,
            'task_id': task_id,
            'agent_role': agent_role,
            'provider': provider_val,
            'model': model_val,
            'workspace': workspace_val,
            'input_tokens': total_input,
            'output_tokens': output_tokens,
            'cached_input_tokens': cached_input,
            'cache_write_input_tokens': cache_write,
            'reasoning_output_tokens': reasoning_tokens,
            'total_tokens': total_tokens,
            'cache_read_available': 1 if has_cache_read else 0,
            'cache_write_available': 1 if has_cache_write else 0,
            'api_call_count': 1,
            'speed_group_key': None,
            'speed_output_tokens': 0,
            'speed_duration_ms': None,
            'speed_exclusion_reason': EXCLUSION,
            'ttft_ms': None,
            'request_duration_estimate_ms': duration_ms,
            'request_output_tokens_per_second_estimate': req_speed,
            'request_timing_source': timing_source,
            'request_speed_exclusion_reason': req_excl,
            'context_window_tokens': None,
            'context_input_tokens': None,
            'context_observed_at': None,
        })

    return records, parse_errors, parent_links
