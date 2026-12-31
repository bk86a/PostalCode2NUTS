"""Selecting the NUTS version: 2027 by default, 2024 only on request."""

import io
import sqlite3
import zipfile
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from app import data_loader
from app.config import Settings
from scripts.derive_estimates import derive


class TestApi:
    def test_default_is_2027(self, client, mock_data_2024):
        body = client.get("/lookup", params={"country": "BE", "postal_code": "2000"}).json()
        assert (body["nuts_version"], body["nuts3"]) == ("2027", "BE261")
        assert body["nuts3_name"] == "Arr. Antwerpen (2027)"

    def test_2024_on_request(self, client, mock_data_2024):
        body = client.get(
            "/lookup", params={"country": "BE", "postal_code": "2000", "nuts_version": "2024"}
        ).json()
        assert (body["nuts_version"], body["nuts3"]) == ("2024", "BE211")
        assert body["nuts3_name"] == "Arr. Antwerpen (2024)"

    def test_estimation_stays_in_the_requested_version(self, client, mock_data_2024):
        for version, expected in (("2024", "BE211"), ("2027", "BE261")):
            body = client.get(
                "/lookup", params={"country": "BE", "postal_code": "2001", "nuts_version": version}
            ).json()
            assert (body["match_type"], body["nuts3"]) == ("approximate", expected)

    def test_resolve_follows_the_version(self, client, mock_data_2024):
        for params, expected in (({}, ("2027", "BE261")), ({"nuts_version": "2024"}, ("2024", "BE211"))):
            body = client.get("/resolve", params={"country": "BE", "postal_code": "2000", **params}).json()
            assert (body["nuts_version"], body["nuts3"]) == expected

    def test_not_found_echoes_the_version(self, client, mock_data_2024):
        body = client.get(
            "/lookup", params={"country": "ZZ", "postal_code": "1", "nuts_version": "2024"}
        ).json()
        assert body["found"] is False
        assert body["nuts_version"] == "2024"

    def test_uk_is_shared_between_versions(self, client, mock_data_2024):
        assert not any(cc == "UK" for cc, _ in data_loader.dataset("2024").lookup)
        for version in ("2024", "2027"):
            body = client.get(
                "/lookup", params={"country": "UK", "postal_code": "SW1A 2AA", "nuts_version": version}
            ).json()
            assert (body["nuts3"], body["code_system"]) == ("TLI32", "ITL")
            assert body["nuts3_name"] == "Tower Hamlets and Newham"

    @pytest.mark.parametrize("path", ["/lookup", "/resolve"])
    def test_unknown_version_is_422(self, client, path):
        r = client.get(path, params={"country": "BE", "postal_code": "2000", "nuts_version": "2021"})
        assert r.status_code == 422

    @pytest.mark.parametrize("path", ["/lookup", "/resolve"])
    def test_version_without_data_is_503_not_another_version(self, client, path):
        r = client.get(path, params={"country": "BE", "postal_code": "2000", "nuts_version": "2024"})
        assert r.status_code == 503

    def test_health_reports_each_version(self, client, mock_data_2024):
        body = client.get("/health").json()
        assert body["nuts_version"] == "2027"
        assert list(body["nuts_versions"]) == ["2027", "2024"]
        assert body["nuts_versions"]["2024"]["postal_codes"] == 3


