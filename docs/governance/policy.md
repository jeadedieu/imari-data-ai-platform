# Imari data governance policy

| | |
|---|---|
| **Version** | 1.0 |
| **Owner** | Chief Data Officer, on behalf of the Data Governance Council |
| **Framework** | DAMA-DMBOK 2 (Revised), the current edition of DAMA International's Data Management Body of Knowledge |
| **Applies to** | Every dataset ingested, stored, transformed or published by the Imari platform |
| **Enforced by** | `python -m imari.governance build` (policy checks GOV-01 to GOV-08), run at the end of every pipeline run |

## 1. Purpose

Supervisory decisions are only as good as the data behind them. This policy makes sure that every
dataset on the platform has an accountable owner, an agreed meaning, a known sensitivity, a known
origin and a measured quality, and that these are **checked automatically** rather than assumed.

## 2. Principles

1. **Data is an asset with an owner.** Every dataset belongs to one domain, and every domain has a
   business owner who is accountable for it. IT is the custodian, never the owner.
2. **One definition per term.** Business terms are defined once, in the glossary, and linked to the
   columns that implement them.
3. **Fit for purpose, proven.** Quality is measured against documented business rules; data that fails
   a critical rule is never published.
4. **Protect by default.** Data is classified by sensitivity, and handling rules follow from the class.
   Personal data is minimised and pseudonymised before it leaves the warehouse.
5. **Traceable.** Every published number can be traced back to the source system and the record it
   came from.
6. **Policy as code.** Where a rule can be checked by a machine, it is, on every run. A violation fails
   the run like a failed test fails a build.

## 3. Roles and responsibilities

