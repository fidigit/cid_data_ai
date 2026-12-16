from base64 import urlsafe_b64encode
import hashlib
from urllib.parse import parse_qs, urlsplit, urlencode

import pytest

from app.api import chatgpt_oauth as oauth, mcp
from app.models import ChatGPTLink
from test_mcp_v023 import env, BASE, EST, SUB

BASE_URL = "https://tools.example.test"
VERIFIER = "p" * 50
PARAMS = dict(client_id=oauth.CLIENT, redirect_uri=oauth.CALLBACK,
              scope="laicha.query offline_access", state="test&state",
              resource=BASE_URL+"/mcp", response_type="code", code_challenge_method="S256",
              code_challenge=urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("="))


@pytest.fixture
def enabled(env,monkeypatch):
    settings = mcp.get_settings()
    settings.mcp_public_url = BASE_URL
    settings.auth_session_secret = "isolated-test-only-" * 3
    settings.chatgpt_oauth_enabled = True
    monkeypatch.setattr(oauth,"get_settings",lambda:settings)
    client,call,sessions,fake = env
    client.app.include_router(oauth.router)
    return env


def connect(client,sessions):
    with sessions() as db:
        db.add(ChatGPTLink(user_id=1))
        db.commit()
    response = client.get("/oauth/authorize", params=PARAMS,follow_redirects=False)
    assert response.status_code == 303
    params=urlsplit(response.headers["location"]).fragment.removeprefix("chatgpt=")
    body=dict(params=params,username="u1",policy="aggregate",decision="approve")
    assert client.post("/oauth/consent",json=body).status_code==403
    reply=client.post("/oauth/consent",headers={"Origin":BASE_URL},json=body).json()
    assert reply["redirect"].startswith(oauth.CALLBACK+"?")
    values=parse_qs(urlsplit(reply["redirect"]).query)
    assert values["iss"]==[BASE_URL] and values["state"]==[PARAMS["state"]]
    return dict(grant_type="authorization_code",code=values["code"][0],code_verifier=VERIFIER,
                redirect_uri=oauth.CALLBACK,resource=BASE_URL+"/mcp",client_id=oauth.CLIENT)


def rpc(client,name,args,token=""):
    headers={"Authorization":"Bearer "+token} if token else {}
    return client.post("/mcp",headers=headers,json={"id":1,"jsonrpc":"2.0","method":"tools/call",
        "params":{"name":name,"arguments":args}})


def test_exchange_and_rotation(enabled):
    client,call,sessions,fake=enabled
    meta=client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"]==BASE_URL and meta["code_challenge_methods_supported"]==["S256"]
    assert client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"]==BASE_URL+"/mcp"
    denied=rpc(client,EST,BASE)
    assert denied.status_code==401 and "resource_metadata" in denied.headers["www-authenticate"]
    tools=client.post("/mcp",json={"id":1,"jsonrpc":"2.0","method":"tools/list"}).json()["result"]["tools"]
    assert len(tools)==3
    payload=connect(client,sessions)
    for change in (dict(code_verifier="q"*50),dict(resource="https://other.test"),dict(client_id="x")):
        assert client.post("/oauth/token",data={**payload,**change}).status_code==400
    tokens=client.post("/oauth/token",data=payload).json()
    assert client.post("/oauth/token",data=payload).status_code==400
    token=tokens["access_token"]
    assert "CHATGPT_AGGREGATE_ONLY" in rpc(client,EST,dict(BASE,result_mode="details"),token).text
    refresh=dict(client_id=oauth.CLIENT,refresh_token=tokens["refresh_token"],grant_type="refresh_token")
    fresh=client.post("/oauth/token",data=refresh).json()["access_token"]
    assert client.post("/oauth/token",data=refresh).status_code==400
    assert rpc(client,EST,BASE,token).status_code==401
    assert not rpc(client,EST,BASE,fresh).json()["result"]["isError"]
    assert call(EST,BASE)["error"]=="ESTIMATE_RATE_LIMIT_60S"
    with sessions() as db:
        db.delete(db.get(ChatGPTLink,1))
        db.commit()
    assert rpc(client,EST,BASE,fresh).status_code==401
    assert not fake.calls


