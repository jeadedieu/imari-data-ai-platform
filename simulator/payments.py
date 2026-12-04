"""
Simulates the national payment switch feed: every payment routed between institutions,
landed in the warehouse (raw.payment_transaction), month by month.

Synthetic, deterministic (fixed seed per month) and idempotent: each month is written in
one transaction that first deletes that month, so re-running never duplicates anything.

Run:  python -m simulator.payments                      (3 million rows, up to last month)
      python -m simulator.payments --rows 500000        (smaller, faster)
"""
from __future__ import annotations

import argparse
import io
import logging
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
from sqlalchemy import text

from imari import config, db
from simulator.bank_returns import FIRST_PERIOD, INSTITUTIONS, month_add

log = logging.getLogger("payments")
SEED = 11
KIGALI = timezone(timedelta(hours=2))

# Rwanda's 30 districts by province, with a relative weight for payment activity.
DISTRICTS = {
    "Kigali": {"Gasabo": 14, "Kicukiro": 10, "Nyarugenge": 11},
    "Eastern": {"Bugesera": 3, "Gatsibo": 2.5, "Kayonza": 2.5, "Kirehe": 2, "Ngoma": 2, "Nyagatare": 3,
                "Rwamagana": 3},
    "Northern": {"Burera": 1.5, "Gakenke": 1.5, "Gicumbi": 2, "Musanze": 4, "Rulindo": 1.5},
    "Southern": {"Gisagara": 1.5, "Huye": 3.5, "Kamonyi": 2.5, "Muhanga": 3, "Nyamagabe": 1.5, "Nyanza": 2,
                 "Nyaruguru": 1.2, "Ruhango": 2},
    "Western": {"Karongi": 2, "Ngororero": 1.3, "Nyabihu": 1.5, "Nyamasheke": 1.5, "Rubavu": 4, "Rusizi": 3.5,
                "Rutsiro": 1.2},
}
# channel: (share, lognormal mean of log(amount RWF), sigma)
CHANNELS = {
    "mobile_money": (0.55, 9.2, 1.1),     # ~10,000 RWF typical
    "card": (0.15, 10.0, 0.9),
    "instant_transfer": (0.12, 11.0, 1.2),
    "ach": (0.08, 12.0, 1.0),
    "ussd": (0.08, 8.8, 0.9),
    "rtgs": (0.02, 16.5, 1.3),            # large-value interbank payments
}
PURPOSES = {"p2p": 0.38, "merchant": 0.27, "bill": 0.14, "salary": 0.07, "loan_repayment": 0.06,
            "government": 0.05, "interbank": 0.03}
STATUSES = {"success": 0.975, "failed": 0.02, "reversed": 0.005}
N_PAYERS = 600_000


def month_weights(n_months: int) -> np.ndarray:
    w = 1.025 ** np.arange(n_months)                  # ~35% growth a year
    return w / w.sum()


def generate_month(month_index: int, month_start: date, n: int) -> pd.DataFrame:
    rng = np.random.default_rng([SEED, month_index])
    districts = [d for p in DISTRICTS.values() for d in p]
    d_w = np.array([w for p in DISTRICTS.values() for w in p.values()], dtype=float)
    inst = [i[0] for i in INSTITUTIONS]
    i_w = np.array([i[4] for i in INSTITUTIONS], dtype=float) ** 0.8   # bigger banks route more
    ch_names = list(CHANNELS)
    ch_w = np.array([c[0] for c in CHANNELS.values()])

    days = (month_add(month_start, 1) - month_start).days
    seconds = rng.integers(0, days * 86400, n)
    channel = rng.choice(ch_names, n, p=ch_w)
    mu = np.array([CHANNELS[c][1] for c in channel])
    sigma = np.array([CHANNELS[c][2] for c in channel])
    amount = np.round(np.clip(np.exp(rng.normal(mu, sigma)), 100, 5e10), 2)
    purpose = np.where(channel == "rtgs", "interbank", rng.choice(list(PURPOSES), n, p=list(PURPOSES.values())))
    payer = (rng.zipf(1.3, n) % N_PAYERS) + 1
    start = datetime.combine(month_start, datetime.min.time(), KIGALI)
    return pd.DataFrame({
        "txn_id": month_index * 10_000_000 + np.arange(1, n + 1),
        "txn_ts": [start + timedelta(seconds=int(s)) for s in np.sort(seconds)],
        "payer_id": payer.astype(int),
        "sender_code": rng.choice(inst, n, p=i_w / i_w.sum()),
        "receiver_code": rng.choice(inst, n, p=i_w / i_w.sum()),
        "channel": channel,
        "district": rng.choice(districts, n, p=d_w / d_w.sum()),
        "purpose": purpose,
        "amount_rwf": amount,
        "status": rng.choice(list(STATUSES), n, p=list(STATUSES.values())),
    })


def write_month(engine, df: pd.DataFrame, month_start: date) -> None:
    buf = io.StringIO()
    df.to_csv(buf, index=False, header=False, date_format="%Y-%m-%d %H:%M:%S%z")
    cols = ", ".join(df.columns)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM raw.payment_transaction WHERE txn_ts >= :a AND txn_ts < :b"),
                     {"a": datetime.combine(month_start, datetime.min.time(), KIGALI),
                      "b": datetime.combine(month_add(month_start, 1), datetime.min.time(), KIGALI)})
        raw = conn.connection.driver_connection
        with raw.cursor() as cur, cur.copy(f"COPY raw.payment_transaction ({cols}) FROM STDIN (FORMAT csv)") as cp:
            cp.write(buf.getvalue())


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate the payment switch feed.")
    parser.add_argument("--rows", type=int, default=3_000_000, help="total transactions across all months")
    parser.add_argument("--until", type=date.fromisoformat, default=date.today(),
                        help="include every month that has ended before this date")
    args = parser.parse_args()
    config.setup_logging()

    engine = db.warehouse_engine()
    db.run_sql_file(engine, config.SQL_DIR / "warehouse" / "001_raw.sql")
    db.run_sql_file(engine, config.SQL_DIR / "warehouse" / "003_payments.sql")
    months, m = [], FIRST_PERIOD
    while month_add(m, 1) <= args.until:
        months.append(m)
        m = month_add(m, 1)
    weights = month_weights(len(months))
    total = 0
    for idx, month in enumerate(months):
        df = generate_month(idx, month, max(1, int(args.rows * weights[idx])))
        write_month(engine, df, month)
        total += len(df)
        if idx % 12 == 11 or idx == len(months) - 1:
            log.info("payments: %s done, %d rows so far", month.strftime("%Y-%m"), total)
    log.info("payment switch feed: %d transactions over %d months", total, len(months))


if __name__ == "__main__":
    main()
