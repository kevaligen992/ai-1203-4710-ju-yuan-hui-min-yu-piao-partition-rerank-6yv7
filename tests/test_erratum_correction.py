from __future__ import annotations

import unittest

from concert_seat_rerank.erratum_correction import (
    ErratumError,
    ReceiptUsability,
    affected_scope_from_slots,
    build_receipt_verdict,
    registry_from_snapshot,
    reproduce_debias_basis,
    validate_slot_updates,
)
from concert_seat_rerank.seat_bias_estimator import BiasRegistryError, PropensityRegistry


def _floor_map() -> dict[str, str]:
    return {
        "F1-A": "F1_STALLS",
        "F1-B": "F1_STALLS",
        "F1-C": "F1_STALLS",
        "F2-A": "F2_DRESS",
        "F2-B": "F2_DRESS",
    }


def _slot_map() -> dict[str, int]:
    return {"F1-A": 1, "F1-B": 2, "F1-C": 3, "F2-A": 8, "F2-B": 6}


class TestErratumDomain(unittest.TestCase):
    def test_affected_scope_resolves_floors_and_tickets_from_slots(self) -> None:
        floors, tickets = affected_scope_from_slots(
            {2: 0.30},
            floor_by_ticket=_floor_map(),
            slot_by_ticket=_slot_map(),
        )
        self.assertEqual(floors, ("F1_STALLS",))
        self.assertEqual(tickets, ("F1-B",))

    def test_affected_scope_can_span_multiple_floors(self) -> None:
        floors, tickets = affected_scope_from_slots(
            {2: 0.30, 8: 0.09},
            floor_by_ticket=_floor_map(),
            slot_by_ticket=_slot_map(),
        )
        self.assertEqual(list(floors), ["F1_STALLS", "F2_DRESS"])
        self.assertEqual(set(tickets), {"F1-B", "F2-A"})

    def test_empty_erratum_scope_rejected(self) -> None:
        with self.assertRaises(ErratumError) as ctx:
            affected_scope_from_slots({}, floor_by_ticket=_floor_map(), slot_by_ticket=_slot_map())
        self.assertEqual(ctx.exception.code, "EMPTY_ERRATUM_SCOPE")

    def test_validate_slot_updates_bounds(self) -> None:
        with self.assertRaises(BiasRegistryError):
            validate_slot_updates({0: 0.5})
        with self.assertRaises(BiasRegistryError):
            validate_slot_updates({3: 1.2})
        self.assertEqual(validate_slot_updates({3: 0.5}), {3: 0.5})

    def test_verdict_unaffected_floor_fully_usable_even_when_other_floor_changes(self) -> None:
        # Correction touches F1 only; F2 keeps its full order.
        verdict = build_receipt_verdict(
            run_id="BOX-1",
            receipt_bias_version=5,
            active_bias_version=6,
            old_ranked_ticket_ids=["F1-A", "F2-A", "F1-B", "F2-B"],
            corrected_ranked_ticket_ids=["F1-B", "F2-A", "F1-A", "F2-B"],
            floor_by_ticket=_floor_map(),
            affected_floors=["F1_STALLS"],
            erratum_order_ids=["ERR-1"],
        )
        self.assertEqual(verdict.usability, ReceiptUsability.PARTIALLY_USABLE)
        by_floor = {v.floor: v for v in verdict.floor_verdicts}
        self.assertEqual(by_floor["F2_DRESS"].usability, ReceiptUsability.FULLY_USABLE)
        self.assertEqual(by_floor["F2_DRESS"].reusable_ticket_ids, ("F2-A", "F2-B"))
        self.assertEqual(by_floor["F1_STALLS"].usability, ReceiptUsability.SUPERSEDED)
        # F2 seats stay listable while only F1 needs a local rerank.
        self.assertIn("F2-A", verdict.reusable_ticket_ids)
        self.assertIn("F2-B", verdict.reusable_ticket_ids)
        self.assertEqual(set(verdict.superseded_ticket_ids), {"F1-A", "F1-B"})

    def test_verdict_partial_prefix_remains_usable_on_touched_floor(self) -> None:
        verdict = build_receipt_verdict(
            run_id="BOX-2",
            receipt_bias_version=5,
            active_bias_version=6,
            old_ranked_ticket_ids=["F1-A", "F1-B", "F1-C"],
            corrected_ranked_ticket_ids=["F1-A", "F1-C", "F1-B"],
            floor_by_ticket=_floor_map(),
            affected_floors=["F1_STALLS"],
            erratum_order_ids=["ERR-1"],
        )
        by_floor = {v.floor: v for v in verdict.floor_verdicts}
        f1 = by_floor["F1_STALLS"]
        self.assertEqual(f1.usability, ReceiptUsability.PARTIALLY_USABLE)
        self.assertEqual(f1.reusable_ticket_ids, ("F1-A",))
        self.assertEqual(f1.first_diverged_rank, 2)
        self.assertEqual(verdict.reusable_ticket_ids, ("F1-A",))

    def test_verdict_fully_usable_when_correction_does_not_change_order(self) -> None:
        verdict = build_receipt_verdict(
            run_id="BOX-3",
            receipt_bias_version=5,
            active_bias_version=6,
            old_ranked_ticket_ids=["F1-A", "F2-A"],
            corrected_ranked_ticket_ids=["F1-A", "F2-A"],
            floor_by_ticket=_floor_map(),
            affected_floors=["F1_STALLS"],
            erratum_order_ids=["ERR-1"],
        )
        self.assertEqual(verdict.usability, ReceiptUsability.FULLY_USABLE)
        self.assertEqual(set(verdict.reusable_ticket_ids), {"F1-A", "F2-A"})
        self.assertEqual(verdict.superseded_ticket_ids, ())

    def test_reproduced_ips_basis_tracks_archived_curve(self) -> None:
        registry = PropensityRegistry(model_version=5, slot_propensities={1: 1.0, 2: 0.64})
        snapshot = registry.snapshot()
        rebuilt = registry_from_snapshot(snapshot)
        self.assertEqual(rebuilt.model_version, 5)
        basis = reproduce_debias_basis(
            ranked_ticket_ids=["F1-A", "F1-B"],
            slot_by_ticket=_slot_map(),
            floor_by_ticket=_floor_map(),
            snapshot=snapshot,
        )
        self.assertEqual([b.ticket_id for b in basis], ["F1-A", "F1-B"])
        self.assertEqual([b.model_version for b in basis], [5, 5])
        self.assertAlmostEqual(basis[0].propensity, 1.0, places=9)
        # Slot 2 propensity 0.64 -> inverse 1/0.64
        self.assertAlmostEqual(basis[1].inverse_weight, 1.0 / 0.64, places=9)


if __name__ == "__main__":
    unittest.main()
