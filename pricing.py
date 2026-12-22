"""Reference pricing and configured free models for Codex rollout logs.

Rates are US dollars per million tokens.  The catalog intentionally returns
an unpriced result for unknown models instead of guessing from a model family.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import math
from typing import Dict, Mapping, Optional, Tuple


PRICING_REFERENCE_DATE = "2026-09-23"
OPENAI_PRICING_URL = "https://developers.openai.com/api/docs/pricing"
DEEPSEEK_PRICING_URL = "https://api-docs.deepseek.com/quick_start/pricing/"
QWEN_PRICING_URL = "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
XIAOMI_PRICING_URL = "https://xiaomimimo.com"
GOOGLE_PRICING_URL = "https://ai.google.dev/gemini-api/docs/pricing"
GOOGLE_CLOUD_PRICING_URL = "https://cloud.google.com/model-garden/pricing"
TOKENS_PER_MILLION = 1_000_000
_DEC_ZERO = Decimal(0)
_DEC_ONE = Decimal(1)
_DEC_MILLION = Decimal(TOKENS_PER_MILLION)
OPENAI_LONG_CONTEXT_THRESHOLD = 272_000
GEMINI_LONG_CONTEXT_THRESHOLD = 200_000
SOL_FLAT_RATE_NOTE = ("GPT-6.1 Sol uses standard rates at all context lengths in this catalog; "
                      "official API long-context surcharges are not included.")
GPT_62_FLAT_RATE_NOTE = ("GPT-6.2 uses standard rates at all context lengths in this catalog; "
                         "official API long-context surcharges are not included.")


@dataclass(frozen=True)
class TokenRates:
    input: float
    cached_input: float
    cache_write: float
    output: float

    def scaled(self, factor: float) -> "TokenRates":
        return TokenRates(
            self.input * factor,
            self.cached_input * factor,
            self.cache_write * factor,
            self.output * factor,
        )


@lru_cache(maxsize=256)
def _decimal_rates(inp: float, cached: float, write: float, out: float) -> Tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    d_in = Decimal(str(inp))
    d_cached = Decimal(str(cached))
    d_write = Decimal(str(write))
    d_out = Decimal(str(out))
    d_save = d_in - d_cached if d_in > d_cached else _DEC_ZERO
    return d_in, d_cached, d_write, d_out, d_save


_INT_SCALE = 1_000_000  # 6 decimal places for exact integer rate math
_INT_DENOM = TOKENS_PER_MILLION * _INT_SCALE  # Keep int for correctly rounded int/int true division


@lru_cache(maxsize=256)
def _scaled_rates(inp: float, cached: float, write: float, out: float):
    d_in, d_cached, d_write, d_out, d_save = _decimal_rates(inp, cached, write, out)
    scale = Decimal(_INT_SCALE)
    s_in = d_in * scale
    s_cached = d_cached * scale
    s_write = d_write * scale
    s_out = d_out * scale
    s_save = d_save * scale
    if (s_in == int(s_in) and s_cached == int(s_cached)
            and s_write == int(s_write) and s_out == int(s_out)):
        return (int(s_in), int(s_cached), int(s_write), int(s_out), int(s_save))
    return None


@dataclass(frozen=True)
class Quote:
    status: str
    estimated_cost_usd: float = 0.0
    pricing_model: Optional[str] = None
    rate_band: Optional[str] = None
    source_url: Optional[str] = None
    note: Optional[str] = None
    # Fields are appended to preserve the original six-position constructor.
    cost_before_discount_usd: Optional[float] = None
    cost_after_discount_usd: Optional[float] = None
    cost_multiplier: Optional[float] = None
    rate_snapshot: Dict[str, object] = field(default_factory=dict)
    cost_breakdown_before_discount: Dict[str, Optional[float]] = field(default_factory=dict)
    cache_savings_before_discount_usd: Optional[float] = None
    cache_savings_after_discount_usd: Optional[float] = None

    @property
    def is_priced(self) -> bool:
        return self.status == "priced"


OPENAI_RATES: Dict[str, Tuple[TokenRates, Optional[TokenRates]]] = {
    # User-selected flat estimate; official API pricing has a long-context surcharge.
    "gpt-6.3-astra": (TokenRates(8.0, 0.4, 10.0, 40.0), None),
    "gpt-6.2-astra": (TokenRates(8.0, 0.4, 10.0, 40.0), None),
    "gpt-6.2-sol": (TokenRates(2.0, 0.1, 2.5, 10.0), None),
    # 1M context models use 272K input tokens as the tier boundary.
    "gpt-6-astra": (
        TokenRates(10.0, 1.0, 12.5, 50.0),
        TokenRates(20.0, 2.0, 25.0, 75.0),
    ),
    "gpt-6.1-terra": (
        TokenRates(1.0, 0.05, 1.25, 5.0),
        TokenRates(2.0, 0.1, 2.5, 7.5),
    ),
    # User-selected flat estimate; official API pricing has a long-context surcharge.
    "gpt-6.1-sol": (
        TokenRates(2.0, 0.1, 2.5, 10.0),
        None,
    ),
    "gpt-6-sol": (
        TokenRates(2.0, 0.2, 2.5, 10.0),
        TokenRates(4.0, 0.4, 5.0, 15.0),
    ),
    "gpt-6-luna": (
        TokenRates(0.1, 0.01, 0.125, 0.5),
        TokenRates(0.2, 0.02, 0.25, 0.75),
    ),
    "gpt-5.6-sol": (
        TokenRates(4.0, 0.4, 5.0, 20.0),
        TokenRates(8.0, 0.8, 10.0, 30.0),
    ),
    "gpt-5.6-terra": (
        TokenRates(2.0, 0.2, 2.5, 12.0),
        TokenRates(4.0, 0.4, 5.0, 18.0),
    ),
    "gpt-5.6-luna": (
        TokenRates(0.2, 0.02, 0.25, 1.2),
        TokenRates(0.4, 0.04, 0.5, 1.8),
    ),
    # The public page does not list a separate cache-write rate.  Treat cache
    # writes as ordinary input if a client or relay reports them.
    "gpt-5.3-codex": (
        TokenRates(1.75, 0.175, 1.75, 14.0),
        None,
    ),
}

FLAT_RATE_NOTES = {
    "gpt-6.3-astra": ("GPT-6.3 Astra uses standard rates and 30-minute cache writes at all context "
                      "lengths in this catalog; official API long-context surcharges are not included."),
    "gpt-6.1-sol": SOL_FLAT_RATE_NOTE,
    "gpt-6.2-astra": GPT_62_FLAT_RATE_NOTE,
    "gpt-6.2-sol": GPT_62_FLAT_RATE_NOTE,
}


# DeepSeek publishes off-peak rates and says peak rates are exactly double.
DEEPSEEK_RATES: Dict[str, TokenRates] = {
    "deepseek-flash": TokenRates(0.15, 0.003, 0.15, 0.6),
    "deepseek-v4-pro": TokenRates(0.66, 0.022, 0.66, 1.98),
}


# Alibaba Cloud Model Studio international rates.  Context cache hits are 10%
# of input and explicit cache creation is 125% of input.
QWEN_RATES: Dict[str, TokenRates] = {
    "qwen3.8-max": TokenRates(2.0, 0.2, 2.5, 6.0),
}


# Xiaomi MiMo real-time inference rates. The public table lists cache-hit and
# ordinary input separately but no cache-write rate, so writes bill as input.
XIAOMI_RATES: Dict[str, TokenRates] = {
    "mimo-v2.6-pro": TokenRates(0.435, 0.0036, 0.435, 0.87),
}


# Google Gemini / Antigravity PAYG reference rates (USD per million tokens).
_HYDROGEN_HELIUM = ("gemini-4-hydrogen", "gemini-helium")
_CACHE_WRITE_START = _dt.datetime(2027, 1, 12, tzinfo=_dt.timezone.utc)
GEMINI_RATES: Dict[str, Tuple[TokenRates, Optional[TokenRates]]] = {
    "gemini-4-neon": (TokenRates(3.0, 0.15, 3.0, 15.0), None),
    "gemini-4-hydrogen": (TokenRates(1.5, 0.075, 0.0, 7.5), None),
    "gemini-helium": (TokenRates(1.5, 0.075, 0.0, 7.5), None),
    "gemini-4-carbon": (TokenRates(4.0, 0.2, 4.0, 20.0), None),
    "gemini-3.1-pro-preview": (
        TokenRates(2.0, 0.2, 2.0, 12.0),
        TokenRates(4.0, 0.4, 4.0, 18.0),
    ),
    "gemini-3.1-pro": (
        TokenRates(2.0, 0.2, 2.0, 12.0),
        TokenRates(4.0, 0.4, 4.0, 18.0),
    ),
    "gemini-2.5-flash-lite": (TokenRates(0.1, 0.01, 0.1, 0.4), None),
}

GEMINI_NOTES = {
    "gemini-4-neon": "Gemini 4 Neon global PAYG reference rates; custom rules override.",
    **{model: "Google 全球标准 API 估算，非订阅扣费。显式缓存写入自 2027-01-12 起按 1.875 美元/百万 Token 估算。"
       for model in _HYDROGEN_HELIUM},
    "gemini-4-carbon": ("Gemini 4 Carbon standard PAYG reference estimate; regional or tier schedules "
                        "may differ and can be overridden in pricing rules."),
}


MODEL_ALIASES = {
    # Relays and provider routers can prefix the provider id onto the model
    # name they report (for example "deepseek/deepseek-flash"); such names
    # bill at the same reference rates as the bare model.
    "deepseek/deepseek-flash": "deepseek-flash",
    "deepseek-v4.1-flash": "deepseek-flash",
    "deepseek/deepseek-v4.1-flash": "deepseek-flash",
    "xiaomi-mimo/mimo-v2.6-pro": "mimo-v2.6-pro",
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash-vision-exp": "deepseek-flash",
    "qwen3.8-max-0902": "qwen3.8-max",
    "gpt-daybreak-blue-latest": "gpt-5.6-sol",
    "google/gemini-3.1-pro-preview": "gemini-3.1-pro-preview",
    "google/gemini-3.1-pro": "gemini-3.1-pro",
    "google/gemini-2.5-flash-lite": "gemini-2.5-flash-lite",
}

for _gemini_base in ("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"):
    MODEL_ALIASES[f"google/{_gemini_base}"] = _gemini_base
    MODEL_ALIASES[f"antigravity/{_gemini_base}"] = _gemini_base
    for _effort in ("low", "medium", "high", "xhigh", "extra"):
        MODEL_ALIASES[f"{_gemini_base}-{_effort}"] = _gemini_base
        MODEL_ALIASES[f"google/{_gemini_base}-{_effort}"] = _gemini_base
        MODEL_ALIASES[f"antigravity/{_gemini_base}-{_effort}"] = _gemini_base


# Antigravity reports both reasoning levels and specific tiered IDs. Only
# normalize known variants. Existing per-variant custom rules stay distinct.
_AGY_VARIANTS: Dict[str, str] = {}
for _base in _HYDROGEN_HELIUM:
    for _prefix in ("", "google/", "antigravity/"):
        for _tier in ("", "-tiered"):
            for _level in ("", "-minimal", "-low", "-medium", "-high", "-xhigh", "-extra"):
                if _level == "-minimal" and _base != "gemini-helium":
                    continue
                _name = f"{_prefix}{_base}{_tier}{_level}"
                if _name != _base and _name not in MODEL_ALIASES:
                    _AGY_VARIANTS[_name] = _base
MODEL_ALIASES.update(_AGY_VARIANTS)

# Explicit local estimation policy; this is not a published API price.
FREE_RATES = {"codex-auto-review": TokenRates(0.0, 0.0, 0.0, 0.0)}
FREE_PRICING_NOTE = "按免费计价，输入、输出及缓存费用均为 0。"
UNPRICED_MODELS: Dict[str, str] = {}


@lru_cache(maxsize=512)
def _canonical_model_str(raw: str) -> str:
    value = raw.strip().casefold()
    if value.startswith("models/"):
        value = value[len("models/") :]
    return MODEL_ALIASES.get(value, value)


def _normalize_model(model: object) -> str:
    value = str(model or "").strip().casefold()
    if value.startswith("models/"):
        value = value[len("models/") :]
    return value


def canonical_model(model: object) -> str:
    if isinstance(model, str):
        return _canonical_model_str(model)
    if model is None:
        return ""
    return _canonical_model_str(str(model))


def _timestamp_utc(value: object) -> Optional[_dt.datetime]:
    if isinstance(value, _dt.datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            parsed = _dt.datetime.fromtimestamp(float(value), tz=_dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            parsed = _dt.datetime.fromisoformat(
                text.replace("Z", "+00:00").replace("z", "+00:00")
            )
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc)


def is_deepseek_peak(value: object) -> bool:
    """Return whether a timestamp falls in DeepSeek's published peak window."""

    timestamp = _timestamp_utc(value)
    if timestamp is None or timestamp.weekday() >= 5:
        return False
    minute = timestamp.hour * 60 + timestamp.minute
    return 60 <= minute < 240 or 360 <= minute < 600


