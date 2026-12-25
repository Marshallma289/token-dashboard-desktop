"""Tests for online model pricing sync (models.dev & modelinfo.dev) and custom rule priority."""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from backend import DashboardDB, DashboardService, create_server
from pricing import PricingCatalog
import pricing_sync


SAMPLE_MODELS_DEV = {
    "openrouter": {
        "id": "openrouter",
        "models": {
            "anthropic/claude-opus-5-6": {
                "id": "anthropic/claude-opus-5-6",
                "name": "Claude Opus 5.6 (OpenRouter)",
                "cost": {"input": 9.9, "output": 49.9, "cache_read": 0.9, "cache_write": 11.0},
            },
        },
    },
    "anthropic": {
        "id": "anthropic",
        "models": {
            "claude-opus-5-6": {
                "id": "claude-opus-5-6",
                "name": "Claude Opus 5.6",
                "cost": {
                    "input": 4.0,
                    "output": 20.0,
                    "cache_read": 0.2,
                    "cache_write": 5.0,
                    "context_over_200k": {
                        "input": 8.0,
                        "output": 30.0,
                        "cache_read": 0.4,
                        "cache_write": 10.0,
                    },
                },
            },
            "claude-sonnet-5-6": {
                "id": "claude-sonnet-5-6",
                "name": "Claude Sonnet 5.6",
                "cost": {"input": 2.0, "output": 10.0},  # missing cache_read/write -> fallback to input
            },
        },
    },
    "openai": {
        "id": "openai",
        "models": {
            "gpt-6-luna": {
                "id": "gpt-6-luna",
                "name": "GPT-6 Luna Updated",
                "cost": {"input": 0.12, "output": 0.6, "cache_read": 0.012, "cache_write": 0.15},
            },
        },
    },
}

SAMPLE_MODELINFO_DEV = {
    "object": "list",
    "data": [
        {
            "id": "kimi-k3.1-pro",
            "name": "Kimi K3.1 Pro",
            "owned_by": "moonshotai",
            "aliases": ["kimi-k3-1-pro"],
            "prices": [
                {"currency": "CNY", "unit": "1M_tokens", "input": 10, "output": 30},
                {"currency": "USD", "unit": "1M_tokens", "input": 1.5, "output": 6.0, "cache_read": 0.15, "cache_write": None},
            ],
        },
        {
            "id": "cny-only-model",
            "name": "CNY Only",
            "owned_by": "local",
            "prices": [{"currency": "CNY", "unit": "1M_tokens", "input": 1, "output": 2}],
        },
    ],
}


