import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from helium_dewar_recall.cli import main as cli_main
from helium_dewar_recall.dispatch_manifest import (
    AWARD_EMERGENCY_PRIORITY,
    AWARD_SOLE_COMPATIBLE,
    DispatchCandidate,
    DispatchManifestPlanner,
    DispatchOrder,
    TankClaimRegistry,
    build_dispatch_manifest,
    reconcile_dispatch_ledger,
)
from helium_dewar_recall.http_server import create_http_server
from helium_dewar_recall.service_bus import DewarRecallServiceBus

ROOT = Path(__file__).resolve().parents[1]
CONTENTION_REQUESTS = ROOT / "sample_data" / "dispatch_contention_requests.json"
CONTENTION_FLEET = ROOT / "sample_data" / "dispatch_contention_fleet.json"


def order(request_id, hospital="H001", tier=2, target="DEPOT-A", need=1, index=0, **kw):
    return DispatchOrder(
        request_id=request_id,
        hospital_code=hospital,
        hospital_name=kw.pop("name", f"医院-{hospital}"),
        emergency_tier=tier,
        target_depot_id=target,
        requested_vessels=need,
        batch_index=index,
        **kw,
    )


def cand(dewar_id, rank, depot="DEPOT-A", distance=10.0, **kw):
    return DispatchCandidate(
        dewar_id=dewar_id,
        rank_position=rank,
        depot_id=depot,
        distance_km=distance,
        score=max(0.0, 1.0 - rank * 0.07),
        **kw,
    )


