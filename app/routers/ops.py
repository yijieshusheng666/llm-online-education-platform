"""运营与审计（FR-10-01、FR-10-02；表 6-2）。"""
from __future__ import annotations

from fastapi import Depends, APIRouter, Request

from .. import config, db
from ..api_util import bad, json_object, forbidden, ok, paginate
from ..roles import Role
from ..security import current_user, Principal
from ..services import analytics

router = APIRouter()


@router.get("/api/usage/summary")
def usage_summary(org_id: int | None = None, course_id: int | None = None,
                  days: int = 30, user: Principal = Depends(current_user)):
    """调用量与成本统计（表 6-2）。权限：平台管理员。"""
    if user.role is not Role.ADMIN:
        raise forbidden("仅平台管理员可查看调用量与成本")
    where = "WHERE datetime(created_at) >= datetime('now', ?)"
    sql_day = f"-{max(1, days)} days"
    params: list = [sql_day]
    if org_id is not None:
        where += (" AND (course_id IN (SELECT id FROM course WHERE org_id=?)"
                  " OR (course_id IS NULL AND user_id IN (SELECT id FROM app_user WHERE org_id=?)))")
        params.extend([org_id, org_id])
    if course_id:
        where += " AND course_id=?"
        params.append(course_id)

    by_scene = db.query(
        f"SELECT scene, COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS pt,"
        f" COALESCE(SUM(completion_tokens),0) AS ct,"
        f" COALESCE(AVG(latency_ms),0) AS avg_latency,"
        f" SUM(CASE WHEN error_code IS NOT NULL THEN 1 ELSE 0 END) AS errors"
        f" FROM model_call_log {where} GROUP BY scene ORDER BY calls DESC", params)
    by_model = db.query(
        f"SELECT provider, model, COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS pt,"
        f" COALESCE(SUM(completion_tokens),0) AS ct FROM model_call_log {where}"
        f" GROUP BY provider, model ORDER BY calls DESC", params)
    daily = db.query(
        f"SELECT date(created_at) AS day, COUNT(*) AS calls,"
        f" COALESCE(SUM(prompt_tokens+completion_tokens),0) AS tokens"
        f" FROM model_call_log {where} GROUP BY day ORDER BY day", params)

    scenes = []
    total_cost = 0.0
    total_pt = total_ct = total_calls = 0
    for r in by_scene:
        cost = (r["pt"] / 1000 * config.COST_PER_1K_PROMPT
                + r["ct"] / 1000 * config.COST_PER_1K_COMPLETION)
        total_cost += cost
        total_pt += r["pt"]
        total_ct += r["ct"]
        total_calls += r["calls"]
        scenes.append({
            "scene": r["scene"],
            "calls": r["calls"],
            "prompt_tokens": r["pt"],
            "completion_tokens": r["ct"],
            "total_tokens": r["pt"] + r["ct"],
            "avg_latency_ms": round(r["avg_latency"], 1),
            "errors": r["errors"],
            "cost_cny": round(cost, 4),
        })

    return ok({
        "window_days": max(1, days),
        "total_calls": total_calls,
        "total_tokens": total_pt + total_ct,
        "total_cost_cny": round(total_cost, 4),
        "pricing": {
            "prompt_per_1k_cny": config.COST_PER_1K_PROMPT,
            "completion_per_1k_cny": config.COST_PER_1K_COMPLETION,
        },
        "by_scene": scenes,
        "by_model": [dict(r) for r in by_model],
        "daily": [dict(r) for r in daily],
        "prompt_versions": [dict(r) for r in db.query(
            f"SELECT prompt_version, COUNT(*) AS calls FROM model_call_log {where}"
            f" GROUP BY prompt_version ORDER BY calls DESC", params)],
    })


@router.get("/api/audit-logs")
def audit_logs(action: str | None = None, result: str | None = None,
               user_id: int | None = None, page: int = 1, size: int = 50,
               user: Principal = Depends(current_user)):
    """审计日志查询（表 6-2）。权限：平台管理员。"""
    if user.role is not Role.ADMIN:
        raise forbidden("仅平台管理员可查询审计日志")
    sql = "SELECT a.*, u.account FROM audit_log a LEFT JOIN app_user u ON u.id=a.user_id WHERE 1=1"
    params: list = []
    if action:
        sql += " AND a.action=?"
        params.append(action)
    if result:
        sql += " AND a.result=?"
        params.append(result)
    if user_id:
        sql += " AND a.user_id=?"
        params.append(user_id)
    sql += " ORDER BY a.id DESC"
    rows = db.query(sql, params)
    items = [{
        "id": r["id"],
        "user_id": r["user_id"],
        "account": r["account"],
        "action": r["action"],
        "target_type": r["target_type"],
        "target_id": r["target_id"],
        "ip": r["ip"],
        "result": r["result"],
        "detail": r["detail"],
        "created_at": r["created_at"],
    } for r in rows]
    return ok(paginate(items, page, size))


@router.get("/api/config/mastery-params")
def get_mastery_params(user: Principal = Depends(current_user)):
    if user.role not in (Role.ADMIN, Role.COURSE_ADMIN):
        raise forbidden("无权限")
    params, version = analytics.current_params()
    return ok({"params": params, "calc_version": version})


@router.put("/api/config/mastery-params")
async def put_mastery_params(request: Request, user: Principal = Depends(current_user)):
    """掌握度规则参数可配置，变更记录版本（需求 3.2.4、7.5）。"""
    if user.role is not Role.ADMIN:
        raise forbidden("仅平台管理员可修改计算参数")
    payload = await json_object(request)
    try:
        result = analytics.update_params(payload or {}, user.user_id)
    except analytics.CalcError as e:
        raise bad(str(e))
    return ok(result)


@router.get("/api/health")
def health():
    from ..services.llm import gateway
    return ok({
        "status": "ok",
        "llm": gateway().status(),
        "kb_threshold": config.SIM_THRESHOLD,
    })
