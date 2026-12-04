from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence

from concert_seat_rerank.erratum_correction import (
    ErratumError,
    ErratumOrder,
    ErratumOrderStatus,
)
from concert_seat_rerank.quota_conservation import BudgetAllocationPlan, IntegerQuotaPlan
from concert_seat_rerank.seat_bias_estimator import BiasModelSnapshot, PropensityRegistry
from concert_seat_rerank.tier_diversity_packer import RerankOutcome

from .types import (
    BoxOfficeTraceError,
    ExportSealReceipt,
    RankingLedgerEntry,
    RerankCommitGuardError,
    TraceOverview,
)


def compute_envelope_sha256(content: Mapping[str, object]) -> str:
    canonical = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def verify_trace_export(export_path: str | Path) -> tuple[bool, str]:
    file_path = Path(export_path)
    if not file_path.exists():
        return False, "EXPORT_FILE_MISSING"
    try:
        envelope = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"MALFORMED_EXPORT:{exc}"
    seal = str(envelope.get("sha256_seal", ""))
    ledger_body = envelope.get("ledger_body")
    if not seal or not isinstance(ledger_body, dict):
        return False, "MISSING_SEAL_OR_LEDGER_BODY"
    if compute_envelope_sha256(ledger_body) != seal:
        return False, "SEAL_VERIFICATION_FAILED"
    return True, "SEAL_VALID"


