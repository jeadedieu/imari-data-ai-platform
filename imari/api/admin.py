"""
API administration, for the custodian. Access is granted here, never through the API itself.

  python -m imari.api.admin setup                                  create/refresh the API's database role
  python -m imari.api.admin add-user alice --role analyst          (asks for the password)
  python -m imari.api.admin add-user bk1 --role institution --institution B001
  python -m imari.api.admin deactivate-user alice
  python -m imari.api.admin create-key research-agent --role analyst --days 90   (key shown ONCE)
  python -m imari.api.admin revoke-key <prefix>
  python -m imari.api.admin list
  python -m imari.api.admin demo                                   one demo user per role (local use)
"""
from __future__ import annotations

import argparse
import getpass
import logging
import secrets

from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config, db
from imari.api import auth
from imari.api.access import policy

log = logging.getLogger("api.admin")
CATALOGUE_TABLES = ["meta.catalog_asset", "meta.catalog_column", "meta.data_domain", "meta.glossary_term",
                    "meta.glossary_term_column", "meta.lineage_edge"]


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def ensure_api_role(engine: Engine) -> None:
    """Least privilege: the API's database role can read the certified marts and the catalogue,
    check credentials, and append to the audit log. It cannot read raw, staging or any personal
    data, cannot write data, and cannot change the audit log - whatever bug the API might have."""
    role, pw = _ident(config.API_DB_USER), config.API_DB_PASSWORD.replace("'", "''")
    reader = _ident(config.AGENT_DB_ROLE)
    database = _ident(engine.url.database)
    statements = [
        # The agent's SQL runs as this role: SELECT on the certified marts, nothing else, cannot log in.
        f"""DO $$ BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{config.AGENT_DB_ROLE.replace("'", "''")}') THEN
                  CREATE ROLE {reader} NOLOGIN;
              END IF;
            END $$""",
        f"GRANT USAGE ON SCHEMA mart TO {reader}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA mart TO {reader}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA mart GRANT SELECT ON TABLES TO {reader}",
        f"""DO $$ BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{config.API_DB_USER.replace("'", "''")}') THEN
                  CREATE ROLE {role} LOGIN;
              END IF;
            END $$""",
        f"ALTER ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{pw}'",
        f"GRANT CONNECT ON DATABASE {database} TO {role}",
        f"GRANT USAGE ON SCHEMA mart, meta, security, rag TO {role}",
        f"GRANT SELECT ON rag.document, rag.chunk TO {role}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA mart TO {role}",
        # dbt recreates the marts on every build; tables created later get the grant automatically
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA mart GRANT SELECT ON TABLES TO {role}",
        f"GRANT SELECT ON {', '.join(CATALOGUE_TABLES)} TO {role}",
        f"GRANT SELECT ON security.api_user TO {role}",
        f"GRANT SELECT, UPDATE (last_used_at) ON security.api_key TO {role}",
        f"GRANT SELECT, INSERT ON security.audit_log TO {role}",
        f"GRANT USAGE ON SEQUENCE security.audit_log_audit_id_seq TO {role}",
        f"GRANT {reader} TO {role}",                       # the API may switch to the reader role
        f"GRANT USAGE ON SCHEMA agent TO {role}",
        f"GRANT SELECT, INSERT ON agent.run, agent.step TO {role}",
    ]
    with engine.begin() as conn, conn.connection.driver_connection.cursor() as cur:
        for stmt in statements:          # straight to the driver: no '%' placeholder surprises
            cur.execute(stmt)
    if config.API_DB_PASSWORD == config.DEV_API_DB_PASSWORD:
        log.warning("API database role uses the development password: set API_DB_PASSWORD in .env")


def _check_role(role: str, institution: str | None) -> None:
    if role not in policy()["roles"]:
        raise SystemExit(f"unknown role {role!r}; roles: {', '.join(policy()['roles'])}")
    if policy()["roles"][role].get("row_filter") and not institution:
        raise SystemExit(f"role {role!r} needs --institution")


