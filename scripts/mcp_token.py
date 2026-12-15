"""Run from repository root: python -m scripts.mcp_token USER [--revoke]."""
import argparse
import hashlib
import secrets
from sqlalchemy import select
from app.database import SessionLocal, init_db
from app.models import McpCredential, UserAccount


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username")
    parser.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    init_db()
    with SessionLocal() as db:
        user = db.scalar(select(UserAccount).filter_by(username=args.username))
        if not user or (not user.is_active and not args.revoke):
            parser.error("No eligible account")
        key = db.get(McpCredential, user.id)
        if not key:
            key = McpCredential(user_id=user.id)
            db.add(key)
        token = secrets.token_urlsafe(36)
        key.digest = hashlib.sha256(token.encode()).hexdigest()
        db.commit()
        print("Revoked" if args.revoke else token)


if __name__ == "__main__":
    main()
