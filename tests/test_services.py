"""关键功能自测：python -m unittest -v

覆盖：
1. 同车间多工班巡同一道岔只算一台；不同车间同号道岔分别计数
2. 同一记录号重送幂等、撤回后重送恢复
3. 撤回在最后一笔引用消失时才减台数
4. 划转两阶段：准备期可补录/撤回，生效后两边台数与归属同时更新
5. 准备期有改动 -> 生效作废，原归属供数、改动不撤销
6. 模拟划转失败 -> 原归属供数、改动不撤销
7. 网页读数来自 workshop_count，且与 switch_ref 始终自洽
8. 两张不同工班的划转单依次确认：后一单按确认时实际引用更新两边台数，
   不因前一单改了同号道岔引用而多算一台或报错
9. 已取消/被取代的旧单确认 -> 提示已作废的 noop；新单照常生效
10. 确认先入账后迟到的取消 -> 提示已生效，保留已生效状态
"""
from __future__ import annotations

import os
import tempfile
import unittest


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["INSPECTION_DB"] = os.path.join(self._tmp.name, "test.db")
        os.environ["INSPECTION_MONTH"] = "2026-11"
        from app import db as dbmod
        from app import services

        self.dbmod = dbmod
        self.services = services
        self.conn = dbmod.connect()
        dbmod.init_db(self.conn)
        self.month = "2026-11"
        rows = {r["name"]: r["id"] for r in self.conn.execute("SELECT id,name FROM team")}
        self.team = rows
        ws = {r["name"]: r["id"] for r in self.conn.execute("SELECT id,name FROM workshop")}
        self.ws = ws

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()
        os.environ.pop("INSPECTION_DB", None)
        os.environ.pop("INSPECTION_MONTH", None)

    # ------------------------------------------------------------ helpers
    def add(self, rec, team_name, switch):
        return self.services.add_inspection(
            self.conn, self.month, rec, self.team[team_name], switch
        )

    def withdraw(self, rec):
        return self.services.withdraw_inspection(self.conn, self.month, rec)

    def prepare(self, team_name, workshop_name):
        return self.services.prepare_transfer(
            self.conn, self.month, self.team[team_name], self.ws[workshop_name]
        )

    def apply(self, transfer_id, force_fail=False):
        return self.services.apply_transfer(self.conn, transfer_id, force_fail)

    def cancel(self, transfer_id):
        return self.services.cancel_transfer(self.conn, transfer_id)

    def count(self, workshop_name):
        return self.services._workshop_count(
            self.conn, self.month, self.ws[workshop_name]
        )

    def affiliation(self, team_name):
        return self.services._team_workshop(self.conn, self.team[team_name])

    def assert_refs_integrity(self):
        """workshop_count 必须等于 switch_ref 去重行数，且引用数为正。"""
        for w in self.conn.execute(
            "SELECT * FROM workshop_count WHERE month=?", (self.month,)
        ).fetchall():
            n = self.conn.execute(
                "SELECT COUNT(*) c FROM switch_ref "
                "WHERE month=? AND workshop_id=? AND ref_count>0",
                (self.month, w["workshop_id"]),
            ).fetchone()["c"]
            self.assertEqual(n, w["distinct_switches"], "台数与道岔引用表不一致")
            bad = self.conn.execute(
                "SELECT COUNT(*) c FROM switch_ref WHERE ref_count<=0"
            ).fetchone()["c"]
            self.assertEqual(bad, 0, "存在非正引用数")

    # ------------------------------------------------------------ tests
    def test_01_dedup_within_workshop_and_separate_across_workshops(self):
        r1 = self.add("R1", "一工班", "101#")
        r2 = self.add("R2", "一工班", "102#")
        r3 = self.add("R3", "二工班", "102#")  # 同车间重复
        r4 = self.add("R4", "三工班", "102#")  # 别车间同号
        self.assertTrue(r1["new_switch"])
        self.assertTrue(r2["new_switch"])
        self.assertFalse(r3["new_switch"])
        self.assertEqual(self.count("一车间"), 2)
        self.assertEqual(self.count("二车间"), 1)
        # 明细有 3 笔，但一车间去重台数只有 2
        active = self.conn.execute(
            "SELECT COUNT(*) c FROM inspection WHERE status='ACTIVE'"
        ).fetchone()["c"]
        self.assertEqual(active, 4)
        self.assert_refs_integrity()

    def test_02_resend_same_record_is_idempotent(self):
        self.add("R1", "一工班", "101#")
        again = self.add("R1", "三工班", "999#")  # 内容不同也不覆盖
        self.assertEqual(again["result"], "DUPLICATE")
        self.assertEqual(self.count("一车间"), 1)
        self.assertEqual(self.count("二车间"), 0)
        rows = self.conn.execute(
            "SELECT COUNT(*) c FROM inspection WHERE record_no='R1'"
        ).fetchone()["c"]
        self.assertEqual(rows, 1)
        # 流水里能看到 DUPLICATE 快照
        led = self.conn.execute(
            "SELECT * FROM inspection_ledger WHERE record_no='R1' ORDER BY seq"
        ).fetchall()
        self.assertEqual([r["result"] for r in led], ["BOOKED", "DUPLICATE"])
        self.assertTrue(all(r["workshop_count_after"] == 1 for r in led))

    def test_03_withdraw_only_reduces_count_when_last_ref_gone(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "二工班", "101#")  # 同车间另一工班也巡
        self.assertEqual(self.count("一车间"), 1)
        w1 = self.withdraw("R1")
        self.assertEqual(w1["result"], "BOOKED")
        self.assertEqual(self.count("一车间"), 1)  # 还有 R2，台数不减
        w2 = self.withdraw("R2")
        self.assertEqual(self.count("一车间"), 0)  # 最后一笔消失，减台
        # 重复撤回幂等
        w3 = self.withdraw("R2")
        self.assertEqual(w3["result"], "ALREADY_WITHDRAWN")
        # 撤回不存在
        self.assertEqual(self.withdraw("NOPE")["result"], "NOT_FOUND")
        self.assert_refs_integrity()

    def test_04_readd_after_withdraw_restores(self):
        self.add("R1", "一工班", "101#")
        self.withdraw("R1")
        self.assertEqual(self.count("一车间"), 0)
        re = self.add("R1", "一工班", "101#")
        self.assertEqual(re["result"], "BOOKED")
        self.assertTrue(re["new_switch"])
        self.assertEqual(self.count("一车间"), 1)
        rows = self.conn.execute(
            "SELECT COUNT(*) c FROM inspection WHERE record_no='R1'"
        ).fetchone()["c"]
        self.assertEqual(rows, 1)  # 仍是同一行
        self.assert_refs_integrity()

    def test_05_transfer_two_phase_happy_path(self):
        # 一工班在一车间巡 101#、102#；二工班也巡 102#
        self.add("R1", "一工班", "101#")
        self.add("R2", "一工班", "102#")
        self.add("R3", "二工班", "102#")
        # 二车间已有 202#
        self.add("R4", "三工班", "202#")
        self.assertEqual(self.count("一车间"), 2)
        self.assertEqual(self.count("二车间"), 1)

        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        self.assertEqual(prep["source_delta"], -1)  # 102# 二工班还在巡，不丢；只丢 101#
        self.assertEqual(prep["target_delta"], 2)   # 101#、102# 二车间都没有
        # 准备期归属未变、台数未变
        self.assertEqual(
            self.services._team_workshop(self.conn, self.team["一工班"]),
            self.ws["一车间"],
        )
        self.assertEqual(self.count("一车间"), 2)

        applied = self.services.apply_transfer(self.conn, prep["transfer_id"])
        self.assertEqual(applied["result"], "EFFECTIVE")
        self.assertEqual(applied["from_count"], 1)  # 只剩 102#
        self.assertEqual(applied["to_count"], 3)    # 202# + 101# + 102#
        self.assertEqual(
            self.services._team_workshop(self.conn, self.team["一工班"]),
            self.ws["二车间"],
        )
        # 巡检明细本身没被改写，只是归属变化：
        # R1,R2（一工班 2 笔）+ R4（三工班 1 笔）= 3 笔现归二车间
        own = self.conn.execute(
            "SELECT COUNT(*) c FROM inspection i JOIN team t ON t.id=i.team_id "
            "WHERE t.workshop_id=? AND i.status='ACTIVE'",
            (self.ws["二车间"],),
        ).fetchone()["c"]
        self.assertEqual(own, 3)
        self.assert_refs_integrity()

    def test_06_changes_during_preparation_invalidate_apply(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "一工班", "102#")
        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        # 准备期继续补录/撤回 —— 允许
        self.add("R9", "一工班", "105#")
        self.withdraw("R2")
        self.assertEqual(self.count("一车间"), 2)  # 101#、105#

        out = self.services.apply_transfer(self.conn, prep["transfer_id"])
        self.assertEqual(out["result"], "FAILED")
        # 原归属供数、改动不撤销
        self.assertEqual(
            self.services._team_workshop(self.conn, self.team["一工班"]),
            self.ws["一车间"],
        )
        self.assertEqual(self.count("一车间"), 2)
        self.assertEqual(self.count("二车间"), 0)
        tr = self.conn.execute(
            "SELECT status FROM transfer WHERE id=?", (prep["transfer_id"],)
        ).fetchone()
        self.assertEqual(tr["status"], "FAILED")
        # 重新准备后可以正常生效
        prep2 = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        out2 = self.services.apply_transfer(self.conn, prep2["transfer_id"])
        self.assertEqual(out2["result"], "EFFECTIVE")
        self.assertEqual(out2["from_count"], 0)
        self.assertEqual(out2["to_count"], 2)
        self.assert_refs_integrity()

    def test_07_force_fail_keeps_affiliation_and_ledger(self):
        self.add("R1", "一工班", "101#")
        seq_before = self.services._seq(self.conn)
        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        out = self.services.apply_transfer(
            self.conn, prep["transfer_id"], force_fail=True
        )
        self.assertEqual(out["result"], "FAILED")
        self.assertEqual(
            self.services._team_workshop(self.conn, self.team["一工班"]),
            self.ws["一车间"],
        )
        self.assertEqual(self.count("一车间"), 1)
        self.assertEqual(self.count("二车间"), 0)
        # 已入账巡检流水一条不少
        self.assertEqual(self.services._seq(self.conn), seq_before)
        self.assert_refs_integrity()

    def test_08_ledger_snapshots_attach_to_pending_transfer(self):
        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["一工班"], self.ws["二车间"]
        )
        self.add("R1", "一工班", "101#")
        led = self.conn.execute(
            "SELECT * FROM inspection_ledger WHERE record_no='R1'"
        ).fetchone()
        self.assertEqual(led["pending_transfer_id"], prep["transfer_id"])
        self.assertEqual(led["workshop_count_after"], 1)  # 当时归属仍在一车间

    def test_09_dashboard_reads_precomputed_counts(self):
        self.add("R1", "一工班", "101#")
        self.add("R2", "三工班", "101#")
        data = self.services.dashboard(self.conn, self.month)
        by_name = {w["name"]: w["distinct_switches"] for w in data["workshops"]}
        self.assertEqual(by_name["一车间"], 1)
        self.assertEqual(by_name["二车间"], 1)
        self.assertEqual(by_name["三车间"], 0)
        # 现行工班归属展示
        teams = {t["name"]: t["workshop_name"] for t in data["teams"]}
        self.assertEqual(teams["一工班"], "一车间")

    def test_10_transfer_guards_and_double_apply_is_noop(self):
        # 同车间划转拒绝
        with self.assertRaises(ValueError):
            self.services.prepare_transfer(
                self.conn, self.month, self.team["五工班"], self.ws["三车间"]
            )
        # 无巡检工班：空方案也能划转，台数 0 变化
        prep = self.services.prepare_transfer(
            self.conn, self.month, self.team["六工班"], self.ws["一车间"]
        )
        self.assertEqual(prep["plan"], [])
        out = self.services.apply_transfer(self.conn, prep["transfer_id"])
        self.assertEqual(out["result"], "EFFECTIVE")
        # 重复生效是 noop，不再改动数据
        again = self.services.apply_transfer(self.conn, prep["transfer_id"])
        self.assertTrue(again.get("noop"))
        self.assertEqual(
            self.services._team_workshop(self.conn, self.team["六工班"]),
            self.ws["一车间"],
        )
        self.assert_refs_integrity()

    # ------------------------------------------------ 两单依次确认（本次修复）
    def test_11_second_transfer_dedupes_source_by_actual_refs(self):
        # 一车间：一工班巡 102#，二工班巡 102#、103#
        self.add("R1", "一工班", "102#")
        self.add("R2", "二工班", "102#")
        self.add("R3", "二工班", "103#")
        self.assertEqual(self.count("一车间"), 2)

        prep_a = self.prepare("一工班", "二车间")
        prep_b = self.prepare("二工班", "三车间")
        # 依次确认：A 先把一工班的 102# 引用划走（一车间还剩二工班 1 笔）
        out_a = self.apply(prep_a["transfer_id"])
        self.assertEqual(out_a["result"], "EFFECTIVE")
        self.assertEqual(self.count("一车间"), 2)   # 102#、103# 都还有人巡
        self.assertEqual(self.count("二车间"), 1)   # 102#
        # B 确认时 102# 在一车间实际只剩 1 笔：划走后必须删行减台，
        # 不能按准备时快照残留 ref_count=0 让一车间多算一台
        out_b = self.apply(prep_b["transfer_id"])
        self.assertEqual(out_b["result"], "EFFECTIVE")
        self.assertEqual(out_b["from_count"], 0)    # 102#、103# 全部划走
        self.assertEqual(out_b["to_count"], 2)      # 三车间新增 102#、103#
        self.assertEqual(self.count("一车间"), 0)
        self.assertEqual(self.count("三车间"), 2)
        self.assert_refs_integrity()

    def test_12_second_transfer_to_same_target_merges_refs(self):
        # 一工班、二工班都巡 102#，两张单都划到二车间
        self.add("R1", "一工班", "102#")
        self.add("R2", "二工班", "102#")
        prep_a = self.prepare("一工班", "二车间")
        prep_b = self.prepare("二工班", "二车间")
        # A 生效后二车间已有 102#；B 确认时不得再 INSERT 同键行（主键冲突），
        # 应累加引用且目标台数只加一次
        self.assertEqual(self.apply(prep_a["transfer_id"])["result"], "EFFECTIVE")
        out_b = self.apply(prep_b["transfer_id"])
        self.assertEqual(out_b["result"], "EFFECTIVE")
        self.assertEqual(out_b["gained_switches"], 0)  # 目标已有该台，不重复加
        self.assertEqual(self.count("二车间"), 1)
        self.assertEqual(self.count("一车间"), 0)
        ref = self.conn.execute(
            "SELECT ref_count FROM switch_ref WHERE month=? AND workshop_id=? "
            "AND switch_no='102#'",
            (self.month, self.ws["二车间"]),
        ).fetchone()
        self.assertEqual(int(ref["ref_count"]), 2)  # 两工班引用都到账
        self.assert_refs_integrity()

    def test_13_source_refs_changed_by_incoming_transfer_no_error(self):
        # 三工班（二车间）巡 102#，一工班（一车间）巡 102#
        self.add("R1", "三工班", "102#")
        self.add("R2", "一工班", "102#")
        prep_a = self.prepare("三工班", "一车间")   # 三工班划入一车间
        prep_b = self.prepare("一工班", "二车间")   # 准备时一车间 102# 仅一工班 1 笔
        # A 生效后一车间 102# 引用变 2，与 B 准备时快照(1)不一致：
        # 旧实现在此抛“引用数与预计算不一致”；修复后按实际引用划走本工班部分
        self.assertEqual(self.apply(prep_a["transfer_id"])["result"], "EFFECTIVE")
        out_b = self.apply(prep_b["transfer_id"])
        self.assertEqual(out_b["result"], "EFFECTIVE")
        # 一车间还剩三工班划入的 1 笔引用，不能丢台
        self.assertEqual(self.count("一车间"), 1)
        # 二车间的 102# 行已被 A 删净，B 划入后重新新增一台
        self.assertEqual(self.count("二车间"), 1)
        self.assert_refs_integrity()

    def test_14_stale_or_cancelled_transfer_apply_is_noop(self):
        self.add("R1", "一工班", "101#")
        prep1 = self.prepare("一工班", "二车间")
        prep2 = self.prepare("一工班", "三车间")  # 同工班新单取代旧单
        # 旧单确认：提示已作废，按已入账归属和台数供数，什么都不改
        out_old = self.apply(prep1["transfer_id"])
        self.assertEqual(out_old["result"], "FAILED")
        self.assertTrue(out_old.get("noop"))
        self.assertIn("作废", out_old["reason"])
        self.assertEqual(self.affiliation("一工班"), self.ws["一车间"])
        self.assertEqual(self.count("一车间"), 1)
        self.assertEqual(self.count("三车间"), 0)
        # 新单照常办理
        out_new = self.apply(prep2["transfer_id"])
        self.assertEqual(out_new["result"], "EFFECTIVE")
        self.assertEqual(self.affiliation("一工班"), self.ws["三车间"])
        self.assertEqual(self.count("三车间"), 1)
        # 人工取消的单同理：确认是 noop
        prep3 = self.prepare("五工班", "一车间")
        self.cancel(prep3["transfer_id"])
        out_c = self.apply(prep3["transfer_id"])
        self.assertEqual(out_c["result"], "FAILED")
        self.assertTrue(out_c.get("noop"))
        self.assert_refs_integrity()

    def test_15_late_cancel_after_effective_keeps_state(self):
        self.add("R1", "一工班", "101#")
        prep = self.prepare("一工班", "二车间")
        out = self.apply(prep["transfer_id"])
        self.assertEqual(out["result"], "EFFECTIVE")
        # 确认已入账，迟到的取消：提示已生效，保留已生效状态
        res = self.cancel(prep["transfer_id"])
        self.assertTrue(res.get("noop"))
        self.assertIn("已生效", res["reason"])
        tr = self.conn.execute(
            "SELECT status FROM transfer WHERE id=?", (prep["transfer_id"],)
        ).fetchone()
        self.assertEqual(tr["status"], "EFFECTIVE")
        self.assertEqual(self.affiliation("一工班"), self.ws["二车间"])
        self.assertEqual(self.count("一车间"), 0)
        self.assertEqual(self.count("二车间"), 1)
        # 已生效单重复确认也是 noop
        again = self.apply(prep["transfer_id"])
        self.assertTrue(again.get("noop"))
        self.assert_refs_integrity()


if __name__ == "__main__":
    unittest.main(verbosity=2)