def _usage_counts(
    input_tokens: int,
    cached_input_tokens: int,
    cache_write_input_tokens: int,
    output_tokens: int,
) -> Dict[str, int]:
    total_input = max(0, int(input_tokens or 0))
    cached = min(total_input, max(0, int(cached_input_tokens or 0)))
    cache_write = min(
        max(0, total_input - cached),
        max(0, int(cache_write_input_tokens or 0)),
    )
    return {
        "input": max(0, total_input - cached - cache_write),
        "cached_input": cached,
        "cache_write": cache_write,
        "output": max(0, int(output_tokens or 0)),
    }


def _decimal(value: object, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{label} must be a finite number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label} must be a finite number") from None
    if not result.is_finite():
        raise ValueError(f"{label} must be a finite number")
    return result


def _effective_datetime(value: object) -> Tuple[_dt.datetime, str]:
    """Parse an explicit UTC ISO timestamp and return its canonical form."""

    if not isinstance(value, str) or "T" not in value.upper():
        raise ValueError("effective_at must be a UTC ISO timestamp")
    text = value.strip()
    if not (text.endswith("Z") or text.endswith("z") or text.endswith("+00:00") or text.endswith("+0000")):
        raise ValueError("effective_at must include a UTC timezone")
    parsed = _timestamp_utc(text)
    if parsed is None:
        raise ValueError("effective_at must be a valid UTC ISO timestamp")
    canonical = parsed.isoformat(timespec="auto").replace("+00:00", "Z")
    return parsed, canonical


