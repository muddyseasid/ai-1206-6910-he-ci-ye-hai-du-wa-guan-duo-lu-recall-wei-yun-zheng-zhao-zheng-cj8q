"""调度单实派规划器：按单融合候选、急诊优先争罐仲裁、跨仓调剂与台账对账。

设计要点（对应业务约束）：

1. **按单配额**：每张订单只使用经 *本单* 核验通过的排序候选；多路召回候选在
   进入本规划器前已按 ``dewar_id`` 去重并经 RRF/IPS 排序融合。
2. **全局唯一领罐**：``TankClaimRegistry`` 以锁保护 ``dewar_id -> request_id``
   的原子认领；整批规划结束后同一只罐不可能出现在两张订单的实派行中。
3. **争罐仲裁**：两单争同一只罐时，先比对双方在各自排序里“当前可执行的替代
   罐”：唯一可接、无替代的一方优先保罐；否则按急诊等级（tier 越小越急）与
   批次顺序定归属；被挤出方改派排序中的最佳空闲替代罐，若替代罐位于非目标
   仓则记为跨仓调剂。
4. **缺口逐单可见**：``shortfall = requested_vessels - len(assigned)``，
   同院不同 ``request_id`` 各自成行、各自结算。
5. **台账对账**：``reconcile_ledger`` 把调度单 ``(request_id, dewar_id)``
   实派对与台账 ``DISPATCHED`` 记录逐对核对，产出 manifest_only / ledger_only。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from helium_dewar_recall.dispatch_manifest.contracts import (
    AWARD_BATCH_ORDER,
    AWARD_EMERGENCY_PRIORITY,
    AWARD_SOLE_COMPATIBLE,
    ASSIGN_RANK_FILL,
    ASSIGN_RANK_PREFERRED,
    ContentionResolution,
    ContestantEvidence,
    DispatchCandidate,
    DispatchManifest,
    DispatchOrder,
    DispatchOrderSheet,
    ExcludedCandidate,
    LEDGER_DECISION_DISPATCHED,
    LedgerReconciliation,
    OrderReconciliation,
    AssignedTank,
)


def utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_batch_id(check_utc: str | None = None) -> str:
    date_part = (check_utc or utc_iso_now())[:10].replace("-", "")
    return f"DISP-{date_part}-{uuid.uuid4().hex[:8].upper()}"


class TankClaimRegistry:
    """线程安全的罐号认领注册表：同一只罐在同一批中只能被一个订单领走。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owners: dict[str, str] = {}

    def claim(self, dewar_id: str, request_id: str) -> bool:
        """原子认领。罐空闲则归属 ``request_id`` 返回 True；已被他单认领返回 False；
        同单重复认领幂等返回 True。"""
        dewar_id = str(dewar_id)
        request_id = str(request_id)
        with self._lock:
            owner = self._owners.get(dewar_id)
            if owner is None:
                self._owners[dewar_id] = request_id
                return True
            return owner == request_id

    def owner(self, dewar_id: str) -> str | None:
        with self._lock:
            return self._owners.get(str(dewar_id))

    def release(self, dewar_id: str, request_id: str) -> bool:
        """仅当当前归属确为 ``request_id`` 时释放（争罐换罐用）。"""
        dewar_id = str(dewar_id)
        with self._lock:
            if self._owners.get(dewar_id) == str(request_id):
                del self._owners[dewar_id]
                return True
            return False

    def reassign(self, dewar_id: str, from_request_id: str, to_request_id: str) -> bool:
        """把罐从 ``from_request_id`` 原子改判给 ``to_request_id``。"""
        dewar_id = str(dewar_id)
        with self._lock:
            if self._owners.get(dewar_id) != str(from_request_id):
                return False
            self._owners[dewar_id] = str(to_request_id)
            return True

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._owners)

    def __len__(self) -> int:
        with self._lock:
            return len(self._owners)


