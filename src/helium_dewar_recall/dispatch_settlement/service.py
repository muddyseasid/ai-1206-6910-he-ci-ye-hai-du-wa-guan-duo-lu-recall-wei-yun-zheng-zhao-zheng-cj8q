"""兼容垫片：真实实现见 :mod:`helium_dewar_recall.dispatch_manifest.service`。"""

from helium_dewar_recall.dispatch_manifest.service import (  # noqa: F401
    DispatchManifestPlanner,
    DispatchManifestService,
    DispatchSettlementService,
    TankClaimRegistry,
    _PlanContext,
    _AssignRecord,
    build_dispatch_manifest,
    new_batch_id,
    reconcile_dispatch_ledger,
    utc_iso_now,
)

DispatchSettlementPlanner = DispatchManifestPlanner
DispatchScheduler = DispatchManifestPlanner
DispatchAllocator = DispatchManifestPlanner
LedgerReconciler = DispatchManifestPlanner