class BoxOfficeTraceLedger:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_tables()

    def _open_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _bootstrap_tables(self) -> None:
        conn = self._open_db()
        try:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS boxoffice_rerank_runs (
                        run_id TEXT PRIMARY KEY,
                        recorded_at TEXT NOT NULL,
                        reference_utc_iso TEXT NOT NULL,
                        pool_digest TEXT NOT NULL,
                        bias_model_version INTEGER NOT NULL,
                        bias_model_digest TEXT NOT NULL,
                        policy_digest TEXT NOT NULL,
                        status TEXT NOT NULL,
                        selected_count INTEGER NOT NULL,
                        ood_rejected_count INTEGER NOT NULL,
                        quarantined_count INTEGER NOT NULL,
                        budget_conserved INTEGER NOT NULL,
                        quota_conserved INTEGER NOT NULL,
                        tier_dist_json TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS propensity_version_archive (
                        model_version INTEGER PRIMARY KEY,
                        updated_by TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        model_digest TEXT NOT NULL,
                        snapshot_json TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS erratum_work_orders (
                        order_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        expected_version INTEGER NOT NULL,
                        from_model_version INTEGER NOT NULL,
                        to_model_version INTEGER NOT NULL,
                        slot_updates_json TEXT NOT NULL,
                        affected_floors_json TEXT NOT NULL,
                        affected_ticket_ids_json TEXT NOT NULL,
                        from_model_digest TEXT NOT NULL,
                        to_model_digest TEXT NOT NULL,
                        applied_at TEXT NOT NULL,
                        applied_by TEXT NOT NULL,
                        duplicate_of TEXT
                    );

                    CREATE TABLE IF NOT EXISTS rerank_receipt_basis (
                        run_id TEXT PRIMARY KEY,
                        bias_model_version INTEGER NOT NULL,
                        bias_model_digest TEXT NOT NULL,
                        floor_by_ticket_json TEXT NOT NULL,
                        slot_by_ticket_json TEXT NOT NULL,
                        ranked_ips_json TEXT NOT NULL,
                        ticket_snapshot_json TEXT NOT NULL,
                        policy_digest TEXT NOT NULL,
                        reference_utc_iso TEXT NOT NULL,
                        pool_digest TEXT NOT NULL,
                        top_k INTEGER NOT NULL,
                        strict_caps INTEGER NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
        finally:
            conn.close()

    def current_journal_mode(self) -> str:
        conn = self._open_db()
        try:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"
        finally:
            conn.close()

    def archive_bias_snapshot(self, snap: BiasModelSnapshot) -> None:
        conn = self._open_db()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO propensity_version_archive
                        (model_version, updated_by, updated_at, model_digest, snapshot_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        snap.model_version,
                        snap.updated_by,
                        snap.updated_at,
                        snap.model_digest,
                        json.dumps(snap.as_record(), ensure_ascii=False, sort_keys=True),
                    ),
                )
        finally:
            conn.close()

    def fetch_archived_snapshot(self, model_version: int) -> BiasModelSnapshot | None:
        conn = self._open_db()
        try:
            row = conn.execute(
                "SELECT snapshot_json FROM propensity_version_archive WHERE model_version = ?",
                (int(model_version),),
            ).fetchone()
            if row is None:
                return None
            record = json.loads(str(row["snapshot_json"]))
            ordered = tuple(
                sorted(
                    ((int(k), float(v)) for k, v in record["slot_propensities"].items()),
                    key=lambda pair: pair[0],
                )
            )
            return BiasModelSnapshot(
                model_version=int(record["model_version"]),
                updated_by=str(record["updated_by"]),
                updated_at=str(record["updated_at"]),
                decay_gamma=float(record["decay_gamma"]),
                min_propensity=float(record["min_propensity"]),
                slot_propensities=ordered,
                model_digest=str(record["model_digest"]),
            )
        finally:
            conn.close()

    def apply_erratum_order(
        self,
        *,
        order_id: str,
        expected_version: int,
        slot_updates: Mapping[int, float],
        affected_floors: Sequence[str],
        affected_ticket_ids: Sequence[str],
        active_snapshot_provider: Callable[[], BiasModelSnapshot | None],
        active_snapshot_writer: Callable[[sqlite3.Connection, BiasModelSnapshot], None],
        applied_by: str = "erratum_ops",
    ) -> ErratumOrder:
        """Idempotently apply a curve erratum; retrying the same order_id never double-fires.

        The active curve is the version authority. The revision, its archive row,
        the active-state update and the work-order row commit in one
        ``BEGIN IMMEDIATE`` transaction (single SQLite writer), so an erratum and a
        concurrent rerank cannot interleave around the version bump.
        """
        order_key = str(order_id).strip()
        if not order_key:
            raise ErratumError("INVALID_ERRATUM_ORDER", "erratum order_id must be a non-empty string")

        conn = self._open_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            duplicate = conn.execute(
                "SELECT * FROM erratum_work_orders WHERE order_id = ?",
                (order_key,),
            ).fetchone()
            if duplicate is not None:
                conn.rollback()
                return self._row_to_erratum_order(duplicate, is_retry=True)

            from_snap = active_snapshot_provider()
            if from_snap is None:
                conn.rollback()
                raise BoxOfficeTraceError(
                    "BIAS_STATE_MISSING",
                    "Cannot apply erratum before the propensity model is initialized",
                )
            if from_snap.model_version != int(expected_version):
                conn.rollback()
                from concert_seat_rerank.seat_bias_estimator import StaleBiasVersionError

                raise StaleBiasVersionError(
                    expected_version=int(expected_version),
                    active_version=from_snap.model_version,
                )

            registry = PropensityRegistry(
                model_version=from_snap.model_version,
                decay_gamma=from_snap.decay_gamma,
                min_propensity=from_snap.min_propensity,
                slot_propensities=dict(from_snap.slot_propensities),
                updated_by=from_snap.updated_by,
                updated_at=from_snap.updated_at,
            )
            to_snap = registry.publish_revision(
                expected_version=from_snap.model_version,
                slot_updates=dict(slot_updates),
                updated_by=applied_by,
            )
            # Same writer connection: active curve, archive and work order commit atomically.
            active_snapshot_writer(conn, to_snap)
            conn.execute(
                """
                INSERT INTO propensity_version_archive
                    (model_version, updated_by, updated_at, model_digest, snapshot_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    to_snap.model_version,
                    to_snap.updated_by,
                    to_snap.updated_at,
                    to_snap.model_digest,
                    json.dumps(to_snap.as_record(), ensure_ascii=False, sort_keys=True),
                ),
            )
            order = ErratumOrder(
                order_id=order_key,
                status=ErratumOrderStatus.APPLIED,
                expected_version=int(expected_version),
                from_model_version=from_snap.model_version,
                to_model_version=to_snap.model_version,
                slot_updates=dict(slot_updates),
                affected_floors=tuple(sorted(affected_floors)),
                affected_ticket_ids=tuple(affected_ticket_ids),
                from_model_digest=from_snap.model_digest,
                to_model_digest=to_snap.model_digest,
                applied_at=to_snap.updated_at,
                applied_by=applied_by,
                duplicate_of=None,
            )
            self._insert_erratum_row(conn, order)
            conn.commit()
            return order
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _insert_erratum_row(conn: sqlite3.Connection, order: ErratumOrder) -> None:
        conn.execute(
            """
            INSERT INTO erratum_work_orders (
                order_id, status, expected_version, from_model_version, to_model_version,
                slot_updates_json, affected_floors_json, affected_ticket_ids_json,
                from_model_digest, to_model_digest, applied_at, applied_by, duplicate_of
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order.order_id,
                order.status.value,
                order.expected_version,
                order.from_model_version,
                order.to_model_version,
                json.dumps({str(k): float(v) for k, v in order.slot_updates.items()}, sort_keys=True),
                json.dumps(list(order.affected_floors), ensure_ascii=False),
                json.dumps(list(order.affected_ticket_ids), ensure_ascii=False),
                order.from_model_digest,
                order.to_model_digest,
                order.applied_at,
                order.applied_by,
                order.duplicate_of,
            ),
        )

    @staticmethod
    def _row_to_erratum_order(row: sqlite3.Row, *, is_retry: bool = False) -> ErratumOrder:
        slot_doc = json.loads(str(row["slot_updates_json"]))
        stored_status = str(row["status"])
        if is_retry and stored_status == ErratumOrderStatus.APPLIED.value:
            # The work order already fired once; this submission is an idempotent retry.
            status = ErratumOrderStatus.DUPLICATE_IGNORED
            duplicate_of = str(row["order_id"])
        elif stored_status == ErratumOrderStatus.DUPLICATE_IGNORED.value:
            status = ErratumOrderStatus.DUPLICATE_IGNORED
            duplicate_of = str(row["duplicate_of"]) if row["duplicate_of"] is not None else str(row["order_id"])
        else:
            status = ErratumOrderStatus.APPLIED
            duplicate_of = str(row["duplicate_of"]) if row["duplicate_of"] is not None else None
        return ErratumOrder(
            order_id=str(row["order_id"]),
            status=status,
            expected_version=int(row["expected_version"]),
            from_model_version=int(row["from_model_version"]),
            to_model_version=int(row["to_model_version"]),
            slot_updates={int(k): float(v) for k, v in slot_doc.items()},
            affected_floors=tuple(json.loads(str(row["affected_floors_json"]))),
            affected_ticket_ids=tuple(json.loads(str(row["affected_ticket_ids_json"]))),
            from_model_digest=str(row["from_model_digest"]),
            to_model_digest=str(row["to_model_digest"]),
            applied_at=str(row["applied_at"]),
            applied_by=str(row["applied_by"]),
            duplicate_of=duplicate_of,
        )

    def fetch_erratum_order(self, order_id: str) -> ErratumOrder | None:
        conn = self._open_db()
        try:
            row = conn.execute(
                "SELECT * FROM erratum_work_orders WHERE order_id = ?",
                (str(order_id),),
            ).fetchone()
            return self._row_to_erratum_order(row) if row is not None else None
        finally:
            conn.close()

    def list_erratum_orders_since(self, model_version: int) -> list[ErratumOrder]:
        conn = self._open_db()
        try:
            rows = conn.execute(
                """
                SELECT * FROM erratum_work_orders
                WHERE status = ? AND from_model_version >= ?
                ORDER BY applied_at ASC, order_id ASC
                """,
                (ErratumOrderStatus.APPLIED.value, int(model_version)),
            ).fetchall()
            return [self._row_to_erratum_order(row) for row in rows]
        finally:
            conn.close()

    def save_rerank_receipt_basis(
        self,
        *,
        run_id: str,
        bias_snapshot: BiasModelSnapshot,
        rerank_outcome: RerankOutcome,
        ticket_snapshot: Sequence[Mapping[str, object]],
        reference_utc_iso: str,
        pool_digest: str,
        top_k: int,
        strict_caps: bool,
    ) -> None:
        floor_by_ticket: dict[str, str] = {}
        slot_by_ticket: dict[str, int] = {}
        ranked_ips: dict[str, float] = {}
        for ticket in ticket_snapshot:
            ticket_id = str(ticket["ticket_id"])
            floor_by_ticket[ticket_id] = str(ticket.get("floor", ""))
            slot_by_ticket[ticket_id] = int(ticket.get("exposure_slot", 1))
        for seat in rerank_outcome.ranked_seats:
            ranked_ips[seat.ticket_id] = float(seat.ips_multiplier)
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = self._open_db()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO rerank_receipt_basis (
                        run_id, bias_model_version, bias_model_digest, floor_by_ticket_json,
                        slot_by_ticket_json, ranked_ips_json, ticket_snapshot_json, policy_digest,
                        reference_utc_iso, pool_digest, top_k, strict_caps, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(run_id),
                        bias_snapshot.model_version,
                        bias_snapshot.model_digest,
                        json.dumps(floor_by_ticket, ensure_ascii=False, sort_keys=True),
                        json.dumps(slot_by_ticket, ensure_ascii=False, sort_keys=True),
                        json.dumps(ranked_ips, ensure_ascii=False, sort_keys=True),
                        json.dumps(list(ticket_snapshot), ensure_ascii=False, sort_keys=True),
                        rerank_outcome.policy_digest,
                        reference_utc_iso,
                        pool_digest,
                        int(top_k),
                        1 if strict_caps else 0,
                        created_at,
                    ),
                )
        finally:
            conn.close()

    def fetch_rerank_receipt_basis(self, run_id: str) -> dict[str, object] | None:
        conn = self._open_db()
        try:
            row = conn.execute(
                "SELECT * FROM rerank_receipt_basis WHERE run_id = ?",
                (str(run_id),),
            ).fetchone()
            if row is None:
                return None
            return {
                "run_id": str(row["run_id"]),
                "bias_model_version": int(row["bias_model_version"]),
                "bias_model_digest": str(row["bias_model_digest"]),
                "floor_by_ticket": json.loads(str(row["floor_by_ticket_json"])),
                "slot_by_ticket": {k: int(v) for k, v in json.loads(str(row["slot_by_ticket_json"])).items()},
                "ranked_ips": {k: float(v) for k, v in json.loads(str(row["ranked_ips_json"])).items()},
                "ticket_snapshot": json.loads(str(row["ticket_snapshot_json"])),
                "policy_digest": str(row["policy_digest"]),
                "reference_utc_iso": str(row["reference_utc_iso"]),
                "pool_digest": str(row["pool_digest"]),
                "top_k": int(row["top_k"]),
                "strict_caps": bool(row["strict_caps"]),
                "created_at": str(row["created_at"]),
            }
        finally:
            conn.close()

    def append_rerank_run_guarded(
        self,
        *,
        observed_bias_version: int,
        reference_utc_iso: str,
        pool_digest: str,
        bias_snapshot: BiasModelSnapshot,
        rerank_outcome: RerankOutcome,
        budget_plan: BudgetAllocationPlan,
        quota_plan: IntegerQuotaPlan,
        quarantined_count: int,
        ticket_snapshot: Sequence[Mapping[str, object]],
        top_k: int,
        strict_caps: bool,
        run_id: str | None = None,
    ) -> RankingLedgerEntry:
        """Fenced ledger commit: reject if an erratum bumped the curve mid-rerank."""
        conn = self._open_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            active_row = conn.execute(
                "SELECT MAX(model_version) AS v FROM propensity_version_archive"
            ).fetchone()
            active_version = int(active_row["v"]) if active_row and active_row["v"] is not None else 0
            if active_version != int(observed_bias_version):
                conn.rollback()
                raise RerankCommitGuardError(
                    observed_version=int(observed_bias_version),
                    active_version=active_version,
                )
            resolved_run_id = run_id or f"BOX-{uuid.uuid4().hex[:12].upper()}"
            recorded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            full_payload = {
                "rerank": rerank_outcome.as_record(),
                "budget_allocation": budget_plan.as_record(),
                "quota_allocation": quota_plan.as_record(),
            }
            entry = RankingLedgerEntry(
                run_id=resolved_run_id,
                recorded_at=recorded_at,
                reference_utc_iso=reference_utc_iso,
                pool_digest=pool_digest,
                bias_model_version=bias_snapshot.model_version,
                bias_model_digest=bias_snapshot.model_digest,
                policy_digest=rerank_outcome.policy_digest,
                status=rerank_outcome.status.value,
                selected_count=len(rerank_outcome.ranked_seats),
                ood_rejected_count=len(rerank_outcome.ood_rejected_ids),
                quarantined_count=int(quarantined_count),
                budget_conserved=budget_plan.conserved,
                quota_conserved=quota_plan.conserved,
                tier_distribution=dict(rerank_outcome.tier_distribution),
                payload=full_payload,
            )
            conn.execute(
                """
                INSERT INTO boxoffice_rerank_runs (
                    run_id, recorded_at, reference_utc_iso, pool_digest,
                    bias_model_version, bias_model_digest, policy_digest,
                    status, selected_count, ood_rejected_count, quarantined_count,
                    budget_conserved, quota_conserved, tier_dist_json, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.run_id,
                    entry.recorded_at,
                    entry.reference_utc_iso,
                    entry.pool_digest,
                    entry.bias_model_version,
                    entry.bias_model_digest,
                    entry.policy_digest,
                    entry.status,
                    entry.selected_count,
                    entry.ood_rejected_count,
                    entry.quarantined_count,
                    1 if entry.budget_conserved else 0,
                    1 if entry.quota_conserved else 0,
                    json.dumps(dict(entry.tier_distribution), ensure_ascii=False, sort_keys=True),
                    json.dumps(entry.as_record(), ensure_ascii=False, sort_keys=True),
                ),
            )
            floor_by_ticket: dict[str, str] = {}
            slot_by_ticket: dict[str, int] = {}
            ranked_ips: dict[str, float] = {}
            for ticket in ticket_snapshot:
                ticket_id = str(ticket["ticket_id"])
                floor_by_ticket[ticket_id] = str(ticket.get("floor", ""))
                slot_by_ticket[ticket_id] = int(ticket.get("exposure_slot", 1))
            for seat in rerank_outcome.ranked_seats:
                ranked_ips[seat.ticket_id] = float(seat.ips_multiplier)
            conn.execute(
                """
                INSERT OR REPLACE INTO rerank_receipt_basis (
                    run_id, bias_model_version, bias_model_digest, floor_by_ticket_json,
                    slot_by_ticket_json, ranked_ips_json, ticket_snapshot_json, policy_digest,
                    reference_utc_iso, pool_digest, top_k, strict_caps, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.run_id,
                    bias_snapshot.model_version,
                    bias_snapshot.model_digest,
                    json.dumps(floor_by_ticket, ensure_ascii=False, sort_keys=True),
                    json.dumps(slot_by_ticket, ensure_ascii=False, sort_keys=True),
                    json.dumps(ranked_ips, ensure_ascii=False, sort_keys=True),
                    json.dumps(list(ticket_snapshot), ensure_ascii=False, sort_keys=True),
                    rerank_outcome.policy_digest,
                    reference_utc_iso,
                    pool_digest,
                    int(top_k),
                    1 if strict_caps else 0,
                    recorded_at,
                ),
            )
            conn.commit()
            return entry
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def append_rerank_run(
        self,
        *,
        reference_utc_iso: str,
        pool_digest: str,
        bias_snapshot: BiasModelSnapshot,
        rerank_outcome: RerankOutcome,
        budget_plan: BudgetAllocationPlan,
        quota_plan: IntegerQuotaPlan,
        quarantined_count: int,
        run_id: str | None = None,
    ) -> RankingLedgerEntry:
        resolved_run_id = run_id or f"BOX-{uuid.uuid4().hex[:12].upper()}"
        recorded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        full_payload = {
            "rerank": rerank_outcome.as_record(),
            "budget_allocation": budget_plan.as_record(),
            "quota_allocation": quota_plan.as_record(),
        }
        entry = RankingLedgerEntry(
            run_id=resolved_run_id,
            recorded_at=recorded_at,
            reference_utc_iso=reference_utc_iso,
            pool_digest=pool_digest,
            bias_model_version=bias_snapshot.model_version,
            bias_model_digest=bias_snapshot.model_digest,
            policy_digest=rerank_outcome.policy_digest,
            status=rerank_outcome.status.value,
            selected_count=len(rerank_outcome.ranked_seats),
            ood_rejected_count=len(rerank_outcome.ood_rejected_ids),
            quarantined_count=int(quarantined_count),
            budget_conserved=budget_plan.conserved,
            quota_conserved=quota_plan.conserved,
            tier_distribution=dict(rerank_outcome.tier_distribution),
            payload=full_payload,
        )

        conn = self._open_db()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO boxoffice_rerank_runs (
                        run_id, recorded_at, reference_utc_iso, pool_digest,
                        bias_model_version, bias_model_digest, policy_digest,
                        status, selected_count, ood_rejected_count, quarantined_count,
                        budget_conserved, quota_conserved, tier_dist_json, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.run_id,
                        entry.recorded_at,
                        entry.reference_utc_iso,
                        entry.pool_digest,
                        entry.bias_model_version,
                        entry.bias_model_digest,
                        entry.policy_digest,
                        entry.status,
                        entry.selected_count,
                        entry.ood_rejected_count,
                        entry.quarantined_count,
                        1 if entry.budget_conserved else 0,
                        1 if entry.quota_conserved else 0,
                        json.dumps(dict(entry.tier_distribution), ensure_ascii=False, sort_keys=True),
                        json.dumps(entry.as_record(), ensure_ascii=False, sort_keys=True),
                    ),
                )
        finally:
            conn.close()
        return entry

    def fetch_run(self, run_id: str) -> dict[str, object] | None:
        conn = self._open_db()
        try:
            row = conn.execute(
                "SELECT payload_json FROM boxoffice_rerank_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return json.loads(str(row["payload_json"])) if row is not None else None
        finally:
            conn.close()

    def recent_runs(self, *, limit: int = 15) -> list[dict[str, object]]:
        conn = self._open_db()
        try:
            rows = conn.execute(
                """
                SELECT payload_json FROM boxoffice_rerank_runs
                ORDER BY recorded_at DESC, run_id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [json.loads(str(row["payload_json"])) for row in rows]
        finally:
            conn.close()

    def overview(self) -> TraceOverview:
        conn = self._open_db()
        try:
            mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            total_runs = int(conn.execute("SELECT COUNT(*) FROM boxoffice_rerank_runs").fetchone()[0])
            total_bias = int(conn.execute("SELECT COUNT(*) FROM propensity_version_archive").fetchone()[0])
            max_v_row = conn.execute("SELECT MAX(model_version) FROM propensity_version_archive").fetchone()
            latest_v = int(max_v_row[0]) if max_v_row and max_v_row[0] is not None else 0
            if latest_v == 0:
                run_v = conn.execute("SELECT MAX(bias_model_version) FROM boxoffice_rerank_runs").fetchone()
                latest_v = int(run_v[0]) if run_v and run_v[0] is not None else 0
            recents = conn.execute(
                "SELECT run_id FROM boxoffice_rerank_runs ORDER BY recorded_at DESC, run_id DESC LIMIT 10"
            ).fetchall()
            return TraceOverview(
                db_path=str(self._db_path),
                journal_mode=mode,
                total_runs=total_runs,
                total_bias_snapshots=total_bias,
                latest_bias_version=latest_v,
                recent_run_ids=tuple(str(r["run_id"]) for r in recents),
            )
        finally:
            conn.close()

    def dump_atomic_json(self, destination: str | Path) -> ExportSealReceipt:
        dest_path = Path(destination)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        exported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        conn = self._open_db()
        try:
            mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            run_rows = conn.execute(
                "SELECT payload_json FROM boxoffice_rerank_runs ORDER BY recorded_at ASC, run_id ASC"
            ).fetchall()
            bias_rows = conn.execute(
                "SELECT snapshot_json FROM propensity_version_archive ORDER BY model_version ASC"
            ).fetchall()
            erratum_rows = conn.execute(
                """
                SELECT order_id, status, expected_version, from_model_version, to_model_version,
                       slot_updates_json, affected_floors_json, affected_ticket_ids_json,
                       from_model_digest, to_model_digest, applied_at, applied_by, duplicate_of
                FROM erratum_work_orders ORDER BY applied_at ASC, order_id ASC
                """
            ).fetchall()
        finally:
            conn.close()

        runs = [json.loads(str(r["payload_json"])) for r in run_rows]
        bias_versions = [json.loads(str(r["snapshot_json"])) for r in bias_rows]
        erratum_orders = [
            {
                "order_id": str(r["order_id"]),
                "status": str(r["status"]),
                "expected_version": int(r["expected_version"]),
                "from_model_version": int(r["from_model_version"]),
                "to_model_version": int(r["to_model_version"]),
                "slot_updates": json.loads(str(r["slot_updates_json"])),
                "affected_floors": json.loads(str(r["affected_floors_json"])),
                "affected_ticket_ids": json.loads(str(r["affected_ticket_ids_json"])),
                "from_model_digest": str(r["from_model_digest"]),
                "to_model_digest": str(r["to_model_digest"]),
                "applied_at": str(r["applied_at"]),
                "applied_by": str(r["applied_by"]),
                "duplicate_of": (str(r["duplicate_of"]) if r["duplicate_of"] is not None else None),
            }
            for r in erratum_rows
        ]
        latest_ver = bias_versions[-1]["model_version"] if bias_versions else (
            max((int(r["bias_model_version"]) for r in runs), default=0)
        )
        ledger_body = {
            "exported_at": exported_at,
            "journal_mode": mode,
            "latest_bias_version": latest_ver,
            "propensity_versions": bias_versions,
            "erratum_orders": erratum_orders,
            "rerank_runs": runs,
        }
        seal = compute_envelope_sha256(ledger_body)
        envelope = {
            "format_tag": "concert-boxoffice-trace-v1",
            "sha256_seal": seal,
            "ledger_body": ledger_body,
        }

        fd, tmp_file = tempfile.mkstemp(dir=str(dest_path.parent), prefix=".trace_", suffix=".json.tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(envelope, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_file, dest_path)
        except Exception as exc:
            if os.path.exists(tmp_file):
                os.unlink(tmp_file)
            raise BoxOfficeTraceError("ATOMIC_EXPORT_FAILED", f"Failed to write trace JSON: {exc}") from exc

        return ExportSealReceipt(
            output_path=str(dest_path),
            exported_at=exported_at,
            run_count=len(runs),
            latest_bias_version=latest_ver,
            journal_mode=mode,
            sha256_seal=seal,
        )
