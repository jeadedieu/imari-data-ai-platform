# Imari data API

A small, secure API that serves the **certified** datasets to people and services (including the
AI assistant in Phase 7). What each caller may see is decided by the **data catalogue** built in
Phase 4: the API compares the caller's role clearance with each dataset's and column's
classification. Every request is audited.

## Run it

```powershell
python -m imari.api.admin setup          # the API's own least-privilege database role
python -m imari.api.admin demo           # one demo user per role, passwords shown once
python -m imari.api                      # http://127.0.0.1:8000/docs  (--port 8001 if 8000 is taken)
```

In Swagger (`/docs`), click **Authorize**, log in with a demo user, and try the endpoints.

| Endpoint | Who | What |
|---|---|---|
| `POST /auth/token` | anyone | username + password → access token (15 minutes) |
| `GET /me` | authenticated | your role, clearance, row filter and the datasets you can see |
| `GET /datasets` | authenticated | certified datasets available to your role, with owner and steward |
| `GET /datasets/{name}` | authenticated | columns you may see (with classification and glossary terms), grain, source systems |
| `GET /datasets/{name}/rows` | authenticated | rows; filters `filter=col:op:value` (repeatable, also in Swagger) or `col__op=value` (eq, ne, gt, gte, lt, lte); `columns=`, `limit`, `offset` |
| `GET /documents` | authenticated | policy documents you may search (by classification) |
| `POST /ask` | authenticated | question → answer with citations from the documents ([rag.md](rag.md)); the question is audited |
| `POST /agent` | authenticated | ask the agent: it queries data and documents as you, and cites both ([agent.md](agent.md)) |
| `GET /agent/runs/{run_id}` | the asker, or auditor | full step-by-step trace of an agent run |
| `GET /audit` | auditor | recent audited requests |
| `GET /health` | anyone | liveness |

Services authenticate with an API key in the `X-API-Key` header:
`python -m imari.api.admin create-key research-agent --role analyst --days 90` (shown once).

## Roles

| Role | Clearance | Sees |
|---|---|---|
| viewer | internal | institution list, macro indicators |
| institution | confidential, **own rows only** | its own prudential figures; nobody else's; only public documents |
| analyst | confidential | all certified data |
| auditor | public | the audit log, and public data only (separation of duties) |

Defined in [`config/governance/access.yml`](../config/governance/access.yml). No role is cleared for
**restricted** data, so personal data can never be served (tested).

## How a request is checked

```
request ─► audit middleware (request id) ─► authenticate (token / API key) ─► rate limit ─►
           authorize (clearance vs classification, row filter) ─► safe query ─► response
           └──────────── audit record written; if that fails: 503, no data ────────────┘
```

## Security controls, mapped to the OWASP API Security Top 10 (2023)

| Risk | Control in Imari | Test |
|---|---|---|
| **API1** Broken object level authorization | Datasets checked against clearance; `institution` users get a row filter added last, which a query parameter can't override | `test_institution_user_sees_only_its_own_rows` |
| **API2** Broken authentication | Argon2id password hashes; same response and timing for unknown user and wrong password; JWT with pinned algorithm, expiry, issuer, audience; role re-read from the database on every request; hashed, expiring, revocable API keys | `test_forged_tampered_and_expired_tokens_are_rejected`, `test_deactivated_user_loses_access_immediately` |
| **API3** Broken object property level authorization | Columns above clearance are removed **and cannot be used as filters** (filtering on a hidden column would leak its values) | `test_hidden_columns_cannot_be_returned_or_filtered_on` |
| **API4** Unrestricted resource consumption | Per-caller rate limit (429 + Retry-After); login attempts limited per client and username; page size capped | `test_each_caller_is_rate_limited`, `test_password_guessing_is_slowed_down` |
| **API5** Broken function level authorization | `/audit` only for the auditor; access is granted through the admin CLI, never through the API | `test_only_the_auditor_reads_the_audit_log` |
| **API8** Security misconfiguration | Security headers, `Cache-Control: no-store`, no server banner, generic 500 errors with a request id (no stack traces) | `test_security_headers_and_no_leaked_internals` |
| **API9** Improper inventory management | Only catalogued, certified datasets are served; the catalogue is the inventory | `test_viewer_sees_only_public_and_internal_datasets` |

Beyond the Top 10:

- **SQL injection:** table and column names come only from the catalogue (an allow-list), and values
  are typed and sent as bound parameters. `test_sql_injection_attempts_are_inert`
- **Least privilege in the database:** the API connects as `imari_api`, which can read the marts
  and the catalogue, check credentials and append to the audit log, and nothing else. Even a bug in
  the API can't read raw or personal data. `test_api_database_role_has_least_privilege`
- **Tamper-proof audit:** `security.audit_log` rejects UPDATE, DELETE and TRUNCATE, even from the
  table's owner. `test_the_audit_log_cannot_be_changed_even_by_the_owner`
- **Fail closed:** if the audit record can't be written, the request is refused (503).
  `test_no_audit_no_data`
- **No existence oracle:** a dataset you may not see gets the same 404 as one that doesn't exist.

## Production notes (not needed for local use)

- Run behind a reverse proxy that terminates **TLS**; never send tokens over plain HTTP.
- Set `JWT_SECRET` and `API_DB_PASSWORD` from a secrets manager, and rotate them.
- With several API processes, move rate-limit counters to a shared store (Redis).
- Ship the audit log to a separate system the platform's administrators can't modify.
- Short-lived tokens limit damage if one leaks. Revocation lists or refresh tokens are the next
  step if longer sessions are needed.
