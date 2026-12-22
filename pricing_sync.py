"""Fetch, normalize, and validate online reference model pricing catalogs.

Supported official public sources:
- models.dev     (https://models.dev/api.json)
- modelinfo.dev  (https://modelinfo.dev/v1/models)

Synced reference rates never overwrite user custom rules; custom rules always
retain highest priority inside PricingCatalog.
"""
from __future__ import annotations

import datetime as _dt
import gzip
import io
import json
import math
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pricing import canonical_model

MODELS_DEV_URL = "https://models.dev/api.json"
MODELINFO_DEV_URL = "https://modelinfo.dev/v1/models"

FETCH_TIMEOUT_SECONDS = 60
MAX_RESPONSE_BYTES = 32 * 1024 * 1024  # 32 MiB hard cap (raw & decompressed)
_CHUNK_SIZE = 64 * 1024

SYNC_SOURCES: Dict[str, Dict[str, str]] = {
    "models.dev": {
        "id": "models.dev",
        "name": "models.dev",
        "url": MODELS_DEV_URL,
        "homepage": "https://models.dev",
        "description": "公开大模型价格库（支持长上下文阶梯价与主流厂商）",
    },
    "modelinfo.dev": {
        "id": "modelinfo.dev",
        "name": "modelinfo.dev",
        "url": MODELINFO_DEV_URL,
        "homepage": "https://modelinfo.dev",
        "description": "统一模型元信息与参考价目录（优先采用 USD 百万 Token 单价）",
    },
}

_ALLOWED_HOSTS = frozenset({"models.dev", "modelinfo.dev"})

# Prefer official first-party provider entries when multiple providers publish
# the same bare model ID in models.dev.
_PROVIDER_PRIORITY: Dict[str, int] = {
    "openai": 100,
    "anthropic": 99,
    "google": 98,
    "deepseek": 97,
    "alibaba": 90,
    "alibaba-cn": 89,
    "qwen": 88,
    "moonshotai": 87,
    "moonshotai-cn": 86,
    "zhipuai": 85,
    "xai": 84,
    "mistral": 83,
    "xiaomi": 82,
    "minimax": 81,
    "cohere": 80,
    "meta": 75,
    "groq": 60,
    "fireworks-ai": 55,
    "togetherai": 50,
    "amazon-bedrock": 45,
    "google-vertex": 45,
    "azure": 45,
    "openrouter": 30,
    "vercel": 25,
}


def available_sync_sources() -> List[Dict[str, str]]:
    return [dict(item) for item in SYNC_SOURCES.values()]


def _as_non_negative_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return round(num, 8)


def _as_positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if num > 0 else None


def _normalize_entry(
    *,
    model: str,
    display_name: str,
    provider: str,
    input_rate: float,
    cached_input: float,
    cache_write: float,
    output_rate: float,
    source_url: str,
    long_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "model": model,
        "display_name": display_name or model,
        "provider": provider or "*",
        "input": round(float(input_rate), 8),
        "cached_input": round(float(cached_input), 8),
        "cache_write": round(float(cache_write), 8),
        "output": round(float(output_rate), 8),
        "source": source_url,
        "long_context": None,
    }
    if isinstance(long_context, Mapping):
        lc_in = _as_non_negative_float(long_context.get("input"))
        lc_out = _as_non_negative_float(long_context.get("output"))
        lc_thr = _as_positive_int(long_context.get("threshold"))
        if lc_in is not None and lc_out is not None and lc_thr is not None:
            lc_cached = _as_non_negative_float(long_context.get("cached_input"))
            lc_write = _as_non_negative_float(long_context.get("cache_write"))
            entry["long_context"] = {
                "input": lc_in,
                "cached_input": lc_cached if lc_cached is not None else lc_in,
                "cache_write": lc_write if lc_write is not None else lc_in,
                "output": lc_out,
                "threshold": lc_thr,
            }
    return entry


def _read_bounded(stream: Any, max_bytes: int, label: str) -> bytes:
    buf = bytearray()
    while True:
        chunk = stream.read(_CHUNK_SIZE)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(f"{label} 响应体积超过上限（{max_bytes // (1024 * 1024)} MB）")
    return bytes(buf)


