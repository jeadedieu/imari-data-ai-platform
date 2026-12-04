"""Unit tests for the World Bank extractor: no network, the HTTP session is faked."""
import pytest

from imari.http import SourceError
from imari.sources import worldbank


class FakeResponse:
    def __init__(self, body, status=200):
        self.status_code, self._body, self.headers, self.text = status, body, {}, str(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, bodies):
        self.bodies, self.calls = list(bodies), []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        return FakeResponse(self.bodies.pop(0))


def record(country, year, value):
    return {"indicator": {"id": "FP.CPI.TOTL.ZG", "value": "Inflation"}, "country": {"id": "RW", "value": country},
            "countryiso3code": "RWA", "date": str(year), "value": value, "obs_status": "", "decimal": 1}


def test_reads_every_page():
    session = FakeSession([
        [{"page": 1, "pages": 2, "lastupdated": "2026-10-15"}, [record("Rwanda", 2024, 4.8)]],
        [{"page": 2, "pages": 2, "lastupdated": "2026-10-15"}, [record("Rwanda", 2023, 14.0)]],
    ])
    df = worldbank.fetch_observations(session, "FP.CPI.TOTL.ZG", ["RWA"], 2023, 2024)
    assert list(df["year"]) == [2024, 2023]
    assert [c["page"] for c in session.calls] == [1, 2]


def test_unpublished_values_are_kept_as_null():
    session = FakeSession([[{"page": 1, "pages": 1}, [record("Rwanda", 2026, None)]]])
    df = worldbank.fetch_observations(session, "FP.CPI.TOTL.ZG", ["RWA"], 2026, 2026)
    assert df["value"].isna().all() and len(df) == 1


def test_no_data_at_all_gives_an_empty_table():
    session = FakeSession([[{"page": 1, "pages": 0}, None]])
    assert worldbank.fetch_observations(session, "FP.CPI.TOTL.ZG", ["RWA"], 2026, 2026).empty


def test_api_error_message_becomes_a_clear_exception():
    error = [{"message": [{"id": "120", "key": "Invalid value", "value": "The provided parameter value is not valid"}]}]
    with pytest.raises(SourceError, match="not valid"):
        worldbank.fetch_observations(FakeSession([error]), "BAD.CODE", ["RWA"], 2020, 2024)


def test_unexpected_shape_fails_loudly():
    with pytest.raises(SourceError, match="changed shape"):
        worldbank.fetch_observations(FakeSession([{"data": []}]), "FP.CPI.TOTL.ZG", ["RWA"], 2020, 2024)


def test_settings_file_is_valid():
    s = worldbank.load_settings()
    assert s["countries"] and all(i["id"] and i["short_name"] for i in s["indicators"])
