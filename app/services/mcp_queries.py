"""MCP quote, reservation and dispatch. One persisted SQL per approval."""
import hashlib
import json
import logging
import time
import uuid
from datetime import date, datetime, UTC
from decimal import Decimal, ROUND_CEILING
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update, func

from app.core.config import get_settings
from app.database import SessionLocal
from app.domain.partitions import latest_calendar_days, calendar_date_range
from app.domain.query_filters import QueryFilters, export_limit
from app.infrastructure.odps_gateway import OdpsGateway
from app.models import (McpPlan, McpPolicy, McpCredential, QueryJob, QueryJobContext,
                        JobStatus, UsageEvent, UserAccount)
from app.services.query_plan import build_query_plan
from app.services import mcp_cache as cache
from app.services.mcp_cache import Rejected

ZONE = ZoneInfo("Asia/Shanghai")
APPROVAL_THRESHOLD_UNITS = 15 * 10_000  # Same rounded units as the budget ledger.


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Event(Strict):
    code: str = Field(pattern=r"^[A-Za-z0-9_]{5,32}$")
    suffix: str | None = Field(default=None, pattern=r"^0{0,3}[1-3]$")


class Version(Strict):
    mode: Literal["greater_equal","greater","enum","exclude"] = "greater_equal"
    values: list[str] = Field(min_length=1, max_length=50)


class Filters(Strict):
    version: Version | None = None


class Dates(Strict):
    start: date
    end: date


class Yesterday(Strict):
    preset: Literal["yesterday"]


class Estimate(Strict):
    log_type: Literal["client"] = "client"
    events: list[Event] = Field(min_length=1, max_length=50)
    date_range: Dates | Yesterday = Field(default_factory=lambda: Yesterday(preset="yesterday"))
    filters: Filters = Field(default_factory=Filters)
    result_mode: Literal["aggregate","details","sample"] = "aggregate"
    fields: list[str] | None = Field(default=None, min_length=1, max_length=40)
    sample_size: int = Field(default=100, ge=1, le=500)


class Submit(Strict):
    estimate_id: uuid.UUID
    idempotency_key: str = Field(min_length=1, max_length=128)


class Page(Strict):
    job_id: uuid.UUID
    offset: int = Field(default=0, ge=0, le=10**8)
    limit: int = Field(default=100, ge=1, le=500)


class Analysis(Page):
    group_by: list[str] = Field(min_length=1, max_length=5)
    metrics: list[Literal["count","percentage"]] = Field(default_factory=lambda: ["count","percentage"])


def normalized(v):
    settings = get_settings()
    today = datetime.now(ZONE).date()
    fmt = settings.partition_date_format
    dates = v.date_range
    if isinstance(dates, Dates):
        p = calendar_date_range(today=today, start_date=dates.start, end_date=dates.end, fmt=fmt)
        days = (dates.end - dates.start).days + 1
    else:
        p, days = latest_calendar_days(today, fmt), 1
    codes = list(dict.fromkeys(e.code + ("-" + e.suffix.zfill(4) if e.suffix else "") for e in v.events))
    ver = v.filters.version
    agg = v.result_mode == "aggregate"
    if (agg and v.fields) or (v.result_mode != "sample" and "sample_size" in v.model_fields_set):
        raise Rejected("INVALID_MODE_OPTIONS")
    fields = cache.AGG if agg else v.fields or cache.DEFAULT
    if not agg:
        cache.check_fields(fields)
    filters = QueryFilters(version_mode=ver.mode if ver else "greater_equal",
                           versions=ver.values if ver else [],
                           value_fields=[c for c in fields if c.startswith("value")])
    if ver and not filters.versions:
        raise Rejected("INVALID_VERSION")
    cap = min(export_limit(settings), v.sample_size if v.result_mode == "sample" else 200000)
    detail, aggregate = build_query_plan(settings, codes, p, filters=filters, row_limit=cap)
    if agg:
        sql = aggregate
    else:
        # Project only authorized identifiers before any data leaves MaxCompute.
        base = detail.rsplit("\nLIMIT ", 1)[0]
        sql = f"SELECT {', '.join(fields)} FROM (\n{base}\n) mcp_detail LIMIT {cap};"
    summary = dict(start=p.start, end=p.end, days=days, events=codes,
                   version_mode=filters.version_mode, versions=filters.versions,
                   fields=fields, result_mode=v.result_mode, cap=None if agg else cap,
                   project=settings.odps_project, endpoint=settings.odps_endpoint)
    return sql, summary


