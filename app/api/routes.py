from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
import json
from uuid import NAMESPACE_URL, uuid5
from sqlalchemy.exc import IntegrityError
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.api.schemas import (
    DailyAggregationResponse,
    JobResponse,
    QueryEstimateRequest,
    QueryEstimateResponse,
    QueryRequest,
)
from app.api.auth_routes import get_current_user, require_superadmin
from app.core.config import Settings, get_settings
from app.database import get_db
from app.domain.event_codes import EventCodeExtractionError, extract_event_codes, missing_event_codes, normalize_question
from app.domain.partitions import PartitionRange, calendar_date_range, latest_calendar_days
from app.infrastructure.odps_gateway import OdpsGateway, QueryCost
from app.services.query_plan import build_query_plan, plan_fingerprint
from app.domain.query_filters import effective_filters, export_limit
from app.infrastructure.sql_renderer import SqlTemplateError
from app.models import JobStatus, QueryJob, QueryJobContext
from app.services.cost_estimates import (
    CostEstimateTokenError,
    issue_cost_estimate_token,
    verify_cost_estimate_token,
)
from app.services.auth import SessionPrincipal
from app.services.query_jobs import admin_summary, create_job, get_daily_aggregation, record_download
from app.services.task_dispatch import dispatch_query_job
from app.services.usage_stats import DailyBudgetExceeded, record_usage_event, reserve_daily_budget

router = APIRouter(prefix="/api/v1")


def _client_ip(request: Request) -> str | None:
    # 生产环境只允许受信任 Nginx/Ingress 写入转发地址；不要直接信任公网 X-Forwarded-For。
    return request.client.host if request.client else None


def _job_response(db: Session, job: QueryJob) -> JobResponse:
    context = db.get(QueryJobContext, job.id)
    codes = (json.loads(context.event_codes_json) if context else []) or [job.event_code]
    log_type = context.log_type if context else "client"
    aggregation = (
        [
            DailyAggregationResponse(event_date=item.event_date, event_code=item.event_code or job.event_code, pv=item.pv, uv=item.uv)
            for item in get_daily_aggregation(db, job.id)
        ]
        if job.status == JobStatus.SUCCEEDED
        else []
    )
    return JobResponse(
        event_codes=codes,
        missing_event_codes=missing_event_codes(codes, [item.event_code for item in aggregation], log_type) if job.status == JobStatus.SUCCEEDED else [],
        total_row_count=sum(item.pv for item in aggregation) if job.status == JobStatus.SUCCEEDED else None,
        truncated=bool(aggregation and job.detail_row_count is not None and sum(item.pv for item in aggregation) > job.detail_row_count),
        export_limit=context.export_limit if context else 200000,
        log_type=context.log_type if context else "client",
        id=job.id,
        status=job.status,
        event_code=job.event_code,
        created_at=job.created_at,
        detail_row_count=job.detail_row_count,
        error_message=job.error_message if job.status == JobStatus.FAILED else None,
        aggregation=aggregation,
    )


def _signing_secret(settings: Settings) -> str:
    if settings.cost_estimate_token_secret:
        return settings.cost_estimate_token_secret
    if settings.app_env != "production":
        return "development-only-cost-estimate-secret"
    raise HTTPException(status_code=503, detail="生产环境尚未配置费用评估签名密钥。")


