"""调度实派结算的兼容门面模块。

正式实现位于 :mod:`helium_dewar_recall.dispatch_manifest` 子包；本模块把
调度单规划器、罐号认领注册表、契约对象与对账入口按常用命名再导出，方便以
``from helium_dewar_recall.dispatch import ...`` 形式接入。
"""

from __future__ import annotations

from helium_dewar_recall.dispatch_manifest import (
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
    DispatchManifestPlanner,
    DispatchManifestService,
    DispatchOrder,
    DispatchOrderSheet,
    DispatchSettlementService,
    ExcludedCandidate,
    LedgerReconciliation,
    OrderReconciliation,
    TankClaimRegistry,
    build_dispatch_manifest,
    new_batch_id,
    reconcile_dispatch_ledger,
)

# 常见命名别名
DispatchScheduler = DispatchManifestPlanner
DispatchAllocator = DispatchManifestPlanner
DispatchSheetBuilder = DispatchManifestPlanner
LedgerReconciler = DispatchManifestPlanner
DispatchPlanner = DispatchManifestPlanner
DispatchSheet = DispatchManifest
DispatchOrderLine = DispatchOrderSheet
DispatchAssignment = AssignedTank
DispatchConflict = ContentionResolution
DispatchReconciliation = LedgerReconciliation

__all__ = [
    "AWARD_BATCH_ORDER",
    "AWARD_EMERGENCY_PRIORITY",
    "AWARD_SOLE_COMPATIBLE",
    "ASSIGN_RANK_FILL",
    "ASSIGN_RANK_PREFERRED",
    "CROSS_DEPOT_TRANSFER",
    "EXCLUDE_CONNECTOR_MISMATCH",
    "GAP_NO_COMPATIBLE_VESSEL",
    "GAP_POOL_EXHAUSTED",
    "LEDGER_DECISION_DISPATCHED",
    "LEDGER_DECISION_SHORTFALL",
    "AssignedTank",
    "ContentionResolution",
    "ContestantEvidence",
    "DispatchCandidate",
    "DispatchManifest",
    "DispatchManifestPlanner",
    "DispatchManifestService",
    "DispatchOrder",
    "DispatchOrderSheet",
    "DispatchSettlementService",
    "ExcludedCandidate",
    "LedgerReconciliation",
    "OrderReconciliation",
    "TankClaimRegistry",
    "build_dispatch_manifest",
    "reconcile_dispatch_ledger",
    "new_batch_id",
    "DispatchScheduler",
    "DispatchAllocator",
    "DispatchSheetBuilder",
    "LedgerReconciler",
    "DispatchPlanner",
    "DispatchSheet",
    "DispatchOrderLine",
    "DispatchAssignment",
    "DispatchConflict",
    "DispatchReconciliation",
]
