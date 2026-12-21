"""Tests for Antigravity transcript ingestion, pricing, diagnostics, skills, and UI."""
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

import antigravity_source
from backend import DashboardDB, DashboardService, create_server
from pricing import PricingCatalog, canonical_model
from skills_core import SkillError, SkillLibrary
from skills_service import SkillsService


def _write_transcript(brain_dir: Path, conv_id: str, events: list[dict]) -> Path:
    log_path = brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(item, ensure_ascii=False) for item in events]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return log_path


class AntigravitySourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.brain = self.root / "ag" / "brain"
        self.codex_empty = self.root / "codex_empty"
        self.codex_empty.mkdir(parents=True)

    def test_resolve_root_precedence(self):
        explicit = self.root / "custom-brain"
        with patch.dict(os.environ, {"ANTIGRAVITY_HOME": str(self.root / "ag")}):
            self.assertEqual(antigravity_source.resolve_antigravity_root(explicit), explicit)
            self.assertEqual(antigravity_source.resolve_antigravity_root(), self.brain)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ANTIGRAVITY_HOME", None)
            expected = Path.home() / ".gemini" / "antigravity" / "brain"
            self.assertEqual(antigravity_source.resolve_antigravity_root(), expected)

    def test_parse_transcript_token_normalization_speed_and_subagent_link(self):
        parent_id = "11111111-1111-1111-1111-111111111111"
        child_id = "22222222-2222-2222-2222-222222222222"
        parent_log = _write_transcript(self.brain, parent_id, [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-16T10:00:00Z",
                "workspace": "F:\\gemini\\demo-project",
                "content": "hello",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-16T10:00:02Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 1000,
                "cache_read_tokens": 9000,
                "output_tokens": 500,
                "tool_calls": [{"name": "invoke_subagent", "args": {"Role": "Researcher"}}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2026-12-16T10:00:07Z",
                "content": f"Subagent started with conversationId: {child_id}",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-16T10:00:10Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 200,
                "cache_read_tokens": 800,
                "output_tokens": 100,
            },
        ])
        _write_transcript(self.brain, child_id, [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-16T10:00:03Z",
                "model": "gemini-4-hydrogen-medium",
                "input_tokens": 500,
                "cache_read_tokens": 500,
                "output_tokens": 250,
            }
        ])
        # Inject one malformed line to verify resilience and parse error count
        with parent_log.open("a", encoding="utf-8") as fh:
            fh.write("{not-valid-json\n")

        db = DashboardDB(self.root / "usage.sqlite3", roots=[self.codex_empty],
                         timezone_name="UTC", antigravity_root=self.brain)
        self.addCleanup(db.close)
        scan = db.scan()
        self.assertEqual(scan.antigravity_rows_read, 3)
        self.assertEqual(scan.antigravity_source_errors, 1)

        summary = db.dashboard(0, source_kind="antigravity")["summary"]
        # Step 1: 1000 + 9000 + 500 = 10500
        # Step 3: 200 + 800 + 100 = 1100
        # Child: 500 + 500 + 250 = 1250
        self.assertEqual(summary["request_count"], 3)
        self.assertEqual(summary["input_tokens"], 12000)
        self.assertEqual(summary["cached_input_tokens"], 10300)
        self.assertEqual(summary["fresh_input_tokens"], 1700)
        self.assertEqual(summary["output_tokens"], 850)
        self.assertEqual(summary["total_tokens"], 12850)
        self.assertAlmostEqual(summary["cache_hit_rate"], 10300 / 12000, places=6)

        reqs = db.requests(days=0, source_kind="antigravity")["data"]
        self.assertEqual(len(reqs), 3)
        step1 = next(r for r in reqs if r["output_tokens"] == 500)
        self.assertEqual(step1["workspace"], "demo-project")
        self.assertEqual(step1["request_timing_source"], "antigravity_tool_dispatch")
        self.assertAlmostEqual(step1["request_duration_estimate_ms"], 5000.0, places=3)
        self.assertAlmostEqual(step1["request_output_tokens_per_second_estimate"], 100.0, places=3)
        self.assertEqual(step1["fresh_input_tokens"], 1000)
        self.assertAlmostEqual(step1["cache_hit_rate"], 0.9, places=6)

        step3 = next(r for r in reqs if r["output_tokens"] == 100)
        self.assertIsNone(step3["request_output_tokens_per_second_estimate"])
        self.assertEqual(step3["request_speed_exclusion_reason"], "missing_end_timestamp")

        child_req = next(r for r in reqs if r["output_tokens"] == 250)
        self.assertEqual(child_req["agent_role"], "subagent")

        tasks = db.tasks(days=0, source_kind="antigravity")["data"]
        self.assertEqual(len(tasks), 1)
        self.assertTrue(tasks[0]["relationship_available"])
        self.assertEqual(len(tasks[0]["agents"]), 2)
        self.assertEqual({a["agent_role"] for a in tasks[0]["agents"]}, {"main", "subagent"})

        sessions = db.sessions(days=0, source_kind="antigravity")["data"]
        self.assertEqual(len(sessions), 2)

    def test_incremental_scan_and_history_retention(self):
        conv_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        tpath = _write_transcript(self.brain, conv_id, [{
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-16T12:00:00Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 1000,
            "cache_read_tokens": 0,
            "output_tokens": 100,
        }])
        db = DashboardDB(self.root / "usage.sqlite3", roots=[self.codex_empty],
                         timezone_name="UTC", antigravity_root=self.brain)
        self.addCleanup(db.close)
        first = db.scan()
        self.assertEqual(first.files_scanned, 1)
        self.assertEqual(first.antigravity_rows_read, 1)

        second = db.scan()
        self.assertEqual(second.files_unchanged, 1)
        self.assertEqual(second.files_scanned, 0)

        # Append a second step
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-16T12:01:00Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 2000,
                "cache_read_tokens": 0,
                "output_tokens": 200,
            }) + "\n")
        third = db.scan()
        self.assertEqual(third.files_scanned, 1)
        self.assertEqual(db.dashboard(0, source_kind="antigravity")["summary"]["request_count"], 2)

        # Remove source directory: retained history stays intact
        shutil.rmtree(self.brain)
        fourth = db.scan()
        self.assertEqual(fourth.antigravity_unavailable, 1)
        self.assertEqual(db.dashboard(0, source_kind="antigravity")["summary"]["request_count"], 2)

    def test_diagnostics_and_repricing(self):
        conv_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        _write_transcript(self.brain, conv_id, [{
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-16T12:00:00Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 1_000_000,
            "cache_read_tokens": 0,
            "output_tokens": 100_000,
        }])
        db = DashboardDB(self.root / "usage.sqlite3", roots=[self.codex_empty],
                         timezone_name="UTC", antigravity_root=self.brain)
        self.addCleanup(db.close)
        service = DashboardService(db)
        service.refresh()

        server = create_server(service, "127.0.0.1", 0, skills_data_dir=self.root / "state")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(Request(f"http://127.0.0.1:{server.server_port}/api/diagnostics"), timeout=4) as resp:
                diag = json.load(resp)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=4)

        sources = {s["kind"]: s for s in diag["sources"]}
        self.assertIn("antigravity", sources)
        self.assertEqual(sources["antigravity"]["status"], "loaded")
        self.assertEqual(sources["antigravity"]["available_records"], 1)

        # Neon: 1M * $3 + 0.1M * $15 = $4.50
        dash = db.dashboard(0, source_kind="antigravity")
        self.assertAlmostEqual(dash["summary"]["estimated_cost_usd"], 4.5, places=6)
        self.assertEqual(dash["request_metrics"]["scope"], "antigravity")

        # Override with custom rule
        db.set_pricing_rules([{
            "id": "ag-custom",
            "provider": "antigravity",
            "model": "gemini-4-neon",
            "effective_at": "2026-01-01T00:00:00Z",
            "input": 1.0,
            "cached_input": 0.1,
            "cache_write": 1.0,
            "output": 5.0,
            "multiplier": 0.5,
            "source": "custom-test",
            "note": "half price",
        }])
        preview = db.reprice_preview(days=0, source_kind="antigravity")
        self.assertEqual(preview["request_count"], 1)
        self.assertAlmostEqual(preview["cost_before_discount_usd"], 1.5, places=6)
        self.assertAlmostEqual(preview["cost_after_discount_usd"], 0.75, places=6)
        db.reprice_apply(preview["preview_token"])
        self.assertAlmostEqual(
            db.dashboard(0, source_kind="antigravity")["summary"]["estimated_cost_usd"], 0.75, places=6
        )