def validate_pricing_rules(rules: object) -> list[Dict[str, object]]:
    """Validate and normalize editable provider/model rate rules.

    Rules are applied in UTC and contain prices in dollars per million tokens.
    A multiplier of 0.8 means the final estimated cost is 80% of the listed
    reference-rate estimate.
    """

    if rules is None:
        return []
    if isinstance(rules, Mapping):
        entries = [rules]
    elif isinstance(rules, (list, tuple)):
        entries = list(rules)
    else:
        raise ValueError("pricing rules must be a list of rule objects")

    required = {
        "id", "provider", "model", "effective_at", "input", "cached_input",
        "cache_write", "output", "multiplier",
    }
    normalized: list[Dict[str, object]] = []
    seen_ids: set[str] = set()
    seen_keys: set[Tuple[str, str, str]] = set()
    for index, raw in enumerate(entries):
        if not isinstance(raw, Mapping):
            raise ValueError(f"pricing rule {index} must be an object")
        missing = sorted(required.difference(raw.keys()))
        if missing:
            raise ValueError(f"pricing rule {index} is missing: {', '.join(missing)}")

        rule_id = raw.get("id")
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ValueError(f"pricing rule {index} id must be a non-empty string")
        rule_id = rule_id.strip()
        if rule_id in seen_ids:
            raise ValueError(f"duplicate pricing rule id: {rule_id}")

        provider = raw.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError(f"pricing rule {index} provider must be '*' or a non-empty id")
        provider = provider.strip()

        model_value = raw.get("model")
        if not isinstance(model_value, str):
            raise ValueError(f"pricing rule {index} model must be a non-empty string")
        raw_model = _normalize_model(model_value)
        model = raw_model if raw_model in _AGY_VARIANTS else canonical_model(model_value)
        if not model:
            raise ValueError(f"pricing rule {index} model must be non-empty")

        _, effective_at = _effective_datetime(raw.get("effective_at"))
        rates = {}
        for name in ("input", "cached_input", "cache_write", "output"):
            amount = _decimal(raw.get(name), f"pricing rule {index} {name}")
            if amount < 0:
                raise ValueError(f"pricing rule {index} {name} must be non-negative")
            as_float = float(amount)
            if not math.isfinite(as_float):
                raise ValueError(f"pricing rule {index} {name} must be finite")
            rates[name] = as_float

        multiplier = _decimal(raw.get("multiplier"), f"pricing rule {index} multiplier")
        if multiplier < 0 or multiplier > 100:
            raise ValueError(f"pricing rule {index} multiplier must be between 0 and 100")

        key = (provider, model, effective_at)
        if key in seen_keys:
            raise ValueError(
                f"duplicate pricing rule for provider={provider}, model={model}, effective_at={effective_at}"
            )
        seen_ids.add(rule_id)
        seen_keys.add(key)

        source = raw.get("source")
        note = raw.get("note")
        if source is not None and not isinstance(source, str):
            raise ValueError(f"pricing rule {index} source must be a string or null")
        if note is not None and not isinstance(note, str):
            raise ValueError(f"pricing rule {index} note must be a string or null")
        normalized.append({
            "id": rule_id,
            "provider": provider,
            "model": model,
            "effective_at": effective_at,
            **rates,
            "multiplier": float(multiplier),
            "source": source.strip() if isinstance(source, str) else None,
            "note": note.strip() if isinstance(note, str) else None,
        })
    return normalized


