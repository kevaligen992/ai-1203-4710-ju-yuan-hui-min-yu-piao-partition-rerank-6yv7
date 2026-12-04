from __future__ import annotations

from datetime import datetime, timezone
from typing import Mapping, Sequence

from concert_seat_rerank.seat_bias_estimator import (
    BiasModelSnapshot,
    BiasRegistryError,
    PropensityRegistry,
)

from .types import (
    DebiasBasisItem,
    ErratumError,
    FloorVerdict,
    ReceiptReplayReport,
    ReceiptUsability,
    ReceiptVerdict,
    common_prefix_len,
    group_order_by_floor,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def affected_scope_from_slots(
    slot_updates: Mapping[int, float],
    floor_by_ticket: Mapping[str, str],
    slot_by_ticket: Mapping[str, int],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resolve which floors/tickets touch any corrected exposure slot."""
    corrected_slots = {int(slot) for slot in slot_updates}
    if not corrected_slots:
        raise ErratumError("EMPTY_ERRATUM_SCOPE", "An erratum order must correct at least one slot")
    affected_tickets = sorted(
        ticket_id
        for ticket_id, slot in slot_by_ticket.items()
        if int(slot) in corrected_slots
    )
    affected_floors = sorted({floor_by_ticket[t] for t in affected_tickets if t in floor_by_ticket})
    return tuple(affected_floors), tuple(affected_tickets)


def build_floor_verdicts(
    *,
    old_ranked_ticket_ids: Sequence[str],
    corrected_ranked_ticket_ids: Sequence[str],
    floor_by_ticket: Mapping[str, str],
    affected_floors: Sequence[str],
) -> tuple[FloorVerdict, ...]:
    """Compare per-floor seat order before vs. after the corrected curve.

    Floors untouched by the erratum keep their full order. Touched floors only
    keep the longest rank-identical prefix; the first diverged rank forces a
    local rerank instead of disabling the whole ticket batch.
    """
    old_by_floor = group_order_by_floor(old_ranked_ticket_ids, floor_by_ticket)
    new_by_floor = group_order_by_floor(corrected_ranked_ticket_ids, floor_by_ticket)
    affected = frozenset(affected_floors)

    verdicts: list[FloorVerdict] = []
    all_floors = sorted(frozenset(old_by_floor) | frozenset(new_by_floor))
    for floor in all_floors:
        old_order = tuple(old_by_floor.get(floor, ()))
        new_order = tuple(new_by_floor.get(floor, ()))
        if floor not in affected:
            usability = ReceiptUsability.FULLY_USABLE
            reusable = old_order
            first_diverged: int | None = None
        else:
            prefix = common_prefix_len(old_order, new_order)
            reusable = tuple(old_order[:prefix])
            if prefix == len(old_order) and old_order == new_order:
                usability = ReceiptUsability.FULLY_USABLE
                first_diverged = None
            elif prefix > 0:
                usability = ReceiptUsability.PARTIALLY_USABLE
                first_diverged = prefix + 1
            else:
                usability = ReceiptUsability.SUPERSEDED
                first_diverged = 1
        verdicts.append(
            FloorVerdict(
                floor=floor,
                usability=usability,
                old_order=old_order,
                corrected_order=new_order,
                reusable_ticket_ids=reusable,
                first_diverged_rank=first_diverged,
            )
        )
    return tuple(verdicts)


def build_receipt_verdict(
    *,
    run_id: str,
    receipt_bias_version: int,
    active_bias_version: int,
    old_ranked_ticket_ids: Sequence[str],
    corrected_ranked_ticket_ids: Sequence[str],
    floor_by_ticket: Mapping[str, str],
    affected_floors: Sequence[str],
    erratum_order_ids: Sequence[str],
    evaluated_at: str | None = None,
) -> ReceiptVerdict:
    floor_verdicts = build_floor_verdicts(
        old_ranked_ticket_ids=old_ranked_ticket_ids,
        corrected_ranked_ticket_ids=corrected_ranked_ticket_ids,
        floor_by_ticket=floor_by_ticket,
        affected_floors=affected_floors,
    )
    reusable_set: set[str] = set()
    for verdict in floor_verdicts:
        reusable_set.update(verdict.reusable_ticket_ids)
    # Preserve the original recommendation rank order on the receipt.
    reusable = [ticket_id for ticket_id in old_ranked_ticket_ids if ticket_id in reusable_set]
    superseded = [ticket_id for ticket_id in old_ranked_ticket_ids if ticket_id not in reusable_set]

    if all(v.usability is ReceiptUsability.FULLY_USABLE for v in floor_verdicts):
        overall = ReceiptUsability.FULLY_USABLE
    elif any(v.usability is ReceiptUsability.FULLY_USABLE or v.usability is ReceiptUsability.PARTIALLY_USABLE for v in floor_verdicts):
        overall = ReceiptUsability.PARTIALLY_USABLE
    else:
        overall = ReceiptUsability.SUPERSEDED

    return ReceiptVerdict(
        run_id=run_id,
        usability=overall,
        receipt_bias_version=receipt_bias_version,
        active_bias_version=active_bias_version,
        erratum_order_ids=tuple(erratum_order_ids),
        reusable_ticket_ids=tuple(reusable),
        superseded_ticket_ids=tuple(superseded),
        floor_verdicts=floor_verdicts,
        corrected_ranked_ticket_ids=tuple(corrected_ranked_ticket_ids),
        evaluated_at=evaluated_at or _utc_now(),
    )


def registry_from_snapshot(snapshot: BiasModelSnapshot) -> PropensityRegistry:
    return PropensityRegistry(
        model_version=snapshot.model_version,
        decay_gamma=snapshot.decay_gamma,
        min_propensity=snapshot.min_propensity,
        slot_propensities=dict(snapshot.slot_propensities),
        updated_by=snapshot.updated_by,
        updated_at=snapshot.updated_at,
    )


def reproduce_debias_basis(
    *,
    ranked_ticket_ids: Sequence[str],
    slot_by_ticket: Mapping[str, int],
    floor_by_ticket: Mapping[str, str],
    snapshot: BiasModelSnapshot,
) -> list[DebiasBasisItem]:
    """Recompute the exact IPS debiasing basis from an archived curve snapshot."""
    registry = registry_from_snapshot(snapshot)
    basis: list[DebiasBasisItem] = []
    for ticket_id in ranked_ticket_ids:
        slot = int(slot_by_ticket.get(ticket_id, 1))
        ips = registry.compute_ips(slot)
        basis.append(
            DebiasBasisItem(
                ticket_id=ticket_id,
                floor=floor_by_ticket.get(ticket_id, ""),
                exposure_slot=slot,
                propensity=ips.propensity,
                inverse_weight=ips.inverse_weight,
                damped_multiplier=ips.damped_multiplier,
                model_version=snapshot.model_version,
            )
        )
    return basis


def replay_receipt(
    *,
    run_id: str,
    archived_ranked_ticket_ids: Sequence[str],
    archived_ips_by_ticket: Mapping[str, float],
    slot_by_ticket: Mapping[str, int],
    floor_by_ticket: Mapping[str, str],
    snapshot: BiasModelSnapshot,
    reproduced_ranked_ticket_ids: Sequence[str],
) -> ReceiptReplayReport:
    basis = reproduce_debias_basis(
        ranked_ticket_ids=archived_ranked_ticket_ids,
        slot_by_ticket=slot_by_ticket,
        floor_by_ticket=floor_by_ticket,
        snapshot=snapshot,
    )
    order_matches = tuple(reproduced_ranked_ticket_ids) == tuple(archived_ranked_ticket_ids)
    ips_matches = all(
        abs(item.damped_multiplier - float(archived_ips_by_ticket.get(item.ticket_id, item.damped_multiplier))) < 1e-9
        for item in basis
    )
    return ReceiptReplayReport(
        run_id=run_id,
        model_version=snapshot.model_version,
        model_digest=snapshot.model_digest,
        replay_matches_receipt=order_matches and ips_matches,
        reproduced_order=tuple(reproduced_ranked_ticket_ids),
        archived_order=tuple(archived_ranked_ticket_ids),
        debias_basis=tuple(basis),
    )


def validate_slot_updates(slot_updates: Mapping[int, float]) -> dict[int, float]:
    validated: dict[int, float] = {}
    for raw_slot, raw_prob in slot_updates.items():
        slot = int(raw_slot)
        prob = float(raw_prob)
        if slot < 1 or not (0.0 < prob <= 1.0):
            raise BiasRegistryError(
                "INVALID_SLOT_PROPENSITY",
                f"Slot {slot} propensity must be in (0, 1], got {prob}",
            )
        validated[slot] = prob
    if not validated:
        raise ErratumError("EMPTY_ERRATUM_SCOPE", "An erratum order must correct at least one slot")
    return validated
