"""Read Antigravity local transcript JSONL logs without modifying source files."""
from __future__ import annotations

from collections import Counter
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit


EXCLUSION = 'antigravity_no_turn_boundary'
_UUID_RE = re.compile(r'\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b', re.IGNORECASE)
_CONV_ID_KEY_RE = re.compile(
    r'["\']?(?:conversationId|conversation_id)["\']?\s*[:=]\s*["\']?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})["\']?',
    re.IGNORECASE,
)
_DATE_DIR_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_WIN_PATH_RE = re.compile(r'([A-Za-z]:[\\/][^\s"\'<>|;,)\]}]+)')
_TOOL_PATH_KEYS = frozenset({
    'Path', 'path', 'TargetFile', 'DirectoryPath', 'SearchPath',
    'Cwd', 'cwd', 'AbsolutePath', 'ScriptPath',
})
_WRITE_TOOL_NAMES = frozenset({
    'write_file', 'edit_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content',
})
_INVALID_SEG_CHARS = set('*?<>|"')
_COMPACTION_TYPES = frozenset({'CHECKPOINT', 'COMPACTION', 'CONTEXT_COMPACTION'})
_COMPACTION_CONTENT_MARKER = 'resuming from a compaction'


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


def load_conversation_metadata(brain_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Read workspace_uris and parent_conversation_id from Antigravity's summaries DB (read-only)."""
    candidates = [brain_dir.parent / 'conversation_summaries.db']
    if brain_dir.name.casefold() != 'brain':
        candidates.append(brain_dir / 'conversation_summaries.db')
    db_path = next((p for p in candidates if p.is_file()), None)
    if db_path is None:
        return {}
    conn: Optional[sqlite3.Connection] = None
    try:
        try:
            conn = sqlite3.connect(db_path.as_uri() + '?mode=ro&immutable=1', uri=True, timeout=2.0)
        except sqlite3.Error:
            conn = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=2.0)
        conn.execute('PRAGMA query_only=ON')
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_summaries'"
        ).fetchone():
            return {}
        cols = {row[1] for row in conn.execute('PRAGMA table_info(conversation_summaries)').fetchall()}
        if 'conversation_id' not in cols or 'workspace_uris' not in cols:
            return {}
        parent_expr = 'parent_conversation_id' if 'parent_conversation_id' in cols else "''"
        rows = conn.execute(
            f'SELECT conversation_id, workspace_uris, {parent_expr} FROM conversation_summaries'
        ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    metadata: Dict[str, Dict[str, Any]] = {}
    for cid, uris_raw, parent_raw in rows:
        if not isinstance(cid, str) or not cid.strip():
            continue
        uris: List[Any] = []
        if isinstance(uris_raw, str) and uris_raw.strip():
            try:
                parsed = json.loads(uris_raw)
                if isinstance(parsed, list):
                    uris = parsed
            except (ValueError, RecursionError):
                uris = []
        ws_roots: List[str] = []
        for uri in uris:
            if not isinstance(uri, str) or not uri.lower().startswith('file://'):
                continue
            path_part = unquote(urlsplit(uri).path)
            if re.match(r'^/[A-Za-z]:', path_part):
                path_part = path_part[1:]
            cleaned = re.sub(r'/+', '/', path_part.replace('\\', '/')).rstrip('/')
            if cleaned:
                ws_roots.append(cleaned)
        parent = parent_raw.strip().lower() if isinstance(parent_raw, str) and parent_raw.strip() else None
        metadata[cid.strip().lower()] = {'ws_roots': ws_roots, 'parent': parent}
    return metadata


def _unquote_tool_arg(value: Any) -> Any:
    if isinstance(value, str) and len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return value


def _infer_project_workspace(entries: List[Tuple[int, Dict[str, Any]]], ws_roots: List[str]) -> Optional[str]:
    norm_roots = [r.lower() for r in ws_roots if r]
    if not norm_roots:
        return None
    scores: Counter[str] = Counter()
    for _, obj in entries:
        tool_calls = obj.get('tool_calls')
        if not isinstance(tool_calls, list):
            continue
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            weight = 3 if str(call.get('name') or '') in _WRITE_TOOL_NAMES else 1
            args = call.get('args')
            if args is None:
                args = call.get('arguments')
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if not isinstance(args, dict):
                continue
            candidates: List[str] = []
            for k, v in args.items():
                v = _unquote_tool_arg(v)
                if not isinstance(v, str):
                    continue
                if k in _TOOL_PATH_KEYS:
                    candidates.append(v)
                elif k == 'CommandLine':
                    candidates.extend(_WIN_PATH_RE.findall(v))
            for raw in candidates:
                norm = re.sub(r'/+', '/', raw.strip().strip('"\'').replace('\\', '/'))
                nl = norm.lower()
                for rl in norm_roots:
                    if not nl.startswith(rl + '/'):
                        continue
                    rel = norm[len(rl) + 1:].strip('/')
                    parts = [p for p in rel.split('/') if p and p not in ('.', '..')]
                    if not parts:
                        continue
                    first = parts[0]
                    if first.startswith('.') or any(ch in _INVALID_SEG_CHARS for ch in first):
                        continue
                    project: Optional[str] = None
                    if _DATE_DIR_RE.match(first):
                        if len(parts) >= 2:
                            second = parts[1]
                            if not second.startswith('.') and not any(ch in _INVALID_SEG_CHARS for ch in second):
                                project = f'{first}/{second}'
                    elif len(parts) >= 2 or '.' not in first:
                        project = first
                    if project:
                        scores[project] += weight
    return scores.most_common(1)[0][0] if scores else None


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


def _is_compaction_entry(obj: Dict[str, Any]) -> bool:
    """Return True for Antigravity context-compaction / system checkpoint events."""
    entry_type = str(obj.get('type') or '').strip().upper()
    if entry_type in _COMPACTION_TYPES:
        return True
    entry_source = str(obj.get('source') or '').strip().upper()
    content = obj.get('content')
    if entry_source == 'SYSTEM' and isinstance(content, str):
        if _COMPACTION_CONTENT_MARKER in content[:256].lower():
            return True
    return False


def _tool_cycle_ms(entries, idx, tz):
    """Only infer a complete, uninterrupted model -> tools -> model cycle."""
    start = entries[idx][1]
    calls = start.get('tool_calls')
    if not isinstance(calls, list) or not calls or not isinstance(start.get('step_index'), int):
        return None
    last = idx + len(calls) + 1
    if last >= len(entries):
        return None
    first = previous = None
    for pos in range(idx, last + 1):
        line, event = entries[pos]
        expected = 'PLANNER_RESPONSE' if pos in (idx, last) else 'GENERIC'
        if (event.get('source') != 'MODEL' or event.get('type') != expected
                or event.get('status') != 'DONE'
                or event.get('step_index') != start['step_index'] + pos - idx
                or line != entries[idx][0] + pos - idx):
            return None
        stamp = _parse_datetime(event.get('created_at'), tz)
        if stamp is None or (previous is not None and stamp < previous):
            return None
        first = first or stamp
        previous = stamp
    elapsed = (previous - first).total_seconds() * 1000
    return elapsed if 0 < elapsed <= 3_600_000 else None


def parse_transcript(
    path: Path,
    conversation_id: str,
    timezone: Optional[dt.tzinfo] = None,
    *,
    conv_meta: Optional[Dict[str, Any]] = None,
    excluded_steps: Optional[set] = None,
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

    ws_roots: List[str] = []
    if isinstance(conv_meta, dict):
        if explicit_parent is None and isinstance(conv_meta.get('parent'), str) and conv_meta['parent'].strip():
            explicit_parent = conv_meta['parent'].strip()
        raw_roots = conv_meta.get('ws_roots')
        if isinstance(raw_roots, list):
            ws_roots = [r for r in raw_roots if isinstance(r, str) and r]
    if conv_workspace is None and ws_roots:
        conv_workspace = _infer_project_workspace(entries, ws_roots) or _workspace_label(ws_roots[0])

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

        raw_step = obj.get('step_index')
        step_index = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else line_no

        if _is_compaction_entry(obj):
            if excluded_steps is not None:
                excluded_steps.add(step_index)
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

        # Tool events can precede the end of a multi-tool response.
        duration_ms: Optional[float] = None
        timing_source: Optional[str] = None
        explicit_dur = _as_float(obj.get('duration_ms'))
        generation_ms = _as_float(obj.get('generation_duration_ms'))
        if generation_ms is not None and 0 < generation_ms <= 3_600_000:
            duration_ms = generation_ms
            timing_source = 'antigravity_generation_ms'
        elif explicit_dur is not None and 0 < explicit_dur <= 3_600_000:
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
        if duration_ms is None and all(obj.get(k) is None for k in
                                       ('generation_duration_ms', 'duration_ms', 'completed_at')):
            duration_ms = _tool_cycle_ms(entries, idx, tz)
            if duration_ms is not None:
                timing_source = 'antigravity_tool_cycle'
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