def add_user(engine: Engine, username: str, password: str, role: str, institution: str | None = None) -> None:
    _check_role(role, institution)
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO security.api_user (username, password_hash, role, institution_code)
            VALUES (:u, :h, :r, :i)
            ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash, role = EXCLUDED.role,
                institution_code = EXCLUDED.institution_code, is_active = true"""),
                     {"u": username, "h": auth.hash_password(password), "r": role, "i": institution})


def deactivate_user(engine: Engine, username: str) -> bool:
    with engine.begin() as conn:
        return conn.execute(text("UPDATE security.api_user SET is_active = false WHERE username = :u"),
                            {"u": username}).rowcount == 1


def create_key(engine: Engine, name: str, role: str, days: int = 90, institution: str | None = None) -> str:
    _check_role(role, institution)
    if not 1 <= days <= policy()["limits"]["api_key_max_days"]:
        raise SystemExit(f"--days must be between 1 and {policy()['limits']['api_key_max_days']}")
    key, prefix, digest = auth.new_api_key()
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO security.api_key (prefix, secret_sha256, name, role, institution_code, expires_at)
            VALUES (:p, :s, :n, :r, :i, now() + make_interval(days => :d))"""),
                     {"p": prefix, "s": digest, "n": name, "r": role, "i": institution, "d": days})
    return key


def revoke_key(engine: Engine, prefix: str) -> bool:
    with engine.begin() as conn:
        return conn.execute(text("UPDATE security.api_key SET revoked_at = now() "
                                 "WHERE prefix = :p AND revoked_at IS NULL"), {"p": prefix}).rowcount == 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Imari API administration")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup")
    sub.add_parser("list")
    sub.add_parser("demo")
    p = sub.add_parser("add-user")
    p.add_argument("username")
    p.add_argument("--role", required=True)
    p.add_argument("--institution")
    p = sub.add_parser("deactivate-user")
    p.add_argument("username")
    p = sub.add_parser("create-key")
    p.add_argument("name")
    p.add_argument("--role", required=True)
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--institution")
    p = sub.add_parser("revoke-key")
    p.add_argument("prefix")
    args = parser.parse_args()
    config.setup_logging()
    wh = db.warehouse_engine()
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "005_security.sql")

    if args.cmd == "setup":
        ensure_api_role(wh)
        print(f"database role {config.API_DB_USER} ready (read: marts + catalogue; write: audit log only)")
    elif args.cmd == "add-user":
        pw = getpass.getpass("password (12+ characters): ")
        if pw != getpass.getpass("again: "):
            raise SystemExit("passwords differ")
        add_user(wh, args.username, pw, args.role, args.institution)
        print(f"user {args.username} ({args.role}) saved")
    elif args.cmd == "deactivate-user":
        print("deactivated" if deactivate_user(wh, args.username) else "no such user")
    elif args.cmd == "create-key":
        key = create_key(wh, args.name, args.role, args.days, args.institution)
        print(f"API key for {args.name} ({args.role}, {args.days} days). Shown ONCE - store it in a secrets "
              f"manager:\n\n  {key}\n")
    elif args.cmd == "revoke-key":
        print("revoked" if revoke_key(wh, args.prefix) else "no active key with that prefix")
    elif args.cmd == "list":
        with wh.connect() as conn:
            for r in conn.execute(text("SELECT username, role, institution_code, is_active FROM security.api_user "
                                       "ORDER BY username")):
                print(f"user  {r.username:<22} {r.role:<12} {r.institution_code or '':<6} "
                      f"{'active' if r.is_active else 'deactivated'}")
            for r in conn.execute(text("SELECT prefix, name, role, expires_at, revoked_at, last_used_at "
                                       "FROM security.api_key ORDER BY created_at")):
                state = "revoked" if r.revoked_at else f"expires {r.expires_at:%Y-%m-%d}"
                print(f"key   {r.prefix:<14} {r.name:<22} {r.role:<12} {state}, last used {r.last_used_at}")
    elif args.cmd == "demo":
        print("Demo users (local use only). Passwords are shown once:\n")
        for role, inst in [("viewer", None), ("institution", "B001"), ("analyst", None), ("auditor", None)]:
            pw = secrets.token_urlsafe(12)
            add_user(wh, f"demo_{role}", pw, role, inst)
            print(f"  demo_{role:<12} {pw}   ({role}{', institution ' + inst if inst else ''})")
        print()


if __name__ == "__main__":
    main()
