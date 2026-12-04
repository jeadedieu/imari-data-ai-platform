# Data quality requirements

Gathered from the data's business owners and translated into rules in
[`config/dq_rules.yml`](../../config/dq_rules.yml). Every rule points back to one
requirement here, so a failing check can always be explained in business terms.

| ID | Raised by | Requirement (in the owner's words) | Why it matters | Rules |
|---|---|---|---|---|
| REQ-01 | Banking Supervision | "Every licensed institution must send its return for every month." | A missing return hides an institution's risk from supervisors. | RET-001 |
| REQ-02 | Banking Supervision | "Returns are due 15 days after month-end." | Late returns delay the monthly sector report. | RET-003 |
| REQ-03 | Statistics | "A return must include every required line item." | Missing items make sector totals and ratios wrong. | RET-002 |
| REQ-04 | Statistics | "Balance sheets must balance: assets = liabilities + equity." | An unbalanced return means at least one figure is wrong. | RET-004 |
| REQ-05 | Banking Supervision | "Non-performing loans can never exceed total loans." | The NPL ratio drives supervisory action; it must be credible. | RET-005 |
| REQ-06 | Statistics | "All figures are reported in RWF millions." | A figure typed in thousands is 1,000 times too large and distorts every total. | RET-006 |
| REQ-07 | Banking Supervision | "Unusual month-to-month jumps must be explained." | Large jumps are often errors; if real, supervisors want to know. | RET-007 |
| REQ-08 | Statistics | "A return must not simply repeat last month's figures." | A copied return means the real figures were never sent. | RET-008 |
| REQ-09 | Banking Supervision | "Tier 1 capital cannot exceed total equity." | Capital adequacy ratios would be overstated. | RET-009 |
| REQ-10 | Data Management Office | "Each institution has exactly one current version of each return." | Two current versions would double-count. | RET-010 |
| REQ-11 | Research | "Economic indicators must be within plausible ranges." | Implausible values point to source or loading errors. | WB-001 |
| REQ-12 | Research | "Each indicator should have a value from the last three years for every country." | Analyses need recent data; gaps must be visible. | WB-002 |
| REQ-13 | Research | "Indicator data must have been updated by the source within the last 400 days." | Stale data can mislead policy analysis. | WB-003 |
