"""
Imari data API: certified datasets, served under the governance rules.

  uvicorn imari.api.app:app            (or: python -m imari.api)        docs at /docs

Every request passes through, in order:
  1. audit middleware   - gives the request an id; after it is handled, writes who/what/result to
                          security.audit_log. If the audit write FAILS, the response is replaced by
                          503: no audit, no data (fail closed). Denied requests are audited too.
  2. authentication     - bearer token (people) or X-API-Key (services)              -> 401
  3. rate limit         - per caller                                                 -> 429
  4. authorization      - role clearance vs catalogue classification; row filter    -> 404 / 403
  5. safe query         - allow-listed names, bound parameters, size limits         -> 422
"""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import APIKeyHeader, OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import Engine
from starlette.concurrency import run_in_threadpool

from imari import db
from imari import llm as llm_mod
from imari.api import access, auth, query
from imari.api.access import Principal
from imari.api.ratelimit import RateLimiter

log = logging.getLogger("api")
NOT_AUDITED = {"/", "/health", "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",            # confidential data must not sit in caches
}


def write_audit(engine: Engine, record: dict) -> None:
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO security.audit_log (request_id, principal, role, method, path, query, status, dataset,
                                            classification, rows_returned, duration_ms, client_ip)
            VALUES (:request_id, :principal, :role, :method, :path, :query, :status, :dataset,
                    :classification, :rows_returned, :duration_ms, :client_ip)"""), record)


class Question(BaseModel):
    question: str = Field(min_length=3, max_length=1000, examples=["What is the minimum liquid assets ratio?"])
    k: int = Field(5, ge=1, le=10, description="number of passages to retrieve")


def create_app(engine: Engine | None = None, requests_per_minute: int | None = None,
               login_attempts_per_minute: int = 10, audit_writer: Callable[[Engine, dict], None] = write_audit,
               rag_embedder=None, rag_provider: str | None = None, rag_model=None,
               agent_provider: str | None = None, agent_model=None) -> FastAPI:
    limits = access.policy()["limits"]
    app = FastAPI(title="Imari data API",
                  description="Certified supervisory datasets. Access follows the data classification "
                              "in the catalogue; every request is audited.", version="1.0")
    app.state.engine = engine or db.api_engine()
    calls = RateLimiter(requests_per_minute or limits["requests_per_minute"])
    logins = RateLimiter(login_attempts_per_minute)
    bearer = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)
    api_key = APIKeyHeader(name="X-API-Key", auto_error=False)

    # ---------------------------------------------------------------- middleware: audit + headers
    @app.middleware("http")
    async def audit_and_harden(request: Request, call_next):
        request.state.request_id = uuid.uuid4().hex
        request.state.audit = {}
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:                                       # never leak internals to the caller
            log.exception("unhandled error in request %s", request.state.request_id)
            response = JSONResponse({"detail": "internal error", "request_id": request.state.request_id}, 500)
        if request.url.path not in NOT_AUDITED:
            p: Principal | None = getattr(request.state, "principal", None)
            record = {"request_id": request.state.request_id,
                      "principal": p.name if p else request.state.audit.get("attempted"),
                      "role": p.role if p else None, "method": request.method, "path": request.url.path,
                      "query": (request.state.audit.get("question") or str(request.url.query))[:2000] or None,
                      "status": response.status_code,
                      "dataset": request.state.audit.get("dataset"),
                      "classification": request.state.audit.get("classification"),
                      "rows_returned": request.state.audit.get("rows"),
                      "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                      "client_ip": request.client.host if request.client else None}
            try:
                await run_in_threadpool(audit_writer, app.state.engine, record)
            except Exception:
                log.exception("audit write failed: refusing request %s", request.state.request_id)
                response = JSONResponse({"detail": "audit unavailable: request refused",
                                         "request_id": request.state.request_id}, 503)
        for k, v in SECURITY_HEADERS.items():
            response.headers[k] = v
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    # ---------------------------------------------------------------- authentication + rate limit
    def current_principal(request: Request, token: str | None = Depends(bearer),
                          key: str | None = Depends(api_key)) -> Principal:
        engine = request.app.state.engine
        p = auth.principal_from_api_key(engine, key) if key else (
            auth.principal_from_token(engine, token) if token else None)
        if p is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not authenticated",
                                headers={"WWW-Authenticate": "Bearer"})
        request.state.principal = p
        allowed, wait = calls.check(p.name)
        if not allowed:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "rate limit exceeded",
                                headers={"Retry-After": str(wait)})
        return p

    def catalog(request: Request) -> dict[str, access.Dataset]:
        return access.load_catalog(request.app.state.engine)

    def dataset_for(name: str, p: Principal, cat: dict[str, access.Dataset]) -> access.Dataset:
        ds = cat.get(name)
        if ds is None or not access.can_see(p, ds):
            # Same answer whether it doesn't exist or isn't allowed: no way to probe what exists.
            raise HTTPException(status.HTTP_404_NOT_FOUND, "dataset not found or not available to your role")
        return ds

    # ---------------------------------------------------------------- endpoints
    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @app.get("/health", tags=["service"])
    def health():
        return {"status": "ok"}

    @app.post("/auth/token", tags=["auth"], summary="Log in: username + password -> access token")
    def login(request: Request, form: OAuth2PasswordRequestForm = Depends()):
        request.state.audit["attempted"] = f"login:{form.username[:64]}"
        client = request.client.host if request.client else "?"
        allowed, wait = logins.check(f"{client}:{form.username.lower()}")
        if not allowed:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many login attempts",
                                headers={"Retry-After": str(wait)})
        p = auth.authenticate_user(request.app.state.engine, form.username, form.password)
        if p is None:   # one message for unknown user and wrong password: no user enumeration
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "incorrect username or password",
                                headers={"WWW-Authenticate": "Bearer"})
        request.state.principal = p
        minutes = access.policy()["limits"]["access_token_minutes"]
        return {"access_token": auth.create_access_token(form.username), "token_type": "bearer",
                "expires_in": minutes * 60}

    @app.get("/me", tags=["auth"], summary="Who am I, and what may I see?")
    def me(p: Principal = Depends(current_principal), cat=Depends(catalog)):
        return {"principal": p.name, "role": p.role, "clearance": p.clearance,
                "institution_code": p.institution_code, "row_filter": p.row_filter,
                "can_read_audit": p.can_read_audit,
                "datasets": [d.name for d in access.visible_datasets(p, cat)]}

    @app.get("/datasets", tags=["data"], summary="Certified datasets available to you")
    def list_datasets(p: Principal = Depends(current_principal), cat=Depends(catalog)):
        return [{"name": d.name, "description": d.description, "classification": d.classification,
                 "domain": d.domain, "owner": d.owner, "steward": d.steward, "grain": d.grain,
                 "rows": d.row_count} for d in access.visible_datasets(p, cat)]

    @app.get("/datasets/{name}", tags=["data"], summary="A dataset's metadata: columns, meaning, sources")
    def describe(name: str, request: Request, p: Principal = Depends(current_principal), cat=Depends(catalog)):
        ds = dataset_for(name, p, cat)
        request.state.audit["dataset"] = ds.asset_id
        cols = access.visible_columns(p, ds)
        with request.app.state.engine.connect() as conn:
            edges = conn.execute(text("SELECT source, target FROM meta.lineage_edge")).all()
            external = {r[0] for r in conn.execute(text(
                "SELECT asset_id FROM meta.catalog_asset WHERE platform = 'external'")).all()}
        parents: dict[str, list[str]] = {}
        for s, t in edges:
            parents.setdefault(t, []).append(s)
        seen, todo = set(), [ds.asset_id]
        while todo:
            for up in parents.get(todo.pop(), []):
                if up not in seen:
                    seen.add(up)
                    todo.append(up)
        return {"name": ds.name, "description": ds.description, "classification": ds.classification,
                "domain": ds.domain, "owner": ds.owner, "steward": ds.steward, "grain": ds.grain,
                "certified": True, "source_systems": sorted(seen & external),
                "row_filter": {p.row_filter: p.institution_code} if p.row_filter and p.row_filter in
                ds.column_names() else None,
                "columns": [{"name": c.name, "type": c.data_type, "classification": c.classification,
                             "description": c.description, "glossary_terms": c.terms} for c in cols],
                "columns_hidden_for_your_role": len(ds.columns) - len(cols)}

    @app.get("/datasets/{name}/rows", tags=["data"], summary="Read rows (filters: column=value, column__gte=...)",
             description="Filter with query parameters: `institution_code=B001`, `period_start__gte=2025-01-01`. "
                         "Operators: eq, ne, gt, gte, lt, lte. Only columns you are cleared to see can be "
                         "returned or filtered on.")
    def rows(name: str, request: Request,
             limit: int = Query(None, ge=1), offset: int = Query(0, ge=0),
             columns: str | None = Query(None, description="comma-separated subset of columns"),
             filter: list[str] | None = Query(None, description="repeatable: column:operator:value, e.g. "
                                              "institution_code:eq:B001 or period_start:gte:2025-01-01"),
             p: Principal = Depends(current_principal), cat=Depends(catalog)):
        ds = dataset_for(name, p, cat)
        request.state.audit["dataset"] = ds.asset_id
        lim = access.policy()["limits"]
        limit = min(limit or lim["default_page_size"], lim["max_page_size"])
        visible = access.visible_columns(p, ds)
        row_filter = None
        if p.row_filter and p.row_filter in ds.column_names():
            row_filter = (p.row_filter, p.institution_code)
        wanted = [c.strip() for c in columns.split(",") if c.strip()] if columns else None
        try:
            params = list(request.query_params.multi_items()) + query.parse_filter_param(filter)
            cols, data, more = query.fetch(request.app.state.engine, ds, [c.name for c in visible],
                                           params, row_filter, limit, offset, wanted)
        except query.QueryError as exc:
            raise HTTPException(422, str(exc)) from None
        returned = [c for c in visible if c.name in cols]
        level = max((c.classification for c in returned), key=access.rank, default=ds.classification)
        request.state.audit.update(classification=level, rows=len(data))
        return {"dataset": ds.name, "classification": level, "columns": cols, "rows": data, "count": len(data),
                "limit": limit, "offset": offset, "next_offset": offset + limit if more else None}

    # ---------------------------------------------------------------- policy assistant (RAG)
    @app.get("/documents", tags=["policy assistant"], summary="Policy documents you may search")
    def documents(request: Request, p: Principal = Depends(current_principal)):
        with request.app.state.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT d.doc_id, d.title, d.doc_type, d.effective_date, d.status, d.superseded_by, d.classification,
                       d.domain, count(c.chunk_id) AS passages
                FROM rag.document d LEFT JOIN rag.chunk c USING (doc_id)
                WHERE d.classification = ANY(:levels) GROUP BY d.doc_id ORDER BY d.doc_id"""),
                {"levels": access.document_levels(p)}).mappings().all()
        return [dict(r) for r in rows]

    @app.post("/ask", tags=["policy assistant"], summary="Ask a question; answered from policy documents, cited")
    def ask(body: Question, request: Request, p: Principal = Depends(current_principal)):
        from imari.rag import answer as rag_answer
        from imari.rag import embed as rag_embed
        request.state.audit.update(dataset="rag:ask", question=body.question)   # prompts are audited
        embedder = rag_embedder or rag_embed.get()
        try:
            a = rag_answer.ask(request.app.state.engine, body.question, access.document_levels(p), k=body.k,
                               provider=rag_provider, model=rag_model, embedder=embedder)
        except llm_mod.LLMError:
            log.exception("answer generation failed")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the answer service is unavailable") from None
        cited = {c["doc_id"] for c in a.citations}
        shown = a.sources
        level = max((h.classification for h in shown), key=access.rank, default=None)
        request.state.audit.update(classification=level, rows=len(cited))
        return {"question": a.question, "answer": a.text, "grounded": a.grounded, "citations": a.citations,
                "sources": [{"ref": f"S{i}", "doc_id": h.doc_id, "title": h.title, "section": h.section,
                             "citation": h.citation, "classification": h.classification,
                             "excerpt": h.content[:300]} for i, h in enumerate(shown, 1)],
                "model": a.model, "latency_ms": round(a.latency_ms)}

    # ---------------------------------------------------------------- AI agent
    @app.post("/agent", tags=["agent"], summary="Ask the agent: it uses data and documents, as you, and cites both")
    def agent_ask(body: Question, request: Request, p: Principal = Depends(current_principal)):
        from imari.agent import core as agent_core
        from imari.rag import embed as rag_embed
        request.state.audit.update(dataset="agent", question=body.question)
        model = agent_model if agent_model is not None else llm_mod.get(agent_provider)
        if model is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "the agent needs a language model (LLM_PROVIDER=claude or ollama)")
        try:
            r = agent_core.run(request.app.state.engine, body.question, p, model=model,
                               embedder=rag_embedder or rag_embed.get())
        except llm_mod.LLMError:
            log.exception("agent failed")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the agent is unavailable") from None
        request.state.audit.update(rows=r.tool_calls)
        return {"run_id": r.run_id, "status": r.status, "answer": r.answer, "model": r.model,
                "steps": [{"step": s.step_no, "action": s.action, "ok": s.ok} for s in r.steps],
                "unverified_numbers": r.unverified_numbers, "latency_ms": round(r.latency_ms)}

    @app.get("/agent/runs/{run_id}", tags=["agent"],
             summary="The full trace of an agent run (yours, or any run for auditors)")
    def agent_trace(run_id: uuid.UUID, request: Request, p: Principal = Depends(current_principal)):
        with request.app.state.engine.connect() as conn:
            run = conn.execute(text("SELECT * FROM agent.run WHERE run_id = :r"), {"r": run_id}).mappings().first()
            if run is None or (run["principal"] != p.name and not p.can_read_audit):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
            steps = conn.execute(text("SELECT step_no, thought, action, input, observation, ok, latency_ms "
                                      "FROM agent.step WHERE run_id = :r ORDER BY step_no"), {"r": run_id})
            return {**dict(run), "trace": [dict(s) for s in steps.mappings()]}

    @app.get("/audit", tags=["audit"], summary="Recent audited requests (auditor role)")
    def audit(request: Request, limit: int = Query(100, ge=1, le=1000), principal: str | None = None,
              p: Principal = Depends(current_principal)):
        if not p.can_read_audit:          # function-level authorization (OWASP API5)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "the audit log is for the auditor role")
        sql = "SELECT * FROM security.audit_log {} ORDER BY audit_id DESC LIMIT :n"
        with request.app.state.engine.connect() as conn:
            rows = conn.execute(text(sql.format("WHERE principal = :p" if principal else "")),
                                {"n": limit, "p": principal}).mappings().all()
        return [dict(r) for r in rows]

    return app


def __getattr__(name: str):
    """`uvicorn imari.api.app:app` builds the app on first use (not at import, which needs a database)."""
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