class PricingSyncParserTests(unittest.TestCase):
    def test_parse_models_dev_prefers_official_provider_and_extracts_long_context(self):
        parsed = pricing_sync.parse_models_dev(SAMPLE_MODELS_DEV)
        self.assertIn("claude-opus-5-6", parsed)
        opus = parsed["claude-opus-5-6"]
        self.assertEqual(opus["provider"], "anthropic")
        self.assertAlmostEqual(opus["input"], 4.0)
        self.assertAlmostEqual(opus["cached_input"], 0.2)
        self.assertAlmostEqual(opus["cache_write"], 5.0)
        self.assertAlmostEqual(opus["output"], 20.0)
        self.assertIsNotNone(opus["long_context"])
        self.assertEqual(opus["long_context"]["threshold"], 200_000)
        self.assertAlmostEqual(opus["long_context"]["input"], 8.0)

        sonnet = parsed["claude-sonnet-5-6"]
        self.assertAlmostEqual(sonnet["cached_input"], 2.0)
        self.assertAlmostEqual(sonnet["cache_write"], 2.0)

    def test_parse_modelinfo_dev_selects_usd_and_aliases(self):
        parsed = pricing_sync.parse_modelinfo_dev(SAMPLE_MODELINFO_DEV)
        self.assertIn("kimi-k3.1-pro", parsed)
        self.assertIn("kimi-k3-1-pro", parsed)
        self.assertNotIn("cny-only-model", parsed)
        kimi = parsed["kimi-k3.1-pro"]
        self.assertEqual(kimi["provider"], "moonshotai")
        self.assertAlmostEqual(kimi["input"], 1.5)
        self.assertAlmostEqual(kimi["cached_input"], 0.15)
        self.assertAlmostEqual(kimi["cache_write"], 1.5)
        self.assertAlmostEqual(kimi["output"], 6.0)

    def test_fetch_url_json_enforces_allowed_hosts_gzip_and_size_limit(self):
        with self.assertRaises(ValueError):
            pricing_sync.fetch_url_json("http://models.dev/api.json")
        with self.assertRaises(ValueError):
            pricing_sync.fetch_url_json("https://evil.example.com/api.json")

        payload = gzip.compress(json.dumps({"ok": True}).encode("utf-8"))

        class FakeResp(io.BytesIO):
            status = 200
            headers = {"Content-Encoding": "gzip"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch.object(pricing_sync, "urlopen", return_value=FakeResp(payload)):
            self.assertEqual(pricing_sync.fetch_url_json("https://models.dev/api.json"), {"ok": True})

        with patch.object(pricing_sync, "urlopen", return_value=FakeResp(payload)):
            with self.assertRaises(ValueError):
                pricing_sync.fetch_url_json("https://models.dev/api.json", max_bytes=4)


class PricingSyncWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()

    def _write_codex_rollout(self, model: str, input_tokens: int = 100_000, output_tokens: int = 10_000):
        events = [
            {"timestamp": "2026-12-20T10:00:00Z", "type": "session_meta",
             "payload": {"id": f"th-{model}", "cwd": "demo", "model_provider": "openai"}},
            {"timestamp": "2026-12-20T10:00:01Z", "type": "turn_context",
             "payload": {"turn_id": f"turn-{model}", "model": model}},
            {"timestamp": "2026-12-20T10:00:02Z", "type": "token_usage_record",
             "payload": {
                 "thread_id": f"th-{model}", "turn_id": f"turn-{model}", "response_id": f"resp-{model}",
                 "usage": {"input_tokens": input_tokens, "cached_input_tokens": 0,
                           "output_tokens": output_tokens, "total_tokens": input_tokens + output_tokens},
             }},
        ]
        log = self.sessions / f"{model.replace('/', '_')}.jsonl"
        log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    def test_sync_preview_apply_backfill_custom_priority_and_clear(self):
        self._write_codex_rollout("claude-opus-5-6", input_tokens=1_000_000, output_tokens=100_000)
        self._write_codex_rollout("gpt-6-luna", input_tokens=1_000_000, output_tokens=100_000)
        db = DashboardDB(self.root / "usage.sqlite3", roots=[self.sessions], timezone_name="UTC")
        self.addCleanup(db.close)
        db.scan()

        # Before sync: claude-opus-5-6 is unpriced; gpt-6-luna uses built-in ($0.10 + $0.05 = $0.15).
        before_opus = db.dashboard(0, model="claude-opus-5-6")["summary"]
        self.assertEqual(before_opus["estimated_cost_usd"], 0.0)
        self.assertEqual(before_opus["unpriced_request_count"], 1)

        # Add a custom rule for claude-sonnet-5-6 to prove custom rules ALWAYS override synced rates.
        db.set_pricing_rules([{
            "id": "custom-sonnet",
            "provider": "*",
            "model": "claude-sonnet-5-6",
            "effective_at": "2026-01-01T00:00:00Z",
            "input": 99.0,
            "cached_input": 9.9,
            "cache_write": 99.0,
            "output": 199.0,
            "multiplier": 1.0,
            "source": "My Contract",
            "note": "keep custom priority",
        }])

        # Preview sync (overwrite_builtin=False): preserves built-in gpt-6-luna, detects unpriced claude-opus-5-6.
        preview = db.pricing_sync_preview(
            "models.dev",
            overwrite_builtin=False,
            fetcher=lambda _url: SAMPLE_MODELS_DEV,
        )
        self.assertEqual(preview["source"], "models.dev")
        self.assertEqual(preview["summary"]["matched_unpriced"], 1)
        self.assertEqual(preview["summary"]["builtin_skipped"], 1)
        self.assertEqual(preview["summary"]["overridden_by_custom"], 1)
        self.assertEqual(preview["matched_unpriced_models"][0]["model"], "claude-opus-5-6")

        applied = db.pricing_sync_apply(preview["preview_token"])
        self.assertEqual(applied["sync"]["active"]["source"], "models.dev")
        self.assertEqual(applied["sync"]["active"]["model_count"], 2)  # opus + sonnet (gpt-6-luna kept builtin)

        # Verify custom rule still beats synced catalog!
        q_sonnet = db.pricing.quote(
            "claude-sonnet-5-6", timestamp="2026-12-20T10:00:00Z",
            input_tokens=1_000_000, output_tokens=0,
        )
        self.assertEqual(q_sonnet.rate_band, "custom")
        self.assertAlmostEqual(q_sonnet.estimated_cost_usd, 99.0)

        # Verify built-in gpt-6-luna was NOT overwritten when overwrite_builtin=False (standard tier <=272k = $0.10/1M).
        q_luna = db.pricing.quote(
            "gpt-6-luna", timestamp="2026-12-20T10:00:00Z",
            input_tokens=100_000, output_tokens=0,
        )
        self.assertAlmostEqual(q_luna.estimated_cost_usd, 0.01)

        # Verify synced claude-opus-5-6 supports standard AND long-context (>200k) pricing.
        q_opus_std = db.pricing.quote(
            "claude-opus-5-6", timestamp="2026-12-20T10:00:00Z",
            input_tokens=100_000, output_tokens=10_000,
        )
        self.assertAlmostEqual(q_opus_std.estimated_cost_usd, 0.6)
        q_opus_long = db.pricing.quote(
            "claude-opus-5-6", timestamp="2026-12-20T10:00:00Z",
            input_tokens=1_000_000, output_tokens=100_000,
        )
        self.assertEqual(q_opus_long.rate_band, "long_context")
        self.assertAlmostEqual(q_opus_long.estimated_cost_usd, 11.0)

        # Historical unpriced request stays frozen until explicit backfill ("仅补算未计价").
        self.assertEqual(db.dashboard(0, model="claude-opus-5-6")["summary"]["unpriced_request_count"], 1)
        rp = db.reprice_preview(days=0, only_unpriced=True)
        self.assertEqual(rp["request_count"], 1)
        self.assertAlmostEqual(rp["cost_after_discount_usd"], 11.0)
        db.reprice_apply(rp["preview_token"])
        after_opus = db.dashboard(0, model="claude-opus-5-6")["summary"]
        self.assertEqual(after_opus["unpriced_request_count"], 0)
        self.assertAlmostEqual(after_opus["estimated_cost_usd"], 11.0)

        # Persisted across DB reopen!
        db.close()
        db2 = DashboardDB(self.root / "usage.sqlite3", roots=[self.sessions], timezone_name="UTC")
        self.addCleanup(db2.close)
        self.assertEqual(db2.pricing_settings()["sync"]["active"]["source"], "models.dev")
        self.assertTrue(db2.pricing.quote("claude-opus-5-6", timestamp="2026-12-20T10:00:00Z", input_tokens=1000).is_priced)

        # Overwrite built-in option updates gpt-6-luna ($0.12/1M -> $0.012 per 100k), still keeps custom claude-sonnet-5-6.
        p2 = db2.pricing_sync_preview("models.dev", overwrite_builtin=True, fetcher=lambda _url: SAMPLE_MODELS_DEV)
        db2.pricing_sync_apply(p2["preview_token"])
        self.assertAlmostEqual(
            db2.pricing.quote("gpt-6-luna", timestamp="2026-12-20T10:00:00Z", input_tokens=100_000).estimated_cost_usd,
            0.012,
        )
        self.assertAlmostEqual(
            db2.pricing.quote("claude-sonnet-5-6", timestamp="2026-12-20T10:00:00Z", input_tokens=1_000_000).estimated_cost_usd,
            99.0,
        )

        # Clear synced catalog restores built-in gpt-6-luna ($0.10/1M -> $0.01 per 100k) while keeping custom rule ($99).
        cleared = db2.pricing_sync_clear()
        self.assertIsNone(cleared["sync"]["active"])
        self.assertAlmostEqual(
            db2.pricing.quote("gpt-6-luna", timestamp="2026-12-20T10:00:00Z", input_tokens=100_000).estimated_cost_usd,
            0.01,
        )
        self.assertAlmostEqual(
            db2.pricing.quote("claude-sonnet-5-6", timestamp="2026-12-20T10:00:00Z", input_tokens=1_000_000).estimated_cost_usd,
            99.0,
        )

    def test_http_pricing_sync_endpoints(self):
        db = DashboardDB(self.root / "usage.sqlite3", roots=[self.sessions], timezone_name="UTC")
        self.addCleanup(db.close)
        service = DashboardService(db)
        server = create_server(service, "127.0.0.1", 0, skills_data_dir=self.root / "state")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        def post(path, body):
            req = Request(
                base + path,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Dashboard-Request": "1", "Origin": base},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                return json.load(resp)

        try:
            with patch("pricing_sync.fetch_url_json", return_value=SAMPLE_MODELINFO_DEV):
                prev = post("/api/pricing/sync/preview", {"source": "modelinfo.dev", "overwrite_builtin": False})
                self.assertEqual(prev["source"], "modelinfo.dev")
                self.assertIn("preview_token", prev)
                applied = post("/api/pricing/sync/apply", {"preview_token": prev["preview_token"]})
                self.assertEqual(applied["sync"]["active"]["source"], "modelinfo.dev")
                cleared = post("/api/pricing/sync/clear", {})
                self.assertIsNone(cleared["sync"]["active"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=4)

    @unittest.skipUnless(shutil.which("node"), "Node is needed for frontend behavior")
    def test_frontend_pricing_sync_flow(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            ["node", str(root / "tests" / "frontend_pricing_sync_harness.js")],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