class AntigravityPricingTests(unittest.TestCase):
    def test_tiered_hydrogen_and_helium_share_base_rates(self):
        catalog = PricingCatalog()
        for raw, base in (
            ("gemini-4-hydrogen-tiered-high", "gemini-4-hydrogen"),
            ("antigravity/gemini-4-hydrogen-tiered", "gemini-4-hydrogen"),
            ("gemini-helium-high", "gemini-helium"),
            ("models/gemini-helium-medium", "gemini-helium"),
            ("google/gemini-helium-tiered-xhigh", "gemini-helium"),
        ):
            with self.subTest(model=raw):
                self.assertEqual(canonical_model(raw), base)
                q = catalog.quote(raw, timestamp="2026-12-19T00:00:00Z", provider="antigravity",
                                  input_tokens=2_000_000, cached_input_tokens=1_000_000, output_tokens=100_000)
                self.assertEqual(q.pricing_model, base)
                self.assertAlmostEqual(q.estimated_cost_usd, 2.325)
                self.assertAlmostEqual(q.cache_savings_after_discount_usd, 1.425)
        for model in ("unknown", "gemini-4-neon-tiered-high", "gemini-helium-other-high"):
            self.assertEqual(catalog.quote(model, timestamp="2026-12-19T00:00:00Z", input_tokens=1).status, "unpriced")

    def test_gemini_write_cutover_and_frozen_rates(self):
        catalog = PricingCatalog()
        usage = dict(input_tokens=1_000_000, cache_write_input_tokens=1_000_000)
        for model in ("gemini-helium-medium", "gemini-4-hydrogen-tiered-high"):
            before = catalog.quote(model, timestamp="2027-01-11T23:59:59Z", **usage)
            after = catalog.quote(model, timestamp="2027-01-12T08:00:00+08:00", **usage)
            self.assertEqual(before.estimated_cost_usd, 0)
            self.assertEqual(after.estimated_cost_usd, 1.875)
            frozen = catalog.quote_from_snapshot(before.rate_snapshot, timestamp="2027-01-13T00:00:00Z", **usage)
            self.assertEqual(frozen.estimated_cost_usd, 0)

    def test_existing_variant_rule_does_not_override_other_efforts(self):
        rule = dict(provider="antigravity", effective_at="2026-12-18T00:00:00Z",
                    cached_input=0, cache_write=0, output=1, multiplier=1)
        catalog = PricingCatalog([dict(rule, id="base", model="gemini-helium", input=2),
                                  dict(rule, id="exact", model="gemini-helium-high", input=3)])
        args = dict(timestamp="2026-12-19T00:00:00Z", provider="antigravity", input_tokens=1_000_000)
        self.assertEqual(catalog.quote("gemini-helium-high", **args).estimated_cost_usd, 3)
        self.assertEqual(catalog.quote("gemini-helium-medium", **args).estimated_cost_usd, 2)

    def test_gemini_aliases_and_reference_rates(self):
        self.assertEqual(canonical_model("models/gemini-4-neon-high"), "gemini-4-neon")
        self.assertEqual(canonical_model("antigravity/gemini-4-hydrogen-low"), "gemini-4-hydrogen")
        self.assertEqual(canonical_model("google/gemini-4-carbon-extra"), "gemini-4-carbon")

        pricing = PricingCatalog()
        # 100k total input = 20k uncached + 80k cached, 10k output
        # Neon: (20k*3 + 80k*0.15 + 10k*15) / 1M = (60000 + 12000 + 150000)/1M = 0.222
        q = pricing.quote(
            "gemini-4-neon-high",
            timestamp="2026-12-16T10:00:00Z",
            input_tokens=100_000,
            cached_input_tokens=80_000,
            output_tokens=10_000,
            provider="antigravity",
        )
        self.assertTrue(q.is_priced)
        self.assertEqual(q.pricing_model, "gemini-4-neon")
        self.assertAlmostEqual(q.estimated_cost_usd, 0.222, places=8)
        # Cache savings: 80k * (3.0 - 0.15) / 1M = 0.228
        self.assertAlmostEqual(q.cache_savings_after_discount_usd, 0.228, places=8)

        # Gemini 3.1 Pro > 200k switches to long_context
        q_long = pricing.quote(
            "gemini-3.1-pro",
            timestamp="2026-12-16T10:00:00Z",
            input_tokens=250_000,
            cached_input_tokens=0,
            output_tokens=10_000,
        )
        self.assertEqual(q_long.rate_band, "long_context")
        self.assertAlmostEqual(q_long.estimated_cost_usd, 1.18, places=8)


class AntigravitySkillsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.env = patch.dict(os.environ, {
            "CODEX_HOME": str(self.base / "codex"),
            "HERMES_HOME": str(self.base / "hermes"),
            "ANTIGRAVITY_SKILLS_HOME": str(self.base / "ag-skills"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.data = self.base / "state"

    def test_antigravity_skills_workspace_and_isolation(self):
        ag = SkillLibrary(self.data, "antigravity")
        codex = SkillLibrary(self.data, "codex")
        hermes = SkillLibrary(self.data, "hermes")
        self.assertEqual(Path(ag.state()["root"]), self.base / "ag-skills")

        # External skill discovery under ANTIGRAVITY_SKILLS_HOME
        ext = self.base / "ag-skills" / "demo-ext"
        ext.mkdir(parents=True)
        (ext / "SKILL.md").write_text("---\nname: demo-ext\ndescription: ag ext\n---\nbody\n", encoding="utf-8")
        skills = ag.state()["skills"]
        self.assertEqual([s["id"] for s in skills], ["external:demo-ext"])

        # Isolated from both codex and hermes roots
        self.assertEqual(ag.action("root", {"path": str(self.base / "codex" / "skills")})["code"], "unsafe_root")
        self.assertEqual(ag.action("root", {"path": str(self.base / "hermes" / "skills")})["code"], "unsafe_root")
        self.assertEqual(codex.action("root", {"path": str(self.base / "ag-skills")})["code"], "unsafe_root")
        self.assertEqual(hermes.action("root", {"path": str(self.base / "ag-skills")})["code"], "unsafe_root")

        # Service dispatch works for antigravity
        svc = SkillsService(self.data)
        res = svc.dispatch({"agent": "antigravity", "op": "state", "payload": {}})
        self.assertEqual(len(res["skills"]), 1)

        # Managed skill import + install
        src = self.base / "input" / "ag-managed"
        src.mkdir(parents=True)
        (src / "SKILL.md").write_text("---\nname: ag-managed\ndescription: managed\n---\nhello\n", encoding="utf-8")
        imported = ag.import_path(src)
        self.assertEqual(imported["id"], "ag-managed")
        self.assertTrue(ag.action("install", {"id": "ag-managed"})["ok"])
        self.assertTrue((self.base / "ag-skills" / "ag-managed" / "SKILL.md").is_file())


class AntigravityFrontendTests(unittest.TestCase):
    def test_project_workspace_inference_and_subagent_inheritance(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            ag_root = Path(tmp).resolve()
            brain = ag_root / "brain"
            codex_empty = ag_root / "codex_empty"
            codex_empty.mkdir()
            db_path = ag_root / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT)"
                )
                c_dated = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
                c_child = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
                c_plain = "cccccccc-cccc-cccc-cccc-cccccccccccc"
                c_glob = "dddddddd-dddd-dddd-dddd-dddddddddddd"
                ws_uri = json.dumps(["file:///f%3A/gemini"])
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    [
                        (c_dated, ws_uri, ""),
                        (c_child, ws_uri, c_dated),
                        (c_plain, ws_uri, ""),
                        (c_glob, ws_uri, ""),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            _write_transcript(brain, c_dated, [
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-16T10:00:00Z", "model": "gemini-4-neon-high",
                    "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20,
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": json.dumps(r"F:\gemini\other_proj\README.md")}},
                        {"name": "write_file", "args": {"Path": json.dumps(r"F:\gemini\2026-12-16\my-demo\app.py")}},
                    ],
                }
            ])
            _write_transcript(brain, c_child, [
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-16T10:01:00Z", "model": "gemini-4-hydrogen-medium",
                    "input_tokens": 50, "cache_read_tokens": 0, "output_tokens": 10,
                }
            ])
            _write_transcript(brain, c_plain, [
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-16T10:02:00Z", "model": "gemini-4-neon-high",
                    "input_tokens": 60, "cache_read_tokens": 0, "output_tokens": 15,
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": json.dumps(r"python F:\gemini\tju_opus_film\build.py")}},
                    ],
                }
            ])
            _write_transcript(brain, c_glob, [
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-16T10:03:00Z", "model": "gemini-4-neon-high",
                    "input_tokens": 40, "cache_read_tokens": 0, "output_tokens": 10,
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": json.dumps(r"dir F:\gemini\*GWHD*\file.txt")}},
                    ],
                }
            ])

            dash = DashboardDB(ag_root / "usage.sqlite3", roots=[codex_empty],
                               timezone_name="UTC", antigravity_root=brain)
            try:
                dash.scan()
                rows = dash.dashboard(0, source_kind="antigravity")["workspace_distribution"]
                by_name = {r["workspace"]: r["request_count"] for r in rows}
                self.assertEqual(by_name.get("2026-12-16/my-demo"), 2)  # parent + inherited child
                self.assertEqual(by_name.get("tju_opus_film"), 1)
                self.assertEqual(by_name.get("gemini"), 1)  # glob rejected -> fallback to root basename
                self.assertNotIn("*GWHD*", by_name)
            finally:
                dash.close()

    def test_frontend_supports_antigravity_filter_and_skills_agent(self):
        repo_root = Path(__file__).resolve().parents[1]
        index_html = (repo_root / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<option value="antigravity">Antigravity</option>', index_html)
        self.assertIn('id="sourceKindSwitcher"', index_html)
        for kind in ("all", "codex", "hermes", "antigravity"):
            self.assertIn(f'data-source-kind="{kind}"', index_html)
        skills_js = (repo_root / "web" / "skills.js").read_text(encoding="utf-8")
        self.assertIn("antigravity: 'Antigravity'", skills_js)

        node = shutil.which("node") or "node"
        script = r"""
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const root = process.cwd();
        const fixture = fs.readFileSync(path.join(root, 'tests/frontend_request_refresh_harness.js'), 'utf8');
        const setup = fixture.slice(fixture.indexOf('function environment() {'), fixture.indexOf('async function settle()'));
        const env = new Function('vm', 'cacheMetrics', 'require', 'path', 'root', setup + '\nreturn environment();')(
          vm, require(path.join(root, 'web/cache-metrics.js')), require, path, root
        );
        let app = fs.readFileSync(path.join(root, 'web/app.js'), 'utf8');
        app = app.replace('getData: () => state.data,', 'getData: () => state.data, __renderTest: payload => renderAll(normalize(payload)),');
        vm.runInContext(app, env.context);
        env.node('#sourceKindFilter').dispatch('change', { target: { value: 'antigravity' } });
        assert.equal(env.window.CodexDashboard.getState().sourceKind, 'antigravity');
        assert.ok(env.requests.some(r => /source_kind=antigravity/.test(r.url)));
        let analytics = fs.readFileSync(path.join(root, 'web/analytics.js'), 'utf8');
        analytics = analytics.replace("document.addEventListener('DOMContentLoaded', initialize, { once: true });",
          'window.__ag = { renderSourceDiagnostics, detailRows };');
        vm.runInContext(analytics, env.context);
        const diagHtml = env.window.__ag.renderSourceDiagnostics([
          { kind: 'antigravity', status: 'loaded', available_records: 4, scan_errors: 0, paths: [{ path: 'C:/ag/brain', status: 'readable', role: 'brain', files_seen: 1, records_seen: 4 }] }
        ]);
        assert.match(diagHtml, /Antigravity/);
        assert.match(diagHtml, /会话日志目录/);
        const rows = env.window.__ag.detailRows({ source_kind: 'antigravity', rate_snapshot: { note: 'Gemini 4 Neon' }, input_tokens: 10, output_tokens: 5, total_tokens: 15 });
        assert.equal(rows[0][0], '记录类型');
        assert.equal(rows[0][1], 'Antigravity 单次模型请求');
        """
        result = subprocess.run([node, "-e", script], cwd=repo_root, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
