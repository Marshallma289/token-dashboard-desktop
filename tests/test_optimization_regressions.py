"""Regression tests covering performance, storage compaction, and concurrency fixes."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import gc
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener
import zipfile

from backend import DashboardDB, DashboardService, ProviderCatalog, RolloutParser, create_server
from pricing import TokenRates, _priced_quote
from tests.test_review_regressions import FIXTURE_NOW, session, turn, usage, write_lines


class OptimizationRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.db_path = self.root / "usage.sqlite3"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _open_db(self, db_path: Path | None = None, hermes_db: Path | None = None) -> DashboardDB:
        return DashboardDB(
            db_path or self.db_path,
            roots=[self.sessions],
            timezone_name="UTC",
            clock=lambda: FIXTURE_NOW,
            hermes_db=hermes_db,
        )

    def _make_hermes_db(self, path: Path) -> Path:
        conn = sqlite3.connect(str(path))
        conn.execute("""CREATE TABLE sessions (
            id TEXT PRIMARY KEY, cwd TEXT, source TEXT, profile_name TEXT
        )""")
        conn.execute("""CREATE TABLE session_model_usage (
            session_id TEXT NOT NULL, model TEXT NOT NULL, billing_provider TEXT NOT NULL,
            billing_base_url TEXT, billing_mode TEXT, task TEXT NOT NULL DEFAULT '',
            input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens INTEGER NOT NULL DEFAULT 0, cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            reasoning_tokens INTEGER NOT NULL DEFAULT 0, api_call_count INTEGER NOT NULL DEFAULT 1,
            cost_status TEXT, cost_source TEXT, estimated_cost_usd REAL, actual_cost_usd REAL,
            first_seen REAL NOT NULL, last_seen REAL NOT NULL
        )""")
        ts = FIXTURE_NOW.timestamp()
        conn.execute("INSERT INTO sessions VALUES ('h-sess-1', ?, 'cli', 'default')", (r"C:\work\hermes",))
        conn.execute(
            """INSERT INTO session_model_usage VALUES (
                'h-sess-1','gpt-6.3-astra','openai',NULL,'api','',
                500,200,100,0,0,2,'estimated','catalog',NULL,NULL,?,?
            )""",
            (ts - 60, ts),
        )
        conn.commit()
        conn.close()
        return path

    def test_requests_detail_and_reprice_preserve_associations(self) -> None:
        parent_meta = session("parent-thread")
        child_meta = {
            "timestamp": "2026-10-16T12:00:00Z",
            "type": "session_meta",
            "payload": {
                "id": "child-thread",
                "cwd": r"C:\work\proj",
                "model_provider": "openai",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent-thread"}}},
            },
        }
        write_lines(self.sessions / "p.jsonl", [parent_meta, turn("gpt-6.3-astra"), usage("parent-thread", "r-p", 200)])
        write_lines(self.sessions / "c.jsonl", [child_meta, turn("gpt-6.3-astra"), usage("child-thread", "r-c", 300)])
        hermes_db = self._make_hermes_db(self.root / "hermes.db")

        db = self._open_db(hermes_db=hermes_db)
        try:
            db.scan()
            view_rows = {
                r["request_id"]: dict(r)
                for r in db._connection.execute("SELECT * FROM usage_records").fetchall()
            }
            self.assertEqual(len(view_rows), 3)

            listed = db.requests(days=0, page=1, page_size=50)["data"]
            self.assertEqual(len(listed), 3)
            for item in listed:
                rid = item["request_id"]
                vrow = view_rows[rid]
                detail = db.request_detail(rid)
                self.assertIsNotNone(detail)
                self.assertEqual(item["thread_key"], vrow["thread_key"])
                self.assertEqual(detail["thread_key"], vrow["thread_key"])
                self.assertEqual(item["parent_thread_key"], vrow["parent_thread_key"])
                self.assertEqual(detail["parent_thread_key"], vrow["parent_thread_key"])
                self.assertEqual(item["speed_group_key"], vrow["speed_group_key"])
                self.assertEqual(detail["speed_group_key"], vrow["speed_group_key"])
                if item["source_kind"] == "codex":
                    self.assertTrue(item["thread_key"])
                    self.assertTrue(item["task_id"])
                    self.assertTrue(item["speed_group_key"])
                    filtered = db.requests(days=0, thread_key=item["thread_key"])["data"]
                    self.assertEqual(len(filtered), 1)
                    self.assertEqual(filtered[0]["thread_key"], item["thread_key"])
                    self.assertEqual(filtered[0]["parent_thread_key"], item["parent_thread_key"])
                    self.assertEqual(filtered[0]["task_id"], item["task_id"])
                    self.assertEqual(filtered[0]["speed_group_key"], item["speed_group_key"])

            child_item = next(i for i in listed if i["parent_thread_key"])
            self.assertEqual(child_item["task_id"], child_item["parent_thread_key"])

            # Reprice must preserve all thread, parent, task, and speed_group associations.
            preview = db.reprice_preview(days=0)
            db.reprice_apply(preview["preview_token"])
            after_listed = db.requests(days=0, page=1, page_size=50)["data"]
            after_by_id = {i["request_id"]: i for i in after_listed}
            for item in listed:
                after = after_by_id[item["request_id"]]
                for field in ("thread_key", "parent_thread_key", "task_id", "speed_group_key", "cost_breakdown_before_discount"):
                    self.assertEqual(after[field], item[field], f"Mismatch on {field} after reprice")
            self.assertEqual(db.requests(days=0, thread_key=child_item["thread_key"])["total"], 1)
        finally:
            db.close()

        # Verify persistence across close & reopen.
        db2 = self._open_db(hermes_db=hermes_db)
        try:
            reopened = db2.requests(days=0, page=1, page_size=50)["data"]
            self.assertEqual(len(reopened), 3)
            codex_items = [i for i in reopened if i["source_kind"] == "codex"]
            self.assertTrue(all(i["thread_key"] and i["task_id"] and i["speed_group_key"] for i in codex_items))
        finally:
            db2.close()

    def test_reader_pool_bounded_no_deadlock_and_concurrent_maintenance(self) -> None:
        write_lines(self.sessions / "a.jsonl", [session("t1"), turn("gpt-6.3-astra"), usage("t1", "r1", 100)])
        db = self._open_db()
        try:
            db.scan()
            # 1. Bounded pool across 50 short-lived ThreadingHTTPServer requests.
            server = create_server(DashboardService(db), port=0, skills_data_dir=self.root / "skills")
            th = threading.Thread(target=lambda: [server.handle_request() for _ in range(50)], daemon=True)
            th.start()
            opener = build_opener(ProxyHandler({}))
            for _ in range(50):
                with opener.open(f"http://127.0.0.1:{server.server_port}/api/requests?days=0", timeout=5) as res:
                    self.assertEqual(json.load(res)["total"], 1)
            th.join(5)
            server.server_close()
            gc.collect()
            self.assertLessEqual(len(db._readers_all), db._max_idle_readers)
            self.assertLessEqual(len(db._readers_all), 2)

            # 2. Cross-thread generation change during reader open must NOT deadlock.
            db._close_readers()
            original_open = db._open_reader_connection
            bumped = {"done": False}
            closer_done = threading.Event()

            def open_with_bump(path: Path) -> sqlite3.Connection:
                conn = original_open(path)
                if not bumped["done"]:
                    bumped["done"] = True
                    closer = threading.Thread(
                        target=lambda: (db._close_readers(), closer_done.set()),
                        daemon=True,
                    )
                    closer.start()
                    time.sleep(0.05)  # Give closer thread time to enter _suspend_readers
                return conn

            done = threading.Event()
            err: list[BaseException] = []

            def worker() -> None:
                try:
                    with patch.object(db, "_open_reader_connection", side_effect=open_with_bump):
                        self.assertEqual(db.counts()["usage_records"], 1)
                except BaseException as exc:  # pragma: no cover - assertion target
                    err.append(exc)
                finally:
                    done.set()

            t = threading.Thread(target=worker, daemon=True)
            t.start()
            self.assertTrue(done.wait(3.0), "Reader checkout deadlocked on generation change")
            self.assertTrue(closer_done.wait(3.0), "Concurrent _close_readers deadlocked")
            self.assertEqual(err, [])

            # 3. Concurrent queries + cleanup + relocate must finish without errors.
            rid = db.requests(days=0)["data"][0]["request_id"]
            stop = threading.Event()
            query_errors: list[BaseException] = []

            def reader_loop() -> None:
                while not stop.is_set():
                    try:
                        db.requests(days=0)
                        db.request_detail(rid)
                        db.counts()
                    except BaseException as exc:  # pragma: no cover
                        query_errors.append(exc)
                        return

            readers = [threading.Thread(target=reader_loop, daemon=True) for _ in range(3)]
            for r in readers:
                r.start()
            try:
                db.cleanup_history(3650)
                reloc_dir = self.root / "relocated"
                reloc_dir.mkdir()
                db.relocate_database(reloc_dir)
                time.sleep(0.05)
            finally:
                stop.set()
                for r in readers:
                    r.join(5)
            self.assertEqual(query_errors, [])
            self.assertLessEqual(len(db._readers_all), db._max_idle_readers)
        finally:
            db.close()
        self.assertEqual(len(db._readers_all), 0)

    def test_write_rollback_clears_id_caches(self) -> None:
        write_lines(self.sessions / "a.jsonl", [session("t1"), turn("gpt-6.3-astra"), usage("t1", "r1", 100)])
        hermes_db = self._make_hermes_db(self.root / "hermes.db")
        db = self._open_db(hermes_db=hermes_db)
        try:
            # 1. Codex scan rollback then retry in same process.
            with patch.object(db, "_store_source", side_effect=RuntimeError("boom-codex")):
                with self.assertRaises(RuntimeError):
                    db.scan()
            db.scan()
            self.assertEqual(db.counts()["usage_records"], 2)

            # 2. Hermes sync rollback on fresh DB then retry.
            db2 = self._open_db(db_path=self.root / "h2.sqlite3", hermes_db=hermes_db)
            try:
                calls = {"n": 0}
                orig_store_source = db2._store_source

                def fail_on_second(*args, **kwargs):
                    calls["n"] += 1
                    if calls["n"] == 2:
                        raise RuntimeError("boom-hermes")
                    return orig_store_source(*args, **kwargs)

                with patch.object(db2, "_store_source", side_effect=fail_on_second):
                    with self.assertRaises(RuntimeError):
                        db2.scan()
                db2.scan()
                self.assertEqual(db2.counts()["usage_records"], 2)
            finally:
                db2.close()

            # 3. Reprice rollback then retry in same process.
            preview = db.reprice_preview(days=0)
            with patch.object(db, "_rebuild_logical_records", side_effect=RuntimeError("boom-reprice")):
                with self.assertRaises(RuntimeError):
                    db.reprice_apply(preview["preview_token"])
            res = db.reprice_apply(preview["preview_token"])
            self.assertGreaterEqual(res["updated_count"], 2)
        finally:
            db.close()

    def test_provider_catalog_atomic_reload_and_error_recovery(self) -> None:
        cfg = self.root / "providers.json"
        cfg.write_text(json.dumps({"aliases": {"provA": "AliasA"}}), encoding="utf-8")
        cat = ProviderCatalog(cfg)
        self.assertEqual(cat.label("provA"), "AliasA")

        # Update file and pause mid-read: concurrent reader must still see consistent old map.
        cfg.write_text(json.dumps({"aliases": {"provA": "AliasB", "provB": "Second"}}), encoding="utf-8")
        entered = threading.Event()
        release = threading.Event()
        orig_read_text = Path.read_text

        def slow_read(path_self: Path, *args, **kwargs):
            if path_self == cfg:
                entered.set()
                release.wait(3.0)
            return orig_read_text(path_self, *args, **kwargs)

        t = threading.Thread(target=lambda: patch.object(Path, "read_text", slow_read).__enter__() or None)
        with patch.object(Path, "read_text", slow_read):
            reloader = threading.Thread(target=cat.reload, daemon=True)
            reloader.start()
            self.assertTrue(entered.wait(2.0))
            self.assertEqual(cat.label("provA"), "AliasA")
            release.set()
            reloader.join(3.0)
        self.assertEqual(cat.label("provA"), "AliasB")
        self.assertEqual(cat.label("provB"), "Second")

        # Malformed JSON must not poison _stat_signature so a fixed rewrite reloads.
        cfg.write_text("{bad json", encoding="utf-8")
        cat.reload()
        self.assertEqual(cat.label("provA"), "AliasB")
        cfg.write_text(json.dumps({"aliases": {"provA": "AliasC"}}), encoding="utf-8")
        cat.reload()
        self.assertEqual(cat.label("provA"), "AliasC")

    def test_pre_compact_backup_sql_view_and_fingerprint_compat(self) -> None:
        # Build a DB with two files sharing one event, then downgrade schema to simulate 1.8.8.
        lines = [session("t-compat"), turn("gpt-6.3-astra"), usage("t-compat", "r-compat", 100)]
        f1 = self.sessions / "dup1.jsonl"
        f2 = self.sessions / "dup2.jsonl"
        write_lines(f1, lines)
        write_lines(f2, lines)
        db = self._open_db()
        db.scan()
        row = dict(db._connection.execute("SELECT * FROM usage_records").fetchone())
        snap = dict(db._connection.execute("SELECT * FROM history_snapshots").fetchone())
        self.assertEqual(len(snap["fingerprint"]), 32)
        db.close()

        # Reconstruct a 1.8.8-style table without thread_ref_id / speed_group_id and inline fields populated.
        legacy_db = self.root / "legacy_188.sqlite3"
        shutil_copy = sqlite3.connect(str(legacy_db))
        src = sqlite3.connect(str(self.db_path))
        src.backup(shutil_copy)
        src.close()
        shutil_copy.execute("PRAGMA foreign_keys=OFF")
        shutil_copy.execute("DROP VIEW IF EXISTS usage_records")
        shutil_copy.execute("DROP INDEX IF EXISTS idx_history_thread_ref")
        shutil_copy.execute("UPDATE history_snapshots SET thread_key=?, parent_thread_key=?, task_id=?, speed_group_key=?, cost_breakdown_before_discount=?",
                            (row["thread_key"], row["parent_thread_key"], row["task_id"], row["speed_group_key"], row["cost_breakdown_before_discount"]))
        shutil_copy.execute("ALTER TABLE history_snapshots DROP COLUMN thread_ref_id")
        shutil_copy.execute("ALTER TABLE history_snapshots DROP COLUMN speed_group_id")
        shutil_copy.execute("DROP TABLE history_threads")
        shutil_copy.execute("DROP TABLE history_speed_groups")
        shutil_copy.commit()
        shutil_copy.close()

        upgraded = self._open_db(db_path=legacy_db)
        try:
            bak = Path(str(legacy_db) + ".pre-compact.bak")
            self.assertTrue(bak.exists(), "Expected .pre-compact.bak before first compaction")
            bconn = sqlite3.connect(str(bak))
            try:
                self.assertEqual(bconn.execute("PRAGMA quick_check(1)").fetchone()[0], "ok")
                bcols = {r[1] for r in bconn.execute("PRAGMA table_info(history_snapshots)")}
                self.assertNotIn("thread_ref_id", bcols)
                b_tk = bconn.execute("SELECT thread_key FROM history_snapshots").fetchone()[0]
                self.assertEqual(b_tk, row["thread_key"])
            finally:
                bconn.close()

            # Upgraded usage_records view still exposes valid JSON breakdown and associations.
            u_row = dict(upgraded._connection.execute("SELECT * FROM usage_records").fetchone())
            self.assertEqual(u_row["thread_key"], row["thread_key"])
            self.assertEqual(u_row["speed_group_key"], row["speed_group_key"])
            bd = json.loads(u_row["cost_breakdown_before_discount"])
            self.assertGreater(bd["input"], 0)
            self.assertGreater(bd["output"], 0)

            # Touch only one of two files and rescan: fingerprint must match 1.8.8 -> still 1 snapshot!
            os.utime(f1, (time.time() + 5, time.time() + 5))
            upgraded.scan()
            snap_count = upgraded._connection.execute("SELECT COUNT(*) FROM history_snapshots").fetchone()[0]
            self.assertEqual(snap_count, 1)
        finally:
            upgraded.close()

    def test_source_identity_filter_safe_with_codex_and_empty_metadata(self) -> None:
        write_lines(self.sessions / "a.jsonl", [session("t1"), turn("gpt-6.3-astra"), usage("t1", "r1", 100)])
        hermes_db = self._make_hermes_db(self.root / "hermes.db")
        db = self._open_db(hermes_db=hermes_db)
        try:
            db.scan()
            # Force one legacy-style empty string to verify SQL NULLIF protection too.
            db._connection.execute("UPDATE history_snapshots SET hermes_metadata='' WHERE source_kind='codex'")
            db._connection.commit()
            self.assertEqual(db.requests(days=0, source_identity="a" * 64)["total"], 0)
            from hermes_source import resolve_hermes_paths
            valid_ident = hashlib.sha256(str(resolve_hermes_paths(hermes_db)[0]).encode("utf-8")).hexdigest()
            res = db.requests(days=0, source_identity=valid_ident)
            self.assertEqual(res["total"], 1)
            self.assertEqual(res["data"][0]["source_kind"], "hermes")
        finally:
            db.close()

    def test_pricing_integer_scaling_matches_decimal_exact(self) -> None:
        cases = [
            (TokenRates(1.123457, 0.0, 0.0, 0.0), 1, 10_000_000_003, 0, 0, 0),
            (TokenRates(2.5, 0.25, 3.125, 10.0), 1, 9_999_999_997, 3_333_333_331, 1_111_111_113, 7_777_777_779),
            (TokenRates(0.0, 0.0, 0.0, 0.0), 1, 0, 0, 0, 0),
            (TokenRates(1.1234567, 0.0, 0.0, 0.0), 1, 10_000_000_003, 0, 0, 0),
            (TokenRates(1.123457, 0.0, 0.0, 0.0), 0.75, 10_000_000_003, 0, 0, 0),
        ]
        for rates, mult, inp, cached, write, out in cases:
            q = _priced_quote(
                model="m", rates=rates, multiplier=mult, timestamp=None,
                input_tokens=inp, cached_input_tokens=cached,
                cache_write_input_tokens=write, output_tokens=out,
                rate_band=None, source_url=None,
            )
            c_cached = min(max(cached, 0), max(inp, 0))
            c_write = min(max(write, 0), max(inp, 0) - c_cached)
            c_in = max(inp, 0) - c_cached - c_write
            d_before = (
                Decimal(c_in) * Decimal(str(rates.input))
                + Decimal(c_cached) * Decimal(str(rates.cached_input))
                + Decimal(c_write) * Decimal(str(rates.cache_write))
                + Decimal(out) * Decimal(str(rates.output))
            ) / Decimal(1_000_000)
            d_after = d_before * Decimal(str(mult))
            self.assertEqual(q.cost_before_discount_usd, float(d_before))
            self.assertEqual(q.cost_after_discount_usd, float(d_after))

    def test_streaming_chunked_parser_and_zip_cleanup_backup(self) -> None:
        # Build a >512 KB rollout crossing multiple 256 KB chunks with extra events and valid usage.
        big = self.sessions / "big.jsonl"
        write_lines(big, [session("big-t"), turn("gpt-6.3-astra")])
        with big.open("ab") as handle:
            filler = b'{"type":"extra","text":"' + b"x" * 8160 + b'"}\n'
            for _ in range(80):
                handle.write(filler)
            handle.write((json.dumps(usage("big-t", "big-r1", 250)) + "\n").encode("utf-8"))
        db = self._open_db()
        try:
            db.scan()
            self.assertEqual(db.counts()["usage_records"], 1)
            with db._lock:
                bak = db._cleanup_backup_locked()
            self.assertEqual(bak.suffix, ".zip")
            with zipfile.ZipFile(bak) as zf:
                self.assertEqual(zf.namelist(), ["usage.sqlite3"])
                self.assertIsNone(zf.testzip())
                extracted = self.root / "restored.sqlite3"
                extracted.write_bytes(zf.read("usage.sqlite3"))
            conn = sqlite3.connect(str(extracted))
            try:
                self.assertEqual(conn.execute("PRAGMA quick_check(1)").fetchone()[0], "ok")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM history_requests").fetchone()[0], 1)
            finally:
                conn.close()
        finally:
            db.close()

    def _downgrade_to_188(self, src_path: Path, dst_path: Path) -> None:
        """Clone a DB and revert its schema to uncompacted 1.8.8 format."""
        dst = sqlite3.connect(str(dst_path))
        src = sqlite3.connect(str(src_path))
        src.backup(dst)
        src.close()
        dst.row_factory = sqlite3.Row
        rows = dst.execute("SELECT * FROM usage_records").fetchall()
        dst.execute("PRAGMA foreign_keys=OFF")
        dst.execute("DROP VIEW IF EXISTS usage_records")
        dst.execute("DROP INDEX IF EXISTS idx_history_thread_ref")
        for r in rows:
            dst.execute(
                """UPDATE history_snapshots
                   SET thread_key=?, parent_thread_key=?, task_id=?, speed_group_key=?,
                       cost_breakdown_before_discount=?
                   WHERE id=(SELECT snapshot_id FROM history_requests WHERE logical_key=?)""",
                (r["thread_key"], r["parent_thread_key"], r["task_id"], r["speed_group_key"],
                 r["cost_breakdown_before_discount"], r["record_key"]),
            )
        dst.execute("ALTER TABLE history_snapshots DROP COLUMN thread_ref_id")
        dst.execute("ALTER TABLE history_snapshots DROP COLUMN speed_group_id")
        dst.execute("DROP TABLE history_threads")
        dst.execute("DROP TABLE history_speed_groups")
        dst.commit()
        dst.close()

    def test_pre_compact_backup_preserves_corrupt_or_stale_and_aborts_on_failure(self) -> None:
        write_lines(self.sessions / "s1.jsonl", [session("t-bak1"), turn("gpt-6.3-astra"), usage("t-bak1", "r-bak1", 100)])
        seed = self._open_db()
        seed.scan()
        seed_req = seed.requests(days=0)["data"][0]
        seed.close()

        # Case A: Pre-existing corrupt .pre-compact.bak must be preserved and NOT reused.
        db_a = self.root / "case_a.sqlite3"
        self._downgrade_to_188(self.db_path, db_a)
        corrupt_bak = Path(str(db_a) + ".pre-compact.bak")
        corrupt_bak.write_bytes(b"broken")

        upgraded_a = self._open_db(db_path=db_a)
        try:
            self.assertEqual(corrupt_bak.read_bytes(), b"broken")
            self.assertIsNotNone(upgraded_a.database_migration)
            actual_bak = Path(upgraded_a.database_migration["backup"])
            self.assertNotEqual(actual_bak, corrupt_bak)
            self.assertTrue(actual_bak.exists())
            recorded_meta = upgraded_a._connection.execute(
                "SELECT value FROM history_meta WHERE key='pre_compact_backup'"
            ).fetchone()[0]
            self.assertEqual(recorded_meta, str(actual_bak))
            bconn = sqlite3.connect(str(actual_bak))
            try:
                self.assertEqual(bconn.execute("PRAGMA quick_check(1)").fetchone()[0], "ok")
                bcols = {r[1] for r in bconn.execute("PRAGMA table_info(history_snapshots)")}
                self.assertNotIn("thread_ref_id", bcols)
                brow = bconn.execute("SELECT thread_key, speed_group_key, cost_after_discount_usd FROM history_snapshots").fetchone()
                self.assertEqual(brow[0], seed_req["thread_key"])
                self.assertEqual(brow[1], seed_req["speed_group_key"])
                self.assertAlmostEqual(brow[2], seed_req["cost_after_discount_usd"], places=9)
            finally:
                bconn.close()
        finally:
            upgraded_a.close()

        # Case B: Readable-but-stale .pre-compact.bak (after restore + new request + re-upgrade).
        write_lines(self.sessions / "s2.jsonl", [session("t-bak2"), turn("gpt-6.3-astra"), usage("t-bak2", "r-bak2", 250)])
        seed2 = self._open_db(db_path=self.root / "seed2.sqlite3")
        seed2.scan()
        seed2.close()
        db_b = self.root / "case_b.sqlite3"
        self._downgrade_to_188(self.root / "seed2.sqlite3", db_b)
        stale_bak = Path(str(db_b) + ".pre-compact.bak")
        # Copy the older 1-request backup into the default .pre-compact.bak slot.
        stale_bak.write_bytes(actual_bak.read_bytes())

        upgraded_b = self._open_db(db_path=db_b)
        try:
            fresh_bak = Path(upgraded_b.database_migration["backup"])
            self.assertNotEqual(fresh_bak, stale_bak)
            # Stale backup still has 1 row; fresh backup has BOTH latest rows!
            sconn = sqlite3.connect(str(stale_bak))
            fconn = sqlite3.connect(str(fresh_bak))
            try:
                self.assertEqual(sconn.execute("SELECT COUNT(*) FROM history_requests").fetchone()[0], 1)
                self.assertEqual(fconn.execute("SELECT COUNT(*) FROM history_requests").fetchone()[0], 2)
                self.assertEqual(fconn.execute("PRAGMA quick_check(1)").fetchone()[0], "ok")
            finally:
                sconn.close()
                fconn.close()
        finally:
            upgraded_b.close()

        # Case C: Backup failure must abort upgrade without mutating the live 1.8.8 DB.
        db_c = self.root / "case_c.sqlite3"
        self._downgrade_to_188(self.db_path, db_c)
        orig_connect = sqlite3.connect

        def fail_on_tmp_backup(target_path, *args, **kwargs):
            if ".pre-compact" in str(target_path) and str(target_path).endswith(".tmp"):
                raise sqlite3.OperationalError("simulated disk full during backup")
            return orig_connect(target_path, *args, **kwargs)

        with patch("backend.sqlite3.connect", side_effect=fail_on_tmp_backup):
            with self.assertRaises(sqlite3.OperationalError):
                self._open_db(db_path=db_c)
        # Live DB must remain untouched (still uncompacted 1.8.8) and no leftover .tmp/.bak.
        cconn = sqlite3.connect(str(db_c))
        try:
            ccols = {r[1] for r in cconn.execute("PRAGMA table_info(history_snapshots)")}
            self.assertNotIn("thread_ref_id", ccols)
        finally:
            cconn.close()
        self.assertEqual(list(self.root.glob("case_c.sqlite3.pre-compact*")), [])

    def test_reader_pool_hard_total_cap_and_wait_queue(self) -> None:
        write_lines(self.sessions / "a.jsonl", [session("t1"), turn("gpt-6.3-astra"), usage("t1", "r1", 100)])
        db = self._open_db()
        try:
            db.scan()
            cap = db._max_readers
            self.assertEqual(cap, 8)
            acquired = [threading.Event() for _ in range(cap)]
            releases = [threading.Event() for _ in range(cap)]
            max_seen = {"active": 0, "total": 0}
            obs_lock = threading.Lock()

            def holder(idx: int) -> None:
                with db._reader() as r:
                    r.execute("SELECT 1").fetchone()
                    with obs_lock:
                        max_seen["active"] = max(max_seen["active"], db._active_readers)
                        max_seen["total"] = max(max_seen["total"], len(db._readers_all))
                    acquired[idx].set()
                    releases[idx].wait(5.0)

            holders = [threading.Thread(target=holder, args=(i,), daemon=True) for i in range(cap)]
            for t in holders:
                t.start()
            for ev in acquired:
                self.assertTrue(ev.wait(3.0))
            self.assertEqual(db._active_readers, cap)
            self.assertEqual(len(db._readers_all), cap)

            # 9th reader MUST wait until one of the 8 slots is released.
            ninth_acquired = threading.Event()
            ninth_done = threading.Event()

            def ninth_worker() -> None:
                with db._reader() as r:
                    ninth_acquired.set()
                    with obs_lock:
                        max_seen["active"] = max(max_seen["active"], db._active_readers)
                        max_seen["total"] = max(max_seen["total"], len(db._readers_all))
                    self.assertEqual(r.execute("SELECT COUNT(*) FROM history_requests").fetchone()[0], 1)
                ninth_done.set()

            t9 = threading.Thread(target=ninth_worker, daemon=True)
            t9.start()
            self.assertFalse(ninth_acquired.wait(0.15), "9th reader bypassed hard cap")
            self.assertEqual(len(db._readers_all), cap)

            # Release 1 slot -> 9th reader proceeds immediately.
            releases[0].set()
            self.assertTrue(ninth_done.wait(3.0), "9th reader did not wake after slot release")

            # Release remaining slots and confirm maintenance does not deadlock.
            for ev in releases[1:]:
                ev.set()
            for t in holders:
                t.join(3.0)
            t9.join(3.0)
            self.assertLessEqual(max_seen["active"], cap)
            self.assertLessEqual(max_seen["total"], cap)
            db._close_readers()
            self.assertEqual(len(db._readers_all), 0)
        finally:
            db.close()

    def test_close_permanently_blocks_readers_and_interleaved_queries(self) -> None:
        write_lines(self.sessions / "a.jsonl", [session("t1"), turn("gpt-6.3-astra"), usage("t1", "r1", 100)])
        db = self._open_db()
        db.scan()
        # Hold 1 reader, queue a close() concurrently, and verify clean drain + permanent rejection.
        in_reader = threading.Event()
        release_reader = threading.Event()
        holder_err: list[BaseException] = []

        def hold_one() -> None:
            try:
                with db._reader() as r:
                    r.execute("SELECT 1").fetchone()
                    in_reader.set()
                    release_reader.wait(5.0)
            except BaseException as exc:  # pragma: no cover
                holder_err.append(exc)

        th = threading.Thread(target=hold_one, daemon=True)
        th.start()
        self.assertTrue(in_reader.wait(3.0))

        closed_done = threading.Event()
        closer = threading.Thread(target=lambda: (db.close(), closed_done.set()), daemon=True)
        closer.start()
        time.sleep(0.05)  # closer is now draining and waiting for hold_one

        # An interleaved reader arriving while closing must be rejected cleanly.
        interleaved_err: list[BaseException] = []

        def late_reader() -> None:
            try:
                db.counts()
            except BaseException as exc:
                interleaved_err.append(exc)

        tl = threading.Thread(target=late_reader, daemon=True)
        tl.start()
        release_reader.set()
        th.join(3.0)
        self.assertTrue(closed_done.wait(3.0))
        tl.join(3.0)

        self.assertEqual(holder_err, [])
        self.assertEqual(len(interleaved_err), 1)
        self.assertIsInstance(interleaved_err[0], sqlite3.ProgrammingError)
        with self.assertRaises(sqlite3.ProgrammingError):
            db.counts()
        with self.assertRaises(sqlite3.ProgrammingError):
            db.requests(days=0)
        self.assertEqual(len(db._readers_all), 0)
        self.assertEqual(db._active_readers, 0)
        self.assertEqual(db._opening_readers, 0)
        # Idempotent second close must not raise.
        db.close()

    def test_hermes_fingerprint_exact_compat_across_upgrade_rescan_and_reprice(self) -> None:
        hermes_db = self._make_hermes_db(self.root / "hermes_fp.db")
        db = self._open_db(hermes_db=hermes_db)
        try:
            db.scan()
            row = db._connection.execute(
                "SELECT s.fingerprint, s.hermes_metadata FROM history_snapshots s WHERE s.source_kind='hermes'"
            ).fetchone()
            orig_fp = row[0]
            orig_meta = row[1]
            # Must use default JSON separators (", ", ": ") matching 1.8.8 verbatim.
            parsed = json.loads(orig_meta)
            self.assertEqual(orig_meta, json.dumps(parsed, ensure_ascii=False, sort_keys=True))
            self.assertEqual(len(orig_fp), 32)
            # Force rescan must keep identical Hermes metadata bytes and fingerprint.
            db.scan(force=True)
            row2 = db._connection.execute(
                "SELECT s.fingerprint, s.hermes_metadata FROM history_snapshots s WHERE s.source_kind='hermes'"
            ).fetchone()
            self.assertEqual(row2[1], orig_meta)
            self.assertEqual(row2[0], orig_fp)
            # Reprice with unchanged rules must also preserve exact fingerprint.
            preview = db.reprice_preview(days=0)
            db.reprice_apply(preview["preview_token"])
            row3 = db._connection.execute(
                "SELECT s.fingerprint, s.hermes_metadata FROM history_snapshots s WHERE s.source_kind='hermes'"
            ).fetchone()
            self.assertEqual(row3[1], orig_meta)
            self.assertEqual(row3[0], orig_fp)
        finally:
            db.close()

    def test_provider_catalog_delayed_reload_cannot_overwrite_newer(self) -> None:
        cfg = self.root / "providers_race.json"
        cat = ProviderCatalog(cfg)
        cfg.write_text('{"providers":{"test":"old"}}', encoding="utf-8")
        orig_read_text = Path.read_text
        ready = threading.Event()
        go = threading.Event()

        def delayed(path_self: Path, *args, **kwargs):
            data = orig_read_text(path_self, *args, **kwargs)
            if path_self == cfg and threading.current_thread() is not threading.main_thread():
                ready.set()
                go.wait(5.0)
            return data

        with patch.object(Path, "read_text", delayed):
            t = threading.Thread(target=cat.reload, daemon=True)
            t.start()
            self.assertTrue(ready.wait(3.0))
            cfg.write_text('{"providers":{"test":"newer"}}', encoding="utf-8")
            cat.reload()
            self.assertEqual(cat.label("test"), "newer")
            go.set()
            t.join(5.0)
            # Delayed reload that read "old" MUST NOT overwrite "newer".
            self.assertEqual(cat.label("test"), "newer")

    def test_close_closes_writer_even_when_maintenance_fails(self) -> None:
        write_lines(self.sessions / "a.jsonl", [session("t1"), turn("gpt-6.3-astra"), usage("t1", "r1", 100)])
        db = self._open_db()
        db.scan()
        with patch.object(db, "_maintain_storage", side_effect=sqlite3.OperationalError("simulated disk error")):
            with self.assertRaises(sqlite3.OperationalError):
                db.close()
        # Underlying writer connection must already be closed despite maintenance failure.
        with self.assertRaises(sqlite3.ProgrammingError):
            db._connection.execute("SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            db.counts()
        self.assertEqual(len(db._readers_all), 0)
        # Repeat close must be idempotent and leave writer closed.
        db.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            db._connection.execute("SELECT 1")

    def test_closing_reader_counts_toward_physical_cap_and_drain_wait(self) -> None:
        from contextlib import ExitStack

        write_lines(self.sessions / "a.jsonl", [session("t1"), turn("gpt-6.3-astra"), usage("t1", "r1", 100)])
        db = self._open_db()
        try:
            db.scan()
            db._close_readers()
            close_started = threading.Event()
            allow_close = threading.Event()
            connections: list[sqlite3.Connection] = []

            class DelayedClose(sqlite3.Connection):
                def close(self) -> None:
                    if connections and self is connections[0]:
                        close_started.set()
                        allow_close.wait(5.0)
                    super().close()

            def connect(path: Path) -> sqlite3.Connection:
                c = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False, factory=DelayedClose)
                c.row_factory = sqlite3.Row
                c.create_function("canonical_model", 1, lambda m: m)
                connections.append(c)
                return c

            def trigger_broken_reader() -> None:
                try:
                    with db._reader() as c:
                        c.execute("SELECT * FROM no_such_table")
                except sqlite3.Error:
                    pass

            with patch.object(db, "_open_reader_connection", side_effect=connect):
                # 1. Broken reader in delayed physical close must hold 1 of the 8 slots.
                broken_t = threading.Thread(target=trigger_broken_reader, daemon=True)
                broken_t.start()
                self.assertTrue(close_started.wait(3.0))
                self.assertEqual(db._closing_readers, 1)

                with ExitStack() as stack:
                    for _ in range(7):
                        stack.enter_context(db._reader())
                    live = 0
                    for c in connections:
                        try:
                            live += c.execute("SELECT 1").fetchone()[0]
                        except sqlite3.ProgrammingError:
                            pass
                    self.assertEqual(db._active_readers, 7)
                    self.assertEqual(live, 8)

                    eighth_acquired = threading.Event()
                    eighth_done = threading.Event()

                    def eighth() -> None:
                        with db._reader() as r:
                            eighth_acquired.set()
                            self.assertEqual(r.execute("SELECT 1").fetchone()[0], 1)
                        eighth_done.set()

                    t8 = threading.Thread(target=eighth, daemon=True)
                    t8.start()
                    self.assertFalse(eighth_acquired.wait(0.15), "8th active reader exceeded physical cap of 8")

                    allow_close.set()
                    broken_t.join(3.0)
                    self.assertTrue(eighth_done.wait(3.0), "8th reader did not wake after physical close")
                    t8.join(3.0)

                self.assertEqual(db._closing_readers, 0)
                self.assertLessEqual(len(db._readers_all), 8)

                # 2. Maintenance (_suspend_readers / relocate_database) must wait for physical close.
                db._close_readers()
                connections.clear()
                close_started.clear()
                allow_close.clear()
                broken_t2 = threading.Thread(target=trigger_broken_reader, daemon=True)
                broken_t2.start()
                self.assertTrue(close_started.wait(3.0))

                reloc_dir = self.root / "reloc_drain"
                reloc_dir.mkdir()
                reloc_done = threading.Event()
                reloc_err: list[BaseException] = []

                def do_reloc() -> None:
                    try:
                        db.relocate_database(reloc_dir)
                    except BaseException as exc:  # pragma: no cover
                        reloc_err.append(exc)
                    finally:
                        reloc_done.set()

                rt = threading.Thread(target=do_reloc, daemon=True)
                rt.start()
                self.assertFalse(reloc_done.wait(0.15), "relocate_database returned while reader was still closing")
                allow_close.set()
                broken_t2.join(3.0)
                self.assertTrue(reloc_done.wait(3.0), "relocate_database did not complete after physical close")
                self.assertEqual(reloc_err, [])
                self.assertEqual(db._closing_readers, 0)
        finally:
            db.close()
        self.assertEqual(len(db._readers_all), 0)
        self.assertEqual(db._closing_readers, 0)


if __name__ == "__main__":
    unittest.main()
