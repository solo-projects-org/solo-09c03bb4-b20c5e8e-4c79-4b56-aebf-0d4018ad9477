"""演示用种子数据：仅在 inspection 表为空时写入，保证页面一打开就有样例。"""
from __future__ import annotations

from . import db as dbmod
from . import services

# (记录号, 工班名, 道岔号)
SAMPLE_INSPECTIONS = [
    ("JL-2026-0001", "一工班", "101#"),
    ("JL-2026-0002", "一工班", "102#"),
    ("JL-2026-0003", "二工班", "102#"),  # 同车间另一工班巡同一道岔：只算一台
    ("JL-2026-0004", "二工班", "103#"),
    ("JL-2026-0005", "三工班", "201#"),
    ("JL-2026-0006", "三工班", "202#"),
    ("JL-2026-0007", "四工班", "202#"),  # 同车间重复道岔
    ("JL-2026-0008", "五工班", "301#"),
    ("JL-2026-0009", "六工班", "102#"),  # 不同车间的同号道岔，分别计数
]


def seed_if_empty(conn, month: str) -> None:
    row = conn.execute("SELECT COUNT(*) AS c FROM inspection").fetchone()
    if int(row["c"]) > 0:
        return
    team_rows = conn.execute("SELECT id, name FROM team").fetchall()
    team_id = {r["name"]: r["id"] for r in team_rows}
    for record_no, team_name, switch_no in SAMPLE_INSPECTIONS:
        services.add_inspection(
            conn, month, record_no, team_id[team_name], switch_no
        )
