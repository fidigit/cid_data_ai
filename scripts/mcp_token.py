"""Run from repository root: python -m scripts.mcp_token USER [--revoke]."""
import argparse
import hashlib
import secrets
from sqlalchemy import select
from app.database import SessionLocal, init_db
from app.models import ChatGPTLink, McpCredential, UserAccount


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--revoke", action="store_true")
    options.add_argument("--enable-chatgpt", action="store_true")
    options.add_argument("--disable-chatgpt", action="store_true")
    args = parser.parse_args()
    init_db()
    with SessionLocal() as db:
        user = db.scalar(select(UserAccount).filter_by(username=args.username))
        if not user or (not user.is_active and not (args.revoke or args.disable_chatgpt)):
            parser.error("No eligible account")
        link = db.get(ChatGPTLink, user.id)
        if args.disable_chatgpt or args.revoke:
            if link:
                db.delete(link)
            if args.disable_chatgpt:
                db.commit()
                print("ChatGPT disabled")
                return
        key = db.get(McpCredential, user.id)
        if not key:
            key = McpCredential(user_id=user.id, digest=secrets.token_hex(32))
            db.add(key)
        if args.enable_chatgpt:
            if not link:
                db.add(ChatGPTLink(user_id=user.id))
            db.commit()
            print("ChatGPT enabled; no personal token issued")
            return
        token = secrets.token_urlsafe(36)
        key.digest = hashlib.sha256(token.encode()).hexdigest()
        db.commit()
        print("Revoked" if args.revoke else token)


if __name__ == "__main__":
    main()
