from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from concert_seat_rerank.boxoffice_trace import verify_trace_export
from concert_seat_rerank.erratum_correction import ErratumOrderStatus, ReceiptUsability
from concert_seat_rerank.http_gateway import create_boxoffice_server
from concert_seat_rerank.ranker_app import ConcertRerankApp, RuntimeConfigPaths
from concert_seat_rerank.seat_bias_estimator import StaleBiasVersionError

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "sample_data"
CFG_DIR = PROJECT_ROOT / "configs"


class TestErratumWorkflow(unittest.TestCase):
    def _paths(self, tmpdir: str, name: str = "erratum.db") -> RuntimeConfigPaths:
        return RuntimeConfigPaths(
            db_path=Path(tmpdir) / name,
            data_dir=DATA_DIR,
            config_dir=CFG_DIR,
        )

    def _app(self, tmpdir: str, name: str = "erratum.db") -> ConcertRerankApp:
        app = ConcertRerankApp(self._paths(tmpdir, name))
        app.initialize_pool(overwrite=True)
        return app

    def test_retrying_same_erratum_order_applies_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            start_version = app.store.fetch_active_bias_version()

            first = app.apply_erratum(
                order_id="ERR-DUP-1",
                expected_version=start_version,
                slot_updates={8: 0.09},
            )
            self.assertEqual(first["status"], ErratumOrderStatus.APPLIED.value)
            self.assertEqual(first["to_model_version"], start_version + 1)

            # Retry the identical work order: same id, even re-submitting expected_version.
            second = app.apply_erratum(
                order_id="ERR-DUP-1",
                expected_version=start_version,
                slot_updates={8: 0.09},
            )
            self.assertEqual(second["status"], ErratumOrderStatus.DUPLICATE_IGNORED.value)
            self.assertEqual(second["to_model_version"], start_version + 1)
            self.assertEqual(app.store.fetch_active_bias_version(), start_version + 1)

            # A distinct order id bumps the version exactly once more.
            third = app.apply_erratum(
                order_id="ERR-DUP-2",
                expected_version=start_version + 1,
                slot_updates={9: 0.12},
            )
            self.assertEqual(third["status"], ErratumOrderStatus.APPLIED.value)
            self.assertEqual(app.store.fetch_active_bias_version(), start_version + 2)

    def test_stale_erratum_expected_version_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            with self.assertRaises(StaleBiasVersionError):
                app.apply_erratum(
                    order_id="ERR-STALE",
                    expected_version=app.store.fetch_active_bias_version() - 1,
                    slot_updates={8: 0.09},
                )
            self.assertIsNone(app.ledger.fetch_erratum_order("ERR-STALE"))

    def test_new_recommendation_after_erratum_uses_corrected_curve(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            before = app.run_rerank(top_k=8)
            self.assertEqual(before["bias_model"]["model_version"], app.store.fetch_active_bias_version())

            active = app.store.fetch_active_bias_version()
            app.apply_erratum(
                order_id="ERR-CURVE-1",
                expected_version=active,
                # Aggressive correction to slot 8 so IPS weighting materially changes.
                slot_updates={8: 0.95},
            )
            after = app.run_rerank(top_k=8)
            self.assertEqual(after["bias_model"]["model_version"], active + 1)
            self.assertEqual(after["bias_model"]["model_version"], app.store.fetch_active_bias_version())

    def test_concurrent_erratum_and_rerank_never_commit_stale_weight_recommendation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            base_version = app.store.fetch_active_bias_version()
            errors: list[Exception] = []

            barrier = threading.Barrier(2)

            def fire_reranks() -> None:
                try:
                    barrier.wait()
                    for _ in range(8):
                        out = app.run_rerank(top_k=6)
                        # Every persisted run must match the curve version active at commit.
                        active = app.store.fetch_active_bias_version()
                        self.assertEqual(out["bias_model"]["model_version"], active)
                        payload = app.ledger.fetch_run(out["run_id"])
                        assert payload is not None
                        self.assertEqual(payload["bias_model_version"], active)
                except Exception as exc:  # pragma: no cover - failure surfaced below
                    errors.append(exc)

            def fire_erratum() -> None:
                try:
                    barrier.wait()
                    for idx, slot in enumerate((2, 4, 6), start=1):
                        app.apply_erratum(
                            order_id=f"ERR-CONC-{idx}",
                            expected_version=base_version + idx - 1,
                            slot_updates={slot: 0.30},
                        )
                except Exception as exc:  # pragma: no cover - failure surfaced below
                    errors.append(exc)

            t1 = threading.Thread(target=fire_reranks)
            t2 = threading.Thread(target=fire_erratum)
            t1.start()
            t2.start()
            t1.join(timeout=30)
            t2.join(timeout=30)
            self.assertFalse(t1.is_alive() or t2.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(app.store.fetch_active_bias_version(), base_version + 3)

    def test_receipt_verdict_scopes_usable_seats_without_stopping_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            original = app.run_rerank(top_k=8)
            run_id = original["run_id"]
            old_ids = [s["ticket_id"] for s in original["rerank"]["ranked_seats"]]
            self.assertTrue(old_ids)

            active = app.store.fetch_active_bias_version()
            app.apply_erratum(
                order_id="ERR-SCOPE-1",
                expected_version=active,
                slot_updates={8: 0.95},
            )
            verdict = app.evaluate_receipt(run_id)
            self.assertEqual(verdict["receipt_bias_version"], active)
            self.assertEqual(verdict["active_bias_version"], active + 1)
            self.assertEqual(verdict["erratum_order_ids"], ["ERR-SCOPE-1"])
            self.assertIn(verdict["usability"], {v.value for v in ReceiptUsability})

            # Reusable + superseded partition the original recommendation exactly once.
            reusable = set(verdict["reusable_ticket_ids"])
            superseded = set(verdict["superseded_ticket_ids"])
            self.assertEqual(reusable & superseded, set())
            self.assertEqual(reusable | superseded, set(old_ids))

            # At least one floor is unaffected and remains fully usable (batch not halted).
            floor_verdicts = verdict["floor_verdicts"]
            self.assertTrue(
                any(v["usability"] == ReceiptUsability.FULLY_USABLE.value for v in floor_verdicts)
            )
            # The corrected order is queryable on the receipt for the box office.
            self.assertTrue(verdict["corrected_ranked_ticket_ids"])

    def test_verdict_on_uncorrected_run_reports_fully_usable(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            run = app.run_rerank(top_k=6)
            verdict = app.evaluate_receipt(run["run_id"])
            self.assertEqual(verdict["usability"], ReceiptUsability.FULLY_USABLE.value)
            old_ids = [s["ticket_id"] for s in run["rerank"]["ranked_seats"]]
            self.assertEqual(set(verdict["reusable_ticket_ids"]), set(old_ids))

    def test_replay_old_run_reproduces_seat_order_and_debiasing_basis(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            original = app.run_rerank(top_k=8)
            run_id = original["run_id"]
            archived_ids = [s["ticket_id"] for s in original["rerank"]["ranked_seats"]]

            # Apply two corrections so the active curve diverges from the run's curve.
            active = app.store.fetch_active_bias_version()
            app.apply_erratum(order_id="ERR-REP-1", expected_version=active, slot_updates={8: 0.95})
            app.apply_erratum(order_id="ERR-REP-2", expected_version=active + 1, slot_updates={2: 0.30})

            report = app.replay_old_run(run_id)
            self.assertTrue(report["replay_matches_receipt"])
            self.assertEqual(report["model_version"], active)
            self.assertEqual(report["reproduced_order"], archived_ids)
            self.assertEqual(report["archived_order"], archived_ids)
            self.assertEqual(len(report["debias_basis"]), len(archived_ids))
            basis_tickets = {b["ticket_id"] for b in report["debias_basis"]}
            self.assertEqual(basis_tickets, set(archived_ids))
            for item in report["debias_basis"]:
                self.assertEqual(item["model_version"], active)
                self.assertGreater(item["inverse_weight"], 0.0)

    def test_replay_unknown_run_raises_domain_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            from concert_seat_rerank.erratum_correction import ErratumError

            with self.assertRaises(ErratumError) as ctx:
                app.evaluate_receipt("BOX-MISSING")
            self.assertEqual(ctx.exception.code, "RECEIPT_NOT_FOUND")

    def test_sealed_ledger_export_contains_erratum_trail(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app = self._app(tmpdir)
            app.run_rerank(top_k=6)
            active = app.store.fetch_active_bias_version()
            app.apply_erratum(order_id="ERR-EXPORT-1", expected_version=active, slot_updates={8: 0.95})
            out = Path(tmpdir) / "trace.json"
            app.export_ledger_snapshot(out)
            valid, _reason = verify_trace_export(out)
            self.assertTrue(valid)
            doc = json.loads(out.read_text(encoding="utf-8"))
            orders = doc["ledger_body"]["erratum_orders"]
            self.assertEqual(len(orders), 1)
            self.assertEqual(orders[0]["order_id"], "ERR-EXPORT-1")
            self.assertIn("F2_DRESS", orders[0]["affected_floors"])

    def test_http_endpoints_apply_erratum_verdict_and_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            server = create_boxoffice_server("127.0.0.1", 0, paths=self._paths(tmpdir, "http.db"))
            port = server.server_address[1]
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(urllib.request.Request(
                    f"{base}/api/v1/rerank",
                    data=json.dumps({"top_k": 6}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                ), timeout=5) as resp:
                    rerank = json.loads(resp.read().decode("utf-8"))
                run_id = rerank["run_id"]
                version = rerank["bias_model"]["model_version"]

                erratum_req = urllib.request.Request(
                    f"{base}/api/v1/erratum/apply",
                    data=json.dumps({
                        "order_id": "ERR-HTTP-1",
                        "expected_version": version,
                        "slot_updates": {"8": 0.95},
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(erratum_req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertEqual(body["erratum_order"]["to_model_version"], version + 1)

                # Idempotent retry over HTTP does not bump again.
                with urllib.request.urlopen(urllib.request.Request(
                    f"{base}/api/v1/erratum/apply",
                    data=json.dumps({
                        "order_id": "ERR-HTTP-1",
                        "expected_version": version,
                        "slot_updates": {"8": 0.95},
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                ), timeout=5) as resp:
                    again = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(again["erratum_order"]["status"], ErratumOrderStatus.DUPLICATE_IGNORED.value)

                with urllib.request.urlopen(f"{base}/api/v1/receipts/verdict?run_id={run_id}", timeout=5) as resp:
                    verdict_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(verdict_body["ok"])
                self.assertEqual(verdict_body["verdict"]["active_bias_version"], version + 1)

                with urllib.request.urlopen(f"{base}/api/v1/receipts/replay?run_id={run_id}", timeout=5) as resp:
                    replay_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(replay_body["replay"]["replay_matches_receipt"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