def _unpriced_quote(model: str, note: str) -> Quote:
    empty_breakdown = {key: None for key in ("input", "cached_input", "cache_write", "output")}
    return Quote(
        "unpriced",
        pricing_model=model,
        note=note,
        cost_before_discount_usd=None,
        cost_after_discount_usd=None,
        cost_multiplier=None,
        rate_snapshot={
            "status": "unpriced", "model": model,
            "input": None, "cached_input": None, "cache_write": None, "output": None,
            "id": None, "source": None, "effective_at": None,
            "multiplier": None, "note": note,
        },
        cost_breakdown_before_discount=empty_breakdown,
        cache_savings_before_discount_usd=None,
        cache_savings_after_discount_usd=None,
    )


def _priced_quote(
    *,
    model: str,
    rates: TokenRates,
    multiplier: object,
    timestamp: object,
    input_tokens: int,
    cached_input_tokens: int,
    cache_write_input_tokens: int,
    output_tokens: int,
    rate_band: Optional[str],
    source_url: Optional[str],
    rule_id: Optional[str] = None,
    effective_at: Optional[str] = None,
    note: Optional[str] = None,
    snapshot_status: str = "priced",
) -> Quote:
    total_input = int(input_tokens or 0)
    if total_input < 0:
        total_input = 0
    c_cached = int(cached_input_tokens or 0)
    if c_cached < 0:
        c_cached = 0
    elif c_cached > total_input:
        c_cached = total_input
    rem = total_input - c_cached
    c_write = int(cache_write_input_tokens or 0)
    if c_write < 0:
        c_write = 0
    elif c_write > rem:
        c_write = rem
    c_in = rem - c_write
    c_out = int(output_tokens or 0)
    if c_out < 0:
        c_out = 0

    is_unit_mult = multiplier == 1 and not isinstance(multiplier, bool)
    scaled = _scaled_rates(rates.input, rates.cached_input, rates.cache_write, rates.output) if is_unit_mult else None
    if scaled is not None:
        si, sc, sw, so, ss = scaled
        ni = c_in * si
        nc = c_cached * sc
        nw = c_write * sw
        no = c_out * so
        ns = c_cached * ss
        before_float = (ni + nc + nw + no) / _INT_DENOM
        after_float = before_float
        mult_float = 1.0
        breakdown = {
            "input": ni / _INT_DENOM,
            "cached_input": nc / _INT_DENOM,
            "cache_write": nw / _INT_DENOM,
            "output": no / _INT_DENOM,
        }
        save_before = ns / _INT_DENOM
        save_after = save_before
    else:
        d_in, d_cached, d_write, d_out, d_save = _decimal_rates(
            rates.input, rates.cached_input, rates.cache_write, rates.output
        )
        multiplier_decimal = _DEC_ONE if is_unit_mult else _decimal(multiplier, "cost multiplier")

        b_in = Decimal(c_in) * d_in / _DEC_MILLION if c_in and d_in else _DEC_ZERO
        b_cached = Decimal(c_cached) * d_cached / _DEC_MILLION if c_cached and d_cached else _DEC_ZERO
        b_write = Decimal(c_write) * d_write / _DEC_MILLION if c_write and d_write else _DEC_ZERO
        b_out = Decimal(c_out) * d_out / _DEC_MILLION if c_out and d_out else _DEC_ZERO

        before = b_in + b_cached + b_write + b_out
        after = before if multiplier_decimal == _DEC_ONE else before * multiplier_decimal
        cache_savings = Decimal(c_cached) * d_save / _DEC_MILLION if c_cached and d_save else _DEC_ZERO
        cache_savings_after = cache_savings if multiplier_decimal == _DEC_ONE else cache_savings * multiplier_decimal

        before_float = float(before)
        after_float = float(after)
        mult_float = 1.0 if multiplier_decimal == _DEC_ONE else float(multiplier_decimal)
        breakdown = {
            "input": float(b_in),
            "cached_input": float(b_cached),
            "cache_write": float(b_write),
            "output": float(b_out),
        }
        save_before = float(cache_savings)
        save_after = float(cache_savings_after)
    rates_snapshot = {
        "status": snapshot_status,
        "model": model,
        "input": float(rates.input),
        "cached_input": float(rates.cached_input),
        "cache_write": float(rates.cache_write),
        "output": float(rates.output),
        "id": rule_id,
        "source": source_url,
        "effective_at": effective_at,
        "multiplier": mult_float,
        "rate_band": rate_band,
        "note": note,
    }
    return Quote(
        "priced",
        after_float,
        model,
        rate_band,
        source_url,
        note,
        before_float,
        after_float,
        mult_float,
        rates_snapshot,
        breakdown,
        save_before,
        save_after,
    )


