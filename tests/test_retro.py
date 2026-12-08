import http.client
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Thread
from unittest.mock import patch

from app import retro
from app.errors import BusinessError, Conflict, Forbidden
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER

ROOT = Path(__file__).resolve().parents[1]

VIEW_TOKEN = "retro-viewer-token-local-0001"
EDIT_TOKEN = "retro-editor-token-local-0002"
PUBLISH_TOKEN = "retro-publisher-token-local-0003"


def exposure(identifier, shift, category, on_time):
    return {"id": identifier, "shift": shift, "category": category, "on_time": on_time}


class RetroScenarioTests(CatalogCase):
    def seed_canonical(self, composition="balanced", volume=60000):
        return self.catalog.retro_seed(PUBLISHER, composition, volume)

    def current_version(self):
        return self.catalog.retro_current(VIEWER)["version"]

    # -- 复盘主线：45% -> 85% 是构成效应，品类到点率从未改变 ----------

    def test_canonical_dataset_reproduces_the_paradox_exactly(self):
        seeded = self.seed_canonical()
        self.assertTrue(seeded["created"])
        self.assertEqual(seeded["record_count"], 60_000)

        version = self.current_version()
        self.assertEqual(version["version"], 1)
        self.assertEqual(version["record_count"], 60_000)
        shifts = version["summary"]["shifts"]
        self.assertEqual(shifts["old"]["exposures"], 30_000)
        self.assertEqual(shifts["new"]["exposures"], 30_000)
        self.assertEqual(shifts["old"]["on_time"], 13_500)
        self.assertEqual(shifts["new"]["on_time"], 25_500)
        self.assertEqual(shifts["old"]["raw_rate"], 0.45)
        self.assertEqual(shifts["new"]["raw_rate"], 0.85)

        old_cats, new_cats = shifts["old"]["categories"], shifts["new"]["categories"]
        self.assertEqual(old_cats["pastry"],
                         {"exposures": 27_000, "on_time": 10_800, "rate": 0.4,
                          "label": "酥点"})
        self.assertEqual(old_cats["bread"],
                         {"exposures": 3_000, "on_time": 2_700, "rate": 0.9,
                          "label": "面包"})
        self.assertEqual(new_cats["pastry"]["exposures"], 3_000)
        self.assertEqual(new_cats["pastry"]["rate"], 0.4)
        self.assertEqual(new_cats["bread"]["exposures"], 27_000)
        self.assertEqual(new_cats["bread"]["rate"], 0.9)

        paradox = version["summary"]["paradox"]
        self.assertTrue(paradox["category_rates_unchanged"])
        self.assertEqual(paradox["category_rate_delta"], {"pastry": 0.0, "bread": 0.0})
        self.assertAlmostEqual(paradox["raw_gap_new_minus_old"], 0.40, places=6)
        self.assertAlmostEqual(paradox["mix_effect"], 0.40, places=6)
        self.assertAlmostEqual(paradox["within_category_rate_effect"], 0.0, places=6)

    # -- 同一套品类构成：标出所选构成，两版标准化率与差额，酥点留货量 ---

    def test_common_composition_equalizes_two_shifts_and_marks_selection(self):
        self.seed_canonical()
        chosen = self.catalog.retro_select(
            EDITOR, {"composition": "balanced", "volume": 60_000}, "select-balanced")
        self.assertTrue(chosen["marked"])
        self.assertFalse(chosen["replayed"])

        report = chosen["report"]
        self.assertEqual(report["composition"]["selection_id"], chosen["selection_id"])
        self.assertTrue(report["composition"]["marked"])
        self.assertEqual(report["versions"]["old"]["raw_rate"], 0.45)
        self.assertEqual(report["versions"]["new"]["raw_rate"], 0.85)
        self.assertEqual(report["versions"]["old"]["standardized_rate"], 0.65)
        self.assertEqual(report["versions"]["new"]["standardized_rate"], 0.65)
        self.assertEqual(report["difference"]["new_minus_old"], 0.0)
        self.assertEqual(report["difference"]["absolute"], 0.0)

        retention = report["retention"]
        self.assertEqual(retention["category"], "pastry")
        self.assertEqual(retention["category_label"], "酥点")
        self.assertEqual(retention["composition_weight"], 0.5)
        self.assertEqual(retention["expected_exposures"], 30_000)
        self.assertEqual(retention["category_on_time_rate"], 0.4)
        self.assertEqual(retention["retention_units"], 30_000)

        # 标出的构成成为当前选择，空分析请求沿用它
        current = self.catalog.retro_current(VIEWER)
        self.assertEqual(current["selection"]["selection_id"], chosen["selection_id"])
        following = self.catalog.retro_analyze(VIEWER, {})
        self.assertTrue(following["composition"]["marked"])
        self.assertEqual(following["composition"]["selection_id"], chosen["selection_id"])
        self.assertEqual(following["retention"]["retention_units"], 30_000)

    def test_preset_and_chinese_weight_compositions(self):
        self.seed_canonical()
        old_mix = self.catalog.retro_analyze(VIEWER, {"composition": "old_mix"})
        self.assertEqual(old_mix["versions"]["old"]["standardized_rate"], 0.45)
        self.assertEqual(old_mix["versions"]["new"]["standardized_rate"], 0.45)
        self.assertEqual(old_mix["difference"]["new_minus_old"], 0.0)
        self.assertEqual(old_mix["retention"]["retention_units"], 54_000)

        new_mix = self.catalog.retro_analyze(VIEWER, {"composition": "new_mix"})
        self.assertEqual(new_mix["versions"]["old"]["standardized_rate"], 0.85)
        self.assertEqual(new_mix["versions"]["new"]["standardized_rate"], 0.85)
        self.assertEqual(new_mix["retention"]["retention_units"], 6_000)

        custom = self.catalog.retro_analyze(
            VIEWER, {"composition": {"酥点": 0.8, "面包": 0.2}, "volume": 10_000})
        self.assertEqual(custom["composition"]["weights"], {"pastry": 0.8, "bread": 0.2})
        self.assertEqual(custom["versions"]["old"]["standardized_rate"], 0.5)
        self.assertEqual(custom["versions"]["new"]["standardized_rate"], 0.5)
        self.assertEqual(custom["retention"]["retention_units"], 8_000)

        with self.assertRaises(BusinessError):
            self.catalog.retro_analyze(VIEWER, {"composition": {"pastry": 0.7}})
        with self.assertRaises(BusinessError):
            self.catalog.retro_analyze(VIEWER, {"composition": "no-such-mix"})
        with self.assertRaises(BusinessError):
            self.catalog.retro_analyze(VIEWER, {"composition": {"pastry": 1.2, "bread": -0.2}})

    # -- 旧曝光按当时品类固化在版本快照里，后续补录不改旧版 --------------

    def test_old_version_keeps_original_categories_and_counts(self):
        seeded = self.seed_canonical()
        v1 = seeded["version"]["version"]

        self.catalog.retro_backfill(EDITOR, {"batch_id": "LATER", "records": [
            exposure("L1", "old", "pastry", 1), exposure("L2", "new", "bread", 0)]},
            "later-bf")
        self.catalog.retro_publish(PUBLISHER, {"expected_version": v1}, "later-pub")

        old_report = self.catalog.retro_analyze(VIEWER, {"version": v1,
                                                          "composition": "balanced"})
        self.assertEqual(old_report["version"], v1)
        self.assertEqual(old_report["retention"]["volume"], 60_000)
        self.assertEqual(old_report["versions"]["old"]["exposures"], 30_000)
        self.assertEqual(old_report["versions"]["new"]["exposures"], 30_000)
        self.assertEqual(old_report["versions"]["old"]["category_rates"]["pastry"]
                         ["exposures"], 27_000)

        new_report = self.catalog.retro_analyze(VIEWER, {"composition": "balanced"})
        self.assertEqual(new_report["version"], v1 + 1)
        self.assertEqual(new_report["versions"]["old"]["exposures"], 30_001)
        self.assertEqual(new_report["versions"]["new"]["exposures"], 30_001)

        with self.catalog.store.transaction() as db:
            row = db.execute(
                "SELECT total FROM retro_version_strata WHERE version=? "
                "AND shift='old' AND category='pastry'", (v1,)).fetchone()
        self.assertEqual(row["total"], 27_000)

    # -- 补录重试不重复计数；同键异内容冲突；坏批次整体回滚 ---------------

    def test_backfill_retry_is_counted_once(self):
        self.seed_canonical()
        payload = {"batch_id": "DUP", "records": [
            exposure(f"D{i}", "old" if i % 2 else "new",
                     "酥点" if i % 3 else "面包", i % 2) for i in range(6)]}
        first = self.catalog.retro_backfill(EDITOR, payload, "dup-key")
        second = self.catalog.retro_backfill(EDITOR, payload, "dup-key")
        self.assertEqual(first, second)
        self.assertEqual(first["inserted"], 6)
        self.assertFalse(first["replayed"])

        with self.catalog.store.transaction() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM retro_exposures WHERE batch_id='DUP'").fetchone()[0]
        self.assertEqual(count, 6)

        replay = self.catalog.retro_backfill(EDITOR, payload, "dup-key-2")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["inserted"], 0)
        self.assertEqual(replay["duplicates"], 6)
        with self.catalog.store.transaction() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM retro_exposures WHERE batch_id='DUP'").fetchone()[0]
        self.assertEqual(count, 6)

        with self.assertRaises(Conflict):
            self.catalog.retro_backfill(
                EDITOR, {"batch_id": "DUP", "records": [exposure("D0", "old", "bread", 1)]},
                "dup-key")

    def test_conflicting_batch_and_invalid_record_roll_back(self):
        good = {"batch_id": "CB", "records": [exposure("CB1", "old", "bread", 1)]}
        self.catalog.retro_backfill(EDITOR, good, "cb-good")
        with self.assertRaises(Conflict):
            self.catalog.retro_backfill(
                EDITOR, {"batch_id": "CB", "records": [exposure("CB2", "new", "pastry", 0)]},
                "cb-bad")
        with self.catalog.store.transaction() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM retro_exposures WHERE batch_id='CB'").fetchone()[0]
        self.assertEqual(count, 1)

        invalid = {"batch_id": "BAD", "records": [
            exposure("OK1", "old", "bread", 1),
            {"id": "BAD1", "shift": "火星班", "category": "月饼", "on_time": "yes"}]}
        with self.assertRaises(BusinessError):
            self.catalog.retro_backfill(EDITOR, invalid, "bad-batch")
        with self.catalog.store.transaction() as db:
            self.assertIsNone(
                db.execute("SELECT batch_id FROM retro_batches WHERE batch_id='BAD'").fetchone())
            count = db.execute(
                "SELECT COUNT(*) FROM retro_exposures WHERE batch_id='BAD'").fetchone()[0]
        self.assertEqual(count, 0)

    # -- 每版只用完整批次；分块补录封存后才进入发布 -----------------------

    def test_publish_uses_only_sealed_batches(self):
        seeded = self.seed_canonical()
        v1 = seeded["version"]["version"]

        self.catalog.retro_backfill(EDITOR, {
            "batch_id": "OPEN", "declared_count": 10, "complete": False,
            "records": [exposure(f"O{i}", "old", "bread", 1) for i in range(3)]},
            "open-chunk-1")
        self.catalog.retro_backfill(EDITOR, {"batch_id": "SEALED-OK", "records": [
            exposure("S1", "old", "pastry", 1), exposure("S2", "new", "bread", 1)]},
            "sealed-ok")

        published = self.catalog.retro_publish(PUBLISHER, {"expected_version": v1}, "pub-mix")
        self.assertEqual(published["version"], v1 + 1)
        self.assertEqual(published["record_count"], 60_002)
        self.assertEqual(published["complete_batches"], 2)

        with self.assertRaises(BusinessError):
            self.catalog.retro_seal(EDITOR, {"batch_id": "OPEN"}, "seal-open-too-early")

        self.catalog.retro_backfill(EDITOR, {
            "batch_id": "OPEN", "complete": False,
            "records": [exposure(f"O{i}", "old", "bread", 1) for i in range(3, 10)]},
            "open-chunk-2")
        sealed = self.catalog.retro_seal(EDITOR, {"batch_id": "OPEN"}, "seal-open-ok")
        self.assertEqual(sealed["record_count"], 10)

        published_two = self.catalog.retro_publish(
            PUBLISHER, {"expected_version": published["version"]}, "pub-mix-2")
        self.assertEqual(published_two["record_count"], 60_012)
        self.assertEqual(published_two["complete_batches"], 3)

        # 未封存的批次永远不进任何版本的聚合
        with self.catalog.store.transaction() as db:
            open_visible = retro._aggregate_strata(db)
            total = sum(row["total"] for row in open_visible)
        self.assertEqual(total, 60_012)

    # -- CAS、校验和 divergence 与发布失败保留旧版 ------------------------

    def test_stale_cas_and_failed_publish_keep_old_version(self):
        seeded = self.seed_canonical()
        v1 = seeded["version"]["version"]
        original_checksum = seeded["version"]["checksum"]

        with self.assertRaises(Conflict):
            self.catalog.retro_publish(PUBLISHER, {"expected_version": 999}, "stale-pub")
        self.assertEqual(self.current_version()["version"], v1)

        with patch("app.retro.digest", side_effect=RuntimeError("injected publication failure")):
            with self.assertRaises(RuntimeError):
                self.catalog.retro_publish(PUBLISHER, {"expected_version": v1}, "boom-pub")

        current = self.current_version()
        self.assertEqual(current["version"], v1)
        self.assertEqual(current["checksum"], original_checksum)
        report = self.catalog.retro_analyze(VIEWER, {"composition": "balanced"})
        self.assertEqual(report["versions"]["old"]["raw_rate"], 0.45)
        self.assertEqual(report["versions"]["new"]["raw_rate"], 0.85)

    def test_publication_checksum_detects_storage_divergence(self):
        seeded = self.seed_canonical()
        v1 = seeded["version"]["version"]
        with self.catalog.store.transaction(write=True) as db:
            db.execute("UPDATE retro_batches SET checksum=? WHERE batch_id=?",
                       ("0" * 64, retro.CANONICAL_BATCH_ID))
        with self.assertRaisesRegex(Conflict, "divergence"):
            self.catalog.retro_publish(PUBLISHER, {"expected_version": v1}, "diverge-pub")
        self.assertEqual(self.current_version()["version"], v1)

    # -- 并发：相同重试共享一次结果与一条审计；发布 CAS 只有一个赢家 ------

    def test_concurrent_identical_retries_share_one_audit_event(self):
        self.seed_canonical()
        workers = 4
        gate = Barrier(workers)
        payload = {"batch_id": "SHARED", "records": [
            exposure(f"H{i}", "old", "pastry", i % 2) for i in range(20)]}

        def worker(_):
            gate.wait(timeout=5)
            return self.catalog.retro_backfill(EDITOR, payload, "shared-retro-key")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(worker, range(workers)))
        self.assertEqual(results, [results[0]] * workers)
        actions = [event["action"] for event in self.catalog.events(PUBLISHER)]
        self.assertEqual(actions.count("retro_backfill"), 1)
        with self.catalog.store.transaction() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM retro_exposures WHERE batch_id='SHARED'").fetchone()[0]
        self.assertEqual(count, 20)

    def test_concurrent_publish_cas_only_one_wins(self):
        seeded = self.seed_canonical()
        before = seeded["version"]["version"]
        self.catalog.retro_backfill(EDITOR, {"batch_id": "RACE-EXTRA", "records": [
            exposure("RX1", "old", "bread", 1)]}, "race-extra-bf")
        gate = Barrier(2)

        def publish(index):
            gate.wait(timeout=5)
            try:
                return self.catalog.retro_publish(
                    PUBLISHER, {"expected_version": before, "reason": f"race-{index}"},
                    f"race-pub-{index}")["version"]
            except Conflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(publish, range(2)))
        self.assertEqual(set(results), {"conflict", before + 1})
        self.assertEqual(results.count("conflict"), 1)
        self.assertEqual(self.current_version()["version"], before + 1)

    def test_concurrent_backfill_and_publish_keep_complete_totals(self):
        self.seed_canonical()
        workers = 6
        gate = Barrier(workers * 2)
        errors = []

        def backfill_worker(index):
            gate.wait(timeout=10)
            try:
                records = [exposure(f"CB-{index}-{j}",
                                     "old" if j % 2 else "new",
                                     "pastry" if j % 3 else "bread", j % 2)
                           for j in range(50)]
                self.catalog.retro_backfill(
                    EDITOR, {"batch_id": f"CB-{index}", "records": records},
                    f"cb-key-{index}")
            except Exception as exc:  # pragma: no cover - collected for assertion
                errors.append(exc)

        def publish_worker(index):
            gate.wait(timeout=10)
            try:
                self.catalog.retro_publish(
                    PUBLISHER, {"reason": f"mixed-race-{index}"}, f"cp-key-{index}")
            except Exception as exc:  # pragma: no cover - collected for assertion
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=workers * 2) as pool:
            futures = [pool.submit(backfill_worker, i) for i in range(workers)]
            futures += [pool.submit(publish_worker, i) for i in range(workers)]
            for future in futures:
                future.result(timeout=30)
        self.assertEqual(errors, [])

        # The concurrent window may end on a backfill; one final publication
        # must fold every complete batch into a consistent version.
        final = self.catalog.retro_publish(
            PUBLISHER, {"reason": "mixed-race-final"}, "cp-key-final")
        self.assertEqual(final["record_count"], 60_000 + workers * 50)
        current = self.current_version()
        self.assertEqual(current["version"], final["version"])
        self.assertEqual(current["record_count"], 60_000 + workers * 50)
        with self.catalog.store.transaction() as db:
            for batch in retro._complete_batches(db):
                retro._verify_complete_batch(db, batch)
            total = sum(row["total"] for row in retro._aggregate_strata(db))
        self.assertEqual(total, 60_000 + workers * 50)
        for version in range(1, current["version"] + 1):
            loaded = self.catalog.retro_analyze(
                PUBLISHER, {"version": version, "composition": "balanced"})
            self.assertEqual(loaded["version"], version)

    # -- 性能：6 万曝光，读取 p95 <= 300ms，进程峰值内存 <= 256MB --------

    def test_retro_actions_work_through_generic_edit_dispatch(self):
        self.seed_canonical()
        bf = self.catalog.edit(
            EDITOR, "retro_backfill",
            {"batch_id": "EDIT-PATH", "records": [exposure("E1", "old", "pastry", 1)]},
            "edit-bf-key")
        self.assertEqual(bf["inserted"], 1)
        pub = self.catalog.edit(PUBLISHER, "retro_publish",
                                {"expected_version": 1}, "edit-pub-key")
        self.assertEqual(pub["record_count"], 60_001)
        chosen = self.catalog.edit(EDITOR, "retro_select",
                                   {"composition": "balanced"}, "edit-select-key")
        self.assertTrue(chosen["marked"])
        with self.assertRaises(Forbidden):
            self.catalog.edit(EDITOR, "retro_publish",
                              {"expected_version": pub["version"]}, "edit-pub-denied")

    def test_in_process_read_latency_and_memory_limits(self):
        self.seed_canonical()
        bench = self.catalog.retro_bench(VIEWER, iterations=64)
        self.assertEqual(bench["records"], 60_000)
        self.assertLessEqual(bench["p95_ms"], 300)
        self.assertLessEqual(bench["peak_rss_mb"], 256)
        self.assertTrue(bench["pass"])


class RetroHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        from app.access import Actor
        from app.http_api import create_server
        tokens = {VIEW_TOKEN: VIEWER, EDIT_TOKEN: Actor("retro-http-editor", "editor"),
                  PUBLISH_TOKEN: Actor("retro-http-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.catalog.retro_seed(PUBLISHER)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, extra=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra or {})
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_retro_http_reads_validation_and_role_gates(self):
        status, body = self.request("GET", "/v1/retro/current")
        self.assertEqual(status, 401)
        status, current = self.request("GET", "/v1/retro/current", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(current["version"]["record_count"], 60_000)

        status, report = self.request("POST", "/v1/retro/analyze", VIEW_TOKEN,
                                      {"composition": "balanced"})
        self.assertEqual(status, 200)
        self.assertEqual(report["versions"]["old"]["standardized_rate"], 0.65)
        self.assertEqual(report["retention"]["retention_units"], 30_000)

        status, bad = self.request("POST", "/v1/retro/analyze", VIEW_TOKEN,
                                   {"composition": {"pastry": 0.1}})
        self.assertEqual(status, 400)
        self.assertIn("error", bad)

        status, _ = self.request("POST", "/v1/retro/backfill", VIEW_TOKEN,
                                 {"batch_id": "X", "records": []},
                                 {"Idempotency-Key": "http-viewer-bf"})
        self.assertEqual(status, 403)

        bf_payload = {"batch_id": "HTTP-BF", "records": [
            exposure("H1", "老班", "酥点", True), exposure("H2", "新班", "面包", True)]}
        status, result = self.request("POST", "/v1/retro/backfill", EDIT_TOKEN, bf_payload,
                                     {"Idempotency-Key": "http-editor-bf"})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["inserted"], 2)

        status, _ = self.request("POST", "/v1/retro/publish", EDIT_TOKEN,
                                  {"expected_version": 1},
                                  {"Idempotency-Key": "http-editor-pub"})
        self.assertEqual(status, 403)
        status, published = self.request("POST", "/v1/retro/publish", PUBLISH_TOKEN,
                                         {"expected_version": 1},
                                         {"Idempotency-Key": "http-publisher-pub"})
        self.assertEqual(status, 200, published)
        self.assertEqual(published["record_count"], 60_002)

        status, chosen = self.request("POST", "/v1/retro/select", EDIT_TOKEN,
                                      {"composition": "new_mix"},
                                      {"Idempotency-Key": "http-select"})
        self.assertEqual(status, 200, chosen)
        self.assertTrue(chosen["marked"])
        self.assertEqual(chosen["report"]["retention"]["retention_units"], 6_000)

        status, alias = self.request("GET", "/v1/composition/current", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(alias["selection"]["selection_id"], chosen["selection_id"])

        status, flat = self.request(
            "POST", "/v1/retro-backfill", PUBLISH_TOKEN,
            {"batch_id": "FLAT", "records": [exposure("F1", "old", "bread", 1)]},
            {"Idempotency-Key": "flat-bf-key"})
        self.assertEqual(status, 200, flat)
        self.assertEqual(flat["inserted"], 1)
        status, flat_current = self.request("GET", "/v1/retro-current", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(flat_current["version"]["version"], 2)

        status, _ = self.request("GET", "/v1/retro/missing", VIEW_TOKEN)
        self.assertEqual(status, 404)


class RetroCliTests(CatalogCase):
    def run_cli(self, *args, input_json=None):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.database), *args],
            input=json.dumps(input_json) if input_json is not None else None,
            capture_output=True, text=True, timeout=60, cwd=str(ROOT), env=env)

    def test_cli_seed_analyze_bench_and_json_errors(self):
        result = self.run_cli("retro-seed")
        self.assertEqual(result.returncode, 0, result.stderr)
        seeded = json.loads(result.stdout)
        self.assertTrue(seeded["created"])
        self.assertEqual(seeded["record_count"], 60_000)

        current = json.loads(self.run_cli("retro-current").stdout)
        self.assertEqual(current["version"]["summary"]["shifts"]["old"]["raw_rate"], 0.45)
        self.assertIsNotNone(current["selection"])

        analyzed = self.run_cli("retro-analyze", "-", input_json={"composition": "new_mix"})
        self.assertEqual(analyzed.returncode, 0, analyzed.stderr)
        report = json.loads(analyzed.stdout)
        self.assertEqual(report["versions"]["old"]["standardized_rate"], 0.85)
        self.assertEqual(report["versions"]["new"]["standardized_rate"], 0.85)

        bench = self.run_cli("retro-bench", "--iterations", "64")
        self.assertEqual(bench.returncode, 0, bench.stderr)
        metrics = json.loads(bench.stdout)
        self.assertLessEqual(metrics["p95_ms"], 300)
        self.assertLessEqual(metrics["peak_rss_mb"], 256)
        self.assertTrue(metrics["pass"])

        bad = self.run_cli("retro-analyze", "-", input_json={"composition": "bogus"})
        self.assertEqual(bad.returncode, 2)
        error = json.loads(bad.stderr)
        self.assertEqual(error["error"], "invalid_request")

        # Mutation CLI flow with explicit roles and retry keys.
        bf = self.run_cli("--role", "editor", "--actor", "cli-restocker",
                          "retro-backfill", "-", "--key", "cli-bf-key",
                          input_json={"batch_id": "CLI-BF", "records": [
                              exposure("C1", "old", "pastry", 1)]})
        # The helper passes input via stdin when input_json is set; positional "-" reads it.
        self.assertEqual(bf.returncode, 0, bf.stderr)
        published = self.run_cli("--role", "publisher", "retro-publish", "-",
                                 "--key", "cli-pub-key",
                                 input_json={"expected_version": 1})
        self.assertEqual(published.returncode, 0, published.stderr)
        self.assertEqual(json.loads(published.stdout)["record_count"], 60_001)