def _query_context(
    question: str,
    days: int,
    settings: Settings,
    start_date: date | None = None,
    end_date: date | None = None,
    log_type: str = "client",
    filters=None,
) -> tuple[list[str], PartitionRange, str, str, int]:
    try:
        normalized_question = normalize_question(question)
        event_code = extract_event_codes(question, log_type)
        today = datetime.now(ZoneInfo(settings.timezone)).date()
        if (start_date is None) != (end_date is None):
            raise ValueError("开始日期和结束日期必须同时填写。")
        if start_date is not None and end_date is not None:
            partitions = calendar_date_range(
                today=today,
                start_date=start_date,
                end_date=end_date,
                fmt=settings.partition_date_format,
            )
            resolved_days = (end_date - start_date).days + 1
        else:
            partitions = latest_calendar_days(today, settings.partition_date_format, days)
            resolved_days = days
        sql, _ = build_query_plan(settings, event_code, partitions, log_type, filters)
    except EventCodeExtractionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SqlTemplateError as exc:
        raise HTTPException(status_code=503, detail=f"查询模板配置错误：{exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return event_code, partitions, sql, normalized_question, resolved_days


@router.post("/query-estimates", response_model=QueryEstimateResponse)
def estimate_query(
    request_body: QueryEstimateRequest,
    request: Request,
    principal: SessionPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> QueryEstimateResponse:
    settings = get_settings()
    event_code, partitions, sql, _, resolved_days = _query_context(
        request_body.question,
        request_body.days,
        settings,
        request_body.start_date,
        request_body.end_date,
        request_body.log_type,
        request_body.filters,
    )
    record_usage_event(
        db,
        principal=principal,
        event_type="cost_estimate",
        event_code=event_code[0],
    )
    try:
        gateway = OdpsGateway(settings)
        detail_sql, aggregation_sql = build_query_plan(settings, event_code, partitions, request_body.log_type, request_body.filters)
        costs = [gateway.estimate_sql_cost(statement) for statement in (detail_sql, aggregation_sql)]
        cost = QueryCost(
            input_size_bytes=sum(item.input_size_bytes for item in costs),
            complexity=max(item.complexity for item in costs),
            udf_count=sum(item.udf_count for item in costs),
        )
    except Exception as exc:
        message = str(exc).strip()[:300] or type(exc).__name__
        raise HTTPException(status_code=502, detail=f"ODPS 费用评估失败：{message}") from exc

    input_size_gib = cost.input_size_bytes / (1024**3)
    estimated_amount = input_size_gib * settings.cost_estimate_price_per_gib_cny
    token, expires_at = issue_cost_estimate_token(
        secret=_signing_secret(settings),
        requester_id=principal.username,
        event_code=" ".join(event_code),
        partition_start=partitions.start,
        partition_end=partitions.end,
        estimated_amount_cny=estimated_amount,
        ttl_seconds=settings.cost_estimate_token_ttl_seconds,
        query_fingerprint=plan_fingerprint((detail_sql, aggregation_sql)),
        log_type=request_body.log_type,
    )
    return QueryEstimateResponse(
        event_codes=event_code,
        log_type=request_body.log_type,
        event_code=" ".join(event_code),
        days=resolved_days,
        partition_start=partitions.start,
        partition_end=partitions.end,
        input_size_bytes=cost.input_size_bytes,
        input_size_gib=round(input_size_gib, 6),
        complexity=cost.complexity,
        udf_count=cost.udf_count,
        estimated_amount_cny=round(estimated_amount, 4),
        price_per_gib_cny=settings.cost_estimate_price_per_gib_cny,
        expires_at=datetime.fromtimestamp(expires_at, tz=UTC),
        estimate_token=token,
    )


@router.post("/query-requests", response_model=JobResponse, status_code=status.HTTP_202_ACCEPTED)
def submit_query(
    request_body: QueryRequest,
    request: Request,
    principal: SessionPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JobResponse:
    settings = get_settings()
    event_code, partitions, _, normalized_question, resolved_days = _query_context(
        request_body.question,
        request_body.days,
        settings,
        request_body.start_date,
        request_body.end_date,
        request_body.log_type,
        request_body.filters,
    )
    try:
        claims = verify_cost_estimate_token(
            request_body.estimate_token,
            query_fingerprint=plan_fingerprint(build_query_plan(settings, event_code, partitions, request_body.log_type, request_body.filters)),
            secret=_signing_secret(settings),
            requester_id=principal.username,
            event_code=" ".join(event_code),
            partition_start=partitions.start,
            partition_end=partitions.end,
            log_type=request_body.log_type,
        )
    except CostEstimateTokenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # The signed estimate is the submission key. Flush the job first so that
    # competing requests must win the primary key before reserving any budget.
    job_id = str(uuid5(NAMESPACE_URL, request_body.estimate_token))
    try:
        job = create_job(
            db,
            job_id=job_id,
            commit=False,
            source="web",
            requester_id=principal.username,
            requester_name=principal.display_name,
            requester_ip=_client_ip(request),
            raw_question=normalized_question,
            event_code=event_code[0],
            event_codes=event_code,
            partition_start=partitions.start,
            partition_end=partitions.end,
            days=resolved_days,
            estimated_amount_cny=claims.estimated_amount_cny,
            filters=effective_filters(request_body.filters, request_body.log_type).model_dump(),
            export_limit=export_limit(settings),
            log_type=request_body.log_type,
        )
    except IntegrityError:
        db.rollback()
        existing = db.get(QueryJob, job_id)
        if existing is None or existing.requester_id != principal.username:
            raise
        return _job_response(db, existing)

    # Publish the job, context and usage event in one transaction.
    try:
        reserve_daily_budget(
            db,
            commit=False,
            principal=principal,
            amount_cny=claims.estimated_amount_cny,
            event_code=event_code[0],
            timezone=settings.timezone,
        )
        db.commit()
    except DailyBudgetExceeded as exc:
        db.rollback()
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    try:
        dispatch_query_job(job.id, settings)
    except Exception as exc:
        # 保留任务记录，方便后台发现 Redis/Worker 不可用问题。
        raise HTTPException(status_code=503, detail="任务队列不可用，请稍后重试。") from exc
    return _job_response(db, job)


@router.get("/jobs/{job_id}", response_model=JobResponse)
def get_job(
    job_id: str,
    principal: SessionPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JobResponse:
    job = db.get(QueryJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在。")
    if job.requester_id != principal.username and not principal.is_superadmin:
        raise HTTPException(status_code=403, detail="无权查看该任务。")
    return _job_response(db, job)


@router.get("/jobs/{job_id}/download")
def download_job(
    job_id: str,
    request: Request,
    principal: SessionPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileResponse:
    job = db.get(QueryJob, job_id)
    if job is None or job.status != JobStatus.SUCCEEDED or not job.artifact_path:
        raise HTTPException(status_code=404, detail="结果文件尚不可下载。")
    if job.requester_id != principal.username and not principal.is_superadmin:
        raise HTTPException(status_code=403, detail="无权下载该任务。")
    artifact = Path(job.artifact_path)
    if not artifact.is_file():
        raise HTTPException(status_code=410, detail="结果文件已过期或被清理。")
    record_download(
        db,
        job=job,
        requester_id=principal.username,
        requester_ip=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    return FileResponse(
        artifact,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=artifact.name,
    )


@router.get("/admin/stats")
def get_admin_stats(
    _: SessionPrincipal = Depends(require_superadmin), db: Session = Depends(get_db)
) -> dict[str, int]:
    return admin_summary(db)