def test_consent_and_legacy_isolation(enabled):
    client,call,sessions,fake=enabled
    assert client.get("/oauth/policy").json()["enabled"] is False
    body=dict(params=urlencode(PARAMS),username="u1",policy="aggregate",decision="approve")
    assert client.post("/oauth/consent",json=body,headers={"Origin":BASE_URL}).status_code==403
    for change in (dict(redirect_uri="https://other.test"),dict(code_challenge_method="plain"),dict(scope="all")):
        assert client.get("/oauth/authorize",params={**PARAMS,**change}).status_code==400
    payload=connect(client,sessions)
    token=client.post("/oauth/token",data=payload).json()["access_token"]
    quote=call(EST,dict(BASE,result_mode="details"))
    submit=dict(estimate_id=quote["estimate_id"],idempotency_key="test")
    assert "CHATGPT_AGGREGATE_ONLY" in rpc(client,SUB,submit,token).text
    mcp.get_settings().chatgpt_allow_details=True
    assert rpc(client,EST,BASE,token).status_code==401
    assert not fake.calls


def test_approved_aggregate_and_retries(enabled):
    client,call,sessions,fake=enabled
    token=client.post("/oauth/token",data=connect(client,sessions)).json()["access_token"]
    import json
    def invoke(name,args):
        return json.loads(rpc(client,name,args,token).json()["result"]["content"][0]["text"])
    quote=invoke(EST,BASE)
    eid=quote["estimate_id"]
    args=dict(estimate_id=eid,idempotency_key=eid)
    assert invoke(SUB,args)["error"]=="APPROVAL_REQUIRED"
    assert client.post(f"/api/v1/mcp/plans/{eid}/approve",headers={"Origin":BASE_URL}).is_success
    job=invoke(SUB,args)["job_id"]
    assert invoke(SUB,args)["job_id"]==job
    assert invoke("get_event_query",{"job_id":job})["rows"][0][-2:]==[4,2]
    assert len(fake.calls)==1


@pytest.mark.parametrize("site", ["http://172.18.141.126:8765", BASE_URL])
def test_member_cookie_and_personal_mcp(enabled, monkeypatch, site):
    from app.api import auth_routes
    from app.models import UserAccount
    from app.services.auth import hash_password

    client, call, sessions, fake = enabled
    settings = mcp.get_settings()
    settings.app_env = "production"
    settings.mcp_public_url = site
    monkeypatch.setattr(auth_routes, "get_settings", lambda: settings)
    client.app.include_router(auth_routes.router)
    del client.app.dependency_overrides[auth_routes.get_current_user]
    with sessions() as db:
        db.get(UserAccount, 1).password_hash = hash_password("test-password")
        db.commit()
    plan = call(EST, BASE)
    url = site + "/api/v1/mcp/plans/" + plan["estimate_id"]
    assert client.get(url).status_code == 401
    login = client.post(site+"/api/v1/auth/login", json=dict(username="u1", password="test-password"))
    assert login.is_success
    cookie = login.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert ("; secure" in cookie) == site.startswith("https:")
    assert client.get(site+"/api/v1/auth/me").json()["username"] == "u1"
    assert client.get(url).json()["normalized_query"]["events"] == ["160036"]
    assert client.post(url+"/approve", headers={"Origin":"http://other.test"}).status_code == 403
    assert client.post(url+"/approve", headers={"Origin":site}).is_success
    assert not fake.calls
    assert client.post(site+"/api/v1/auth/logout").is_success
    assert client.get(url).status_code == 401


def test_https_and_secret_required(enabled):
    client,*_=enabled
    settings=mcp.get_settings()
    settings.mcp_public_url="http://tools.example.test"
    assert client.get("/.well-known/oauth-authorization-server").status_code==503
    settings.mcp_public_url=BASE_URL
    settings.auth_session_secret=""
    assert client.get("/.well-known/oauth-authorization-server").status_code==503
    settings.chatgpt_oauth_enabled=False
    assert client.get("/.well-known/oauth-authorization-server").status_code==404
