from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import time
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import mcp, usage_routes
from app.version import VERSION
from app.api.auth_routes import get_current_user
from app.core.config import Settings
from app.database import Base, get_db
from app.infrastructure.odps_gateway import QueryCost, QueryStream
from app.models import McpCredential, McpPlan, McpPolicy, QueryJob, UsageEvent, UserAccount, UserRole
from app.services import mcp_queries as q, mcp_cache
from app.services.auth import SessionPrincipal

ORIGIN = {"Origin":"http://testserver"}
BASE = {"events":[{"code":"160036"}]}
EST = "estimate_event_query"
SUB = "submit_event_query"


@pytest.fixture
def env(monkeypatch, tmp_path):
    settings = Settings(_env_file=None, data_source_table="events", data_event_code_column="cid_parm",
                        mcp_public_url="http://testserver", artifacts_dir=tmp_path,
                        mcp_allowed_fields="value1,hdid", cost_estimate_price_per_gib_cny=1)
    engine = create_engine("sqlite:///"+str(tmp_path/"test.db"),connect_args={"check_same_thread":False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions() as db:
        for uid in [1,2]:
            db.add(UserAccount(id=uid,username=f"u{uid}",password_hash="unused"))
            db.add(McpCredential(user_id=uid,digest=hashlib.sha256(str(uid).encode()).hexdigest()))
        db.add(McpPolicy(id=1,daily_units=10000))
        db.commit()

    class Fake:
        calls = []
        size = 2**30
        def __init__(self, config): pass
        def estimate_sql_cost(self,sql):
            return QueryCost(self.size,1,0)
        @contextmanager
        def open_rows(self,sql):
            self.calls.append(sql)
            if "COUNT(1)" in sql:
                yield QueryStream(("event_date","event_code","pv","uv"),[("20260101","160036",4,2)],"agg")
            else:
                yield QueryStream(("sys","value1","hdid"),[("ios","13912345678","raw-device"),
                    ("ios","ok","raw-device"),("android","ok","other")],"det")

    for mod in (q,mcp,mcp_cache,usage_routes):
        monkeypatch.setattr(mod,"get_settings",lambda:settings)
    monkeypatch.setattr(q,"SessionLocal",sessions)
    monkeypatch.setattr(q,"OdpsGateway",Fake)
    app = FastAPI()
    app.include_router(mcp.router)
    app.include_router(usage_routes.router)
    def session():
        with sessions() as db:
            yield db
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: SessionPrincipal(1,"u1",None,UserRole.MEMBER,9999999999)
    with TestClient(app) as client:
        def call(name,args,uid=1):
            response = client.post("/mcp", headers={"Authorization":f"Bearer {uid}"},
                json={"id":1,"jsonrpc":"2.0","method":"tools/call","params":{"name":name,"arguments":args}})
            return json.loads(response.json()["result"]["content"][0]["text"])
        yield client,call,sessions,Fake
    engine.dispose()


def approve(client,eid):
    url=f"/api/v1/mcp/plans/{eid}"
    assert client.get(url).status_code == 200
    assert client.post(url+"/approve").status_code == 403
    assert client.post(url+"/approve",headers=ORIGIN).status_code == 200
    return {"estimate_id":eid,"idempotency_key":eid}


def test_twenty(env):
    client,call,sessions,fake = env
    assert client.post("/mcp",json={}).status_code==401
    assert "error" in call(EST,{})
    quote=call(EST,BASE)
    assert quote["normalized_query"]["days"]==1
    eid=quote["estimate_id"]
    assert quote["approval_required"] is False and quote["confirmation_url"] is None
    args=dict(estimate_id=eid,idempotency_key=eid)
    assert call(SUB,args,2)["error"]=="NOT_FOUND"
    with ThreadPoolExecutor(20) as pool:
        replies=list(pool.map(lambda _:call(SUB,args),range(20)))
    jobs={item["job_id"] for item in replies}
    assert len(jobs)==1
    assert call(SUB,args)["job_id"] in jobs
    job=dict(job_id=jobs.pop())
    assert call("get_event_query",job)["rows"][0][-2:]==[4,2]
    assert "error" in call("get_event_details",job)
    assert "error" in call("get_event_query",job,2)
    assert len(fake.calls)==1
    with sessions() as db:
        assert db.query(QueryJob).count()==1
        assert db.query(McpPlan).filter(McpPlan.job_id.is_not(None)).count()==1
        assert db.query(UsageEvent).filter_by(event_type="mcp_submit").count()==1
    report=client.get("/api/v1/admin/usage").json()
    assert report["recent_queries"][0]["source"]=="mcp"
    assert report["users"][0]["query_count"]==report["users"][0]["mcp_count"]==1
    assert report["users"][0]["consumed_amount_cny"]==0
    assert report["users"][0]["mcp_amount_cny"]==1
    assert sum(day["queries"] for day in report["daily"]) == 1
    assert sum(day["amount"] for day in report["daily"]) == 1
    assert client.get("/api/v1/admin/queries/"+job["job_id"]+"/sql").json()["aggregation_sql"]==fake.calls[0]


@pytest.mark.parametrize("mode",["details","sample"])
def test_cache(env,mode):
    client,call,sessions,fake=env
    args=dict(BASE,result_mode=mode,fields=["sys","value1","hdid"])
    for field in ("ip","value2","user_id"):
        assert "error" in call(EST,dict(args,fields=[field]))
    eid=call(EST,args)["estimate_id"]
    job=dict(job_id=call(SUB,dict(estimate_id=eid,idempotency_key=eid))["job_id"])
    first=call("get_event_sample",dict(job,limit=1))
    assert first["next_offset"]==1 and first["rows"][0][1]=="[redacted]"
    assert "raw-device" not in str(first)
    second=call("get_event_details",dict(job,offset=1))
    if mode=="details":
        assert second["rows"][0][2]==first["rows"][0][2]
    else:
        assert "error" in second
    assert "error" in call("get_event_sample",dict(job,limit=501))
    assert "error" in call("get_event_sample",job,2)
    analysis=call("analyze_event_result",dict(job,group_by=["sys"]))
    assert analysis["rows"][0]==["ios",2,66.6667]
    assert len(fake.calls)==1
    with sessions() as db:
        db.get(McpPlan,eid).cache_until=time.time()-1
        db.commit()
    assert call("get_event_sample",job)["error"]=="CACHE_EXPIRED"


@pytest.mark.parametrize("price,required", [(14.9999,False),(14.99991,True),(15,True),(15.0001,True)])
def test_approval_threshold(env,price,required):
    client,call,sessions,fake=env
    q.get_settings().cost_estimate_price_per_gib_cny=price
    with sessions() as db:
        db.get(McpPolicy,1).daily_units=500000
        db.commit()
    quote=call(EST,BASE)
    eid=quote["estimate_id"]
    args=dict(estimate_id=eid,idempotency_key=eid)
    assert quote["approval_required"] is required
    assert bool(quote["confirmation_url"]) is required
    assert not fake.calls
    if required:
        assert call(SUB,args)["error"]=="APPROVAL_REQUIRED"
    with sessions() as db:
        assert db.get(McpPlan,eid).reserved_day is None
        assert db.query(QueryJob).count()==0
    if required:
        approve(client,eid)
    job=call(SUB,args)["job_id"]
    assert call(SUB,args)["job_id"]==job
    assert len(fake.calls)==1


def test_limits(env):
    client,call,sessions,fake=env
    assert client.put("/api/v1/admin/settings/mcp-limit",headers=ORIGIN,json={"amount_cny":20}).status_code==403
    fake.size=50*2**30+1
    assert call(EST,BASE)["error"]=="PER_QUERY_LIMIT_50_CNY"
    assert call(EST,BASE)["error"]=="ESTIMATE_RATE_LIMIT_60S"
    with sessions() as db:
        db.get(McpCredential,1).last_estimate=0
        db.commit()
    fake.size=50*2**30
    submit=approve(client,call(EST,BASE)["estimate_id"])
    assert call(SUB,submit)["error"]=="MCP_BUDGET_EXCEEDED"
    with sessions() as db:
        db.get(McpCredential,1).last_submit=time.time()
        db.commit()
    assert call(SUB,submit)["error"]=="SUBMIT_RATE_LIMIT_60S"
    assert not fake.calls


def test_admin_and_daily_sum(env):
    client,call,sessions,fake=env
    client.app.dependency_overrides[get_current_user] = lambda: SessionPrincipal(
        1,"u1",None,UserRole.SUPERADMIN,9999999999)
    url="/api/v1/admin/settings/mcp-limit"
    assert client.put(url,headers=ORIGIN,json={"amount_cny":1.5}).json()["daily_limit"]==1.5
    assert client.get("/api/v1/admin/usage").json()["mcp_limit"]==1.5
    first=approve(client,call(EST,BASE)["estimate_id"])
    assert "job_id" in call(SUB,first)
    with sessions() as db:
        key=db.get(McpCredential,1)
        key.last_submit=key.last_estimate=0
        db.commit()
    eid=call(EST,BASE)["estimate_id"]
    second=dict(estimate_id=eid,idempotency_key=eid)
    assert call(SUB,second)["error"]=="MCP_BUDGET_EXCEEDED"
    assert len(fake.calls)==1


def test_protocol_and_expiration(env):
    client,call,sessions,fake=env
    def rpc(method):
        return client.post("/mcp",headers={"Authorization":"Bearer 1"},
                           json={"jsonrpc":"2.0","method":method,"id":1}).json()["result"]
    assert rpc("initialize")["serverInfo"]["version"]==VERSION
    assert len(rpc("tools/list")["tools"])==6
    args=dict(BASE,date_range={"start":"2025-02-01","end":"2025-02-08"})
    assert "error" in call(EST,args)
    args.update(date_range={"start":"2025-02-01","end":"2025-02-07"},
                filters={"version":{"values":["16.7.1"]}})
    quote=call(EST,args)
    assert quote["normalized_query"]["days"]==7
    approved=approve(client,quote["estimate_id"])
    with sessions() as db:
        db.get(McpPlan,quote["estimate_id"]).expires=0
        db.commit()
    assert call(SUB,approved)["error"]=="ESTIMATE_EXPIRED"
    assert not fake.calls