class TestDispatchManifestPlanner(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = DispatchManifestPlanner()

    def test_sheet_lists_actual_tank_ids_and_zero_gap(self) -> None:
        orders = [order("R1", need=2, index=0)]
        pools = {"R1": [cand("DW-1", 1, distance=6), cand("DW-2", 2, distance=12), cand("DW-3", 3)]}
        manifest = self.planner.plan(orders, pools, batch_id="B-1", generated_at="2026-12-07T00:00:00Z")
        sheet = manifest.sheet_by_request("R1")
        self.assertEqual(sheet.assigned_dewar_ids, ["DW-1", "DW-2"])
        self.assertEqual(sheet.shortfall_vessels, 0)
        self.assertEqual(sheet.fulfillment_status, "FULFILLED")
        # 业务别名键
        row = sheet.to_dict()
        self.assertEqual(row["actual_dewar_ids"], ["DW-1", "DW-2"])
        self.assertEqual(row["dispatched_dewar_ids"], ["DW-1", "DW-2"])
        self.assertEqual(row["gap_vessels"], 0)
        self.assertEqual(manifest.total_assigned, 2)
        self.assertTrue(all(manifest.invariants.values()))
        self.assertEqual(manifest.status_code, "DISPATCH_MANIFEST_COMPLETE")

    def test_shortfall_counted_per_order_when_pool_insufficient(self) -> None:
        orders = [order("R1", need=3, index=0), order("R2", need=1, index=1)]
        pools = {
            "R1": [cand("DW-1", 1)],
            "R2": [],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-GAP")
        r1 = manifest.sheet_by_request("R1")
        r2 = manifest.sheet_by_request("R2")
        self.assertEqual(r1.assigned_dewar_ids, ["DW-1"])
        self.assertEqual(r1.shortfall_vessels, 2)
        self.assertEqual(r1.fulfillment_status, "PARTIAL")
        self.assertEqual(r2.assigned, ())
        self.assertEqual(r2.shortfall_vessels, 1)
        self.assertEqual(r2.fulfillment_status, "UNFULFILLED")
        self.assertEqual(manifest.total_shortfall, 3)
        self.assertEqual(manifest.status_code, "DISPATCH_MANIFEST_PARTIAL_SHORTFALL")
        self.assertTrue(manifest.invariants["quota_not_exceeded"])

    def test_global_uniqueness_even_when_two_orders_share_rank1(self) -> None:
        orders = [order("R1", hospital="H1", tier=1, target="D1", index=0),
                  order("R2", hospital="H2", tier=2, target="D1", index=1)]
        pools = {
            "R1": [cand("T", 1, "D1"), cand("A", 2, "D1")],
            "R2": [cand("T", 1, "D1"), cand("B", 2, "D1")],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-UNIQ")
        all_ids = [t.dewar_id for s in manifest.sheets for t in s.assigned]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertEqual(len(manifest.claims), len(all_ids))
        self.assertTrue(manifest.invariants["global_unique_tank_claims"])
        self.assertTrue(manifest.invariants["each_tank_assigned_at_most_once"])
        # T 只能有一个 owner
        owners = [r for r in manifest.sheets if "T" in r.assigned_dewar_ids]
        self.assertEqual(len(owners), 1)

    def test_emergency_order_processed_first_and_takes_nearest_rank1(self) -> None:
        # 输入顺序里普通单在前，但 tier1 急单必须先挑
        orders = [order("NORMAL", hospital="H-N", tier=3, target="D1", index=0),
                  order("EMERG", hospital="H-E", tier=1, target="D1", index=1)]
        pools = {
            "NORMAL": [cand("T", 1, "D1", distance=5), cand("N2", 2, "D1")],
            "EMERG": [cand("T", 1, "D1", distance=5), cand("E2", 2, "D1")],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-EM")
        emerg = manifest.sheet_by_request("EMERG")
        normal = manifest.sheet_by_request("NORMAL")
        self.assertEqual(emerg.assigned_dewar_ids[0], "T")
        self.assertEqual(normal.assigned_dewar_ids, ["N2"])
        contest = manifest.contentions[0]
        self.assertEqual(contest.winner_request_id, "EMERG")
        self.assertEqual(contest.decision_code, AWARD_EMERGENCY_PRIORITY)

    def test_sole_compatible_hospital_wins_contention_with_reroute(self) -> None:
        """有的医院只有这只罐能接：唯一可接方保罐，急诊改取排序替代罐。"""
        orders = [
            order("EMERG", hospital="H-E", tier=1, target="DEPOT-CENTRAL", need=2, index=0),
            order("SOLE", hospital="H-S", tier=3, target="DEPOT-SOUTH", need=1, index=1),
        ]
        pools = {
            "EMERG": [
                cand("T", 1, "DEPOT-CENTRAL", distance=8),
                cand("E2", 2, "DEPOT-CENTRAL", distance=15),
                cand("E3", 3, "DEPOT-NORTH", distance=260),
            ],
            "SOLE": [cand("T", 1, "DEPOT-CENTRAL", distance=42)],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-SOLE")
        sole = manifest.sheet_by_request("SOLE")
        emerg = manifest.sheet_by_request("EMERG")
        self.assertEqual(sole.assigned_dewar_ids, ["T"])
        # 急诊先领 T 与 E2，仲裁换罐后 T 改判唯一医院，急诊补 E3（跨仓）
        self.assertEqual(set(emerg.assigned_dewar_ids), {"E2", "E3"})
        t_row = sole.assigned[0]
        self.assertEqual(t_row.decision_code, AWARD_SOLE_COMPATIBLE)
        self.assertTrue(t_row.cross_depot)  # T 位于 CENTRAL，相对 SOLE 的 SOUTH 仓为跨仓
        contest = manifest.contentions[0]
        self.assertEqual(contest.decision_code, AWARD_SOLE_COMPATIBLE)
        self.assertEqual(contest.winner_request_id, "SOLE")
        self.assertEqual(contest.rerouted_request_id, "EMERG")
        self.assertEqual(contest.rerouted_dewar_id, "E3")
        self.assertTrue(contest.reroute_cross_depot)
        self.assertTrue(contest.cross_depot_transfer)
        self.assertFalse(contest.loser_shortfall)
        self.assertTrue(all(manifest.invariants.values()))

    def test_priority_contention_loser_reroutes_to_local_alternative(self) -> None:
        orders = [
            order("EMERG", hospital="H1", tier=1, target="DEPOT-E", need=1, index=0),
            order("GEN", hospital="H2", tier=2, target="DEPOT-W", need=1, index=1),
        ]
        pools = {
            "EMERG": [cand("T", 1, "DEPOT-E"), cand("A2", 2, "DEPOT-E")],
            "GEN": [cand("T", 1, "DEPOT-E"), cand("B2", 2, "DEPOT-W", distance=9)],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-LOCAL")
        self.assertEqual(manifest.sheet_by_request("EMERG").assigned_dewar_ids, ["T"])
        gen = manifest.sheet_by_request("GEN")
        self.assertEqual(gen.assigned_dewar_ids, ["B2"])
        self.assertFalse(gen.assigned[0].cross_depot)
        contest = manifest.contentions[0]
        self.assertEqual(contest.decision_code, AWARD_EMERGENCY_PRIORITY)
        self.assertFalse(contest.cross_depot_transfer)

    def test_same_tier_contention_uses_batch_order(self) -> None:
        orders = [
            order("R-A", hospital="H", tier=1, target="D", index=0),
            order("R-B", hospital="H", tier=1, target="D", index=1),
        ]
        pools = {
            "R-A": [cand("T", 1, "D"), cand("A", 2, "D")],
            "R-B": [cand("T", 1, "D"), cand("B", 2, "D")],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-TIE")
        contest = manifest.contentions[0]
        self.assertEqual(contest.decision_code, "AWARD_BATCH_ORDER")
        self.assertEqual(contest.winner_request_id, "R-A")
        self.assertEqual(manifest.sheet_by_request("R-B").assigned_dewar_ids, ["B"])

    def test_connector_mismatch_tank_cannot_offset_other_order_gap(self) -> None:
        """接口不符的罐即使通过别单核验并被别单实派，也不能冲抵本单缺口。"""
        orders = [
            order("KF-REQ", hospital="H-KF", tier=2, target="DEPOT-K", need=1, index=0,
                  connector_std="KF-25"),
            order("CGA-REQ", hospital="H-CGA", tier=2, target="DEPOT-C", need=1, index=1,
                  connector_std="CGA-580"),
        ]
        pools = {
            "KF-REQ": [
                cand("KF-TANK", 1, "DEPOT-K", connector_std="KF-25", volume_liters=100),
                DispatchCandidate(
                    dewar_id="CGA-WITNESS", rank_position=0, depot_id="DEPOT-C",
                    connector_std="CGA-580", volume_liters=250, eligible=False, gate_passed=False,
                    reasons=("CONNECTOR_MISMATCH", "VOLUME_OUT_OF_RANGE"),
                ),
            ],
            "CGA-REQ": [
                cand("CGA-WITNESS", 1, "DEPOT-C", connector_std="CGA-580", volume_liters=250),
            ],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-IFACE")
        kf_sheet = manifest.sheet_by_request("KF-REQ")
        cga_sheet = manifest.sheet_by_request("CGA-REQ")
        # 本单只拿到自己接口匹配的罐，缺口为 0；CGA 见证罐归别单
        self.assertEqual(kf_sheet.assigned_dewar_ids, ["KF-TANK"])
        self.assertEqual(kf_sheet.shortfall_vessels, 0)
        self.assertEqual(cga_sheet.assigned_dewar_ids, ["CGA-WITNESS"])
        excluded_ids = [e.dewar_id for e in kf_sheet.excluded_candidates]
        self.assertIn("CGA-WITNESS", excluded_ids)
        mismatch = next(e for e in kf_sheet.excluded_candidates if e.dewar_id == "CGA-WITNESS")
        self.assertIn("CONNECTOR_MISMATCH", mismatch.reasons)
        # 全局台账式 claims 中见证罐 owner 是 CGA 单，绝不串到 KF 单
        self.assertEqual(manifest.claims["CGA-WITNESS"], "CGA-REQ")
        self.assertTrue(manifest.invariants["per_order_only_self_verified_candidates"])

    def test_same_hospital_two_orders_settle_separately(self) -> None:
        orders = [
            order("SAMEH-1", hospital="04004", name="钱塘急救中心", tier=1, target="D-E", index=0),
            order("SAMEH-2", hospital="04004", name="钱塘急救中心", tier=2, target="D-E", index=1),
        ]
        pools = {
            "SAMEH-1": [cand("M1", 1, "D-E", distance=18), cand("M2", 2, "D-S", distance=175)],
            "SAMEH-2": [cand("M1", 1, "D-E", distance=18), cand("M2", 2, "D-S", distance=175)],
        }
        manifest = self.planner.plan(orders, pools, batch_id="B-SAMEH")
        s1 = manifest.sheet_by_request("SAMEH-1")
        s2 = manifest.sheet_by_request("SAMEH-2")
        self.assertEqual(s1.hospital_code, "04004")
        self.assertEqual(s2.hospital_code, "04004")
        self.assertNotEqual(s1.request_id, s2.request_id)
        self.assertEqual(s1.assigned_dewar_ids, ["M1"])
        self.assertEqual(s2.assigned_dewar_ids, ["M2"])
        self.assertTrue(manifest.invariants["same_hospital_orders_settled_separately"])
        # 对账按 request_id 各自成行
        ledger_like = [
            {"request_id": "SAMEH-1", "dewar_id": "M1", "decision": "DISPATCHED",
             "metadata": {"batch_id": "B-SAMEH"}, "seq_no": 1},
            {"request_id": "SAMEH-2", "dewar_id": "M2", "decision": "DISPATCHED",
             "metadata": {"batch_id": "B-SAMEH"}, "seq_no": 2},
        ]
        recon = reconcile_dispatch_ledger(manifest, ledger_like, hash_chain_valid=True)
        self.assertTrue(recon.balanced)
        self.assertEqual({r.request_id for r in recon.orders}, {"SAMEH-1", "SAMEH-2"})

    def test_plain_mapping_inputs_and_module_level_entry(self) -> None:
        orders = [
            {"request_id": "M1", "hospital_code": "H1", "emergency_tier": 1,
             "target_depot_id": "D", "requested_vessels": 1, "batch_index": 0},
        ]
        pools = {"M1": [{"dewar_id": "DW-X", "rank_position": 1, "depot_id": "D", "distance_km": 3}]}
        manifest = build_dispatch_manifest(orders, pools, batch_id="B-MAP")
        self.assertEqual(manifest.sheet_by_request("M1").assigned_dewar_ids, ["DW-X"])

    def test_duplicate_candidates_same_tank_deduped(self) -> None:
        orders = [order("R1", need=1)]
        pools = {"R1": [
            cand("DW-1", 2, distance=9),
            cand("DW-1", 1, distance=9),  # 多路召回重复，保留最优名次
        ]}
        manifest = self.planner.plan(orders, pools, batch_id="B-DEDUP")
        sheet = manifest.sheet_by_request("R1")
        self.assertEqual(len(sheet.assigned), 1)
        self.assertEqual(sheet.merged_recall_candidate_count, 1)
        self.assertEqual(sheet.assigned[0].rank_position, 1)

    def test_deterministic_output_for_fixed_inputs(self) -> None:
        orders = [order("R1", tier=1, need=2, index=0), order("R2", tier=2, need=1, index=1)]
        pools = {
            "R1": [cand("T", 1), cand("A", 2)],
            "R2": [cand("T", 1), cand("B", 2)],
        }
        kwargs = dict(batch_id="B-DET", check_utc="2026-12-07T08:00:00Z", generated_at="2026-12-07T08:00:00Z")
        d1 = self.planner.plan(orders, pools, **kwargs).to_dict()
        d2 = self.planner.plan(orders, pools, **kwargs).to_dict()
        self.assertEqual(json.dumps(d1, sort_keys=True, ensure_ascii=False),
                         json.dumps(d2, sort_keys=True, ensure_ascii=False))

    def test_reconciliation_detects_manifest_only_and_ledger_only(self) -> None:
        orders = [order("R1", need=1)]
        pools = {"R1": [cand("DW-1", 1)]}
        manifest = self.planner.plan(orders, pools, batch_id="B-REC")
        # 台账缺这条实派 -> manifest_only
        recon_missing = self.planner.reconcile_ledger(
            manifest, [], batch_id="B-REC", hash_chain_valid=True
        )
        self.assertFalse(recon_missing.balanced)
        self.assertEqual(recon_missing.manifest_only_pairs[0]["dewar_id"], "DW-1")
        # 台账多出一条幽灵记录 -> ledger_only
        ghost = [{"request_id": "R1", "dewar_id": "GHOST", "decision": "DISPATCHED",
                  "metadata": {"batch_id": "B-REC"}, "seq_no": 9}]
        recon_ghost = self.planner.reconcile_ledger(
            manifest, ghost, batch_id="B-REC", hash_chain_valid=True
        )
        self.assertFalse(recon_ghost.balanced)
        self.assertEqual(recon_ghost.ledger_only_pairs[0]["dewar_id"], "GHOST")
        # 哈希链断裂时对账不得宣称平衡
        ok_entry = [{"request_id": "R1", "dewar_id": "DW-1", "decision": "DISPATCHED",
                     "metadata": {"batch_id": "B-REC"}, "seq_no": 1}]
        recon_broken_chain = self.planner.reconcile_ledger(
            manifest, ok_entry, batch_id="B-REC", hash_chain_valid=False
        )
        self.assertFalse(recon_broken_chain.balanced)

    def test_batch_scoped_reconciliation_ignores_other_batches(self) -> None:
        orders = [order("R1", need=1)]
        pools = {"R1": [cand("DW-1", 1)]}
        manifest = self.planner.plan(orders, pools, batch_id="B-NEW")
        old = [{"request_id": "R1", "dewar_id": "DW-1", "decision": "DISPATCHED",
                "metadata": {"batch_id": "B-OLD"}, "seq_no": 1}]
        recon = self.planner.reconcile_ledger(manifest, old, batch_id="B-NEW")
        self.assertFalse(recon.balanced)
        self.assertEqual(len(recon.manifest_only_pairs), 1)


class TestTankClaimRegistryConcurrency(unittest.TestCase):
    def test_concurrent_claims_same_tank_have_single_owner(self) -> None:
        registry = TankClaimRegistry()
        winners: list[int] = []
        lock = threading.Lock()

        def worker(thread_id: int) -> None:
            if registry.claim("DW-HOT", f"ORDER-{thread_id}"):
                with lock:
                    winners.append(thread_id)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(64)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(winners, winners[:1])  # 恰好一个赢家
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(registry), 1)
        self.assertIn(registry.owner("DW-HOT"), {f"ORDER-{i}" for i in range(64)})

    def test_reassign_and_release_semantics(self) -> None:
        reg = TankClaimRegistry()
        self.assertTrue(reg.claim("T", "A"))
        self.assertFalse(reg.claim("T", "B"))
        self.assertTrue(reg.reassign("T", "A", "B"))
        self.assertEqual(reg.owner("T"), "B")
        self.assertFalse(reg.release("T", "A"))
        self.assertTrue(reg.release("T", "B"))
        self.assertIsNone(reg.owner("T"))
        self.assertTrue(reg.claim("T", "C"))  # 释放后可再领


class TestContentionScenarioBusIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "dispatch.sqlite3"
        self.bus = DewarRecallServiceBus(db_path=self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sample_contention_batch_full_narrative_and_ledger_reconcile(self) -> None:
        export_path = Path(self._tmp.name) / "contention_ledger.json"
        out = self.bus.run_contention_scenario(export_path=export_path)
        sheet = out["dispatch_sheet"]
        recon = out["ledger_reconciliation"]

        self.assertEqual(out["lexer_summary"]["valid_requests"], 6)
        self.assertEqual(sheet["status_code"], "DISPATCH_MANIFEST_COMPLETE")
        self.assertEqual((sheet["total_requested_vessels"], sheet["total_assigned_vessels"]), (7, 7))
        self.assertEqual(sheet["total_shortfall_vessels"], 0)
        self.assertTrue(all(sheet["invariants"].values()))

        by_id = {o["request_id"]: o for o in sheet["orders"]}
        # 黄金结果（确定性算法 + 固定样本）：三条仲裁弧
        self.assertEqual(
            by_id["REQ-DISP-CGA-EMERG"]["assigned_dewar_ids"],
            ["DW-DISP-CGA-E03", "DW-DISP-CGA-E02"],
        )
        self.assertEqual(by_id["REQ-DISP-CGA-SOLE"]["assigned_dewar_ids"], ["DW-DISP-CGA-T01"])
        self.assertEqual(by_id["REQ-DISP-KF25-EMERG"]["assigned_dewar_ids"], ["DW-DISP-KF25-K1"])
        self.assertEqual(by_id["REQ-DISP-KF25-GEN"]["assigned_dewar_ids"], ["DW-DISP-KF25-K3"])
        self.assertEqual(by_id["REQ-DISP-SAMEH-1"]["assigned_dewar_ids"], ["DW-DISP-KF40-M1"])
        self.assertEqual(by_id["REQ-DISP-SAMEH-2"]["assigned_dewar_ids"], ["DW-DISP-KF40-M2"])

        contests = {c["contest_id"]: c for c in sheet["contention_resolutions"]}
        self.assertEqual(len(contests), 3)
        ct1 = contests["CT-0001"]
        self.assertEqual(ct1["dewar_id"], "DW-DISP-CGA-T01")
        self.assertEqual(ct1["decision_code"], AWARD_SOLE_COMPATIBLE)
        self.assertEqual(ct1["winner_request_id"], "REQ-DISP-CGA-SOLE")
        self.assertEqual(ct1["rerouted_dewar_id"], "DW-DISP-CGA-E02")
        ct2 = contests["CT-0002"]
        self.assertEqual(ct2["decision_code"], AWARD_EMERGENCY_PRIORITY)
        self.assertEqual(ct2["winner_request_id"], "REQ-DISP-KF25-EMERG")
        self.assertTrue(ct2["cross_depot_transfer"])
        self.assertEqual(ct2["rerouted_dewar_id"], "DW-DISP-KF25-K3")
        ct3 = contests["CT-0003"]
        self.assertEqual(ct3["winner_request_id"], "REQ-DISP-SAMEH-1")
        self.assertEqual(ct3["rerouted_request_id"], "REQ-DISP-SAMEH-2")
        self.assertTrue(ct3["cross_depot_transfer"])

        # 接口不符隔离：KF 订单实派罐全部是 KF 接口；CGA 罐只出现在 excluded 留痕
        for req_id, prefix in (
            ("REQ-DISP-KF25-EMERG", "DW-DISP-KF25"),
            ("REQ-DISP-KF25-GEN", "DW-DISP-KF25"),
            ("REQ-DISP-SAMEH-1", "DW-DISP-KF40"),
            ("REQ-DISP-SAMEH-2", "DW-DISP-KF40"),
        ):
            row = by_id[req_id]
            self.assertTrue(all(d.startswith(prefix) for d in row["assigned_dewar_ids"]))
            excluded_ids = {e["dewar_id"] for e in row["excluded_candidates"]}
            self.assertTrue(any(d.startswith("DW-DISP-CGA") for d in excluded_ids))
            self.assertTrue(
                any("CONNECTOR_MISMATCH" in e["reasons"] for e in row["excluded_candidates"])
            )

        # 同院两张订单：独立行、独立罐、独立结算
        same_hospital = [o for o in sheet["orders"] if o["hospital_code"] == "04004"]
        self.assertEqual(len(same_hospital), 2)
        self.assertEqual(len({o["request_id"] for o in same_hospital}), 2)
        self.assertEqual(
            set(same_hospital[0]["assigned_dewar_ids"]) & set(same_hospital[1]["assigned_dewar_ids"]),
            set(),
        )

        # 放行台账按实派结果对账
        self.assertTrue(recon["balanced"], msg=json.dumps(recon, ensure_ascii=False, indent=2))
        self.assertEqual(recon["manifest_assignment_count"], 7)
        self.assertEqual(recon["ledger_dispatch_count"], 7)
        self.assertEqual(recon["matched_count"], 7)
        self.assertTrue(out["hash_chain_verification"]["valid"])
        dispatched = self.bus.ledger.list_entries("DISPATCHED")
        batch_entries = [e for e in dispatched if e.metadata.get("batch_id") == sheet["batch_id"]]
        self.assertEqual(len(batch_entries), 7)
        ledger_pairs = {(e.request_id, e.dewar_id) for e in batch_entries}
        manifest_pairs = {
            (o["request_id"], d) for o in sheet["orders"] for d in o["assigned_dewar_ids"]
        }
        self.assertEqual(ledger_pairs, manifest_pairs)

        # 原子导出的台账 JSON 含实派记录
        self.assertTrue(export_path.is_file())
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(len(exported["dispatched"]), 7)
        self.assertEqual(exported["summary"]["dispatched_count"], 7)

    def test_scarce_fleet_produces_per_order_gap_and_shortfall_ledger(self) -> None:
        requests = [
            {
                "request_id": "REQ-GAP-1",
                "hospital_code": "09999",
                "hospital_name": "无兼容罐医院",
                "emergency_tier": 1,
                "region_code": "CN-EAST",
                "target_depot_id": "DEPOT-EAST-01",
                "volume_raw": "500 L",
                "connector_raw": "KF-40",
                "purity_raw": "6N",
                "requested_vessels": 2,
            }
        ]
        fleet = [
            {
                "dewar_id": "DW-CGA-ONLY",
                "depot_id": "DEPOT-EAST-01",
                "region_code": "CN-EAST",
                "volume_liters": 250.0,
                "connector_std": "CGA-580",
                "purity_pct": 99.9995,
                "daily_boiloff_pct": 0.2,
                "thermal_vector": [0.9, 0.9, 0.9, 0.9, 0.9],
                "stock_tags": ["mri", "cga-580", "250l"],
                "distance_km": 10.0,
                "permits": [
                    {
                        "permit_id": "HZ-GAP-1",
                        "carrier_id": "CAR-1",
                        "dewar_id": "DW-CGA-ONLY",
                        "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                        "valid_from_utc": "2026-01-01T00:00:00Z",
                        "valid_until_utc": "2027-01-01T00:00:00Z",
                        "status": "ACTIVE",
                    }
                ],
            }
        ]
        out = self.bus.execute_dispatch(
            raw_requests=requests, raw_fleet=fleet, check_utc="2026-12-07T08:00:00Z", top_k=10
        )
        sheet = out["dispatch_sheet"]
        row = sheet["orders"][0]
        self.assertEqual(row["assigned_dewar_ids"], [])
        self.assertEqual(row["shortfall_vessels"], 2)
        self.assertEqual(row["fulfillment_status"], "UNFULFILLED")
        self.assertEqual(sheet["total_shortfall_vessels"], 2)
        # 接口不符罐被逐单拦截留痕，不能冲抵缺口
        self.assertTrue(
            any(e["dewar_id"] == "DW-CGA-ONLY" and "CONNECTOR_MISMATCH" in e["reasons"]
                for e in row["excluded_candidates"])
        )
        # 缺口挂账 + 对账仍平衡（没有实派就没有 DISPATCHED 对）
        shortfalls = [e for e in self.bus.ledger.list_entries("DISPATCH_SHORTFALL")]
        self.assertTrue(any(e.request_id == "REQ-GAP-1" and e.metadata["shortfall_vessels"] == 2
                           for e in shortfalls))
        self.assertTrue(out["ledger_reconciliation"]["balanced"])
        self.assertEqual(out["ledger_reconciliation"]["manifest_assignment_count"], 0)

    def test_demo_pipeline_includes_balanced_dispatch_sheet(self) -> None:
        out = self.bus.run_demo_scenario()
        sheet = out["dispatch_sheet"]
        self.assertEqual(sheet["total_assigned_vessels"], sheet["total_requested_vessels"])
        self.assertTrue(all(sheet["invariants"].values()))
        self.assertTrue(out["ledger_reconciliation"]["balanced"])
        # 每张有效单都有调度单行
        self.assertEqual(len(sheet["orders"]), out["lexer_summary"]["valid_requests"])


class TestDispatchCliAndHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_dispatch_sample_files_prints_sheet_json(self) -> None:
        db = self.tmp / "cli_dispatch.sqlite3"
        out_buf = __import__("io").StringIO()
        import contextlib
        with contextlib.redirect_stdout(out_buf):
            rc = cli_main([
                "--db-path", str(db),
                "dispatch",
                "--requests", str(CONTENTION_REQUESTS),
                "--fleet", str(CONTENTION_FLEET),
                "--check-utc", "2026-12-07T08:00:00Z",
                "--export-path", str(self.tmp / "cli_dispatch_ledger.json"),
            ])
        self.assertEqual(rc, 0)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["dispatch_sheet"]["status_code"], "DISPATCH_MANIFEST_COMPLETE")
        self.assertTrue(payload["ledger_reconciliation"]["balanced"])
        self.assertTrue((self.tmp / "cli_dispatch_ledger.json").is_file())

    def test_http_dispatch_manifest_route(self) -> None:
        db = self.tmp / "http_dispatch.sqlite3"
        bus = DewarRecallServiceBus(db_path=db)
        server = create_http_server(bus, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            requests = json.loads(CONTENTION_REQUESTS.read_text(encoding="utf-8-sig"))
            fleet = json.loads(CONTENTION_FLEET.read_text(encoding="utf-8-sig"))
            body = json.dumps(
                {"requests": requests, "fleet": fleet, "check_utc": "2026-12-07T08:00:00Z", "top_k": 20}
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/dispatch/manifest",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["dispatch_sheet"]["status_code"], "DISPATCH_MANIFEST_COMPLETE")
            self.assertTrue(payload["ledger_reconciliation"]["balanced"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