def compute_cost_breakdown(
    rate_snapshot: Mapping[str, object],
    input_tokens: int,
    cached_input_tokens: int,
    cache_write_input_tokens: int,
    output_tokens: int,
    *,
    aggregate: bool = False,
) -> Dict[str, Optional[float]]:
    """Derive cost_breakdown_before_discount from a stored rate_snapshot and token counts."""
    status = rate_snapshot.get("status")
    if status == "unpriced" or not status or rate_snapshot.get("cost_origin") == "hermes_reported":
        return {"input": None, "cached_input": None, "cache_write": None, "output": None}
    if status == "free":
        return {"input": 0.0, "cached_input": 0.0, "cache_write": 0.0, "output": 0.0}
    try:
        r_in = float(rate_snapshot["input"])  # type: ignore[arg-type]
        r_cached = float(rate_snapshot["cached_input"])  # type: ignore[arg-type]
        r_write = float(rate_snapshot["cache_write"])  # type: ignore[arg-type]
        r_out = float(rate_snapshot["output"])  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError):
        return {}
    inp = max(0, int(input_tokens or 0))
    cached = max(0, int(cached_input_tokens or 0))
    write = max(0, int(cache_write_input_tokens or 0))
    out = max(0, int(output_tokens or 0))
    if aggregate:
        total_input = inp + cached + write
    else:
        total_input = inp
    c_cached = min(total_input, cached)
    c_write = min(total_input - c_cached, write)
    c_in = total_input - c_cached - c_write
    d_in, d_cached, d_write, d_out, _ = _decimal_rates(r_in, r_cached, r_write, r_out)
    return {
        "input": float(Decimal(c_in) * d_in / _DEC_MILLION) if c_in and d_in else 0.0,
        "cached_input": float(Decimal(c_cached) * d_cached / _DEC_MILLION) if c_cached and d_cached else 0.0,
        "cache_write": float(Decimal(c_write) * d_write / _DEC_MILLION) if c_write and d_write else 0.0,
        "output": float(Decimal(out) * d_out / _DEC_MILLION) if out and d_out else 0.0,
    }


def builtin_reference_models() -> Dict[str, Dict[str, object]]:
    """Return a summary mapping of static built-in priced model rates."""
    result: Dict[str, Dict[str, object]] = {}
    for model, (short, long) in OPENAI_RATES.items():
        result[model] = {
            "model": model, "provider": "openai",
            "input": short.input, "cached_input": short.cached_input,
            "cache_write": short.cache_write, "output": short.output,
            "has_long_context": long is not None, "source": OPENAI_PRICING_URL,
        }
    for model, rates in DEEPSEEK_RATES.items():
        result[model] = {
            "model": model, "provider": "deepseek",
            "input": rates.input, "cached_input": rates.cached_input,
            "cache_write": rates.cache_write, "output": rates.output,
            "has_long_context": False, "source": DEEPSEEK_PRICING_URL,
        }
    for model, rates in QWEN_RATES.items():
        result[model] = {
            "model": model, "provider": "qwen",
            "input": rates.input, "cached_input": rates.cached_input,
            "cache_write": rates.cache_write, "output": rates.output,
            "has_long_context": False, "source": QWEN_PRICING_URL,
        }
    for model, rates in XIAOMI_RATES.items():
        result[model] = {
            "model": model, "provider": "xiaomi",
            "input": rates.input, "cached_input": rates.cached_input,
            "cache_write": rates.cache_write, "output": rates.output,
            "has_long_context": False, "source": XIAOMI_PRICING_URL,
        }
    for model, (short, long) in GEMINI_RATES.items():
        result[model] = {
            "model": model, "provider": "google",
            "input": short.input, "cached_input": short.cached_input,
            "cache_write": short.cache_write, "output": short.output,
            "has_long_context": long is not None,
            "source": GOOGLE_CLOUD_PRICING_URL if model in _HYDROGEN_HELIUM else GOOGLE_PRICING_URL,
        }
    for model, rates in FREE_RATES.items():
        result[model] = {
            "model": model, "provider": "*",
            "input": rates.input, "cached_input": rates.cached_input,
            "cache_write": rates.cache_write, "output": rates.output,
            "has_long_context": False, "source": None,
        }
    return result


