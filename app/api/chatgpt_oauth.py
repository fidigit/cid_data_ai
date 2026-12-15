"""Private ChatGPT connector: single pinned public client and S256 authorization code."""
import base64
import hashlib
import re
import secrets
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.api.auth_routes import get_current_user
from app.core.config import get_settings
from app.database import get_db
from app.models import ChatGPTLink, UserAccount

router = APIRouter(include_in_schema=False)
# Pinned public-client metadata from https://chatgpt.com/oauth/client.json.
CLIENT = "https://chatgpt.com/oauth/client.json"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
SCOPE = "laicha.query"
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def issuer():
    settings = get_settings()
    base = settings.mcp_public_url.rstrip("/")
    if not settings.chatgpt_oauth_enabled:
        raise HTTPException(404)
    if len(settings.auth_session_secret.strip()) < 32 or settings.auth_session_secret == "development-only-auth-session-secret":
        raise HTTPException(503, "ChatGPT 需要至少 32 字符的独立随机 AUTH_SESSION_SECRET")
    if len(settings.auth_session_secret.strip()) < 32 or settings.auth_session_secret == "development-only-auth-session-secret":
        raise HTTPException(503, "ChatGPT 需要至少 32 字符的独立随机 AUTH_SESSION_SECRET")
    parsed = urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or base != "https://" + parsed.netloc or not re.fullmatch(r"[A-Za-z0-9.:-]+", parsed.netloc)):
        raise HTTPException(503, "ChatGPT 需要配置 HTTPS 的 MCP_PUBLIC_URL（不带路径）")
    return base


def scopes():
    return [SCOPE, "offline_access"]


def digest(secret):
    policy = "details" if get_settings().chatgpt_allow_details else "aggregate"
    return hashlib.sha256((issuer() + "\0" + policy + "\0" + secret).encode()).hexdigest()


def challenge():
    if not get_settings().chatgpt_oauth_enabled:
        return HTTPException(401)
    meta = issuer() + "/.well-known/oauth-protected-resource"
    return HTTPException(401, headers={"WWW-Authenticate":
        f'Bearer resource_metadata="{meta}", scope="{SCOPE}"', **NO_STORE})


def resolve(db, token):
    if not get_settings().chatgpt_oauth_enabled:
        return None
    return db.scalar(select(UserAccount).join(ChatGPTLink).where(
        UserAccount.is_active.is_(True), ChatGPTLink.access == digest(token),
        ChatGPTLink.access_until > time.time()))


@router.get("/.well-known/oauth-protected-resource/mcp")
@router.get("/.well-known/oauth-protected-resource")
def resource():
    base = issuer()
    return dict(resource=base+"/mcp", authorization_servers=[base],
                scopes_supported=scopes(), bearer_methods_supported=["header"])


@router.get("/.well-known/oauth-authorization-server")
def metadata():
    base = issuer()
    return dict(issuer=base, authorization_endpoint=base+"/oauth/authorize",
                token_endpoint=base+"/oauth/token", response_types_supported=["code"],
                grant_types_supported=["authorization_code", "refresh_token"],
                code_challenge_methods_supported=["S256"], scopes_supported=scopes(),
                token_endpoint_auth_methods_supported=["none"],
                authorization_response_iss_parameter_supported=True,
                client_id_metadata_document_supported=True)


def unique(params):
    pairs = list(params)
    if len(dict(pairs)) != len(pairs):
        raise HTTPException(400, "duplicate parameters")
    return dict(pairs)


def validate(p):
    base = issuer()
    if (p.get("client_id") != CLIENT or p.get("redirect_uri") != CALLBACK
            or p.get("response_type") != "code" or p.get("resource") != base+"/mcp"
            or p.get("code_challenge_method") != "S256"
            or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", p.get("code_challenge",""))
            or not 0 < len(p.get("state","")) <= 4096
            or set(p.get("scope",SCOPE).split()) not in ({SCOPE},set(scopes()))):
        raise HTTPException(400,"无效的 ChatGPT 授权请求")


@router.get("/oauth/authorize")
def authorize(request: Request):
    p = unique(request.query_params.multi_items())
    validate(p)
    # Fragment stays in the employee browser across the existing web login.
    return RedirectResponse(issuer()+"/#chatgpt="+urlencode(p), status_code=303, headers=NO_STORE)


