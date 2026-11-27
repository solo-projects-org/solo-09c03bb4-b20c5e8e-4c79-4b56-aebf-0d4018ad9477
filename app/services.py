"""业务服务层。

设计要点：
- workshop_count / switch_ref 是预计算结果，补录、撤回、划转都做增量维护，
  网页读数直接取 workshop_count，不重扫 inspection 明细。
- inspection_ledger 记录每笔改动，并把“当时归属下”的车间台数快照一并入账；
  meta.ledger_seq 是单调水位，划转生效时用它校验准备期后有无新改动。
- 划转分两阶段：prepare 只在只读事务外做预计算（读明细），
  apply 在单个写事务里按预计算结果做增量更新，不再扫描巡检明细。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from . import db

ACTIVE = "ACTIVE"
WITHDRAWN = "WITHDRAWN"
PENDING = "PENDING"
EFFECTIVE = "EFFECTIVE"
FAILED = "FAILED"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _seq(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key='ledger_seq'"
    ).fetchone()
    return int(row["value"])


def _workshop_count(
    conn: sqlite3.Connection, month: str, workshop_id: int
) -> int:
    row = conn.execute(
        "SELECT distinct_switches FROM workshop_count "
        "WHERE month=? AND workshop_id=?",
        (month, workshop_id),
    ).fetchone()
    return int(row["distinct_switches"]) if row else 0


def _team_workshop(conn: sqlite3.Connection, team_id: int) -> int:
    row = conn.execute(
        "SELECT workshop_id FROM team WHERE id=?", (team_id,)
    ).fetchone()
    if row is None:
        raise ValueError("工班不存在")
    return int(row["workshop_id"])


def _pending_transfer_id(
    conn: sqlite3.Connection, month: str, team_id: int
) -> int | None:
    row = conn.execute(
        "SELECT id FROM transfer WHERE month=? AND team_id=? AND status=? "
        "ORDER BY id DESC LIMIT 1",
        (month, team_id, PENDING),
    ).fetchone()
    return int(row["id"]) if row else None


def _append_ledger(
    conn: sqlite3.Connection,
    event_type: str,
    record_no: str,
    month: str,
    team_id: int,
    workshop_id: int,
    switch_no: str | None,
    result: str,
    detail: dict | None = None,
) -> int:
    count_after = _workshop_count(conn, month, workshop_id)
    seq = _seq(conn) + 1
    conn.execute(
        """
        INSERT INTO inspection_ledger(
            seq, event_type, record_no, month, team_id, workshop_id,
            switch_no, result, workshop_count_after, detail,
            pending_transfer_id, event_time)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            seq,
            event_type,
            record_no,
            month,
            team_id,
            workshop_id,
            switch_no,
            result,
            count_after,
            json.dumps(detail or {}, ensure_ascii=False),
            _pending_transfer_id(conn, month, team_id),
            _now(),
        ),
    )
    conn.execute(
        "UPDATE meta SET value=? WHERE key='ledger_seq'", (str(seq),)
    )
    return seq


# ---------------------------------------------------------------- 补录 / 撤回