class PricingCatalog:
    """Resolve model usage to configured or reference-rate estimates."""

    def __init__(self, rules: object = None, synced_catalog: object = None):
        self.rules = validate_pricing_rules(rules)
        self._rule_dates = {
            rule["id"]: _timestamp_utc(rule["effective_at"])
            for rule in self.rules
        }
        # Index rules by (provider, model) sorted newest effective_at first for O(1) lookup.
        self._rules_index: Dict[Tuple[str, str], list[Tuple[_dt.datetime, Dict[str, object]]]] = {}
        for rule in self.rules:
            key = (str(rule["provider"]), str(rule["model"]))
            self._rules_index.setdefault(key, []).append((self._rule_dates[rule["id"]], rule))
        for entries in self._rules_index.values():
            entries.sort(key=lambda item: item[0], reverse=True)
        self.synced_catalog: Optional[Dict[str, object]] = None
        self._synced_models: Dict[str, Dict[str, object]] = {}
        self._synced_overwrite_builtin = False
        if isinstance(synced_catalog, Mapping) and isinstance(synced_catalog.get("models"), Mapping):
            self.synced_catalog = {
                "source": str(synced_catalog.get("source") or "").strip(),
                "source_url": str(synced_catalog.get("source_url") or "").strip(),
                "synced_at": str(synced_catalog.get("synced_at") or "").strip(),
                "overwrite_builtin": bool(synced_catalog.get("overwrite_builtin", False)),
                "models": {str(k): dict(v) for k, v in synced_catalog["models"].items() if isinstance(v, Mapping)},
            }
            self._synced_models = self.synced_catalog["models"]  # type: ignore[assignment]
            self._synced_overwrite_builtin = bool(self.synced_catalog["overwrite_builtin"])

    def _quote_synced(
        self,
        raw_model: object,
        pricing_model: str,
        *,
        timestamp: object,
        input_tokens: int,
        cached_input_tokens: int,
        cache_write_input_tokens: int,
        output_tokens: int,
        aggregate: bool,
    ) -> Optional[Quote]:
        if not self._synced_models:
            return None
        entry = self._synced_models.get(pricing_model)
        if entry is None:
            norm_raw = _normalize_model(raw_model)
            entry = self._synced_models.get(norm_raw)
            if entry is None and "/" in norm_raw:
                entry = self._synced_models.get(norm_raw.rsplit("/", 1)[-1])
        if entry is None:
            return None
        rates = TokenRates(
            float(entry["input"]),
            float(entry["cached_input"]),
            float(entry["cache_write"]),
            float(entry["output"]),
        )
        band = "standard"
        long_ctx = entry.get("long_context")
        if (not aggregate and isinstance(long_ctx, Mapping)
                and int(input_tokens or 0) > int(long_ctx.get("threshold") or 0)):
            rates = TokenRates(
                float(long_ctx["input"]),
                float(long_ctx["cached_input"]),
                float(long_ctx["cache_write"]),
                float(long_ctx["output"]),
            )
            band = "long_context"
        sync_source = str((self.synced_catalog or {}).get("source") or "online")
        source_url = str(entry.get("source") or (self.synced_catalog or {}).get("source_url") or sync_source)
        synced_at = str((self.synced_catalog or {}).get("synced_at") or "") or f"{PRICING_REFERENCE_DATE}T00:00:00Z"
        return _priced_quote(
            model=str(entry.get("model") or pricing_model),
            rates=rates,
            multiplier=1,
            timestamp=timestamp,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_input_tokens=cache_write_input_tokens,
            output_tokens=output_tokens,
            rate_band=band,
            source_url=source_url,
            effective_at=synced_at,
            note=f"来自 {sync_source} 在线同步参考价（自定义规则优先）。",
        )

    def _select_rule(
        self, model: str, provider: object, timestamp: object, *, variant: str = ""
    ) -> Optional[Dict[str, object]]:
        if not self.rules or not model:
            return None
        provider_id = str(provider).strip() if provider is not None else ""
        scopes = (provider_id, "*") if provider_id and provider_id != "*" else ("*",)
        request_time = None
        candidates = (variant, model) if variant in _AGY_VARIANTS else (model,)
        for scope in scopes:
            for name in candidates:
                entries = self._rules_index.get((scope, name))
                if not entries:
                    continue
                if request_time is None:
                    request_time = _timestamp_utc(timestamp)
                    if request_time is None:
                        return None
                for effective_dt, rule in entries:
                    if effective_dt <= request_time:
                        return rule
        return None

    def quote(
        self,
        model: object,
        *,
        timestamp: object,
        input_tokens: int,
        cached_input_tokens: int = 0,
        cache_write_input_tokens: int = 0,
        output_tokens: int = 0,
        provider: object = None,
        aggregate: bool = False,
    ) -> Quote:
        pricing_model = canonical_model(model)

        variant = _normalize_model(model) if self.rules and pricing_model in _HYDROGEN_HELIUM else ""
        rule = self._select_rule(pricing_model, provider, timestamp, variant=variant)
        # Keep the existing free default unless the user explicitly supplies
        # an applicable rule through the software's price settings.
        if pricing_model in FREE_RATES and rule is None:
            return _priced_quote(
                model=pricing_model,
                rates=FREE_RATES[pricing_model],
                multiplier=1,
                timestamp=timestamp,
                input_tokens=input_tokens,
                cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens,
                output_tokens=output_tokens,
                rate_band="free",
                source_url=None,
                note=FREE_PRICING_NOTE,
                snapshot_status="free",
            )

        if rule is not None:
            return _priced_quote(
                model=pricing_model,
                rates=TokenRates(
                    rule["input"], rule["cached_input"],
                    rule["cache_write"], rule["output"],
                ),
                multiplier=rule["multiplier"],
                timestamp=timestamp,
                input_tokens=input_tokens,
                cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens,
                output_tokens=output_tokens,
                rate_band="custom",
                source_url=rule["source"],
                rule_id=rule["id"],
                effective_at=rule["effective_at"],
                note=rule["note"],
            )

        if self._synced_overwrite_builtin:
            synced_quote = self._quote_synced(
                model, pricing_model, timestamp=timestamp,
                input_tokens=input_tokens, cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens,
                output_tokens=output_tokens, aggregate=aggregate,
            )
            if synced_quote is not None:
                return synced_quote

        openai_prices = OPENAI_RATES.get(pricing_model)
        if openai_prices is not None:
            short_rates, long_rates = openai_prices
            rates = short_rates
            band = "standard"
            if not aggregate and long_rates is not None and int(input_tokens or 0) > OPENAI_LONG_CONTEXT_THRESHOLD:
                rates = long_rates
                band = "long_context"
            return _priced_quote(
                model=pricing_model, rates=rates, multiplier=1, timestamp=timestamp,
                input_tokens=input_tokens, cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens, output_tokens=output_tokens,
                rate_band=band, source_url=OPENAI_PRICING_URL,
                effective_at=("2026-12-11T00:00:00Z" if pricing_model == "gpt-6.3-astra"
                              else "2026-11-18T00:00:00Z" if pricing_model in ("gpt-6.2-astra", "gpt-6.2-sol")
                              else f"{PRICING_REFERENCE_DATE}T00:00:00Z"),
                note=FLAT_RATE_NOTES.get(pricing_model),
            )

        deepseek_rates = DEEPSEEK_RATES.get(pricing_model)
        if deepseek_rates is not None:
            peak = is_deepseek_peak(timestamp)
            rates = deepseek_rates.scaled(2.0) if peak else deepseek_rates
            return _priced_quote(
                model=pricing_model, rates=rates, multiplier=1, timestamp=timestamp,
                input_tokens=input_tokens, cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens, output_tokens=output_tokens,
                rate_band="peak" if peak else "off_peak", source_url=DEEPSEEK_PRICING_URL,
                effective_at=f"{PRICING_REFERENCE_DATE}T00:00:00Z",
            )

        qwen_rates = QWEN_RATES.get(pricing_model)
        if qwen_rates is not None:
            return _priced_quote(
                model=pricing_model, rates=qwen_rates, multiplier=1, timestamp=timestamp,
                input_tokens=input_tokens, cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens, output_tokens=output_tokens,
                rate_band="standard", source_url=QWEN_PRICING_URL,
                effective_at=f"{PRICING_REFERENCE_DATE}T00:00:00Z",
            )

        xiaomi_rates = XIAOMI_RATES.get(pricing_model)
        if xiaomi_rates is not None:
            return _priced_quote(
                model=pricing_model, rates=xiaomi_rates, multiplier=1, timestamp=timestamp,
                input_tokens=input_tokens, cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens, output_tokens=output_tokens,
                rate_band="real_time", source_url=XIAOMI_PRICING_URL,
                effective_at=f"{PRICING_REFERENCE_DATE}T00:00:00Z",
            )

        gemini_prices = GEMINI_RATES.get(pricing_model)
        if gemini_prices is not None:
            short_rates, long_rates = gemini_prices
            rates = short_rates
            band = "standard"
            if not aggregate and long_rates is not None and int(input_tokens or 0) > GEMINI_LONG_CONTEXT_THRESHOLD:
                rates = long_rates
                band = "long_context"
            source = GOOGLE_PRICING_URL
            effective = "2026-12-16T00:00:00Z"
            if pricing_model in _HYDROGEN_HELIUM:
                source = GOOGLE_CLOUD_PRICING_URL
                effective = ("2026-12-18T00:00:00Z" if pricing_model == "gemini-helium"
                             else "2026-11-12T00:00:00Z")
                request_time = _timestamp_utc(timestamp)
                if request_time and request_time >= _CACHE_WRITE_START:
                    rates = TokenRates(rates.input, rates.cached_input, 1.875, rates.output)
                    effective = "2027-01-12T00:00:00Z"
            return _priced_quote(
                model=pricing_model, rates=rates, multiplier=1, timestamp=timestamp,
                input_tokens=input_tokens, cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens, output_tokens=output_tokens,
                rate_band=band, source_url=source,
                effective_at=effective,
                note=GEMINI_NOTES.get(pricing_model),
            )

        if not self._synced_overwrite_builtin:
            synced_quote = self._quote_synced(
                model, pricing_model, timestamp=timestamp,
                input_tokens=input_tokens, cached_input_tokens=cached_input_tokens,
                cache_write_input_tokens=cache_write_input_tokens,
                output_tokens=output_tokens, aggregate=aggregate,
            )
            if synced_quote is not None:
                return synced_quote

        return _unpriced_quote(
            pricing_model or str(model or "unknown"),
            UNPRICED_MODELS.get(pricing_model, "No official price is configured for this model."),
        )

    def quote_from_snapshot(
        self,
        snapshot: Mapping[str, object],
        *,
        model: object = None,
        timestamp: object = None,
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        cache_write_input_tokens: int = 0,
        output_tokens: int = 0,
        provider: object = None,
    ) -> Quote:
        """Recalculate usage at a frozen quote's rates and discount multiplier."""

        if not isinstance(snapshot, Mapping):
            raise ValueError("rate snapshot must be an object")
        pricing_model = canonical_model(model or snapshot.get("model") or "unknown")
        status = snapshot.get("status")
        note = snapshot.get("note") if isinstance(snapshot.get("note"), str) else None
        if status == "unpriced":
            return _unpriced_quote(pricing_model, note or "The frozen quote was unpriced.")
        if status == "free":
            rates = TokenRates(0.0, 0.0, 0.0, 0.0)
            multiplier = 1
        elif status == "priced":
            values = []
            for key in ("input", "cached_input", "cache_write", "output"):
                amount = _decimal(snapshot.get(key), f"rate snapshot {key}")
                if amount < 0:
                    raise ValueError(f"rate snapshot {key} must be non-negative")
                values.append(float(amount))
            rates = TokenRates(*values)
            multiplier = snapshot.get("multiplier", 1)
            multiplier_decimal = _decimal(multiplier, "rate snapshot multiplier")
            if multiplier_decimal < 0 or multiplier_decimal > 100:
                raise ValueError("rate snapshot multiplier must be between 0 and 100")
        else:
            raise ValueError("rate snapshot status must be priced, free, or unpriced")

        source = snapshot.get("source")
        if source is not None and not isinstance(source, str):
            raise ValueError("rate snapshot source must be a string or null")
        effective_at = snapshot.get("effective_at")
        if effective_at is not None:
            _, effective_at = _effective_datetime(effective_at)
        band = snapshot.get("rate_band")
        if band is not None and not isinstance(band, str):
            raise ValueError("rate snapshot rate_band must be a string or null")
        rule_id = snapshot.get("id")
        if rule_id is not None and not isinstance(rule_id, str):
            raise ValueError("rate snapshot id must be a string or null")
        return _priced_quote(
            model=pricing_model,
            rates=rates,
            multiplier=multiplier,
            timestamp=timestamp,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_input_tokens=cache_write_input_tokens,
            output_tokens=output_tokens,
            rate_band=band,
            source_url=source,
            rule_id=rule_id,
            effective_at=effective_at,
            note=note,
            snapshot_status=status,
        )

    def metadata(self) -> Dict[str, object]:
        models = list(_STATIC_METADATA_MODELS)
        if _dt.datetime.now(_dt.timezone.utc) >= _CACHE_WRITE_START:
            for i, row in enumerate(models):
                if row["model"] in _HYDROGEN_HELIUM:
                    models[i] = {**row, "short_context": {**row["short_context"], "cache_write": 1.875}}
        if self._synced_models:
            existing_index = {str(row["model"]): idx for idx, row in enumerate(models)}
            sync_source = str((self.synced_catalog or {}).get("source") or "online")
            for model_id, entry in sorted(self._synced_models.items()):
                synced_row: Dict[str, object] = {
                    "model": model_id,
                    "status": "priced",
                    "standard": {
                        "input": entry["input"],
                        "cached_input": entry["cached_input"],
                        "cache_write": entry["cache_write"],
                        "output": entry["output"],
                    },
                    "source": entry.get("source"),
                    "note": f"来自 {sync_source} 在线同步参考价（自定义规则优先）。",
                }
                if isinstance(entry.get("long_context"), Mapping):
                    lc = entry["long_context"]
                    synced_row["long_context"] = {
                        "input": lc["input"],
                        "cached_input": lc["cached_input"],
                        "cache_write": lc["cache_write"],
                        "output": lc["output"],
                    }
                idx = existing_index.get(model_id)
                if idx is None:
                    models.append(synced_row)
                elif self._synced_overwrite_builtin or models[idx].get("status") == "unpriced":
                    models[idx] = synced_row
        sources = list(_STATIC_METADATA_SOURCES)
        if self.synced_catalog and self.synced_catalog.get("source_url"):
            s_url = str(self.synced_catalog["source_url"])
            if s_url not in sources:
                sources.append(s_url)
        return {
            "currency": "USD",
            "unit": "per_million_tokens",
            "reference_date": PRICING_REFERENCE_DATE,
            "is_estimate": True,
            "sources": sources,
            "models": models,
            "rules": [dict(rule) for rule in self.rules],
            "synced_catalog": (
                {
                    "source": self.synced_catalog["source"],
                    "source_url": self.synced_catalog["source_url"],
                    "synced_at": self.synced_catalog["synced_at"],
                    "overwrite_builtin": self._synced_overwrite_builtin,
                    "model_count": len(self._synced_models),
                }
                if self.synced_catalog
                else None
            ),
            "notes": list(_STATIC_METADATA_NOTES),
        }


