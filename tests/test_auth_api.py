from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models import UserAccount, UserRole
from app.services.auth import hash_password
from app.version import VERSION


def test_login_cookie_and_admin_role_enforcement() -> None:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = Session(engine)
    db.add_all(
        [
            UserAccount(
                username="member01",
                display_name="成员一",
                password_hash=hash_password("member-pass"),
                role=UserRole.MEMBER,
            ),
            UserAccount(
                username="admin01",
                display_name="管理员",
                password_hash=hash_password("admin-pass"),
                role=UserRole.SUPERADMIN,
            ),
        ]
    )
    db.commit()
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            unauthenticated = client.get("/api/v1/auth/me")
            assert unauthenticated.status_code == 401
            assert client.get(f"/admin/usage?v={VERSION}").status_code == 401
            review = client.get("/?mcp=example&v=old")
            assert review.url.params["mcp"] == "example"
            assert review.url.params["v"] == VERSION
            assert f'href="/admin/usage?v={VERSION}"' in review.text
            assert "__APP_VERSION__" not in review.text

            member_login = client.post(
                "/api/v1/auth/login",
                json={"username": "member01", "password": "member-pass"},
            )
            assert member_login.status_code == 200
            assert client.get("/api/v1/auth/me").json()["username"] == "member01"
            page = client.get("/admin/usage")
            assert len(page.history) == 1
            assert page.history[0].headers["cache-control"] == "no-store"
            assert page.url.params["v"] == VERSION
            assert f'href="/?v={VERSION}"' in page.text
            assert "__APP_VERSION__" not in page.text
            outdated = client.get("/admin/usage?v=old", follow_redirects=False)
            assert outdated.status_code == 307
            assert outdated.headers["location"] == f"/admin/usage?v={VERSION}"
            assert page.status_code == 200 and 'id="matrix"' in page.text
            assert "no-store" in page.headers["cache-control"]
            assert client.get("/admin.html").status_code == 404
            assert client.get("/admin/usage/legacy").status_code == 404
            frontend = client.get("/?view=legacy").text
            assert 'class="modern"' in frontend and 'id="switchView"' not in frontend
            usage = client.get("/api/v1/admin/usage").json()
            assert not usage["can_manage"] and usage["recent_visits"] == []
            assert client.get("/api/v1/admin/queries/unknown/sql").status_code == 404
            assert client.put("/api/v1/admin/settings/daily-limit", json={"amount_cny":1}).status_code == 403

            admin_login = client.post(
                "/api/v1/auth/login",
                json={"username": "admin01", "password": "admin-pass"},
            )
            assert admin_login.status_code == 200
            usage = client.get("/api/v1/admin/usage?query_limit=1000")
            assert usage.status_code == 200
            assert "recent_queries" in usage.json()
            assert client.get("/api/v1/admin/usage?query_limit=1001").status_code == 422

            assert client.post("/api/v1/auth/logout").status_code == 204
            assert client.get("/api/v1/auth/me").status_code == 401
    finally:
        app.dependency_overrides.clear()
        db.close()