def add_inspection(
    conn: sqlite3.Connection,
    month: str,
    record_no: str,
    team_id: int,
    switch_no: str,
) -> dict:
    record_no = (record_no or "").strip()
    switch_no = (switch_no or "").strip()
    if not record_no:
        raise ValueError("记录号不能为空")
    if not switch_no:
        raise ValueError("道岔号不能为空")
    _team_workshop(conn, team_id)  # 校验工班

    _begin(conn)
    try:
        db.ensure_month_rows(conn, month)
        existing = conn.execute(
            "SELECT * FROM inspection WHERE record_no=?", (record_no,)
        ).fetchone()

        if existing is not None and existing["status"] == ACTIVE:
            # 同一笔重送：不重复入账，只留一条 DUPLICATE 流水
            ws_id = _team_workshop(conn, existing["team_id"])
            seq = _append_ledger(
                conn, "ADD", record_no, existing["month"],
                existing["team_id"], ws_id, existing["switch_no"],
                "DUPLICATE",
                {
                    "submitted": {"team_id": team_id, "switch_no": switch_no},
                    "stored": {
                        "team_id": existing["team_id"],
                        "switch_no": existing["switch_no"],
                        "month": existing["month"],
                    },
                },
            )
            conn.commit()
            return {
                "result": "DUPLICATE",
                "record_no": record_no,
                "seq": seq,
                "workshop_count": _workshop_count(
                    conn, existing["month"], ws_id
                ),
            }

        if existing is not None:  # 撤回后重送：原地恢复，仍不新增一笔
            eff_month = existing["month"]
            eff_team = existing["team_id"]
            eff_switch = existing["switch_no"]
            reactivated = True
        else:
            eff_month = month
            eff_team = team_id
            eff_switch = switch_no
            reactivated = False

        ws_id = _team_workshop(conn, eff_team)
        ref = conn.execute(
            "SELECT ref_count FROM switch_ref "
            "WHERE month=? AND workshop_id=? AND switch_no=?",
            (eff_month, ws_id, eff_switch),
        ).fetchone()
        is_new_switch = ref is None
        if is_new_switch:
            conn.execute(
                "INSERT INTO switch_ref(month, workshop_id, switch_no, ref_count) "
                "VALUES (?,?,?,1)",
                (eff_month, ws_id, eff_switch),
            )
            conn.execute(
                "UPDATE workshop_count SET distinct_switches = distinct_switches + 1 "
                "WHERE month=? AND workshop_id=?",
                (eff_month, ws_id),
            )
        else:
            conn.execute(
                "UPDATE switch_ref SET ref_count = ref_count + 1 "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (eff_month, ws_id, eff_switch),
            )

        if reactivated:
            conn.execute(
                "UPDATE inspection SET status=?, team_id=?, switch_no=?, "
                "month=?, updated_at=? WHERE record_no=?",
                (ACTIVE, eff_team, eff_switch, eff_month, _now(), record_no),
            )
        else:
            conn.execute(
                "INSERT INTO inspection(record_no, month, team_id, switch_no, "
                "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (record_no, eff_month, eff_team, eff_switch,
                 ACTIVE, _now(), _now()),
            )

        seq = _append_ledger(
            conn, "ADD", record_no, eff_month, eff_team, ws_id,
            eff_switch, "BOOKED",
            {"reactivated": reactivated, "new_switch_for_workshop": is_new_switch},
        )
        conn.commit()
        return {
            "result": "BOOKED",
            "record_no": record_no,
            "month": eff_month,
            "switch_no": eff_switch,
            "seq": seq,
            "new_switch": is_new_switch,
            "workshop_count": _workshop_count(conn, eff_month, ws_id),
        }
    except Exception:
        conn.rollback()
        raise


def withdraw_inspection(
    conn: sqlite3.Connection, month: str, record_no: str
) -> dict:
    record_no = (record_no or "").strip()
    if not record_no:
        raise ValueError("记录号不能为空")

    row = conn.execute(
        "SELECT * FROM inspection WHERE record_no=?", (record_no,)
    ).fetchone()
    if row is None:
        return {"result": "NOT_FOUND", "record_no": record_no}

    _begin(conn)
    try:
        ws_id = _team_workshop(conn, row["team_id"])
        if row["status"] == WITHDRAWN:
            seq = _append_ledger(
                conn, "WITHDRAW", record_no, row["month"],
                row["team_id"], ws_id, row["switch_no"],
                "ALREADY_WITHDRAWN", None,
            )
            conn.commit()
            return {
                "result": "ALREADY_WITHDRAWN",
                "record_no": record_no,
                "seq": seq,
                "workshop_count": _workshop_count(conn, row["month"], ws_id),
            }

        conn.execute(
            "UPDATE switch_ref SET ref_count = ref_count - 1 "
            "WHERE month=? AND workshop_id=? AND switch_no=?",
            (row["month"], ws_id, row["switch_no"]),
        )
        ref = conn.execute(
            "SELECT ref_count FROM switch_ref "
            "WHERE month=? AND workshop_id=? AND switch_no=?",
            (row["month"], ws_id, row["switch_no"]),
        ).fetchone()
        if ref is None or int(ref["ref_count"]) <= 0:
            # 该道岔在本车间已无任何巡检引用：去重台数 -1
            conn.execute(
                "DELETE FROM switch_ref WHERE month=? AND workshop_id=? "
                "AND switch_no=?",
                (row["month"], ws_id, row["switch_no"]),
            )
            conn.execute(
                "UPDATE workshop_count SET distinct_switches = "
                "distinct_switches - 1 WHERE month=? AND workshop_id=?",
                (row["month"], ws_id),
            )

        conn.execute(
            "UPDATE inspection SET status=?, updated_at=? WHERE record_no=?",
            (WITHDRAWN, _now(), record_no),
        )
        seq = _append_ledger(
            conn, "WITHDRAW", record_no, row["month"], row["team_id"],
            ws_id, row["switch_no"], "BOOKED", None,
        )
        conn.commit()
        return {
            "result": "BOOKED",
            "record_no": record_no,
            "month": row["month"],
            "switch_no": row["switch_no"],
            "seq": seq,
            "workshop_count": _workshop_count(conn, row["month"], ws_id),
        }
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------- 工班划转