class TestSettings:
    def test_first_version_is_the_default(self, monkeypatch):
        assert Settings().nuts_version == "2027"
        monkeypatch.setenv("PC2NUTS_NUTS_VERSIONS", " 2024, 2027 ,2024")
        assert Settings().nuts_versions == ["2024", "2027"]
        assert Settings().nuts_version == "2024"

    @pytest.mark.parametrize("raw", ["", "2021", "2027,2030"])
    def test_unsupported_versions_refuse_to_start(self, monkeypatch, raw):
        monkeypatch.setenv("PC2NUTS_NUTS_VERSIONS", raw)
        with pytest.raises(SystemExit):
            Settings()

    def test_base_url_year_follows_the_version(self, monkeypatch):
        """A deployment still configured with the 2024 URL gets both versions."""
        monkeypatch.setenv("PC2NUTS_TERCET_BASE_URL", "https://mirror/tercet/NUTS-2024/")
        assert Settings().tercet_url("2027") == "https://mirror/tercet/NUTS-2027/"
        assert Settings().tercet_url("2024") == "https://mirror/tercet/NUTS-2024/"

    def test_base_url_without_a_year_cannot_serve_two(self, monkeypatch):
        monkeypatch.setenv("PC2NUTS_TERCET_BASE_URL", "https://mirror/tercet/")
        with pytest.raises(SystemExit):
            Settings()
        monkeypatch.setenv("PC2NUTS_NUTS_VERSIONS", "2024")
        assert Settings().tercet_url("2024") == "https://mirror/tercet/"

    def test_polygon_file_is_used_only_for_its_own_version(self, monkeypatch):
        monkeypatch.setenv("PC2NUTS_NUTS_GEOJSON_PATH", "/app/data/ref-nuts-2024-01m.geojson.zip")
        s = Settings()
        assert s.geojson_path("2024") == "/app/data/ref-nuts-2024-01m.geojson.zip"
        assert s.geojson_path("2027") == ""
        assert "ref-nuts-2027-01m" in s.geojson_url("2027")
        assert "ref-nuts-2024-01m" in s.geojson_url("2024")

    def test_estimates_file_per_version(self):
        s = Settings()
        assert s.estimates_path("2024").name == "tercet_missing_codes.csv"
        assert s.estimates_path("2027").name == "tercet_missing_codes_2027.csv"

    def test_refresh_version_must_be_served(self, monkeypatch):
        monkeypatch.setenv("PC2NUTS_ESTIMATES_REFRESH_URL", "https://x/e.csv")
        assert Settings().estimates_refresh_nuts_version == "2024"
        monkeypatch.setenv("PC2NUTS_NUTS_VERSIONS", "2027")
        with pytest.raises(SystemExit):
            Settings()


