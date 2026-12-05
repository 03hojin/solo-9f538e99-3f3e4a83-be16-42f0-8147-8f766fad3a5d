"""值班页（服务端渲染首屏数据，交互由 static/app.js 调 API 完成）。"""

from flask import Blueprint, redirect, render_template, request, url_for

from .db import get_conn
from .seals import get_sealed_list
from .services import ApiError, get_duty_state

pages_bp = Blueprint("pages", __name__)


@pages_bp.get("/")
def index():
    return redirect(url_for("pages.duty"))


@pages_bp.get("/duty")
def duty():
    state = get_duty_state(get_conn())
    # ?seal_view=<order_id>：首屏直接展示某张已封单的交班清单（刷新后仍一致）
    seal_view = None
    raw_view = request.args.get("seal_view")
    if raw_view:
        try:
            seal_view = get_sealed_list(get_conn(), raw_view)
        except ApiError as err:
            seal_view = {"error": err.message, "code": err.code}
    return render_template("duty.html", state=state, seal_view=seal_view)