def prepare_transfer(
    conn: sqlite3.Connection,
    month: str,
    team_id: int,
    to_workshop_id: int,
) -> dict:
    """读阶段：校验 + 预计算划转方案（此时可以读 inspection 明细）。"""
    team = conn.execute(
        "SELECT * FROM team WHERE id=?", (team_id,)
    ).fetchone()
    if team is None:
        raise ValueError("工班不存在")
    target = conn.execute(
        "SELECT id, name FROM workshop WHERE id=?", (to_workshop_id,)
    ).fetchone()
    if target is None:
        raise ValueError("目标车间不存在")
    from_ws = int(team["workshop_id"])
    if from_ws == to_workshop_id:
        raise ValueError("目标车间与现行归属相同，无需划转")

    _begin(conn)
    try:
        db.ensure_month_rows(conn, month)
        # 同一工班旧的 PENDING 单自动作废，只保留最新一份准备
        conn.execute(
            "UPDATE transfer SET status=?, detail=?, applied_at=? "
            "WHERE team_id=? AND month=? AND status=?",
            (
                FAILED,
                json.dumps({"reason": "被新的划转准备取代"}, ensure_ascii=False),
                _now(), team_id, month, PENDING,
            ),
        )

        # —— 只读预计算：本工班当月每台道岔的巡检引用数 ——
        team_switches = conn.execute(
            "SELECT switch_no, COUNT(*) AS c FROM inspection "
            "WHERE month=? AND team_id=? AND status=? GROUP BY switch_no",
            (month, team_id, ACTIVE),
        ).fetchall()

        plan = []
        for r in team_switches:
            switch_no = r["switch_no"]
            team_refs = int(r["c"])
            src_ref = conn.execute(
                "SELECT ref_count FROM switch_ref "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (month, from_ws, switch_no),
            ).fetchone()
            source_refs_before = int(src_ref["ref_count"]) if src_ref else 0
            tgt_ref = conn.execute(
                "SELECT ref_count FROM switch_ref "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (month, to_workshop_id, switch_no),
            ).fetchone()
            target_had = tgt_ref is not None and int(tgt_ref["ref_count"]) > 0
            source_loses = source_refs_before > 0 and team_refs >= source_refs_before
            plan.append({
                "switch_no": switch_no,
                "team_refs": team_refs,
                "source_refs_before": source_refs_before,
                "source_loses": source_loses,
                "target_had": target_had,
            })

        source_delta = -sum(1 for p in plan if p["source_loses"])
        target_delta = sum(1 for p in plan if not p["target_had"])
        prepare_seq = _seq(conn)
        cur = conn.execute(
            """
            INSERT INTO transfer(month, team_id, from_workshop_id,
                to_workshop_id, status, prepare_seq, detail, created_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                month, team_id, from_ws, to_workshop_id, PENDING, prepare_seq,
                json.dumps(
                    {
                        "plan": plan,
                        "source_delta": source_delta,
                        "target_delta": target_delta,
                    },
                    ensure_ascii=False,
                ),
                _now(),
            ),
        )
        transfer_id = int(cur.lastrowid)
        conn.commit()
        return {
            "transfer_id": transfer_id,
            "team_id": team_id,
            "from_workshop_id": from_ws,
            "to_workshop_id": to_workshop_id,
            "prepare_seq": prepare_seq,
            "plan": plan,
            "source_delta": source_delta,
            "target_delta": target_delta,
        }
    except Exception:
        conn.rollback()
        raise


def _fail_transfer(
    conn: sqlite3.Connection, transfer_id: int, reason: str
) -> dict:
    _begin(conn)
    try:
        conn.execute(
            "UPDATE transfer SET status=?, detail=?, applied_at=? WHERE id=?",
            (
                FAILED,
                json.dumps({"reason": reason}, ensure_ascii=False),
                _now(), transfer_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "result": FAILED,
        "transfer_id": transfer_id,
        "reason": reason,
    }


def apply_transfer(
    conn: sqlite3.Connection, transfer_id: int, force_fail: bool = False
) -> dict:
    """写阶段：单事务按预计算的引用笔数 + 确认时的实际引用做增量更新，
    不重扫 inspection 明细。

    方案里的 source_refs_before / target_had 只是准备时的快照；确认时同号
    道岔的引用可能已被其他工班的划转单改过。这里一律以确认时 switch_ref
    的实际行为准：源车间减去本工班引用后归零才删行减台，目标车间按是否
    已有该道岔决定累加还是新增。因此不同工班的待生效单可以依次确认，
    无需因前一单改了引用而重新准备。
    """
    tr = conn.execute(
        "SELECT * FROM transfer WHERE id=?", (transfer_id,)
    ).fetchone()
    if tr is None:
        raise ValueError("划转单不存在")
    if tr["status"] != PENDING:
        if tr["status"] == EFFECTIVE:
            reason = "该单已生效，无需重复确认"
        else:
            reason = (
                "旧单已作废（人工取消/被新单取代/准备期有改动），"
                "按已入账的归属和台数供数；如有新单，照常确认新单即可"
            )
        return {
            "result": tr["status"],
            "transfer_id": transfer_id,
            "reason": reason,
            "noop": True,
        }

    if force_fail:
        out = _fail_transfer(conn, transfer_id, "模拟划转失败（演示用）")
        out["workshop_unchanged"] = True
        return out

    detail = json.loads(tr["detail"])
    plan = detail["plan"]
    month = tr["month"]
    team_id = int(tr["team_id"])
    from_ws = int(tr["from_workshop_id"])
    to_ws = int(tr["to_workshop_id"])

    _begin(conn)
    try:
        # 1) 水位校验：准备之后若有任何巡检改动入账，本单作废，需重新准备
        seq_now = _seq(conn)
        if seq_now != int(tr["prepare_seq"]):
            conn.rollback()
            return _fail_transfer(
                conn, transfer_id,
                f"准备后已有 {seq_now - int(tr['prepare_seq'])} 笔改动入账，"
                "请重新准备划转",
            )

        # 2) 归属校验：工班仍在原车间
        team = conn.execute(
            "SELECT workshop_id FROM team WHERE id=?", (team_id,)
        ).fetchone()
        if team is None or int(team["workshop_id"]) != from_ws:
            conn.rollback()
            return _fail_transfer(
                conn, transfer_id, "工班归属已变化，划转单作废"
            )

        # 3) 按预计算的引用笔数，结合确认时的实际引用增量维护
        #    switch_ref / workshop_count（不查 inspection 明细表）。
        #    准备后其他工班的划转单可能已改过同号道岔的引用，
        #    因此以当前实际行为准，而不是准备时的快照。
        moved = 0
        gained = 0
        for p in plan:
            sw = p["switch_no"]
            n = int(p["team_refs"])

            # 源车间：减去本工班的 n 笔引用；归零则整台划走（删行、台数 -1）
            src = conn.execute(
                "SELECT ref_count FROM switch_ref "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (month, from_ws, sw),
            ).fetchone()
            if src is not None:
                remaining = int(src["ref_count"]) - n
                if remaining > 0:
                    conn.execute(
                        "UPDATE switch_ref SET ref_count=? "
                        "WHERE month=? AND workshop_id=? AND switch_no=?",
                        (remaining, month, from_ws, sw),
                    )
                else:
                    conn.execute(
                        "DELETE FROM switch_ref "
                        "WHERE month=? AND workshop_id=? AND switch_no=?",
                        (month, from_ws, sw),
                    )
                    conn.execute(
                        "UPDATE workshop_count SET distinct_switches = "
                        "distinct_switches - 1 WHERE month=? AND workshop_id=?",
                        (month, from_ws),
                    )
                    moved += 1

            # 目标车间：已有该道岔（含前一单刚划入的）则累加引用，
            # 否则新增一行、台数 +1
            tgt = conn.execute(
                "SELECT ref_count FROM switch_ref "
                "WHERE month=? AND workshop_id=? AND switch_no=?",
                (month, to_ws, sw),
            ).fetchone()
            if tgt is not None:
                conn.execute(
                    "UPDATE switch_ref SET ref_count = ref_count + ? "
                    "WHERE month=? AND workshop_id=? AND switch_no=?",
                    (n, month, to_ws, sw),
                )
            else:
                conn.execute(
                    "INSERT INTO switch_ref(month, workshop_id, switch_no, ref_count) "
                    "VALUES (?,?,?,?)",
                    (month, to_ws, sw, n),
                )
                conn.execute(
                    "UPDATE workshop_count SET distinct_switches = "
                    "distinct_switches + 1 WHERE month=? AND workshop_id=?",
                    (month, to_ws),
                )
                gained += 1

        # 4) 归属与划转单同时更新，实际台数结果一并入账
        from_count = _workshop_count(conn, month, from_ws)
        to_count = _workshop_count(conn, month, to_ws)
        detail["applied"] = {
            "moved_switches": moved,
            "gained_switches": gained,
            "from_count": from_count,
            "to_count": to_count,
        }
        conn.execute(
            "UPDATE team SET workshop_id=? WHERE id=?", (to_ws, team_id)
        )
        conn.execute(
            "UPDATE transfer SET status=?, apply_seq=?, applied_at=?, detail=? "
            "WHERE id=?",
            (
                EFFECTIVE, _seq(conn), _now(),
                json.dumps(detail, ensure_ascii=False), transfer_id,
            ),
        )
        conn.commit()
        return {
            "result": EFFECTIVE,
            "transfer_id": transfer_id,
            "team_id": team_id,
            "from_workshop_id": from_ws,
            "to_workshop_id": to_ws,
            "moved_switches": moved,
            "gained_switches": gained,
            "from_count": from_count,
            "to_count": to_count,
        }
    except Exception:
        conn.rollback()
        raise


def cancel_transfer(conn: sqlite3.Connection, transfer_id: int) -> dict:
    tr = conn.execute(
        "SELECT id, status FROM transfer WHERE id=?", (transfer_id,)
    ).fetchone()
    if tr is None:
        raise ValueError("划转单不存在")
    if tr["status"] == EFFECTIVE:
        # 确认已先入账：迟到的取消不改变已生效状态
        return {
            "result": EFFECTIVE,
            "transfer_id": transfer_id,
            "reason": "单据已生效，保留已生效状态",
            "noop": True,
        }
    if tr["status"] != PENDING:
        return {
            "result": tr["status"],
            "transfer_id": transfer_id,
            "reason": "划转单已闭环，无需取消",
            "noop": True,
        }
    return _fail_transfer(conn, transfer_id, "人工取消划转准备")


# ---------------------------------------------------------------- 查询（供网页）

def dashboard(conn: sqlite3.Connection, month: str) -> dict:
    db.ensure_month_rows(conn, month)
    workshops = conn.execute(
        """
        SELECT w.id, w.name,
               COALESCE(wc.distinct_switches, 0) AS distinct_switches
        FROM workshop w
        LEFT JOIN workshop_count wc
          ON wc.workshop_id = w.id AND wc.month = ?
        ORDER BY w.id
        """,
        (month,),
    ).fetchall()

    teams = conn.execute(
        """
        SELECT t.id, t.name, t.workshop_id, w.name AS workshop_name,
               (SELECT COUNT(*) FROM inspection i
                 WHERE i.team_id=t.id AND i.month=? AND i.status=?) AS active_records,
               (SELECT COUNT(DISTINCT i.switch_no) FROM inspection i
                 WHERE i.team_id=t.id AND i.month=? AND i.status=?) AS active_switches
        FROM team t JOIN workshop w ON w.id = t.workshop_id
        ORDER BY t.id
        """,
        (month, ACTIVE, month, ACTIVE),
    ).fetchall()

    switches_per_workshop = {}
    for r in conn.execute(
        "SELECT workshop_id, switch_no, ref_count FROM switch_ref "
        "WHERE month=? ORDER BY workshop_id, switch_no",
        (month,),
    ).fetchall():
        switches_per_workshop.setdefault(r["workshop_id"], []).append(
            {"switch_no": r["switch_no"], "ref_count": r["ref_count"]}
        )

    transfers = conn.execute(
        """
        SELECT tr.*, t.name AS team_name,
               fw.name AS from_name, tw.name AS to_name
        FROM transfer tr
        JOIN team t ON t.id = tr.team_id
        JOIN workshop fw ON fw.id = tr.from_workshop_id
        JOIN workshop tw ON tw.id = tr.to_workshop_id
        WHERE tr.month=?
        ORDER BY tr.id DESC
        """,
        (month,),
    ).fetchall()
    transfer_dicts = []
    for tr in transfers:
        d = dict(tr)
        try:
            d["detail_obj"] = json.loads(tr["detail"])
        except (TypeError, json.JSONDecodeError):
            d["detail_obj"] = {}
        transfer_dicts.append(d)

    ledger = conn.execute(
        """
        SELECT l.*, t.name AS team_name, w.name AS workshop_name
        FROM inspection_ledger l
        LEFT JOIN team t ON t.id = l.team_id
        LEFT JOIN workshop w ON w.id = l.workshop_id
        WHERE l.month=?
        ORDER BY l.seq DESC LIMIT 15
        """,
        (month,),
    ).fetchall()

    return {
        "month": month,
        "workshops": [dict(r) for r in workshops],
        "teams": [dict(r) for r in teams],
        "switches_per_workshop": switches_per_workshop,
        "transfers": transfer_dicts,
        "ledger": [dict(r) for r in ledger],
        "seq": _seq(conn),
    }
