"""
Secure data API tests, written as attacks: each test tries something a caller must NOT be able
to do, and checks it fails safely. Mapped to the OWASP API Security Top 10 (2023):
  API1 object-level authorization (BOLA)   - institution users can't read other institutions' rows
  API2 broken authentication               - forged, tampered, expired tokens; enumeration; brute force
  API3 object-property-level authorization - hidden columns can't be read or filtered on
  API4 unrestricted resource consumption   - rate limits, page-size limits
  API5 function-level authorization        - only the auditor reads the audit log
  plus: SQL injection, least-privilege database role, fail-closed audit, no leaked internals.
Runs against the *_test databases (skipped otherwise).
"""
import uuid
from datetime import date, datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from imari import config, db, pipeline, transform
from imari.api import access, admin, auth, query
from imari.api.app import create_app
from imari.governance import catalog
from imari.quality import engine as dq
from imari.sources import returns_oltp
from simulator import bank_returns as sim

pytestmark = pytest.mark.integration
UNTIL = date(2023, 6, 30)
RUN = uuid.uuid4().hex[:6]                       # audit history is append-only: unique names per run
PW = "correct-horse-battery-staple"
USERS = {"viewer": None, "institution": "B001", "analyst": None, "auditor": None}


def user(role: str) -> str:
    return f"t{RUN}_{role}"


@pytest.fixture(scope="module")
def platform():
    if not (config.OLTP_DB_NAME.endswith("_test") and config.WAREHOUSE_DB_NAME.endswith("_test")):
        pytest.skip("integration tests only run against *_test databases")
    oltp, wh = db.oltp_engine(), db.warehouse_engine()
    sim.ensure_reference_data(oltp, UNTIL)
    with oltp.begin() as c:
        c.execute(text("TRUNCATE submission_event, submission_line, submission RESTART IDENTITY CASCADE"))
    pipeline.setup(wh)
    with wh.begin() as c:
        c.execute(text("TRUNCATE raw.returns_submission, raw.returns_submission_line, raw.returns_submission_event"))
    for e in sim.build_events(UNTIL):
        if e.issue != "missing":
            try:
                sim.submit_return(oltp, e.code, e.period, e.lines, e.at, e.by)
            except sim.SubmissionRejected:
                pass
    returns_oltp.extract_and_load(oltp, wh)
    assert transform.run_dbt(["build", "--quiet", "--exclude", "marts"])
    dq.run(wh)
    assert transform.run_dbt(["build", "--quiet", "--select", "marts"])
    assert transform.run_dbt(["parse", "--quiet"])
    catalog.write(wh, catalog.build(wh))
    for role, inst in USERS.items():
        admin.add_user(wh, user(role), PW, role, inst)
    return wh


@pytest.fixture(scope="module")
def client(platform):
    return TestClient(create_app(db.api_engine(), requests_per_minute=10_000))


def login(client, role: str) -> dict:
    r = client.post("/auth/token", data={"username": user(role), "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# --- authentication (API2) -----------------------------------------------------------------------
def test_health_needs_no_login(client):
    assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/me", "/datasets", "/datasets/dim_institution",
                                  "/datasets/dim_institution/rows", "/audit"])
def test_every_endpoint_needs_credentials(client, path):
    assert client.get(path).status_code == 401


