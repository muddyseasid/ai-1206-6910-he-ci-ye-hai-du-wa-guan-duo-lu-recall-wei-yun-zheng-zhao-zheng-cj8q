"""调度单（逐单实派罐号 + 缺口）与放行台账实派对账契约。

业务背景：核磁液氦补液调度把每张订单经三路异构召回 + 危运核验 + IPS 排序
得到的杜瓦罐候选按单融合为该单的总配额候选池。批量调度时：

- 调度单必须逐单列出 ``实派罐号`` 与 ``缺口``（``requested - assigned``）；
- 同批并发订单共享同一物理罐池，同一只罐在整批中只能被一张订单领走；
- 每只罐的接口/容积/证照/蒸发核验只对 ``本单`` 有效，接口不符的罐即使通过
  别单核验也不得冲抵本单缺口；
- 两单争同一只罐时，结合急诊等级与排序中的替代罐决定 award 归属以及是否
  跨仓调剂；
- 同院两张订单以 ``request_id`` 为结算键各自结算。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# 决策 / 原因码（与 docs/SPEC.md 原因码表风格保持一致，全部大写蛇形）
# ---------------------------------------------------------------------------

#: 按本单排序首位（最高偏好）直接实派
ASSIGN_RANK_PREFERRED = "RANK_PREFERRED"
#: 按排序顺位补位实派（非首位偏好）
ASSIGN_RANK_FILL = "RANK_FILL"
#: 争罐仲裁后，把争议罐判给无替代的唯一可接订单（唯一兼容保护）
AWARD_SOLE_COMPATIBLE = "AWARD_SOLE_COMPATIBLE"
#: 争罐仲裁后按急诊等级/批次顺序判给更高优先级订单
AWARD_EMERGENCY_PRIORITY = "AWARD_EMERGENCY_PRIORITY"
#: 争罐仲裁后按批次确定性顺序归属（同急诊等级平局）
AWARD_BATCH_ORDER = "AWARD_BATCH_ORDER"
#: 争罐仲裁失败：争议罐保留给在先持有人，挑战单改取替代罐
CONTEST_KEEP_INCUMBENT = "CONTEST_KEEP_INCUMBENT"
#: 被挤出的订单改派排序中的替代罐（可能跨仓）
REROUTE_ALTERNATIVE = "REROUTE_ALTERNATIVE"
#: 跨仓调剂标记（assignment / resolution 上的布尔位对应原因码）
CROSS_DEPOT_TRANSFER = "CROSS_DEPOT_TRANSFER"
#: 本单无任何可用兼容罐，缺口全额挂账
GAP_NO_COMPATIBLE_VESSEL = "GAP_NO_COMPATIBLE_VESSEL"
#: 罐池被同批订单领尽，本单仍有缺口
GAP_POOL_EXHAUSTED = "GAP_POOL_EXHAUSTED"
#: 接口不符，禁止冲抵本单缺口
EXCLUDE_CONNECTOR_MISMATCH = "CONNECTOR_MISMATCH"

#: 台账中“实派放行”记录的决策名
LEDGER_DECISION_DISPATCHED = "DISPATCHED"
#: 台账中“缺口挂账”记录的决策名
LEDGER_DECISION_SHORTFALL = "DISPATCH_SHORTFALL"


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class DispatchOrder:
    """一张调度订单（结算单元 = ``request_id``；同院多单各自独立）。"""

    request_id: str
    hospital_code: str
    hospital_name: str = ""
    emergency_tier: int = 2
    target_depot_id: str = ""
    region_code: str = ""
    requested_vessels: int = 1
    batch_index: int = 0
    connector_std: str = ""
    volume_liters: float | None = None
    notes: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], batch_index: int = 0) -> "DispatchOrder":
        request_id = _as_str(raw.get("request_id")) or f"REQ-{batch_index + 1:04d}"
        tier = _as_int(raw.get("emergency_tier", 2), 2)
        return cls(
            request_id=request_id,
            hospital_code=_as_str(raw.get("hospital_code") or raw.get("hospital_id")),
            hospital_name=_as_str(raw.get("hospital_name")),
            emergency_tier=max(1, min(3, tier)),
            target_depot_id=_as_str(raw.get("target_depot_id") or raw.get("depot_id")).upper(),
            region_code=_as_str(raw.get("region_code")).upper(),
            requested_vessels=max(0, _as_int(raw.get("requested_vessels", 1), 1)),
            batch_index=_as_int(raw.get("batch_index"), batch_index),
            connector_std=_as_str(raw.get("connector_std") or raw.get("connector_raw")).upper(),
            volume_liters=(
                _as_float(raw["volume_liters"]) if raw.get("volume_liters") is not None else None
            ),
            notes=_as_str(raw.get("notes")),
        )

    @property
    def priority_key(self) -> tuple[int, int, str]:
        """急诊等级越小越紧急（1 最急）；同等级按批次顺序、再按单号确定性兜底。"""
        return (self.emergency_tier, self.batch_index, self.request_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "hospital_code": self.hospital_code,
            "hospital_name": self.hospital_name,
            "emergency_tier": self.emergency_tier,
            "target_depot_id": self.target_depot_id,
            "region_code": self.region_code,
            "requested_vessels": self.requested_vessels,
            "batch_index": self.batch_index,
            "connector_std": self.connector_std,
            "volume_liters": self.volume_liters,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class DispatchCandidate:
    """某张订单自己的排序候选罐（已按该单核验；``eligible=False`` 为被本单 gate 拦截项）。

    候选的偏好顺序由 ``rank_position``（IPS 精排名次，1 为最优）决定；
    直接构造时若没有名次，则退化为 ``distance_km`` 就近、再按罐号字典序。
    """

    dewar_id: str
    rank_position: int = 0
    depot_id: str = ""
    region_code: str = ""
    connector_std: str = ""
    volume_liters: float = 0.0
    distance_km: float = 0.0
    score: float = 0.0
    daily_boiloff_pct: float = 0.0
    purity_pct: float = 0.0
    permit_id: str = ""
    eligible: bool = True
    gate_passed: bool = True
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "DispatchCandidate":
        reasons = raw.get("reasons") or raw.get("isolation_reasons") or ()
        if isinstance(reasons, str):
            reasons = (reasons,)
        return cls(
            dewar_id=_as_str(raw["dewar_id"]),
            rank_position=_as_int(raw.get("rank_position"), 0),
            depot_id=_as_str(raw.get("depot_id")).upper(),
            region_code=_as_str(raw.get("region_code")).upper(),
            connector_std=_as_str(raw.get("connector_std")).upper(),
            volume_liters=_as_float(raw.get("volume_liters")),
            distance_km=_as_float(raw.get("distance_km")),
            score=_as_float(raw.get("score") or raw.get("debiased_score") or raw.get("fused_score")),
            daily_boiloff_pct=_as_float(raw.get("daily_boiloff_pct") or raw.get("effective_boiloff_pct")),
            purity_pct=_as_float(raw.get("purity_pct")),
            permit_id=_as_str(raw.get("permit_id") or raw.get("active_permit_id")),
            eligible=bool(raw.get("eligible", raw.get("passed", True))),
            gate_passed=bool(raw.get("gate_passed", raw.get("passed", True))),
            reasons=tuple(str(r) for r in reasons),
        )

    @property
    def preference_key(self) -> tuple[int, float, str]:
        # rank_position <= 0 表示没有精排名次，用一个很大的名次退到就近排序之前？
        # 约定：调用方（service_bus）总会传入 rank_position；裸构造时以距离为准。
        rank = self.rank_position if self.rank_position > 0 else 10**6
        return (rank, round(self.distance_km, 6), self.dewar_id)

    def is_cross_depot(self, target_depot_id: str) -> bool:
        target = (target_depot_id or "").strip().upper()
        return bool(target) and bool(self.depot_id) and self.depot_id != target

    def to_dict(self) -> dict[str, Any]:
        return {
            "dewar_id": self.dewar_id,
            "rank_position": self.rank_position,
            "depot_id": self.depot_id,
            "region_code": self.region_code,
            "connector_std": self.connector_std,
            "volume_liters": self.volume_liters,
            "distance_km": self.distance_km,
            "score": round(self.score, 8),
            "daily_boiloff_pct": self.daily_boiloff_pct,
            "purity_pct": self.purity_pct,
            "permit_id": self.permit_id,
            "eligible": self.eligible,
            "gate_passed": self.gate_passed,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class AssignedTank:
    """调度单上的一行“实派罐号”。"""

    dewar_id: str
    request_id: str
    assignment_seq: int
    depot_id: str
    region_code: str
    connector_std: str
    volume_liters: float
    distance_km: float
    rank_position: int | None
    score: float
    cross_depot: bool
    decision_code: str
    contest_id: str | None
    permit_id: str
    daily_boiloff_pct: float
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "assignment_seq": self.assignment_seq,
            "dewar_id": self.dewar_id,
            "request_id": self.request_id,
            "depot_id": self.depot_id,
            "region_code": self.region_code,
            "connector_std": self.connector_std,
            "volume_liters": self.volume_liters,
            "distance_km": self.distance_km,
            "rank_position": self.rank_position,
            "debiased_score": round(self.score, 8),
            "cross_depot_transfer": self.cross_depot,
            "decision_code": self.decision_code,
            "contest_id": self.contest_id,
            "permit_id": self.permit_id,
            "daily_boiloff_pct": round(self.daily_boiloff_pct, 4),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ContestantEvidence:
    """争罐双方在仲裁时刻的替代罐证据（来自该单自己的排序列表）。"""

    request_id: str
    hospital_code: str
    emergency_tier: int
    batch_index: int
    held_dewar_ids: tuple[str, ...]
    ranked_candidate_count: int
    sole_compatible_option: bool
    remaining_option_count: int
    viable_alternatives: tuple[str, ...]
    best_alternative_id: str | None
    best_alternative_depot_id: str | None
    best_alternative_cross_depot: bool
    ranked_alternatives: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "hospital_code": self.hospital_code,
            "emergency_tier": self.emergency_tier,
            "batch_index": self.batch_index,
            "held_dewar_ids": list(self.held_dewar_ids),
            "ranked_candidate_count": self.ranked_candidate_count,
            "sole_compatible_option": self.sole_compatible_option,
            "remaining_option_count": self.remaining_option_count,
            "viable_alternatives": list(self.viable_alternatives),
            "best_alternative_id": self.best_alternative_id,
            "best_alternative_depot_id": self.best_alternative_depot_id,
            "best_alternative_cross_depot": self.best_alternative_cross_depot,
            "ranked_alternatives": [dict(item) for item in self.ranked_alternatives],
        }


@dataclass(frozen=True)
class ContentionResolution:
    """两只订单争同一只罐的仲裁结论（含是否跨仓调剂与替代罐改派）。"""

    contest_id: str
    dewar_id: str
    depot_id: str
    challenger_request_id: str
    incumbent_request_id: str
    winner_request_id: str
    loser_request_id: str
    decision_code: str
    rule: str
    cross_depot_transfer: bool
    rerouted_request_id: str | None
    rerouted_dewar_id: str | None
    reroute_depot_id: str | None
    reroute_cross_depot: bool
    loser_shortfall: bool
    claimants: tuple[ContestantEvidence, ContestantEvidence]

    def to_dict(self) -> dict[str, Any]:
        return {
            "contest_id": self.contest_id,
            "dewar_id": self.dewar_id,
            "depot_id": self.depot_id,
            "challenger_request_id": self.challenger_request_id,
            "incumbent_request_id": self.incumbent_request_id,
            "winner_request_id": self.winner_request_id,
            "loser_request_id": self.loser_request_id,
            "decision_code": self.decision_code,
            "rule": self.rule,
            "cross_depot_transfer": self.cross_depot_transfer,
            "rerouted_request_id": self.rerouted_request_id,
            "rerouted_dewar_id": self.rerouted_dewar_id,
            "reroute_depot_id": self.reroute_depot_id,
            "reroute_cross_depot": self.reroute_cross_depot,
            "loser_shortfall": self.loser_shortfall,
            "claimants": [c.to_dict() for c in self.claimants],
        }


@dataclass(frozen=True)
class ExcludedCandidate:
    """未进入本单实派池的候选（典型：接口不符 / 证照 / 蒸发拦截），仅作对账留痕。"""

    dewar_id: str
    depot_id: str
    connector_std: str
    rank_position: int
    reasons: tuple[str, ...]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "dewar_id": self.dewar_id,
            "depot_id": self.depot_id,
            "connector_std": self.connector_std,
            "rank_position": self.rank_position,
            "reasons": list(self.reasons),
            "note": self.note,
        }


@dataclass(frozen=True)
class DispatchOrderSheet:
    """调度单中的一张订单行：配额、逐只实派罐号、缺口与结算状态。"""

    order: DispatchOrder
    assigned: tuple[AssignedTank, ...]
    excluded_candidates: tuple[ExcludedCandidate, ...]
    contentions: tuple[str, ...]
    merged_recall_candidate_count: int
    eligible_candidate_count: int

    @property
    def request_id(self) -> str:
        return self.order.request_id

    @property
    def hospital_code(self) -> str:
        return self.order.hospital_code

    @property
    def requested_vessels(self) -> int:
        return self.order.requested_vessels

    @property
    def assigned_count(self) -> int:
        return len(self.assigned)

    @property
    def assigned_dewar_ids(self) -> list[str]:
        return [item.dewar_id for item in self.assigned]

    @property
    def shortfall_vessels(self) -> int:
        return max(0, self.order.requested_vessels - len(self.assigned))

    @property
    def cross_depot_count(self) -> int:
        return sum(1 for item in self.assigned if item.cross_depot)

    @property
    def fulfillment_status(self) -> str:
        if self.assigned_count == 0:
            return "UNFULFILLED"
        if self.shortfall_vessels > 0:
            return "PARTIAL"
        return "FULFILLED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.order.request_id,
            "hospital_code": self.order.hospital_code,
            "hospital_name": self.order.hospital_name,
            "emergency_tier": self.order.emergency_tier,
            "region_code": self.order.region_code,
            "target_depot_id": self.order.target_depot_id,
            "connector_std": self.order.connector_std,
            "volume_liters": self.order.volume_liters,
            "quota_vessels": self.order.requested_vessels,
            "requested_vessels": self.order.requested_vessels,
            "assigned_count": self.assigned_count,
            "assigned_dewar_ids": self.assigned_dewar_ids,
            "actual_dewar_ids": self.assigned_dewar_ids,
            "dispatched_dewar_ids": self.assigned_dewar_ids,
            "shortfall_vessels": self.shortfall_vessels,
            "gap_vessels": self.shortfall_vessels,
            "shortfall": self.shortfall_vessels,
            "fulfillment_status": self.fulfillment_status,
            "cross_depot_count": self.cross_depot_count,
            "merged_recall_candidate_count": self.merged_recall_candidate_count,
            "eligible_candidate_count": self.eligible_candidate_count,
            "contention_ids": list(self.contentions),
            "assigned_tanks": [item.to_dict() for item in self.assigned],
            "excluded_candidates": [item.to_dict() for item in self.excluded_candidates],
            "settlement_key": self.order.request_id,
            "settled_separately": True,
        }


@dataclass(frozen=True)
class DispatchManifest:
    """整批调度单：逐单实派 + 争罐仲裁 + 全局不变式自检。"""

    batch_id: str
    generated_at: str
    check_utc: str | None
    config_hash: str
    sheets: tuple[DispatchOrderSheet, ...]
    contentions: tuple[ContentionResolution, ...]
    claims: Mapping[str, str]
    total_requested: int
    total_assigned: int
    total_shortfall: int
    cross_depot_assignment_count: int
    invariants: dict[str, bool]
    status_code: str

    def sheet_by_request(self, request_id: str) -> DispatchOrderSheet | None:
        for sheet in self.sheets:
            if sheet.request_id == request_id:
                return sheet
        return None

    def assignment_pairs(self) -> set[tuple[str, str]]:
        return {
            (sheet.request_id, tank.dewar_id)
            for sheet in self.sheets
            for tank in sheet.assigned
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "generated_at": self.generated_at,
            "check_utc": self.check_utc,
            "config_hash": self.config_hash,
            "status_code": self.status_code,
            "total_orders": len(self.sheets),
            "total_requested_vessels": self.total_requested,
            "total_assigned_vessels": self.total_assigned,
            "total_shortfall_vessels": self.total_shortfall,
            "total_gap_vessels": self.total_shortfall,
            "unique_assigned_tank_count": len(self.claims),
            "cross_depot_assignment_count": self.cross_depot_assignment_count,
            "contention_count": len(self.contentions),
            "claims": dict(self.claims),
            "invariants": dict(self.invariants),
            "orders": [sheet.to_dict() for sheet in self.sheets],
            "dispatch_sheets": [sheet.to_dict() for sheet in self.sheets],
            "contention_resolutions": [c.to_dict() for c in self.contentions],
        }


@dataclass(frozen=True)
class OrderReconciliation:
    request_id: str
    hospital_code: str
    expected_dewar_ids: tuple[str, ...]
    ledger_dewar_ids: tuple[str, ...]
    matched_dewar_ids: tuple[str, ...]
    manifest_only: tuple[str, ...]
    ledger_only: tuple[str, ...]
    balanced: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "hospital_code": self.hospital_code,
            "expected_dewar_ids": list(self.expected_dewar_ids),
            "ledger_dewar_ids": list(self.ledger_dewar_ids),
            "matched_dewar_ids": list(self.matched_dewar_ids),
            "manifest_only": list(self.manifest_only),
            "ledger_only": list(self.ledger_only),
            "balanced": self.balanced,
        }


@dataclass(frozen=True)
class LedgerReconciliation:
    """调度单实派结果与放行台账 DISPATCHED 记录的逐单对账。"""

    batch_id: str | None
    balanced: bool
    manifest_assignment_count: int
    ledger_dispatch_count: int
    matched_count: int
    manifest_only_pairs: tuple[dict[str, str], ...]
    ledger_only_pairs: tuple[dict[str, str], ...]
    orders: tuple[OrderReconciliation, ...]
    hash_chain_valid: bool | None
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "balanced": self.balanced,
            "reconciled": self.balanced,
            "manifest_assignment_count": self.manifest_assignment_count,
            "ledger_dispatch_count": self.ledger_dispatch_count,
            "matched_count": self.matched_count,
            "manifest_only": [dict(pair) for pair in self.manifest_only_pairs],
            "ledger_only": [dict(pair) for pair in self.ledger_only_pairs],
            "per_order": [row.to_dict() for row in self.orders],
            "orders": [row.to_dict() for row in self.orders],
            "hash_chain_valid": self.hash_chain_valid,
            "notes": list(self.notes),
        }