def _zip(csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("data.csv", csv_text)
    return buf.getvalue()


@pytest.fixture()
def upstream(tmp_path, monkeypatch):
    """load_data() for both versions against a mock GISCO; returns {filename: body}."""
    s = data_loader.settings
    monkeypatch.setattr(data_loader, "_datasets", {})
    for name, value in {
        "data_dir": str(tmp_path),
        "nuts_versions_raw": "2027,2024",
        "tercet_base_url": "https://gisco.invalid/tercet/NUTS-2024/",
        "countries": ["BE", "IE", "MT", "ME"],
        "extra_sources": "",
        "nspl_url": "",
        "estimates_csv": str(tmp_path / "none.csv"),
    }.items():
        monkeypatch.setattr(s, name, value)
    files = {
        "pc2025_BE_NUTS-2024_v1.0.zip": _zip("NUTS3;CODE\n'BE211';'2000'\n"),
        "pc2025_IE_NUTS-2024_v1.0.zip": _zip("NUTS3;CODE\n'IE041';'A75'\n"),
        "pc2025_MT_NUTS-2024_v1.0.zip": _zip("NUTS3;CODE\n'MT001';'ATD'\n"),
        "pc2026_BE_NUTS-2027_v2.0.zip": _zip("NUTS3;CODE\n'BE261';'2000'\n"),
        "pc2026_IE_NUTS-2027_v1.0.zip": _zip("NUTS3;CODE\n'IE041';'A75 XXXX'\n"),
        "pc2026_MT_NUTS-2027_v1.0.zip": _zip("NUTS3;CODE\n'MT001';'ATD 0000'\n"),
    }

    def handler(request):
        body = files.get(str(request.url).rsplit("/", 1)[-1])
        return httpx.Response(200, content=body) if body else httpx.Response(404)

    real = httpx.Client
    monkeypatch.setattr(
        data_loader.httpx, "Client", lambda *a, **k: real(transport=httpx.MockTransport(handler))
    )
    return files


class TestLoading:
    def test_versions_load_side_by_side(self, upstream):
        data_loader.load_data()
        assert data_loader.lookup("BE", "2000")["nuts3"] == "BE261"
        assert data_loader.lookup("BE", "2000", "2024")["nuts3"] == "BE211"
        assert data_loader.get_data_stale() is False, "ME has no file and must not count as missing"

    def test_reload_from_cache_keeps_versions_apart(self, upstream):
        data_loader.load_data()
        upstream.clear()
        data_loader._datasets.clear()
        data_loader.load_data()
        assert data_loader.lookup("BE", "2000")["nuts3"] == "BE261"
        assert data_loader.lookup("BE", "2000", "2024")["nuts3"] == "BE211"

    def test_placeholder_keys_match_user_input(self, upstream):
        data_loader.load_data()
        for version in ("2024", "2027"):
            assert data_loader.lookup("IE", "A75 X285", version)["match_type"] == "exact"
            assert data_loader.lookup("MT", "ATD 1010", version)["match_type"] == "exact"

    def test_first_build_missing_a_country_is_retried(self, upstream):
        """With no earlier snapshot to carry rows from, the gap must still show."""
        del upstream["pc2026_BE_NUTS-2027_v2.0.zip"]
        data_loader.load_data()
        assert data_loader.dataset("2027").stale is True
        assert data_loader.dataset("2024").stale is False
        with sqlite3.connect(data_loader._db_path("2027")) as con:
            assert con.execute("SELECT value FROM metadata WHERE key='partial'").fetchone() == ("1",)

    def test_extra_source_reaches_only_its_version(self, upstream, monkeypatch):
        upstream["pc2025_BE_NUTS-2024_extra.zip"] = _zip("NUTS3;CODE\n'BE212';'2000'\n")
        monkeypatch.setattr(
            data_loader.settings, "extra_sources", "https://x.invalid/pc2025_BE_NUTS-2024_extra.zip"
        )
        data_loader.load_data()
        assert data_loader.lookup("BE", "2000", "2024")["nuts3"] == "BE212"
        assert data_loader.lookup("BE", "2000")["nuts3"] == "BE261"


def test_latvian_prefix_is_not_doubled():
    assert data_loader._tercet_key("LV", "LV-3124") == "LV3124"


class TestDeriveEstimates:
    def _derive(self, pc, nuts3, old, new, confidence="high"):
        row = SimpleNamespace(
            COUNTRY_CODE="XX",
            POSTAL_CODE=pc,
            ESTIMATED_NUTS3=nuts3,
            ESTIMATED_NUTS2=nuts3[:4],
            ESTIMATED_NUTS1=nuts3[:3],
            CONFIDENCE=confidence,
        )
        old = {("XX", k): v for k, v in old.items()}
        new = {("XX", k): v for k, v in new.items()}
        out, _ = derive([vars(row)], old, new, set(new.values()) | {nuts3 for nuts3 in old.values()})
        return [(r["ESTIMATED_NUTS3"], r["ESTIMATED_NUTS1"], r["CONFIDENCE"]) for r in out]

    def test_now_exact_is_dropped(self):
        assert self._derive("1005", "XX111", {"1001": "XX111"}, {"1001": "XX111", "1005": "XX111"}) == []

    def test_unchanged_region_is_kept(self):
        assert self._derive("1005", "XX111", {"1001": "XX111"}, {"1001": "XX111"}) == [
            ("XX111", "XX1", "high")
        ]

    def test_recoded_region_is_translated(self):
        assert self._derive("1005", "XX111", {"1001": "XX111"}, {"1001": "XX211"}) == [
            ("XX211", "XX2", "high")
        ]

    def test_split_region_follows_its_neighbours(self):
        old = {"1001": "XX111", "2001": "XX111"}
        new = {"1001": "XX211", "2001": "XX212"}
        assert self._derive("1005", "XX111", old, new) == [("XX211", "XX2", "medium")]

    def test_ambiguous_split_is_dropped(self):
        old = {"1001": "XX111", "1002": "XX111"}
        new = {"1001": "XX211", "1002": "XX212"}
        assert self._derive("1005", "XX111", old, new) == []


def test_bundled_2027_estimates_parse_cleanly():
    from pathlib import Path

    text = (Path(__file__).parent.parent / "tercet_missing_codes_2027.csv").read_text(encoding="utf-8")
    parsed, skipped = data_loader.parse_estimates_from_text(text)
    assert skipped == 0
    assert len(parsed) == text.count("\n") - 1
    # Regions NUTS 2027 abolished must not survive in the file.
    gone = ("BG3", "BG4", "BE21", "BE23", "NO06", "NO07", "NO08", "NO09")
    assert not [e["nuts3"] for e in parsed.values() if e["nuts3"].startswith(gone)]