| Role | Who (in Imari) | Accountable / responsible for |
|---|---|---|
| **Data Governance Council** | Chaired by the CDO; directors of Banking Supervision, Statistics and Payment Systems; Head of Information Security; Data Protection Officer | Approves this policy, classification disputes, quality thresholds; resolves escalated issues. Meets monthly. |
| **Data owner** | One director per domain (see [catalog.md](catalog.md#owners-and-stewards)) | **Accountable** for a domain: approves definitions, who may access the data, and acceptable quality. |
| **Data steward** | One steward per domain | **Responsible** day to day: maintains glossary terms and quality rules, triages quality failures, answers questions about meaning. |
| **Data custodian** | Data Engineering Team | Operates the platforms: pipelines, security, backups, access controls. Implements, does not decide. |
| **Data Protection Officer** | Member of the Council | Advises on personal data, reviews any new use of personal data, liaises with the supervisory authority. |
| **Data consumer** | Analysts, supervisors, the AI assistant (Phase 7) | Uses certified data for its approved purpose; reports suspected issues to the steward. |

Roles are recorded in [`config/governance/domains.yml`](../../config/governance/domains.yml); every
catalogued asset inherits its owner and steward from its domain.

## 4. Data classification and handling

| Class | Meaning | Allowed platforms | API access (Phase 5) | Example |
|---|---|---|---|---|
| **Public** | No harm if disclosed | warehouse, analytics | every role | licensed institutions, World Bank data |
| **Internal** | Staff use, not yet released | warehouse, analytics | viewer, institution, analyst | daily payment volumes, quality scores |
| **Confidential** | Could harm an institution or allow re-identification | warehouse, analytics | analyst; institution (own rows only); audited | an institution's NPL ratio; pseudonymised payer ids |
| **Restricted** | Directly identifying personal data | **warehouse only** | never | payer ids as received from the switch |

- Classification is set on each table and inherited by its columns; a column may override it
  (e.g. `quality_status` is internal inside a confidential table).
- The rules live in [`config/governance/classification.yml`](../../config/governance/classification.yml)
  and are enforced: **GOV-06** fails if any column sits on a platform its class forbids.
- Aggregation can lower sensitivity (daily totals by channel are internal even though individual
  payments are confidential). Any such downgrade is a decision of the data owner, recorded in the
  catalogue.

## 5. Personal data

Payer identifiers are personal data under Rwanda's **Law N° 058/2021 of 13/10/2021 relating to the
protection of personal data and privacy**, supervised by the National Cyber Security Authority (NCSA).
Imari applies these controls:

- **Minimisation:** only the payer identifier is received; no names, phone numbers or account numbers.
- **Pseudonymisation before use:** the raw identifier (restricted) never leaves PostgreSQL. ClickHouse
  receives `HMAC-SHA256(payer_id, secret key)` truncated to 60 bits. This keeps distinct-payer analysis
  exact while making the mapping irreversible without the key.
- **A keyed hash, not a plain hash:** hashing a small id space without a key is reversible by hashing
  every possible id. The key is held by the custodian in a secrets store and never committed to code.
- **Pseudonymised is not anonymised:** whoever holds the key can re-identify, so pseudonymised data is
  still treated as personal data (classified confidential).
- **Verified, not assumed:** **GOV-07** checks the data itself on every run: no value in ClickHouse may
  fall in the range of raw identifiers.
- **Key rotation** changes every pseudonym, so it requires a full republish and breaks linkage with
  earlier extracts. It is planned with the DPO.
- **Data residency:** all platforms run in Rwanda. Storing or transferring personal data abroad needs
  prior authorisation under the law and Council approval.

## 6. Metadata, glossary and lineage

- **Business glossary** ([glossary.md](glossary.md)): each term has a definition, formula, owner,
  status (draft or approved), the columns that implement it, and the quality rules that protect it.
  Only the owner can approve a term. **GOV-05** fails if an approved term points at a column that no
  longer exists, so the glossary cannot drift away from the data.
- **Data catalogue** ([catalog.md](catalog.md)): harvested, never typed in. Sources are the dbt
  manifest, the PostgreSQL information schema and ClickHouse's system tables and comments.
  Undeclared tables in governed schemas are catalogued with no metadata, and therefore fail
  **GOV-01** and **GOV-03** until someone takes ownership.
- **Lineage** ([lineage.md](lineage.md)): table-level, from source-system tables through raw,
  staging, intermediate and marts to ClickHouse, including materialized views. **GOV-08** fails if a
  published asset cannot be traced back to a source system.
- **Impact analysis before change:** before changing or removing an asset, the custodian runs
  `python -m imari.governance impact <asset>` and notifies every owner it lists.

## 7. Data quality

Data quality is governed by the rules registry ([`config/dq_rules.yml`](../../config/dq_rules.yml)),
each rule traced to a business requirement ([requirements](../data-quality/requirements.md)), with a
DAMA dimension, a severity and an owner. Critical failures exclude the return from every published
dataset; warnings publish it as *needs review*. Certification **fails closed**: each run records which
return versions it checked, and a return that no run has checked (or checked while a critical rule
errored) is *unchecked* and is not published. Publishing uses an allow-list of statuses, never a deny-list. Results and failing records are kept for trend
analysis and for stewards to correct at the source.

## 8. Issue management and escalation

1. **Detected:** a quality rule or policy check fails; the run log and catalogue page show the finding.
2. **Triaged by the steward** within 2 working days: data error at the source (contact the
   institution), rule error (fix the rule), or platform error (custodian).
3. **Escalated to the owner** if not resolved within 10 working days, or immediately if published
   data was wrong.
4. **Escalated to the Council** if owners disagree, or if a classification or personal-data question
   is involved.

## 9. Change management

- All metadata (glossary, classification, rules, domains) lives in the repository and changes through
  pull requests, so every change is reviewed and versioned.
- A change to an approved term or a classification needs the data owner's approval on the pull
  request. A downgrade of a classification also needs the DPO if personal data is involved.
- The policy checks run in continuous integration; a pull request that breaks one cannot be merged.

## 10. Retention

Data is kept for 10 years unless a domain owner sets a different period. Return versions are never
overwritten (corrections are new versions), so history is auditable for the whole retention period.

## 11. How Imari covers the DAMA-DMBOK knowledge areas

DAMA-DMBOK 2 organises data management into 11 knowledge areas with data governance at the centre.

| Knowledge area | Where it lives in Imari |
|---|---|
| **Data governance** (centre) | This policy; domains, owners and stewards; policy checks GOV-01 to GOV-08; the Council |
| Data architecture | Layered design: source systems → raw → staging → intermediate → marts → ClickHouse (Phases 1–3) |
| Data modelling and design | 3NF returns database (OLTP); star schema in ClickHouse (transaction and periodic snapshot facts) |
| Data storage and operations | PostgreSQL for transactions and governed tables, ClickHouse for analytics; partitioning, idempotent loads, benchmark |
| Data security | Classification and handling rules, pseudonymisation, secure API with roles and audit (Phase 5) |
| Data integration and interoperability | Incremental extraction (watermarks), upserts, reconciled publishing, atomic swaps |
| Document and content management | Policy documents indexed for the AI assistant, with citations (Phase 6) |
| Reference and master data | Institutions, report items and districts as reference data; seeds reviewed through pull requests |
| Data warehousing and BI | dbt warehouse, certified marts, ClickHouse analytics layer |
| Metadata management | Harvested catalogue, glossary, lineage, impact analysis (this phase) |
| Data quality | Rules registry, DAMA dimensions, scorecard, certification of returns (Phase 2) |

DAMA's next edition (DMBOK 3.0) adds AI governance. Imari's AI phases follow the same approach: the
assistant reads only certified data, cites its sources, and is evaluated for accuracy and
hallucination before use (Phases 6–8).

## 12. Governance metrics

Reported monthly to the Council, from the catalogue and quality tables:

- share of columns classified (target 100%) and of assets with an owner (target 100%)
- policy checks passing (target 8 of 8)
- data quality score by DAMA dimension and by institution, and its trend
- quality issues opened and closed, and time to resolve
- glossary terms approved vs draft
