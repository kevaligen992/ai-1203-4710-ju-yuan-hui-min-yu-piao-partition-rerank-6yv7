from __future__ import annotations

from enum import Enum
from typing import Mapping, NamedTuple, Sequence, Tuple


class ErratumError(ValueError):
    """Domain error for the position-tendency curve erratum workflow."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def serialize(self) -> dict[str, object]:
        return {"error_code": self.code, "message": self.message}


class ErratumOrderStatus(str, Enum):
    APPLIED = "APPLIED"
    DUPLICATE_IGNORED = "DUPLICATE_IGNORED"


class ReceiptUsability(str, Enum):
    """How far an existing rerank recommendation can still be followed."""

    FULLY_USABLE = "FULLY_USABLE"
    PARTIALLY_USABLE = "PARTIALLY_USABLE"
    SUPERSEDED = "SUPERSEDED"


class FloorVerdict(NamedTuple):
    floor: str
    usability: ReceiptUsability
    old_order: Tuple[str, ...]
    corrected_order: Tuple[str, ...]
    # Ticket ids that keep the exact same rank on this floor and remain usable.
    reusable_ticket_ids: Tuple[str, ...]
    # First rank (1-based within the recommendation list) that diverged, when any.
    first_diverged_rank: int | None

    def as_record(self) -> dict[str, object]:
        return {
            "floor": self.floor,
            "usability": self.usability.value,
            "old_order": list(self.old_order),
            "corrected_order": list(self.corrected_order),
            "reusable_ticket_ids": list(self.reusable_ticket_ids),
            "first_diverged_rank": self.first_diverged_rank,
        }


class ErratumOrder(NamedTuple):
    order_id: str
    status: ErratumOrderStatus
    expected_version: int
    from_model_version: int
    to_model_version: int
    slot_updates: Mapping[int, float]
    affected_floors: Tuple[str, ...]
    affected_ticket_ids: Tuple[str, ...]
    from_model_digest: str
    to_model_digest: str
    applied_at: str
    applied_by: str
    duplicate_of: str | None

    def as_record(self) -> dict[str, object]:
        return {
            "order_id": self.order_id,
            "status": self.status.value,
            "expected_version": self.expected_version,
            "from_model_version": self.from_model_version,
            "to_model_version": self.to_model_version,
            "slot_updates": {str(k): round(float(v), 6) for k, v in self.slot_updates.items()},
            "affected_floors": list(self.affected_floors),
            "affected_ticket_ids": list(self.affected_ticket_ids),
            "from_model_digest": self.from_model_digest,
            "to_model_digest": self.to_model_digest,
            "applied_at": self.applied_at,
            "applied_by": self.applied_by,
            "duplicate_of": self.duplicate_of,
        }


class ReceiptVerdict(NamedTuple):
    run_id: str
    usability: ReceiptUsability
    receipt_bias_version: int
    active_bias_version: int
    erratum_order_ids: Tuple[str, ...]
    reusable_ticket_ids: Tuple[str, ...]
    superseded_ticket_ids: Tuple[str, ...]
    floor_verdicts: Tuple[FloorVerdict, ...]
    corrected_ranked_ticket_ids: Tuple[str, ...]
    evaluated_at: str

    def as_record(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "usability": self.usability.value,
            "receipt_bias_version": self.receipt_bias_version,
            "active_bias_version": self.active_bias_version,
            "erratum_order_ids": list(self.erratum_order_ids),
            "reusable_ticket_ids": list(self.reusable_ticket_ids),
            "superseded_ticket_ids": list(self.superseded_ticket_ids),
            "floor_verdicts": [v.as_record() for v in self.floor_verdicts],
            "corrected_ranked_ticket_ids": list(self.corrected_ranked_ticket_ids),
            "evaluated_at": self.evaluated_at,
        }


class DebiasBasisItem(NamedTuple):
    ticket_id: str
    floor: str
    exposure_slot: int
    propensity: float
    inverse_weight: float
    damped_multiplier: float
    model_version: int

    def as_record(self) -> dict[str, object]:
        return {
            "ticket_id": self.ticket_id,
            "floor": self.floor,
            "exposure_slot": self.exposure_slot,
            "propensity": round(self.propensity, 6),
            "inverse_weight": round(self.inverse_weight, 6),
            "damped_multiplier": round(self.damped_multiplier, 6),
            "model_version": self.model_version,
        }


class ReceiptReplayReport(NamedTuple):
    run_id: str
    model_version: int
    model_digest: str
    replay_matches_receipt: bool
    reproduced_order: Tuple[str, ...]
    archived_order: Tuple[str, ...]
    debias_basis: Tuple[DebiasBasisItem, ...]

    def as_record(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "model_version": self.model_version,
            "model_digest": self.model_digest,
            "replay_matches_receipt": self.replay_matches_receipt,
            "reproduced_order": list(self.reproduced_order),
            "archived_order": list(self.archived_order),
            "debias_basis": [item.as_record() for item in self.debias_basis],
        }


def group_order_by_floor(
    ranked_ticket_ids: Sequence[str],
    floor_by_ticket: Mapping[str, str],
) -> dict[str, list[str]]:
    """Preserve recommendation rank order while grouping ticket ids per floor."""
    grouped: dict[str, list[str]] = {}
    for ticket_id in ranked_ticket_ids:
        floor = floor_by_ticket.get(ticket_id)
        if not floor:
            raise ErratumError(
                "UNKNOWN_TICKET_FLOOR",
                f"Ticket {ticket_id} has no floor mapping when grouping recommendation",
            )
        grouped.setdefault(floor, []).append(ticket_id)
    return grouped


def common_prefix_len(left: Sequence[str], right: Sequence[str]) -> int:
    depth = 0
    for a, b in zip(left, right):
        if a != b:
            break
        depth += 1
    return depth
