"""The payment switch simulator must be deterministic and realistic enough to analyse."""
from datetime import date

from simulator import payments as p


def test_same_month_same_data():
    a, b = p.generate_month(3, date(2022, 4, 1), 2000), p.generate_month(3, date(2022, 4, 1), 2000)
    assert a.equals(b)


def test_ids_are_unique_across_months():
    a, b = p.generate_month(0, date(2022, 1, 1), 1000), p.generate_month(1, date(2022, 2, 1), 1000)
    assert set(a.txn_id).isdisjoint(b.txn_id)


def test_channel_mix_and_rtgs_are_realistic():
    df = p.generate_month(5, date(2022, 6, 1), 50_000)
    share = df.channel.value_counts(normalize=True)
    assert 0.50 < share["mobile_money"] < 0.60
    assert df[df.channel == "rtgs"].amount_rwf.median() > 100 * df[df.channel == "mobile_money"].amount_rwf.median()
    assert (df[df.channel == "rtgs"].purpose == "interbank").all()


def test_every_transaction_falls_inside_its_month():
    df = p.generate_month(2, date(2022, 3, 1), 5000)
    local = df.txn_ts.map(lambda t: t.date())
    assert local.min() >= date(2022, 3, 1) and local.max() <= date(2022, 3, 31)


def test_thirty_districts():
    assert sum(len(d) for d in p.DISTRICTS.values()) == 30
