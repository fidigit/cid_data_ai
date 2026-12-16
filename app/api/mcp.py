"""Stateless Streamable HTTP: JSON responses; no server-side notification stream."""
import hashlib
import json
import logging
import time
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.api.auth_routes import get_current_user, require_superadmin
from app.api import chatgpt_oauth as oauth
from app.api.usage_routes import DailyLimitRequest
from app.core.config import get_settings
from app.database import get_db
from app.version import VERSION
from app.models import McpCredential, McpPlan, McpPolicy, UserAccount
from app.services import mcp_queries as q

router = APIRouter()
QUOTE_FLOW = ("只估价或要求等确认时，展示估价后停止。用户要求查询时，若 approval_required=false（低于15元），"
              "直接调用 submit_event_query；否则展示 confirmation_url，等待本人在网页批准后再提交。")
TOOLS = {
    "estimate_event_query": (q.Estimate, "仅估价。默认昨天客户端 PV/UV，CID 必填。sample 为前 N 行，details 为明细。" + QUOTE_FLOW),
    "submit_event_query": (q.Submit, "执行付费查询。低于15元免网页批准，15元及以上必须本人网页批准。仅估价时禁止提交。用 estimate_id 作为 idempotency_key，重试沿用原参数。"),
    "get_event_query": (q.Page, "查看任务状态；聚合模式返回分页 PV/UV。"),
    "get_event_sample": (q.Page, "读取已批准的样本或明细缓存，默认100行，非随机。"),
    "get_event_details": (q.Page, "只读本人明细缓存，每页最多500行。"),
    "analyze_event_result": (q.Analysis, "按已批准的缓存字段分组，返回行数及占缓存比例，非全量推算。"),
}


def origin(request, required=False):
    site = request.headers.get("origin")
    if (required or site is not None) and site != get_settings().mcp_public_url.rstrip("/"):
        raise HTTPException(403, "来源不匹配，请检查 MCP_PUBLIC_URL")


def employee(request, db):
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise oauth.challenge()
    digest = hashlib.sha256(header[7:].encode()).hexdigest()
    user = db.scalar(select(UserAccount).join(McpCredential).where(
        McpCredential.digest == digest, UserAccount.is_active.is_(True)))
    if user:
        return user, False
    user = oauth.resolve(db, header[7:])
    if user is None:
        raise oauth.challenge()
    return user, True


def tool_specs(enabled, restricted):
    for name,(model,description) in TOOLS.items():
        if restricted and name not in {"estimate_event_query","submit_event_query","get_event_query"}:
            continue
        schema = model.model_json_schema()
        if restricted and name == "estimate_event_query":
            schema["properties"]["result_mode"]["enum"] = ["aggregate"]
            for key in ("fields", "sample_size"):
                schema["properties"].pop(key, None)
            description = "仅估价客户端每日 PV/UV，默认昨天。事件必填。" + QUOTE_FLOW
        spec = dict(name=name, description=description, inputSchema=schema,
                    annotations=dict(readOnlyHint=name not in {"estimate_event_query","submit_event_query"},
                                     destructiveHint=False,openWorldHint=False))
        if enabled:
            schemes = [{"type":"oauth2","scopes":[oauth.SCOPE]}]
            spec.update(securitySchemes=schemes, _meta={"securitySchemes":schemes})
        yield spec


@router.post("/mcp")
def rpc(body: dict, request: Request, tasks: BackgroundTasks, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    method = body.get("method")
    settings = get_settings()
    enabled = settings.chatgpt_oauth_enabled
    if not enabled or request.headers.get("origin") != "https://chatgpt.com":
        origin(request)
    discovery = method in ("initialize","notifications/initialized","ping","tools/list")
    if enabled and discovery and not request.headers.get("authorization"):
        user, chatgpt = None, True
    else:
        user, chatgpt = employee(request, db)
    restricted = chatgpt and not settings.chatgpt_allow_details
    reply = {"jsonrpc":"2.0", "id":body.get("id")}
    params = body.get("params") or {}
    if body.get("jsonrpc") != "2.0" or not isinstance(params, dict) or not isinstance(method,str):
        return dict(reply, error=dict(code=-32600, message="Invalid Request"))
    if "id" not in body:
        return Response(status_code=202)
    if method == "initialize":
        version = params.get("protocolVersion")
        if version not in ("2025-03-26","2025-06-18","2025-11-25"):
            version = "2025-03-26"
        result = dict(protocolVersion=version, capabilities={"tools":{}},
                      serverInfo={"name":"laicha", "version":VERSION})
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools":list(tool_specs(chatgpt, restricted))}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name,str) or name not in TOOLS:
            return dict(reply,error=dict(code=-32602,message="Unknown tool"))
        failed = True
        try:
            args = TOOLS[name][0].model_validate(params.get("arguments",{}))
            if restricted:
                q.require_aggregate(db,user.id,name,args)
            if name == "estimate_event_query":
                value = q.estimate(db,user,args)
            elif name == "submit_event_query":
                value = q.submit(db,user,args,tasks,request.client.host if request.client else None)
            else:
                value = q.result(db,user.id,name,args)
            failed = False
        except q.Rejected as exc:
            value = {"error":str(exc)}
        except ValueError:
            value = {"error":"INVALID_ARGUMENTS"}
        except Exception:
            logging.exception("MCP tool failed: %s", name)
            value = {"error":"SERVICE_ERROR"}
        finally:
            db.rollback()
        result = dict(isError=failed, content=[dict(type="text", text=json.dumps(
            value, ensure_ascii=False, separators=(",",":")))])
    else:
        return dict(reply,error=dict(code=-32601,message="Method not found"))
    return dict(reply,result=result)


@router.get("/api/v1/mcp/plans/{eid}")
def preview(eid: UUID, response: Response, user=Depends(get_current_user), db: Session=Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    try:
        plan = q.owned(db,user.user_id,eid)
    except q.Rejected:
        raise HTTPException(404)
    return dict(q.public_plan(plan.id,json.loads(plan.summary),plan.units,plan.expires),
                approved=plan.approved, submitted=bool(plan.job_id), expired=plan.expires<=time.time())


@router.post("/api/v1/mcp/plans/{eid}/approve")
def approve(eid: UUID, request: Request, user=Depends(get_current_user), db: Session=Depends(get_db)):
    origin(request, required=True)
    changed = db.execute(update(McpPlan).where(
        McpPlan.id==str(eid), McpPlan.user_id==user.user_id, McpPlan.expires>time.time(),
        McpPlan.job_id.is_(None)
    ).values(approved=True))
    if not changed.rowcount:
        raise HTTPException(409,"估价不存在、已提交或已过期")
    db.commit()
    return {"approved":True}


@router.put("/api/v1/admin/settings/mcp-limit")
def limit(body: DailyLimitRequest, request: Request, user=Depends(require_superadmin),
          db: Session=Depends(get_db)):
    origin(request, required=True)
    if body.amount_cny > 100000:
        raise HTTPException(422,"每日限额不得超过 100000 元")
    policy = db.get(McpPolicy,1,with_for_update=True) or McpPolicy(id=1)
    policy.daily_units = round(body.amount_cny * 10000)
    db.add(policy)
    db.commit()
    return {"daily_limit":policy.daily_units/10000}