def _build_static_metadata_models() -> tuple[Dict[str, object], ...]:
    models: List[Dict[str, object]] = [
        {
            "model": model,
            "status": "priced",
            "short_context": {
                "input": short.input,
                "cached_input": short.cached_input,
                "cache_write": short.cache_write,
                "output": short.output,
            },
            "long_context": (
                {
                    "input": long.input,
                    "cached_input": long.cached_input,
                    "cache_write": long.cache_write,
                    "output": long.output,
                }
                if long
                else None
            ),
            "source": OPENAI_PRICING_URL,
            "note": FLAT_RATE_NOTES.get(model),
        }
        for model, (short, long) in OPENAI_RATES.items()
    ]
    models.extend(
        {
            "model": model,
            "status": "priced",
            "standard": {
                "input": rates.input,
                "cached_input": rates.cached_input,
                "cache_write": rates.cache_write,
                "output": rates.output,
            },
            "rate_band": "free",
            "source": None,
            "note": FREE_PRICING_NOTE,
        }
        for model, rates in FREE_RATES.items()
    )
    models.extend(
        {
            "model": model,
            "status": "priced",
            "off_peak": {
                "input": rates.input,
                "cached_input": rates.cached_input,
                "output": rates.output,
            },
            "peak": {
                "input": rates.input * 2,
                "cached_input": rates.cached_input * 2,
                "output": rates.output * 2,
            },
            "source": DEEPSEEK_PRICING_URL,
        }
        for model, rates in DEEPSEEK_RATES.items()
    )
    models.extend(
        {
            "model": model,
            "status": "priced",
            "standard": {
                "input": rates.input,
                "cached_input": rates.cached_input,
                "cache_write": rates.cache_write,
                "output": rates.output,
            },
            "source": QWEN_PRICING_URL,
        }
        for model, rates in QWEN_RATES.items()
    )
    models.extend(
        {
            "model": model,
            "status": "priced",
            "real_time": {
                "input": rates.input,
                "cached_input": rates.cached_input,
                "cache_write": rates.cache_write,
                "output": rates.output,
            },
            "source": XIAOMI_PRICING_URL,
        }
        for model, rates in XIAOMI_RATES.items()
    )
    models.extend(
        {
            "model": model,
            "status": "priced",
            "short_context": {
                "input": short.input,
                "cached_input": short.cached_input,
                "cache_write": short.cache_write,
                "output": short.output,
            },
            "long_context": (
                {
                    "input": long.input,
                    "cached_input": long.cached_input,
                    "cache_write": long.cache_write,
                    "output": long.output,
                }
                if long
                else None
            ),
            "source": GOOGLE_CLOUD_PRICING_URL if model in _HYDROGEN_HELIUM else GOOGLE_PRICING_URL,
            "note": GEMINI_NOTES.get(model),
        }
        for model, (short, long) in GEMINI_RATES.items()
    )
    models.extend(
        {
            "model": model,
            "status": "unpriced",
            "reason": reason,
        }
        for model, reason in UNPRICED_MODELS.items()
    )
    return tuple(models)