def estimate(db, user, v):
    sql, summary = normalized(v)
    now = time.time()
    changed = db.execute(update(McpCredential).where(
        McpCredential.user_id == user.id, McpCredential.last_estimate <= now-60
    ).values(last_estimate=now))
    if not changed.rowcount:
        raise Rejected("ESTIMATE_RATE_LIMIT_60S")
    db.commit()
    settings = get_settings()
    size = OdpsGateway(settings).estimate_sql_cost(sql).input_size_bytes
    price = Decimal(str(settings.cost_estimate_price_per_gib_cny))
    if size <= 0 or not price.is_finite() or price <= 0:
        raise Rejected("COST_UNAVAILABLE")
    units = int((size * price * 10000 / 2**30).to_integral_value(rounding=ROUND_CEILING))
    if units > 500000:
        raise Rejected("PER_QUERY_LIMIT_50_CNY")
    eid = str(uuid.uuid4())
    expires = time.time()+600
    db.add(McpPlan(id=eid, user_id=user.id, statement=sql, summary=json.dumps(summary),
                   units=units, expires=expires))
    db.add(UsageEvent(user_id=user.id, username=user.username, event_type="mcp_estimate"))
    db.commit()
    return public_plan(eid, summary, units, expires)


def public_plan(eid, summary, units, expires):
    required = units >= APPROVAL_THRESHOLD_UNITS
    return dict(estimate_id=eid, estimated_cny=f"{units/10000:.4f}", expires_at=expires,
                approval_required=required,
                normalized_query={k:v for k,v in summary.items() if k not in ("project","endpoint")},
                confirmation_url=(get_settings().mcp_public_url.rstrip("/") + "/?mcp=" + eid) if required else None)


def owned(db, uid, eid):
    plan = db.scalar(select(McpPlan).filter_by(user_id=uid, id=str(eid)))
    if not plan:
        raise Rejected("NOT_FOUND")
    return plan


def require_aggregate(db, uid, name, args):
    # Enforce policy even for plans created earlier by the same user's legacy client.
    if name == "estimate_event_query":
        mode = args.result_mode
    elif name == "submit_event_query":
        mode = json.loads(owned(db, uid, args.estimate_id).summary)["result_mode"]
    elif name == "get_event_query":
        plan = db.scalar(select(McpPlan).filter_by(user_id=uid, job_id=str(args.job_id)))
        if not plan:
            raise Rejected("NOT_FOUND")
        mode = json.loads(plan.summary)["result_mode"]
    else:
        mode = "details"
    if mode != "aggregate":
        raise Rejected("CHATGPT_AGGREGATE_ONLY")


def submit(db, user, args, tasks, ip):
    uid, name = user.id, user.username
    # Acquire a write lock before reading quote/ledger, including on SQLite.
    db.execute(update(McpCredential).where(McpCredential.user_id == uid)
               .values(last_submit=McpCredential.last_submit))
    db.expire_all()
    key = db.get(McpCredential, uid)
    plan = owned(db, uid, args.estimate_id)
    idem = hashlib.sha256(f"{uid}:{args.idempotency_key}".encode()).hexdigest()
    if db.scalar(select(McpPlan.id).filter_by(idem=idem)) not in (None,plan.id):
        raise Rejected("IDEMPOTENCY_CONFLICT")
    if plan.job_id:
        return dict(job_id=plan.job_id, status=db.get(QueryJob, plan.job_id).status.value)
    now = time.time()
    if plan.expires <= now:
        raise Rejected("ESTIMATE_EXPIRED")
    if plan.units >= APPROVAL_THRESHOLD_UNITS and not plan.approved:
        raise Rejected("APPROVAL_REQUIRED")
    if key.last_submit > now-60:
        raise Rejected("SUBMIT_RATE_LIMIT_60S")
    policy = db.get(McpPolicy, 1, with_for_update=True)
    day = datetime.fromtimestamp(now, ZONE).date().isoformat()
    spent = db.scalar(select(func.sum(McpPlan.units)).filter_by(user_id=uid, reserved_day=day)) or 0
    if not policy or policy.daily_units <= 0 or spent+plan.units > policy.daily_units or plan.units > 500000:
        raise Rejected("MCP_BUDGET_EXCEEDED")
    s = json.loads(plan.summary)
    check_scope(s)
    job = str(uuid.uuid4())
    plan.job_id, plan.idem, plan.reserved_day = job, idem, day
    key.last_submit = now
    db.add(QueryJob(id=job, source="mcp", requester_id=name, requester_ip=ip,
                    raw_question=" ".join(s["events"]), event_code=s["events"][0]))
    db.flush()
    db.add(QueryJobContext(job_id=job, partition_start=s["start"], partition_end=s["end"],
           days=s["days"], estimated_amount_cny=plan.units/10000, event_codes_json=json.dumps(s["events"]),
           filters_json=json.dumps(dict(s, value_fields=[f for f in s["fields"] if f.startswith("value")])),
           export_limit=s["cap"] or 0))
    db.add(UsageEvent(user_id=uid, username=name, event_type="mcp_submit", amount_cny=plan.units/10000))
    db.commit()
    tasks.add_task(execute, job)
    return dict(job_id=job, status="queued")