def fetch_url_json(
    url: str,
    *,
    timeout: int = FETCH_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> Any:
    """Fetch an official HTTPS pricing catalog JSON with gzip and size cap."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS:
        raise ValueError(f"不支持的定价数据源地址：{url}")
    label = parsed.hostname or url
    request = Request(
        url,
        headers={
            "User-Agent": "CodexTokenDashboard/1.12",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status < 200 or status >= 300:
                raise RuntimeError(f"{label} 返回 HTTP {status}")
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > max_bytes:
                        raise ValueError(f"{label} 响应体积超过上限（{max_bytes // (1024 * 1024)} MB）")
                except ValueError as err:
                    if "上限" in str(err):
                        raise
            raw = _read_bounded(response, max_bytes, label)
            encoding = (response.headers.get("Content-Encoding") or "").strip().lower()
    except HTTPError as err:
        raise RuntimeError(f"拉取 {label} 失败：HTTP {err.code}") from err
    except URLError as err:
        raise RuntimeError(f"无法连接 {label}：{err.reason}") from err
    except TimeoutError as err:
        raise RuntimeError(f"拉取 {label} 超时，请检查网络或代理后重试") from err
    except OSError as err:
        raise RuntimeError(f"拉取 {label} 网络异常：{err}") from err

    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                raw = _read_bounded(gz, max_bytes, label)
        except ValueError:
            raise
        except OSError as err:
            raise RuntimeError(f"解压 {label} 响应失败：{err}") from err
    elif encoding and encoding != "identity":
        raise RuntimeError(f"{label} 返回了不支持的压缩格式：{encoding}")

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        raise RuntimeError(f"解析 {label} JSON 失败：{err}") from err


def _extract_models_dev_long_context(cost: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    tiers = cost.get("tiers")
    if isinstance(tiers, list):
        for item in tiers:
            if not isinstance(item, Mapping):
                continue
            tier = item.get("tier")
            if not isinstance(tier, Mapping):
                continue
            if str(tier.get("type") or "").strip().lower() != "context":
                continue
            threshold = _as_positive_int(tier.get("size"))
            lc_in = _as_non_negative_float(item.get("input"))
            lc_out = _as_non_negative_float(item.get("output"))
            if threshold and lc_in is not None and lc_out is not None:
                lc_cached = _as_non_negative_float(item.get("cache_read"))
                lc_write = _as_non_negative_float(item.get("cache_write"))
                return {
                    "input": lc_in,
                    "cached_input": lc_cached if lc_cached is not None else lc_in,
                    "cache_write": lc_write if lc_write is not None else lc_in,
                    "output": lc_out,
                    "threshold": threshold,
                }
    over = cost.get("context_over_200k")
    if isinstance(over, Mapping):
        lc_in = _as_non_negative_float(over.get("input"))
        lc_out = _as_non_negative_float(over.get("output"))
        if lc_in is not None and lc_out is not None:
            lc_cached = _as_non_negative_float(over.get("cache_read"))
            lc_write = _as_non_negative_float(over.get("cache_write"))
            return {
                "input": lc_in,
                "cached_input": lc_cached if lc_cached is not None else lc_in,
                "cache_write": lc_write if lc_write is not None else lc_in,
                "output": lc_out,
                "threshold": 200_000,
            }
    return None


def parse_models_dev(payload: Any, *, source_url: str = MODELS_DEV_URL) -> Dict[str, Dict[str, Any]]:
    """Parse https://models.dev/api.json into a normalized model pricing dict."""
    if not isinstance(payload, Mapping):
        raise ValueError("models.dev 返回格式异常（顶层不是对象）")

    ranked: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    for raw_provider, provider_obj in payload.items():
        if not isinstance(provider_obj, Mapping):
            continue
        provider_id = str(provider_obj.get("id") or raw_provider or "").strip().lower()
        models_obj = provider_obj.get("models")
        if not isinstance(models_obj, Mapping):
            continue
        base_priority = _PROVIDER_PRIORITY.get(provider_id, 20)
        for raw_model_id, model_obj in models_obj.items():
            if not isinstance(model_obj, Mapping):
                continue
            cost = model_obj.get("cost")
            if not isinstance(cost, Mapping):
                continue
            inp = _as_non_negative_float(cost.get("input"))
            out = _as_non_negative_float(cost.get("output"))
            if inp is None or out is None:
                continue
            cached = _as_non_negative_float(cost.get("cache_read"))
            write = _as_non_negative_float(cost.get("cache_write"))
            raw_id = str(model_obj.get("id") or raw_model_id or "").strip()
            if not raw_id:
                continue
            bare_id = raw_id.rsplit("/", 1)[-1] if "/" in raw_id else raw_id
            key = canonical_model(bare_id)
            if not key or key == "unknown":
                continue
            display_name = str(model_obj.get("name") or raw_id).strip()
            long_ctx = _extract_models_dev_long_context(cost)
            # Prefer direct bare model IDs (no slash) and higher-priority official providers.
            score = base_priority * 10 + (5 if "/" not in raw_id else 0) + (2 if cached is not None else 0) + (1 if long_ctx else 0)
            entry = _normalize_entry(
                model=key,
                display_name=display_name,
                provider=provider_id,
                input_rate=inp,
                cached_input=cached if cached is not None else inp,
                cache_write=write if write is not None else inp,
                output_rate=out,
                source_url=source_url,
                long_context=long_ctx,
            )
            existing = ranked.get(key)
            if existing is None or score > existing[0]:
                ranked[key] = (score, entry)
    return {key: item[1] for key, item in sorted(ranked.items())}


def _pick_modelinfo_usd_price(prices: Any) -> Optional[Mapping[str, Any]]:
    if not isinstance(prices, list):
        return None
    fallback: Optional[Mapping[str, Any]] = None
    for item in prices:
        if not isinstance(item, Mapping):
            continue
        currency = str(item.get("currency") or "").strip().upper()
        if currency != "USD":
            continue
        unit = str(item.get("unit") or "").strip().lower()
        if _as_non_negative_float(item.get("input")) is None or _as_non_negative_float(item.get("output")) is None:
            continue
        if unit in ("1m_tokens", "per_million_tokens", ""):
            return item
        if fallback is None:
            fallback = item
    return fallback


def parse_modelinfo_dev(payload: Any, *, source_url: str = MODELINFO_DEV_URL) -> Dict[str, Dict[str, Any]]:
    """Parse https://modelinfo.dev/v1/models into a normalized model pricing dict."""
    if isinstance(payload, Mapping) and isinstance(payload.get("data"), list):
        items = payload["data"]
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError("modelinfo.dev 返回格式异常（缺少 data 列表）")

    models: Dict[str, Dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        price = _pick_modelinfo_usd_price(item.get("prices"))
        if price is None:
            continue
        inp = _as_non_negative_float(price.get("input"))
        out = _as_non_negative_float(price.get("output"))
        if inp is None or out is None:
            continue
        cached = _as_non_negative_float(price.get("cache_read"))
        write = _as_non_negative_float(price.get("cache_write"))
        raw_id = str(item.get("id") or "").strip()
        if not raw_id:
            continue
        key = canonical_model(raw_id)
        if not key or key == "unknown":
            continue
        provider_id = str(item.get("owned_by") or "*").strip().lower() or "*"
        display_name = str(item.get("name") or raw_id).strip()
        entry = _normalize_entry(
            model=key,
            display_name=display_name,
            provider=provider_id,
            input_rate=inp,
            cached_input=cached if cached is not None else inp,
            cache_write=write if write is not None else inp,
            output_rate=out,
            source_url=source_url,
        )
        models[key] = entry
        aliases = item.get("aliases")
        if isinstance(aliases, list):
            for raw_alias in aliases:
                if not isinstance(raw_alias, str) or not raw_alias.strip():
                    continue
                alias_key = canonical_model(raw_alias.strip())
                if alias_key and alias_key != "unknown" and alias_key not in models:
                    models[alias_key] = dict(entry, model=alias_key)
    return dict(sorted(models.items()))


def fetch_remote_catalog(
    source_id: str,
    *,
    fetcher: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Fetch and parse a remote model pricing catalog by source id."""
    source_key = str(source_id or "").strip().lower()
    spec = SYNC_SOURCES.get(source_key)
    if spec is None:
        raise ValueError(f"不支持的定价数据源：{source_id}（可选：models.dev、modelinfo.dev）")
    url = spec["url"]
    payload = fetcher(url) if fetcher is not None else fetch_url_json(url)
    if source_key == "models.dev":
        models = parse_models_dev(payload, source_url=url)
    else:
        models = parse_modelinfo_dev(payload, source_url=url)
    if not models:
        raise ValueError(f"从 {source_key} 未解析到有效模型定价数据")
    return {
        "source": source_key,
        "source_url": url,
        "fetched_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "models": models,
    }


def validate_synced_catalog(raw: Any) -> Optional[Dict[str, Any]]:
    """Validate a stored synced pricing catalog payload; returns None if absent/invalid."""
    if not isinstance(raw, Mapping):
        return None
    source = str(raw.get("source") or "").strip().lower()
    if source not in SYNC_SOURCES:
        return None
    raw_models = raw.get("models")
    if not isinstance(raw_models, Mapping):
        return None
    source_url = str(raw.get("source_url") or SYNC_SOURCES[source]["url"]).strip()
    synced_at = str(raw.get("synced_at") or "").strip()
    overwrite_builtin = bool(raw.get("overwrite_builtin", False))
    cleaned: Dict[str, Dict[str, Any]] = {}
    for key, item in raw_models.items():
        if not isinstance(key, str) or not isinstance(item, Mapping):
            continue
        model_id = canonical_model(item.get("model") or key)
        if not model_id or model_id == "unknown":
            continue
        inp = _as_non_negative_float(item.get("input"))
        out = _as_non_negative_float(item.get("output"))
        if inp is None or out is None:
            continue
        cached = _as_non_negative_float(item.get("cached_input"))
        write = _as_non_negative_float(item.get("cache_write"))
        cleaned[model_id] = _normalize_entry(
            model=model_id,
            display_name=str(item.get("display_name") or model_id).strip(),
            provider=str(item.get("provider") or "*").strip().lower() or "*",
            input_rate=inp,
            cached_input=cached if cached is not None else inp,
            cache_write=write if write is not None else inp,
            output_rate=out,
            source_url=str(item.get("source") or source_url).strip(),
            long_context=item.get("long_context") if isinstance(item.get("long_context"), Mapping) else None,
        )
    if not cleaned:
        return None
    return {
        "source": source,
        "source_url": source_url,
        "synced_at": synced_at,
        "overwrite_builtin": overwrite_builtin,
        "models": cleaned,
    }
