"""``dispatch_settlement`` 兼容别名包。

正式实现位于 :mod:`helium_dewar_recall.dispatch_manifest`；本包仅做再导出，
便于按“调度结算”命名引用同一套实现。
"""

from helium_dewar_recall.dispatch_manifest.contracts import *  # noqa: F401,F403
from helium_dewar_recall.dispatch_manifest.contracts import (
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
    reconcile_dispatch_ledger,
)

DispatchSettlementPlanner = DispatchManifestPlanner
DispatchScheduler = DispatchManifestPlanner

__all__ = [
    "DispatchManifestPlanner",
    "DispatchManifestService",
    "DispatchSettlementService",
    "DispatchSettlementPlanner",
    "DispatchScheduler",
    "TankClaimRegistry",
    "build_dispatch_manifest",
    "reconcile_dispatch_ledger",
    "DispatchOrder",
    "DispatchCandidate",
    "AssignedTank",
    "DispatchOrderSheet",
    "DispatchManifest",
    "ContentionResolution",
    "ContestantEvidence",
    "ExcludedCandidate",
    "OrderReconciliation",
    "LedgerReconciliation",
]