@dataclass
class _AssignRecord:
    candidate: DispatchCandidate
    decision_code: str
    contest_id: str | None
    detail: str = ""


@dataclass
class _PlanContext:
    orders: list[DispatchOrder]
    order_by_id: dict[str, DispatchOrder]
    candidates: dict[str, list[DispatchCandidate]]
    held: dict[str, list[_AssignRecord]]
    skipped: dict[str, set[str]]
    registry: TankClaimRegistry
    contests: list[ContentionResolution]
    contest_seq: int = 0

    def next_contest_id(self) -> str:
        self.contest_seq += 1
        return f"CT-{self.contest_seq:04d}"

    def held_ids(self, request_id: str) -> set[str]:
        return {rec.candidate.dewar_id for rec in self.held[request_id]}


class DispatchManifestPlanner:
    """把逐单排序候选结算为唯一罐号分配的调度单规划器（纯标准库、确定性）。"""

    def __init__(self, protect_sole_compatible: bool = True) -> None:
        # 保留开关：False 时争罐一律按急诊优先级，不做唯一可接保护（供对照/评测）。
        self.protect_sole_compatible = bool(protect_sole_compatible)

    # ------------------------------------------------------------------ inputs
    @staticmethod
    def _normalize_orders(
        orders: Sequence[DispatchOrder | Mapping[str, Any]],
    ) -> list[DispatchOrder]:
        normalized: list[DispatchOrder] = []
        for idx, raw in enumerate(orders):
            if isinstance(raw, DispatchOrder):
                order = raw
                if not order.batch_index:
                    object.__setattr__(order, "batch_index", idx)  # frozen dataclass
                normalized.append(order)
            else:
                normalized.append(DispatchOrder.from_mapping(raw, batch_index=idx))
        return normalized

    @staticmethod
    def _normalize_candidates(
        raw_candidates: Sequence[DispatchCandidate | Mapping[str, Any]] | None,
    ) -> list[DispatchCandidate]:
        candidates: list[DispatchCandidate] = []
        for raw in raw_candidates or ():
            candidates.append(
                raw if isinstance(raw, DispatchCandidate) else DispatchCandidate.from_mapping(raw)
            )
        # 同单同罐多路召回可能重复出现：保留偏好最优的一条。
        best: dict[str, DispatchCandidate] = {}
        for cand in candidates:
            existing = best.get(cand.dewar_id)
            if existing is None or cand.preference_key < existing.preference_key:
                best[cand.dewar_id] = cand
        return sorted(best.values(), key=lambda c: c.preference_key)

    # ------------------------------------------------------------------- plan
    def plan(
        self,
        orders: Sequence[DispatchOrder | Mapping[str, Any]],
        candidates_by_request: Mapping[str, Sequence[DispatchCandidate | Mapping[str, Any]]],
        *,
        batch_id: str | None = None,
        check_utc: str | None = None,
        config_hash: str = "",
        registry: TankClaimRegistry | None = None,
        generated_at: str | None = None,
    ) -> DispatchManifest:
        input_orders = self._normalize_orders(orders)
        order_by_id = {o.request_id: o for o in input_orders}
        if len(order_by_id) != len(input_orders):
            raise ValueError(
                "DispatchOrder.request_id 必须在同一批内唯一；同院多单请使用不同 request_id"
            )

        candidates = {
            o.request_id: self._normalize_candidates(candidates_by_request.get(o.request_id, ()))
            for o in input_orders
        }
        ctx = _PlanContext(
            orders=input_orders,
            order_by_id=order_by_id,
            candidates=candidates,
            held={o.request_id: [] for o in input_orders},
            skipped={o.request_id: set() for o in input_orders},
            registry=registry or TankClaimRegistry(),
            contests=[],
        )

        # 急诊优先（tier 升序）+ 批次顺序：急单先挑本单排序里的就近好罐。
        for order in sorted(input_orders, key=lambda o: o.priority_key):
            self._fill_order(ctx, order)

        sheets = [self._build_sheet(ctx, order) for order in input_orders]
        claims = ctx.registry.snapshot()
        invariants = self._check_invariants(sheets, candidates, claims, input_orders)

        total_requested = sum(o.requested_vessels for o in input_orders)
        total_assigned = sum(sheet.assigned_count for sheet in sheets)
        total_shortfall = max(0, total_requested - total_assigned)
        cross_count = sum(sheet.cross_depot_count for sheet in sheets)
        if total_assigned == 0 and total_requested > 0:
            status = "DISPATCH_MANIFEST_UNFULFILLED"
        elif total_shortfall > 0:
            status = "DISPATCH_MANIFEST_PARTIAL_SHORTFALL"
        else:
            status = "DISPATCH_MANIFEST_COMPLETE"
        if not all(invariants.values()):
            status = "DISPATCH_MANIFEST_INVARIANT_FAILED"

        return DispatchManifest(
            batch_id=batch_id or new_batch_id(check_utc),
            generated_at=generated_at or utc_iso_now(),
            check_utc=check_utc,
            config_hash=config_hash,
            sheets=tuple(sheets),
            contentions=tuple(ctx.contests),
            claims=claims,
            total_requested=total_requested,
            total_assigned=total_assigned,
            total_shortfall=total_shortfall,
            cross_depot_assignment_count=cross_count,
            invariants=invariants,
            status_code=status,
        )

    # ------------------------------------------------------------- fill loop
    def _next_preferred(
        self,
        order: DispatchOrder,
        candidates: list[DispatchCandidate],
        held_records: list[_AssignRecord],
        skipped: set[str],
    ) -> DispatchCandidate | None:
        held_ids = {rec.candidate.dewar_id for rec in held_records}
        for cand in candidates:
            if not cand.eligible:
                continue
            if cand.dewar_id in held_ids or cand.dewar_id in skipped:
                continue
            return cand
        return None

    def _append_assignment(
        self,
        ctx: _PlanContext,
        order: DispatchOrder,
        cand: DispatchCandidate,
        code: str,
        contest_id: str | None,
        detail: str = "",
    ) -> None:
        ctx.held[order.request_id].append(
            _AssignRecord(candidate=cand, decision_code=code, contest_id=contest_id, detail=detail)
        )

    def _claim_free(
        self,
        ctx: _PlanContext,
        order: DispatchOrder,
        cand: DispatchCandidate,
        code: str,
        contest_id: str | None,
        detail: str = "",
    ) -> bool:
        if not ctx.registry.claim(cand.dewar_id, order.request_id):
            return False
        self._append_assignment(ctx, order, cand, code, contest_id, detail)
        return True

    def _fill_order(self, ctx: _PlanContext, order: DispatchOrder) -> None:
        req = order.request_id
        while len(ctx.held[req]) < order.requested_vessels:
            cand = self._next_preferred(
                order, ctx.candidates[req], ctx.held[req], ctx.skipped[req]
            )
            if cand is None:
                break
            owner = ctx.registry.owner(cand.dewar_id)
            if owner is None:
                code = ASSIGN_RANK_PREFERRED if not ctx.held[req] else ASSIGN_RANK_FILL
                self._claim_free(ctx, order, cand, code, None)
                continue
            if owner == req:  # 幂等保护
                ctx.skipped[req].add(cand.dewar_id)
                continue
            self._resolve_contention(ctx, challenger=order, contested=cand, incumbent_id=owner)

    # ----------------------------------------------------------- arbitration
    def _evidence(
        self,
        ctx: _PlanContext,
        order: DispatchOrder,
        contested_id: str,
    ) -> ContestantEvidence:
        cands = ctx.candidates[order.request_id]
        held_ids = ctx.held_ids(order.request_id)
        others = [c for c in cands if c.dewar_id != contested_id and c.eligible]
        # 本单尚未占用的剩余候选（t 本身由调用方排除）
        remaining = [c for c in others if c.dewar_id not in held_ids]
        free_alts = [c for c in remaining if ctx.registry.owner(c.dewar_id) is None]
        best_free = free_alts[0] if free_alts else None
        alt_view: list[dict[str, Any]] = []
        for cand in others[:6]:
            alt_view.append(
                {
                    "dewar_id": cand.dewar_id,
                    "rank_position": cand.rank_position,
                    "depot_id": cand.depot_id,
                    "distance_km": cand.distance_km,
                    "owned_by": ctx.registry.owner(cand.dewar_id),
                    "cross_depot": cand.is_cross_depot(order.target_depot_id),
                    "usable_now": ctx.registry.owner(cand.dewar_id) is None,
                }
            )
        return ContestantEvidence(
            request_id=order.request_id,
            hospital_code=order.hospital_code,
            emergency_tier=order.emergency_tier,
            batch_index=order.batch_index,
            held_dewar_ids=tuple(
                rec.candidate.dewar_id for rec in ctx.held[order.request_id]
            ),
            ranked_candidate_count=len([c for c in cands if c.eligible]),
            sole_compatible_option=len([c for c in cands if c.eligible]) == 1,
            remaining_option_count=len(remaining),
            viable_alternatives=tuple(c.dewar_id for c in free_alts),
            best_alternative_id=best_free.dewar_id if best_free else None,
            best_alternative_depot_id=best_free.depot_id if best_free else None,
            best_alternative_cross_depot=(
                best_free.is_cross_depot(order.target_depot_id) if best_free else False
            ),
            ranked_alternatives=tuple(alt_view),
        )

    def _candidate_of(self, ctx: _PlanContext, request_id: str, dewar_id: str) -> DispatchCandidate:
        for cand in ctx.candidates[request_id]:
            if cand.dewar_id == dewar_id:
                return cand
        raise KeyError(f"候选罐 {dewar_id} 不在订单 {request_id} 的本单排序池中")

    def _resolve_contention(
        self,
        ctx: _PlanContext,
        *,
        challenger: DispatchOrder,
        contested: DispatchCandidate,
        incumbent_id: str,
    ) -> None:
        incumbent = ctx.order_by_id[incumbent_id]
        contest_id = ctx.next_contest_id()
        ev_c = self._evidence(ctx, challenger, contested.dewar_id)
        ev_i = self._evidence(ctx, incumbent, contested.dewar_id)

        c_can_reroute = ev_c.best_alternative_id is not None
        i_can_reroute = ev_i.best_alternative_id is not None
        c_irreplaceable = not c_can_reroute  # 挑战单此刻没有任何可执行替代
        i_irreplaceable = not i_can_reroute  # 在先单若失去 t 也无法即时补位

        winner: DispatchOrder
        decision_code: str
        rule: str
        overturn: bool  # True => 把 t 从 incumbent 改判给 challenger

        if self.protect_sole_compatible and c_irreplaceable and i_can_reroute:
            # “有的医院却只有这只罐能接”：挑战单无替代，在先急诊/优先单排序里有替代。
            winner = challenger
            overturn = True
            decision_code = AWARD_SOLE_COMPATIBLE
            rule = (
                f"争议罐 {contested.dewar_id} 是订单 {challenger.request_id}（医院 {challenger.hospital_code}）"
                "当前唯一可执行兼容罐；在先订单在本单排序中存在可改派替代罐，"
                "故保唯一可接订单，在先订单改取排序替代罐（视仓别决定跨仓调剂）。"
            )
        elif self.protect_sole_compatible and i_irreplaceable and c_can_reroute:
            winner = incumbent
            overturn = False
            decision_code = AWARD_SOLE_COMPATIBLE
            rule = (
                f"争议罐 {contested.dewar_id} 是在先订单 {incumbent.request_id}（医院 {incumbent.hospital_code}）"
                "的唯一可执行兼容罐；挑战订单排序中存在替代罐，故罐保留给唯一可接的在先订单，"
                "挑战订单改取替代罐。"
            )
        else:
            # 双方替代情况相当（都有 / 都没有可执行替代）：按急诊程度与批次顺序定归属。
            c_key = challenger.priority_key
            i_key = incumbent.priority_key
            if c_key < i_key:
                winner = challenger
                overturn = True
                if challenger.emergency_tier < incumbent.emergency_tier:
                    decision_code = AWARD_EMERGENCY_PRIORITY
                    rule = (
                        f"两单争罐：挑战单 {challenger.request_id} 急诊等级 "
                        f"T{challenger.emergency_tier} 高于在先单 {incumbent.request_id} "
                        f"T{incumbent.emergency_tier}，急诊优先领 {contested.dewar_id}，"
                        "被挤出方按排序替代罐补位。"
                    )
                else:
                    decision_code = AWARD_BATCH_ORDER
                    rule = (
                        f"两单同急诊等级，按批次/单号确定性顺序把 {contested.dewar_id} 判给 "
                        f"{challenger.request_id}，另一方改取排序替代罐。"
                    )
            else:
                winner = incumbent
                overturn = False
                if incumbent.emergency_tier < challenger.emergency_tier:
                    decision_code = AWARD_EMERGENCY_PRIORITY
                    rule = (
                        f"两单争罐：在先单 {incumbent.request_id} 急诊等级 "
                        f"T{incumbent.emergency_tier} 高于挑战单 {challenger.request_id} "
                        f"T{challenger.emergency_tier}，{contested.dewar_id} 保留给急单，"
                        "挑战单按排序替代罐补位或挂缺口。"
                    )
                else:
                    decision_code = AWARD_BATCH_ORDER
                    rule = (
                        f"两单同急诊等级，按批次/单号确定性顺序把 {contested.dewar_id} 保留给在先单 "
                        f"{incumbent.request_id}，挑战单 {challenger.request_id} 改取排序替代罐。"
                    )

        rerouted_request_id: str | None = None
        rerouted_dewar_id: str | None = None
        reroute_depot_id: str | None = None
        reroute_cross = False
        loser_shortfall = False

        if not overturn:
            # 争议罐判给在先单：挑战单本批不得再次把该罐选为偏好，避免重复仲裁。
            ctx.skipped[challenger.request_id].add(contested.dewar_id)

        if overturn:
            loser = incumbent
            # 1) 把争议罐从在先单改判给挑战单
            ctx.registry.reassign(contested.dewar_id, incumbent.request_id, challenger.request_id)
            self._remove_record(ctx, incumbent.request_id, contested.dewar_id)
            self._append_assignment(
                ctx,
                challenger,
                contested,
                decision_code,
                contest_id,
                detail=f"争罐仲裁胜出：从 {incumbent.request_id} 改判",
            )
            # 2) 给被挤出的在先单补排序最佳空闲替代罐
            alt_id = ev_i.best_alternative_id
            if alt_id is not None:
                alt_cand = self._candidate_of(ctx, incumbent.request_id, alt_id)
                claimed = self._claim_free(
                    ctx, incumbent, alt_cand, _reroute_code(alt_cand), contest_id,
                    detail=f"争罐 {contest_id} 被挤出后改取排序替代罐",
                )
                if claimed:
                    rerouted_request_id = incumbent.request_id
                    rerouted_dewar_id = alt_cand.dewar_id
                    reroute_depot_id = alt_cand.depot_id
                    reroute_cross = alt_cand.is_cross_depot(incumbent.target_depot_id)
            else:
                loser_shortfall = incumbent.requested_vessels > len(ctx.held[incumbent.request_id])
        else:
            loser = challenger
            # 争议罐保留给在先单；给挑战单直接补最佳空闲替代罐
            alt_id = ev_c.best_alternative_id
            if alt_id is not None:
                alt_cand = self._candidate_of(ctx, challenger.request_id, alt_id)
                claimed = self._claim_free(
                    ctx, challenger, alt_cand, _reroute_code(alt_cand), contest_id,
                    detail=f"争罐 {contest_id} 未获争议罐，改取排序替代罐",
                )
                if claimed:
                    rerouted_request_id = challenger.request_id
                    rerouted_dewar_id = alt_cand.dewar_id
                    reroute_depot_id = alt_cand.depot_id
                    reroute_cross = alt_cand.is_cross_depot(challenger.target_depot_id)
            else:
                # 没有可执行替代：标记跳过争议罐，填充循环随后因无候选而挂缺口
                ctx.skipped[challenger.request_id].add(contested.dewar_id)
                loser_shortfall = challenger.requested_vessels > len(ctx.held[challenger.request_id])

        resolution = ContentionResolution(
            contest_id=contest_id,
            dewar_id=contested.dewar_id,
            depot_id=contested.depot_id,
            challenger_request_id=challenger.request_id,
            incumbent_request_id=incumbent.request_id,
            winner_request_id=winner.request_id,
            loser_request_id=loser.request_id,
            decision_code=decision_code,
            rule=rule,
            cross_depot_transfer=reroute_cross,
            rerouted_request_id=rerouted_request_id,
            rerouted_dewar_id=rerouted_dewar_id,
            reroute_depot_id=reroute_depot_id,
            reroute_cross_depot=reroute_cross,
            loser_shortfall=loser_shortfall,
            claimants=(ev_c, ev_i),
        )
        ctx.contests.append(resolution)

    @staticmethod
    def _remove_record(ctx: _PlanContext, request_id: str, dewar_id: str) -> None:
        ctx.held[request_id] = [
            rec for rec in ctx.held[request_id] if rec.candidate.dewar_id != dewar_id
        ]

    # ------------------------------------------------------------------ sheet
    def _build_sheet(self, ctx: _PlanContext, order: DispatchOrder) -> DispatchOrderSheet:
        cands = ctx.candidates[order.request_id]
        eligible = [c for c in cands if c.eligible]
        excluded = [
            ExcludedCandidate(
                dewar_id=c.dewar_id,
                depot_id=c.depot_id,
                connector_std=c.connector_std,
                rank_position=c.rank_position,
                reasons=c.reasons,
                note=(
                    "接口不符：该罐未通过本单连接器核验，即使通过别单核验也不得冲抵本单缺口"
                    if "CONNECTOR_MISMATCH" in c.reasons
                    else "未通过本单核验/未进入精排池，不得计入本单实派"
                ),
            )
            for c in cands
            if not c.eligible
        ]
        assigned_dtos: list[AssignedTank] = []
        for seq, record in enumerate(ctx.held[order.request_id], start=1):
            cand = record.candidate
            assigned_dtos.append(
                AssignedTank(
                    dewar_id=cand.dewar_id,
                    request_id=order.request_id,
                    assignment_seq=seq,
                    depot_id=cand.depot_id,
                    region_code=cand.region_code,
                    connector_std=cand.connector_std,
                    volume_liters=cand.volume_liters,
                    distance_km=cand.distance_km,
                    rank_position=cand.rank_position or None,
                    score=cand.score,
                    cross_depot=cand.is_cross_depot(order.target_depot_id),
                    decision_code=record.decision_code,
                    contest_id=record.contest_id,
                    permit_id=cand.permit_id,
                    daily_boiloff_pct=cand.daily_boiloff_pct,
                    detail=record.detail,
                )
            )
        contest_ids = tuple(
            dict.fromkeys(
                rec.contest_id for rec in ctx.held[order.request_id] if rec.contest_id
            )
        )
        return DispatchOrderSheet(
            order=order,
            assigned=tuple(assigned_dtos),
            excluded_candidates=tuple(excluded),
            contentions=contest_ids,
            merged_recall_candidate_count=len(cands),
            eligible_candidate_count=len(eligible),
        )

    # ------------------------------------------------------------- invariants
    @staticmethod
    def _check_invariants(
        sheets: Sequence[DispatchOrderSheet],
        candidates_by_id: Mapping[str, list[DispatchCandidate]],
        claims: Mapping[str, str],
        orders: Sequence[DispatchOrder],
    ) -> dict[str, bool]:
        assigned_ids = [tank.dewar_id for sheet in sheets for tank in sheet.assigned]
        unique_claims = len(assigned_ids) == len(set(assigned_ids)) == len(claims)
        claims_consistent = all(
            claims.get(tank.dewar_id) == sheet.request_id
            for sheet in sheets
            for tank in sheet.assigned
        )
        per_order_self_only = all(
            {tank.dewar_id for tank in sheet.assigned}
            <= {c.dewar_id for c in candidates_by_id[sheet.request_id] if c.eligible}
            for sheet in sheets
        )
        quota_respected = all(sheet.assigned_count <= sheet.requested_vessels for sheet in sheets)
        request_ids_unique = len({o.request_id for o in orders}) == len(orders)
        hospital_groups: dict[str, list[DispatchOrderSheet]] = {}
        for sheet in sheets:
            hospital_groups.setdefault(sheet.hospital_code or sheet.request_id, []).append(sheet)
        same_hospital_separate = True
        for group in hospital_groups.values():
            if len(group) > 1:
                id_sets = [{t.dewar_id for t in sheet.assigned} for sheet in group]
                for i in range(len(id_sets)):
                    for j in range(i + 1, len(id_sets)):
                        if id_sets[i] & id_sets[j]:
                            same_hospital_separate = False
        return {
            "global_unique_tank_claims": bool(unique_claims),
            "claim_owner_consistent": bool(claims_consistent),
            "each_tank_assigned_at_most_once": bool(len(assigned_ids) == len(set(assigned_ids))),
            "per_order_only_self_verified_candidates": bool(per_order_self_only),
            "quota_not_exceeded": bool(quota_respected),
            "request_ids_unique": bool(request_ids_unique),
            "same_hospital_orders_settled_separately": bool(same_hospital_separate),
        }

    # ----------------------------------------------------------- reconciliation
    def reconcile_ledger(
        self,
        manifest: DispatchManifest,
        ledger_entries: Sequence[Any],
        *,
        batch_id: str | None = None,
        hash_chain_valid: bool | None = None,
        decision: str = LEDGER_DECISION_DISPATCHED,
    ) -> LedgerReconciliation:
        """按调度单实派对与放行台账 DISPATCHED 记录逐单对账。

        ``ledger_entries`` 可传 ``LedgerEntry`` 对象或等价 Mapping；仅统计
        ``decision == DISPATCHED`` 且（指定 ``batch_id`` 时）metadata.batch_id
        匹配的记录。
        """
        wanted_batch = batch_id or manifest.batch_id
        ledger_by_request: dict[str, list[str]] = {}
        ledger_pairs: set[tuple[str, str]] = set()
        for entry in ledger_entries:
            if isinstance(entry, Mapping):
                dec = str(entry.get("decision", "")).upper()
                req_id = str(entry.get("request_id", ""))
                dewar_id = str(entry.get("dewar_id", ""))
                meta = entry.get("metadata", {}) or {}
                seq = int(entry.get("seq_no", 0) or 0)
            else:
                dec = str(getattr(entry, "decision", "")).upper()
                req_id = str(getattr(entry, "request_id", ""))
                dewar_id = str(getattr(entry, "dewar_id", ""))
                meta = getattr(entry, "metadata", {}) or {}
                seq = int(getattr(entry, "seq_no", 0) or 0)
            if dec != decision.upper() or not dewar_id or dewar_id == "NONE":
                continue
            if wanted_batch and str(meta.get("batch_id", "")) != wanted_batch:
                continue
            ledger_by_request.setdefault(req_id, []).append(dewar_id)
            ledger_pairs.add((req_id, dewar_id))
            # 保持台账顺序（调用方通常按 seq 升序传入；这里兜底排序）
            ledger_by_request[req_id].sort()

        order_rows: list[OrderReconciliation] = []
        manifest_pairs = manifest.assignment_pairs()
        manifest_only: list[dict[str, str]] = []
        for sheet in manifest.sheets:
            expected = tuple(sheet.assigned_dewar_ids)
            ledger_ids = tuple(ledger_by_request.get(sheet.request_id, ()))
            matched = tuple(d for d in expected if d in set(ledger_ids))
            m_only = tuple(d for d in expected if d not in set(ledger_ids))
            l_only = tuple(d for d in ledger_ids if d not in set(expected))
            if m_only:
                manifest_only.extend(
                    {"request_id": sheet.request_id, "hospital_code": sheet.hospital_code, "dewar_id": d}
                    for d in m_only
                )
            order_rows.append(
                OrderReconciliation(
                    request_id=sheet.request_id,
                    hospital_code=sheet.hospital_code,
                    expected_dewar_ids=expected,
                    ledger_dewar_ids=ledger_ids,
                    matched_dewar_ids=matched,
                    manifest_only=m_only,
                    ledger_only=l_only,
                    balanced=not m_only and not l_only,
                )
            )

        ledger_only_pairs = [
            {"request_id": req_id, "hospital_code": manifest.sheet_by_request(req_id).hospital_code if manifest.sheet_by_request(req_id) else "", "dewar_id": dewar_id}
            for (req_id, dewar_id) in sorted(ledger_pairs - manifest_pairs)
        ]
        balanced = (
            not manifest_only
            and not ledger_only_pairs
            and all(row.balanced for row in order_rows)
            and (hash_chain_valid is not False)
        )
        notes: list[str] = []
        if hash_chain_valid is False:
            notes.append("HASH_CHAIN_BROKEN：台账哈希链校验失败，对账结果仅供排查")
        if manifest.total_shortfall > 0:
            notes.append(
                f"本批共 {manifest.total_shortfall} 罐缺口已在调度单逐单列示，"
                "缺口不产生 DISPATCHED 放行记录，以 DISPATCH_SHORTFALL 挂账为准"
            )
        return LedgerReconciliation(
            batch_id=wanted_batch,
            balanced=balanced,
            manifest_assignment_count=manifest.total_assigned,
            ledger_dispatch_count=len(ledger_pairs),
            matched_count=len(manifest_pairs & ledger_pairs),
            manifest_only_pairs=tuple(manifest_only),
            ledger_only_pairs=tuple(ledger_only_pairs),
            orders=tuple(order_rows),
            hash_chain_valid=hash_chain_valid,
            notes=tuple(notes),
        )


def _reroute_code(cand: DispatchCandidate) -> str:
    # 跨仓替代在 AssignedTank.cross_depot 上体现；决策码统一用 REROUTE_ALTERNATIVE。
    from helium_dewar_recall.dispatch_manifest.contracts import REROUTE_ALTERNATIVE

    return REROUTE_ALTERNATIVE


# 语义别名，便于不同调用习惯引用
DispatchManifestService = DispatchManifestPlanner
DispatchSettlementService = DispatchManifestPlanner


def build_dispatch_manifest(
    orders: Sequence[DispatchOrder | Mapping[str, Any]],
    candidates_by_request: Mapping[str, Sequence[DispatchCandidate | Mapping[str, Any]]],
    **kwargs: Any,
) -> DispatchManifest:
    """模块级便捷入口：一次性规划整批调度单。"""
    return DispatchManifestPlanner().plan(orders, candidates_by_request, **kwargs)


def reconcile_dispatch_ledger(
    manifest: DispatchManifest,
    ledger_entries: Sequence[Any],
    **kwargs: Any,
) -> LedgerReconciliation:
    """模块级便捷入口：调度单 vs 放行台账对账。"""
    return DispatchManifestPlanner().reconcile_ledger(manifest, ledger_entries, **kwargs)
