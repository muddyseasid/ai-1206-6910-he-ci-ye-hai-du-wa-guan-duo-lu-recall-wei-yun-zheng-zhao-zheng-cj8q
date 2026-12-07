"""调度单逐单实派罐号/缺口结算与放行台账实派对账子包。

公开入口：

- :class:`DispatchManifestPlanner` / :class:`DispatchManifestService`：
  按单候选融合、急诊优先争罐仲裁、跨仓调剂与全局唯一领罐。
- :class:`TankClaimRegistry`：同批并发订单的原子罐号认领注册表。
- :func:`build_dispatch_manifest` / :func:`reconcile_dispatch_ledger`：便捷函数。
- 契约对象 :class:`DispatchOrder` / :class:`DispatchCandidate` /
  :class:`DispatchOrderSheet` / :class:`DispatchManifest` /
  :class:`AssignedTank` / :class:`ContentionResolution` /
  :class:`LedgerReconciliation`。
"""

from helium_dewar_recall.dispatch_manifest.contracts import (
    AWARD_BATCH_ORDER,
    AWARD_EMERGENCY_PRIORITY,
    AWARD_SOLE_COMPATIBLE,
    ASSIGN_RANK_FILL,
    ASSIGN_RANK_PREFERRED,
    CROSS_DEPOT_TRANSFER,
    EXCLUDE_CONNECTOR_MISMATCH,
    GAP_NO_COMPATIBLE_VESSEL,
    GAP_POOL_EXHAUSTED,
    LEDGER_DECISION_DISPATCHED,
    LEDGER_DECISION_SHORTFALL,
    AssignedTank,
    ContentionResolution,
    ContestantEvidence,
    DispatchCandidate,
    DispatchManifest,
    DispatchOrder,
    DispatchOrderSheet,
    ExcludedCandidate,
    LedgerReconciliation,
    OrderReconciliation,
)
from helium_dewar_recall.dispatch_manifest.service import (
    DispatchManifestPlanner,
    DispatchManifestService,
    DispatchSettlementService,
    TankClaimRegistry,
    build_dispatch_manifest,
    new_batch_id,
    reconcile_dispatch_ledger,
    utc_iso_now as dispatch_utc_iso_now,
)

__all__ = [
    # 决策码
    "ASSIGN_RANK_PREFERRED",
    "ASSIGN_RANK_FILL",
    "AWARD_SOLE_COMPATIBLE",
    "AWARD_EMERGENCY_PRIORITY",
    "AWARD_BATCH_ORDER",
    "CROSS_DEPOT_TRANSFER",
    "EXCLUDE_CONNECTOR_MISMATCH",
    "GAP_NO_COMPATIBLE_VESSEL",
    "GAP_POOL_EXHAUSTED",
    "LEDGER_DECISION_DISPATCHED",
    "LEDGER_DECISION_SHORTFALL",
    # 服务
    "DispatchManifestPlanner",
    "DispatchManifestService",
    "DispatchSettlementService",
    "TankClaimRegistry",
    "build_dispatch_manifest",
    "reconcile_dispatch_ledger",
    "new_batch_id",
    "dispatch_utc_iso_now",
    # 契约
    "DispatchOrder",
    "DispatchCandidate",
    "AssignedTank",
    "ContentionResolution",
    "ContestantEvidence",
    "DispatchOrderSheet",
    "DispatchManifest",
    "ExcludedCandidate",
    "OrderReconciliation",
    "LedgerReconciliation",
]
