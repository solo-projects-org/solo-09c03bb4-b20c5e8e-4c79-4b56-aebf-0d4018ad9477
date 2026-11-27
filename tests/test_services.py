"""关键功能自测：python -m unittest -v

覆盖：
1. 同车间多工班巡同一道岔只算一台；不同车间同号道岔分别计数
2. 同一记录号重送幂等、撤回后重送恢复
3. 撤回在最后一笔引用消失时才减台数
4. 划转两阶段：准备期可补录/撤回，生效后两边台数与归属同时更新
5. 准备期有改动 -> 生效作废，原归属供数、改动不撤销
6. 模拟划转失败 -> 原归属供数、改动不撤销
7. 网页读数来自 workshop_count，且与 switch_ref 始终自洽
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

    def count(self, workshop_name):
        return self.services._workshop_count(
            self.conn, self.month, self.ws[workshop_name]
        )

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
