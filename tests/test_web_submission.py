"""Exercise the real submit transaction and worker with a temporary DB and no network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api import routes
from app.api.schemas import QueryEstimateRequest, QueryRequest
from app.core.config import Settings
from app.database import Base
from app.infrastructure.odps_gateway import OdpsGateway, QueryCost
from app.models import QueryJob, UsageEvent, UserRole, JobStatus
from app.services.auth import SessionPrincipal
from app.workers import tasks


def test_same_estimate_concurrent_submission_and_worker_redelivery(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}", connect_args={"timeout": 20})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    settings = Settings(_env_file=None, data_source_table="test_table", artifacts_dir=tmp_path,
                        app_env="development", data_event_code_column="cid_parm",
                        data_partition_column="dt", data_user_id_column="uid")
    for module in (routes, tasks):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(Settings, "validate_odps_ready", lambda self: None)
    monkeypatch.setattr(tasks, "SessionLocal", sessions)
    monkeypatch.setattr(OdpsGateway, "estimate_sql_cost", lambda self, sql: QueryCost(1024**3, 1, 0))
    dispatched, statements = [], []
    monkeypatch.setattr(routes, "dispatch_query_job", lambda key, settings: dispatched.append(key))
    principal = SessionPrincipal(1, "tester", None, UserRole.MEMBER, 9999999999)
    request = SimpleNamespace(client=None)
    question = "160036"
    with sessions() as db:
        estimate = routes.estimate_query(QueryEstimateRequest(question=question), request, principal, db)
    payload = QueryRequest(question=question, estimate_token=estimate.estimate_token)

    def submit(_):
        with sessions() as db:
            return routes.submit_query(payload, request, principal, db).id

    with ThreadPoolExecutor(max_workers=20) as pool:
        ids = list(pool.map(submit, range(20)))
    assert ids == [ids[0]] * 20
    assert submit(None) == ids[0]
    assert dispatched == [ids[0]]

    @contextmanager
    def stream(self, sql):
        statements.append(sql)
        yield SimpleNamespace(columns=[], rows=[], instance_id="test")

    monkeypatch.setattr(OdpsGateway, "open_rows", stream)
    monkeypatch.setattr(tasks, "build_xlsx", lambda **kwargs: 0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(tasks.execute_query_job.run, ids[:4]))
    assert len(statements) == 2 and statements[0] != statements[1]
    assert submit(None) == ids[0]
    assert dispatched == [ids[0]]
    with sessions() as db:
        assert db.scalars(select(QueryJob)).one().status == JobStatus.SUCCEEDED
        spent = db.scalars(select(UsageEvent).where(UsageEvent.event_type == "export_click")).one()
        assert spent.amount_cny == estimate.estimated_amount_cny > 0
    engine.dispose()