def check_scope(s):
    settings = get_settings()
    if (s["project"],s["endpoint"]) != (settings.odps_project,settings.odps_endpoint):
        raise Rejected("REESTIMATE_REQUIRED")
    if s["result_mode"] != "aggregate":
        cache.check_fields(s["fields"])


def execute(job):
    with SessionLocal() as db:
        claimed = db.execute(update(QueryJob).where(
            QueryJob.id == job, QueryJob.source == "mcp", QueryJob.status == JobStatus.QUEUED
        ).values(status=JobStatus.RUNNING, started_at=datetime.now(UTC)))
        if not claimed.rowcount:
            return
        db.commit()
        try:
            plan = db.scalar(select(McpPlan).filter_by(job_id=job))
            s = json.loads(plan.summary)
            check_scope(s)
            statement = plan.statement
            db.commit()
            with OdpsGateway(get_settings()).open_rows(statement) as stream:
                record = db.get(QueryJob, job)
                record.odps_instance_id = stream.instance_id
                db.commit()
                count = cache.store(job, s["fields"], stream, s["cap"])
            plan.cache_until = time.time()+86400
            if s["cap"]:
                record.detail_row_count = count
            record.status = JobStatus.SUCCEEDED
        except Exception:
            db.rollback()
            logging.exception("MCP job %s needs review; do not retry automatically", job)
            record = db.get(QueryJob, job)
            record.status = JobStatus.FAILED
            record.error_code = "NEEDS_REVIEW"
        record.completed_at = datetime.now(UTC)
        db.commit()


def result(db, uid, name, args):
    job = str(args.job_id)
    plan = db.scalar(select(McpPlan).filter_by(user_id=uid, job_id=job))
    if not plan:
        raise Rejected("NOT_FOUND")
    record = db.get(QueryJob, job)
    s = json.loads(plan.summary)
    mode = s["result_mode"]
    status = dict(job_id=job, status=record.status.value, instance=record.odps_instance_id,
                  result_mode=mode, expires_at=plan.cache_until, error=record.error_code)
    if record.status != JobStatus.SUCCEEDED:
        return status
    if not plan.cache_until or time.time() >= plan.cache_until:
        raise Rejected("CACHE_EXPIRED")
    check_scope(s)
    if name == "get_event_query":
        if mode != "aggregate":
            return dict(status, cached_rows=record.detail_row_count, row_limit=s["cap"])
    elif mode == "aggregate":
        raise Rejected("DETAIL_APPROVAL_REQUIRED")
    elif name == "get_event_details" and mode != "details":
        raise Rejected("DETAIL_APPROVAL_REQUIRED")
    groups = args.group_by if name == "analyze_event_result" else None
    data = cache.read(job, s["fields"], args.offset, args.limit, groups,
                      sample=mode == "sample" or name == "get_event_sample")
    if groups:
        wanted = groups + list(dict.fromkeys(args.metrics))
        positions = [data["columns"].index(col) for col in wanted]
        data["columns"] = wanted
        data["rows"] = [[row[i] for i in positions] for row in data["rows"]]
    return dict(status, **data, row_limit=s["cap"],
                possibly_truncated=bool(s["cap"] and data["cached_rows"] >= s["cap"]))
