"""Flask 应用工厂与路由。"""
from __future__ import annotations

import os

from flask import Flask, flash, g, redirect, render_template, request, url_for

from . import db as dbmod
from . import services
from .seed import seed_if_empty


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("INSPECTION_SECRET", "dev-secret-key")
    month = dbmod.current_month()
    app.config["MONTH"] = month

    def get_conn():
        if "conn" not in g:
            g.conn = dbmod.connect()
        return g.conn

    @app.teardown_appcontext
    def _close(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    def _parse_team(value: str) -> int:
        return int(value)

    @app.route("/")
    def index():
        conn = get_conn()
        data = services.dashboard(conn, app.config["MONTH"])
        return render_template("index.html", d=data)

    @app.route("/inspections", methods=["POST"])
    def add_inspection():
        conn = get_conn()
        try:
            team_id = _parse_team(request.form["team_id"])
            res = services.add_inspection(
                conn,
                app.config["MONTH"],
                request.form.get("record_no", ""),
                team_id,
                request.form.get("switch_no", ""),
            )
        except (ValueError, KeyError) as exc:
            flash(f"补录失败：{exc}", "error")
            return redirect(url_for("index"))
        if res["result"] == "DUPLICATE":
            flash(
                f"记录号 {res['record_no']} 已存在且为有效巡检，"
                f"按幂等处理未重复入账（流水 #{res['seq']}，"
                f"当时车间台数 {res['workshop_count']}）。",
                "warn",
            )
        else:
            extra = "新道岔，台数 +1" if res.get("new_switch") else "道岔已在本车间，台数不变"
            flash(
                f"补录成功：记录号 {res['record_no']}，道岔 {res['switch_no']}，"
                f"{extra}（流水 #{res['seq']}，车间现行台数 {res['workshop_count']}）。",
                "ok",
            )
        return redirect(url_for("index"))

    @app.route("/withdraw", methods=["POST"])
    def withdraw():
        conn = get_conn()
        try:
            res = services.withdraw_inspection(
                conn, app.config["MONTH"], request.form.get("record_no", "")
            )
        except ValueError as exc:
            flash(f"撤回失败：{exc}", "error")
            return redirect(url_for("index"))
        if res["result"] == "NOT_FOUND":
            flash(f"撤回失败：记录号 {res['record_no']} 不存在。", "error")
        elif res["result"] == "ALREADY_WITHDRAWN":
            flash(
                f"记录号 {res['record_no']} 早已撤回，未重复处理"
                f"（流水 #{res['seq']}）。",
                "warn",
            )
        else:
            flash(
                f"撤回成功：记录号 {res['record_no']}，道岔 {res['switch_no']}"
                f"（流水 #{res['seq']}，车间现行台数 {res['workshop_count']}）。",
                "ok",
            )
        return redirect(url_for("index"))

    @app.route("/transfers/prepare", methods=["POST"])
    def prepare_transfer():
        conn = get_conn()
        try:
            team_id = _parse_team(request.form["team_id"])
            to_ws = _parse_team(request.form["to_workshop_id"])
            res = services.prepare_transfer(
                conn, app.config["MONTH"], team_id, to_ws
            )
        except ValueError as exc:
            flash(f"划转准备失败：{exc}", "error")
            return redirect(url_for("index"))
        flash(
            f"划转准备完成（单号 {res['transfer_id']}，水位 seq={res['prepare_seq']}）："
            f"源车间台数变化 {res['source_delta']}，目标车间台数变化 +{res['target_delta']}；"
            "准备期间仍可补录/撤回，生效时会校验水位。",
            "warn",
        )
        return redirect(url_for("index"))

    @app.route("/transfers/<int:transfer_id>/apply", methods=["POST"])
    def apply_transfer(transfer_id: int):
        conn = get_conn()
        force_fail = request.form.get("force_fail") == "1"
        try:
            res = services.apply_transfer(conn, transfer_id, force_fail)
        except ValueError as exc:
            flash(f"划转失败：{exc}", "error")
            return redirect(url_for("index"))
        if res["result"] == services.FAILED:
            if res.get("noop"):
                # 已取消/被新单取代的旧单：提示已作废，按已入账数据供数
                flash(f"划转单 {transfer_id}：{res.get('reason')}。", "warn")
            else:
                flash(
                    f"划转单 {transfer_id} 失败/作废：{res.get('reason')}。"
                    "工班仍按原归属供数，已入账的巡检改动不撤销。",
                    "error",
                )
        elif res.get("noop"):
            flash(
                f"划转单 {transfer_id}：{res.get('reason')}，未做任何改动。",
                "warn",
            )
        else:
            flash(
                f"划转生效（单号 {transfer_id}）：工班已划归新车间，"
                f"源车间减 {res['moved_switches']} 台、目标车间增 "
                f"{res['gained_switches']} 台；源车间现行台数 "
                f"{res['from_count']}，目标车间现行台数 {res['to_count']}。",
                "ok",
            )
        return redirect(url_for("index"))

    @app.route("/transfers/<int:transfer_id>/cancel", methods=["POST"])
    def cancel_transfer(transfer_id: int):
        conn = get_conn()
        try:
            res = services.cancel_transfer(conn, transfer_id)
        except ValueError as exc:
            flash(f"取消失败：{exc}", "error")
            return redirect(url_for("index"))
        if res.get("noop"):
            # 确认已先入账等迟到取消：提示现状，不做改动
            flash(f"划转单 {transfer_id}：{res.get('reason')}。", "warn")
        else:
            flash(f"划转单 {transfer_id} 已取消，归属与台数均未变化。", "warn")
        return redirect(url_for("index"))

    @app.route("/healthz")
    def healthz():
        return {"status": "ok", "month": app.config["MONTH"]}

    with app.app_context():
        conn = get_conn()
        dbmod.init_db(conn)
        seed_if_empty(conn, app.config["MONTH"])

    return app