@router.post("/oauth/consent")
def consent(request: Request, body: dict[str,str], user=Depends(get_current_user),
            db: Session=Depends(get_db)):
    base = issuer()
    if request.headers.get("origin") != base or body.get("username") != user.username:
        raise HTTPException(403)
    p = unique(parse_qsl(body.get("params",""),keep_blank_values=True))
    validate(p)
    if body.get("policy") != ("details" if get_settings().chatgpt_allow_details else "aggregate"):
        raise HTTPException(409, "授权范围已更新，请重新连接")
    redirect = {"iss":base, "state":p["state"]}
    if body.get("decision") != "approve":
        redirect["error"] = "access_denied"
    else:
        offline = "offline_access" in p.get("scope","").split()
        code = ("r." if offline else "a.") + secrets.token_urlsafe(32)
        changed = db.execute(update(ChatGPTLink).where(ChatGPTLink.user_id==user.user_id)
                             .values(pending=digest(code), challenge=p["code_challenge"],
                                     code_until=time.time()+120))
        if not changed.rowcount:
            raise HTTPException(403,"未开通 ChatGPT，请联系管理员")
        db.commit()
        redirect["code"] = code
    return JSONResponse({"redirect":CALLBACK+"?"+urlencode(redirect)}, headers=NO_STORE)


@router.get("/oauth/policy")
def policy(user=Depends(get_current_user), db: Session=Depends(get_db)):
    issuer()
    return JSONResponse({"enabled":bool(db.get(ChatGPTLink,user.user_id)),
                         "policy":"details" if get_settings().chatgpt_allow_details else "aggregate"},
                        headers=NO_STORE)


def error(name="invalid_grant"):
    return JSONResponse({"error":name}, status_code=400, headers=NO_STORE)


@router.post("/oauth/token")
async def exchange(request: Request, db: Session=Depends(get_db)):
    base = issuer()
    if request.headers.get("content-type","").split(";")[0] != "application/x-www-form-urlencoded":
        return error("invalid_request")
    raw = await request.body()
    if len(raw) > 16384:
        return error("invalid_request")
    try:
        pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
    except ValueError:
        return error("invalid_request")
    p = dict(pairs)
    if len(pairs) != len(p) or p.get("client_id") != CLIENT:
        return error("invalid_client")
    if p.get("resource",base+"/mcp") != base+"/mcp":
        return error("invalid_target")
    now = time.time()
    active = select(UserAccount.id).where(UserAccount.is_active.is_(True))
    stmt = update(ChatGPTLink).where(ChatGPTLink.user_id.in_(active))
    if p.get("grant_type") == "authorization_code":
        verifier = p.get("code_verifier","")
        if p.get("redirect_uri") != CALLBACK or not re.fullmatch(r"[a-zA-Z0-9._~-]{43,128}",verifier):
            return error()
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        code = p.get("code","")
        offline = code.startswith("r.")
        stmt = stmt.where(ChatGPTLink.pending==digest(code), ChatGPTLink.code_until>now,
                          ChatGPTLink.challenge==expected).values(pending=None,challenge=None,code_until=0)
    elif p.get("grant_type") == "refresh_token":
        if "scope" in p and set(p["scope"].split()) != set(scopes()):
            return error("invalid_scope")
        offline = True
        stmt = stmt.where(ChatGPTLink.refresh==digest(p.get("refresh_token","")),
                          ChatGPTLink.refresh_until>now)
    else:
        return error("unsupported_grant_type")
    access = "lcg_" + secrets.token_urlsafe(36)
    refresh = secrets.token_urlsafe(42) if offline else None
    changed = db.execute(stmt.values(access=digest(access), access_until=now+3600,
                         refresh=digest(refresh) if refresh else None,
                         refresh_until=now+30*86400 if refresh else 0)
                         .execution_options(synchronize_session=False))
    if not changed.rowcount:
        db.rollback()
        return error()
    db.commit()
    response = dict(access_token=access, token_type="Bearer", expires_in=3600, scope=SCOPE)
    if refresh:
        response.update(refresh_token=refresh,scope=" ".join(scopes()))
    return JSONResponse(response,headers=NO_STORE)