def test_unknown_user_and_wrong_password_look_the_same(client):
    a = client.post("/auth/token", data={"username": "nobody-at-all", "password": PW})
    b = client.post("/auth/token", data={"username": user("analyst"), "password": "wrong-password-123"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_forged_tampered_and_expired_tokens_are_rejected(client):
    good = login(client, "viewer")["Authorization"].split()[1]
    claims = jwt.decode(good, options={"verify_signature": False})
    now = datetime.now(timezone.utc)
    forged = [
        jwt.encode({**claims, "sub": user("analyst")}, "x" * 32 + "-someone-elses-secret", algorithm="HS256"),
        jwt.encode({**claims, "sub": user("analyst")}, None, algorithm="none"),         # "alg": "none"
        good[:-4] + ("AAAA" if not good.endswith("AAAA") else "BBBB"),                  # tampered signature
        auth.create_access_token(user("viewer"), minutes=-1),                            # expired
        jwt.encode({**claims, "aud": "another-api", "exp": now + timedelta(minutes=5)}, auth._secret,
                   algorithm="HS256"),                                                   # wrong audience
    ]
    for token in forged:
        assert client.get("/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_deactivated_user_loses_access_immediately(platform, client):
    admin.add_user(platform, f"t{RUN}_leaver", PW, "analyst")
    r = client.post("/auth/token", data={"username": f"t{RUN}_leaver", "password": PW})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.get("/me", headers=headers).status_code == 200
    admin.deactivate_user(platform, f"t{RUN}_leaver")
    assert client.get("/me", headers=headers).status_code == 401     # token still unexpired: refused


def test_role_comes_from_the_database_not_the_token(platform, client):
    headers = login(client, "viewer")
    with platform.begin() as c:
        c.execute(text("UPDATE security.api_user SET role = 'auditor' WHERE username = :u"), {"u": user("viewer")})
    try:
        assert client.get("/me", headers=headers).json()["role"] == "auditor"
    finally:
        with platform.begin() as c:
            c.execute(text("UPDATE security.api_user SET role = 'viewer' WHERE username = :u"),
                      {"u": user("viewer")})


def test_short_passwords_are_refused(platform):
    with pytest.raises(ValueError):
        admin.add_user(platform, f"t{RUN}_weak", "short", "viewer")


# --- authorization by classification (API1, API3, API5) -----------------------------------------
def test_viewer_sees_only_public_and_internal_datasets(client):
    h = login(client, "viewer")
    assert {d["name"] for d in client.get("/datasets", headers=h).json()} == {"dim_institution",
                                                                              "fct_macro_indicator"}
    assert client.get("/datasets/fct_prudential_monthly/rows", headers=h).status_code == 404


def test_forbidden_and_missing_datasets_get_the_same_answer(client):
    h = login(client, "viewer")
    a = client.get("/datasets/fct_prudential_monthly", headers=h)
    b = client.get("/datasets/no_such_dataset", headers=h)
    assert a.status_code == b.status_code == 404 and a.json() == b.json()


def test_analyst_reads_certified_rows_with_filters_and_stable_paging(platform, client):
    h = login(client, "analyst")
    page1 = client.get("/datasets/fct_prudential_monthly/rows?institution_code=B001&limit=3", headers=h).json()
    page2 = client.get("/datasets/fct_prudential_monthly/rows?institution_code=B001&limit=3&offset=3",
                       headers=h).json()
    assert page1["count"] == 3 and page1["next_offset"] == 3
    assert {r["institution_code"] for r in page1["rows"] + page2["rows"]} == {"B001"}
    periods = [r["period_start"] for r in page1["rows"] + page2["rows"]]
    assert periods == sorted(periods) and len(set(periods)) == len(periods)       # ordered by grain, no overlap
    later = client.get("/datasets/fct_prudential_monthly/rows?period_start__gte=2023-03-01&limit=1000",
                       headers=h).json()
    assert later["rows"] and all(r["period_start"] >= "2023-03-01" for r in later["rows"])
    assert {r["quality_status"] for r in later["rows"]} <= {"certified", "needs_review"}


def test_institution_user_sees_only_its_own_rows(client):
    h = login(client, "institution")
    own = client.get("/datasets/fct_prudential_monthly/rows?limit=1000", headers=h).json()
    assert own["rows"] and {r["institution_code"] for r in own["rows"]} == {"B001"}
    other = client.get("/datasets/fct_prudential_monthly/rows?institution_code=B002", headers=h).json()
    assert other["count"] == 0                                    # asking for B002 can't override the filter
    dim = client.get("/datasets/dim_institution/rows", headers=h).json()
    assert {r["institution_code"] for r in dim["rows"]} == {"B001"}


def test_hidden_columns_cannot_be_returned_or_filtered_on():
    ds = access.Dataset("t", "mart.t", None, "internal", None, None, None, ["id"], None,
                        [access.ColumnInfo("id", "int", "internal", None),
                         access.ColumnInfo("secret", "int", "confidential", None)])
    viewer = access.Principal("user:v", "viewer")
    assert [c.name for c in access.visible_columns(viewer, ds)] == ["id"]
    for params, wanted in ([("secret__gt", "0")], None), ([], ["secret"]):
        with pytest.raises(query.QueryError, match="not permitted"):
            query.fetch(None, ds, ["id"], params, None, 10, 0, wanted)


def test_only_the_auditor_reads_the_audit_log(client):
    assert client.get("/audit", headers=login(client, "analyst")).status_code == 403
    assert client.get("/audit", headers=login(client, "auditor")).status_code == 200


def test_no_role_is_cleared_for_restricted_data():
    assert all(r["clearance"] != "restricted" for r in access.policy()["roles"].values())


# --- injection and least privilege ----------------------------------------------------------------
def test_sql_injection_attempts_are_inert(platform, client):
    h = login(client, "analyst")
    base = "/datasets/fct_prudential_monthly/rows"
    assert client.get(f"{base}?institution_code=B001' OR '1'='1", headers=h).json()["count"] == 0
    assert client.get(f"{base}?period_start__gte=2023-01-01'; DROP TABLE mart.dim_institution; --",
                      headers=h).status_code == 422
    assert client.get(f"{base}?1=1", headers=h).status_code == 422
    assert client.get(f"{base}?npl_ratio__gt=0 OR 1=1", headers=h).status_code == 422
    assert client.get(f"{base}?columns=npl,(select 1)", headers=h).status_code == 422
    assert client.get("/datasets/fct_prudential_monthly;DROP TABLE x/rows", headers=h).status_code == 404
    with platform.connect() as c:
        assert c.execute(text("SELECT count(*) FROM mart.dim_institution")).scalar() > 0


def test_api_database_role_has_least_privilege(platform):
    api = db.api_engine()
    forbidden = ["SELECT * FROM raw.payment_transaction LIMIT 1",
                 "SELECT * FROM raw.returns_submission_line LIMIT 1",
                 "INSERT INTO security.api_user (username, password_hash, role) VALUES ('x', 'x', 'analyst')",
                 "DELETE FROM mart.dim_institution",
                 "UPDATE security.audit_log SET status = 200",
                 "CREATE TABLE mart.backdoor (x int)"]
    for sql in forbidden:
        with pytest.raises(DBAPIError), api.begin() as c:
            c.execute(text(sql))


def test_marts_rebuilt_by_dbt_stay_readable_by_the_api(client):
    assert transform.run_dbt(["build", "--quiet", "--select", "marts"])
    assert client.get("/datasets/fct_prudential_monthly/rows?limit=1",
                      headers=login(client, "analyst")).status_code == 200


# --- API keys ---------------------------------------------------------------------------------------
def test_api_keys_work_expire_and_can_be_revoked(platform, client):
    key = admin.create_key(platform, f"t{RUN}_agent", "analyst", days=30)
    prefix = key.split("_")[1]
    assert client.get("/me", headers={"X-API-Key": key}).json()["principal"] == f"key:t{RUN}_agent"
    assert client.get("/me", headers={"X-API-Key": key[:-3] + "xyz"}).status_code == 401
    with platform.connect() as c:                                      # the secret itself is never stored
        stored = c.execute(text("SELECT secret_sha256 FROM security.api_key WHERE prefix = :p"),
                           {"p": prefix}).scalar()
    assert key.split("_", 2)[2] not in stored
    with platform.begin() as c:
        c.execute(text("UPDATE security.api_key SET expires_at = now() - interval '1 second' WHERE prefix = :p"),
                  {"p": prefix})
    assert client.get("/me", headers={"X-API-Key": key}).status_code == 401
    key2 = admin.create_key(platform, f"t{RUN}_agent2", "viewer", days=30)
    assert admin.revoke_key(platform, key2.split("_")[1])
    assert client.get("/me", headers={"X-API-Key": key2}).status_code == 401


# --- resource limits (API4) ----------------------------------------------------------------------
def test_each_caller_is_rate_limited(platform):
    c = TestClient(create_app(db.api_engine(), requests_per_minute=3))
    h = login(c, "viewer")
    codes = [c.get("/me", headers=h).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    assert int(c.get("/me", headers=h).headers["Retry-After"]) >= 1


def test_password_guessing_is_slowed_down(platform):
    c = TestClient(create_app(db.api_engine(), login_attempts_per_minute=3))
    codes = [c.post("/auth/token", data={"username": user("analyst"), "password": f"guess-{i}-xxxxxx"}).status_code
             for i in range(4)]
    assert codes == [401, 401, 401, 429]


def test_page_size_is_capped(client):
    r = client.get("/datasets/fct_prudential_monthly/rows?limit=999999", headers=login(client, "analyst")).json()
    assert r["limit"] == access.policy()["limits"]["max_page_size"]


# --- audit ------------------------------------------------------------------------------------------
def audit_rows(platform, where: str, params: dict) -> list:
    with platform.connect() as c:
        return c.execute(text(f"SELECT * FROM security.audit_log WHERE {where} ORDER BY audit_id"),
                         params).mappings().all()


def test_every_request_is_audited_including_denials(platform, client):
    r1 = client.get("/datasets")                                                  # no credentials
    r2 = client.get("/datasets/fct_prudential_monthly/rows?limit=2", headers=login(client, "analyst"))
    [denied] = audit_rows(platform, "request_id = :r", {"r": r1.headers["X-Request-ID"]})
    [served] = audit_rows(platform, "request_id = :r", {"r": r2.headers["X-Request-ID"]})
    assert (denied["status"], denied["principal"]) == (401, None)
    assert (served["status"], served["principal"], served["dataset"]) == \
           (200, f"user:{user('analyst')}", "mart.fct_prudential_monthly")
    assert (served["classification"], served["rows_returned"]) == ("confidential", 2)
    failed_login = client.post("/auth/token", data={"username": f"t{RUN}_ghost", "password": "x" * 12})
    assert failed_login.status_code == 401
    assert audit_rows(platform, "principal = :p", {"p": f"login:t{RUN}_ghost"})[0]["status"] == 401


def test_the_audit_log_cannot_be_changed_even_by_the_owner(platform):
    for sql in ("UPDATE security.audit_log SET status = 200", "DELETE FROM security.audit_log",
                "TRUNCATE security.audit_log"):
        with pytest.raises(DBAPIError, match="append-only"), platform.begin() as c:
            c.execute(text(sql))


def test_no_audit_no_data(platform, client):
    def broken(engine, record):
        raise RuntimeError("audit database unavailable")
    headers = login(client, "analyst")             # a valid token, from the working API
    c = TestClient(create_app(db.api_engine(), audit_writer=broken))
    r = c.get("/datasets/fct_prudential_monthly/rows", headers=headers)
    assert r.status_code == 503 and "rows" not in r.json()
    assert c.post("/auth/token", data={"username": user("analyst"), "password": PW}).status_code == 503


def test_security_headers_and_no_leaked_internals(platform):
    bad_db = create_engine(config.db_url("no_such_database_imari", config.API_DB_USER, "wrong-password"))
    c = TestClient(create_app(bad_db, audit_writer=lambda e, r: None), raise_server_exceptions=False)
    r = c.get("/me", headers={"Authorization": "Bearer x.y.z", "X-API-Key": "imk_abc_def"})
    assert r.status_code == 500 and set(r.json()) == {"detail", "request_id"}
    assert "password" not in r.text.lower() and "traceback" not in r.text.lower()
    for header in ("X-Content-Type-Options", "X-Frame-Options", "Cache-Control", "X-Request-ID"):
        assert header in r.headers