_STATIC_METADATA_SOURCES = (
    OPENAI_PRICING_URL,
    DEEPSEEK_PRICING_URL,
    QWEN_PRICING_URL,
    XIAOMI_PRICING_URL,
    GOOGLE_PRICING_URL,
    GOOGLE_CLOUD_PRICING_URL,
)
_STATIC_METADATA_MODELS = _build_static_metadata_models()
_STATIC_METADATA_NOTES = (
    "OpenAI input, cached input, and cache write tokens are treated as mutually exclusive input classes.",
    "OpenAI models with long-context rates switch when input tokens exceed 272000.",
    "DeepSeek peak hours are 01:00-04:00 and 06:00-10:00 UTC on weekdays; other times use off-peak rates.",
    "DeepSeek Chinese public-holiday exceptions are not inferred from rollout logs; weekday peak windows are applied literally.",
    "Qwen pricing uses Alibaba Cloud Model Studio international rates because rollout logs do not record a deployment region.",
    "Xiaomi MiMo cache-write input tokens are estimated at ordinary input rates because no separate cache-write rate is published in the pricing table.",
    "Gemini PAYG reference rates apply to Antigravity and Gemini models; thinking/reasoning tokens are billed at the output rate, and long-context models switch above 200000 input tokens.",
    "Built-in reference prices match by model name; configured provider/model rules override them.",
    "Estimates use current published reference rates applied to historical token usage and are not billing statements.",
)


DEFAULT_PRICING = PricingCatalog()
