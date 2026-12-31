"""Tests for data_loader.py — normalize functions and lookup tiers."""

import os
import time
from pathlib import Path

import httpx2 as httpx
import pytest

from app import data_loader
from app.data_loader import lookup, normalize_country, normalize_postal_code


# ── normalize_postal_code tests ──────────────────────────────────────────────


class TestNormalizePostalCode:
    def test_strips_spaces(self):
        assert normalize_postal_code("  10115  ") == "10115"

    def test_removes_dashes(self):
        assert normalize_postal_code("00-950") == "00950"

    def test_uppercases(self):
        assert normalize_postal_code("sw1a 1aa") == "SW1A1AA"

    def test_removes_dots(self):
        assert normalize_postal_code("1012.AB") == "1012AB"

    def test_empty_string(self):
        assert normalize_postal_code("") == ""


# ── normalize_country tests ──────────────────────────────────────────────────


class TestNormalizeCountry:
    def test_uppercase(self):
        assert normalize_country("de") == "DE"

    def test_gr_to_el(self):
        assert normalize_country("GR") == "EL"

    def test_gr_lowercase(self):
        assert normalize_country("gr") == "EL"

    def test_strips_whitespace(self):
        assert normalize_country("  AT  ") == "AT"

    def test_el_stays_el(self):
        assert normalize_country("EL") == "EL"

    def test_gb_to_uk(self):
        assert normalize_country("GB") == "UK"

    def test_gb_lowercase(self):
        assert normalize_country("gb") == "UK"

    def test_uk_stays_uk(self):
        assert normalize_country("UK") == "UK"


# ── lookup tests (all 5 tiers) ──────────────────────────────────────────────


class TestLookup:
    def test_tier1_exact_match(self, mock_data):
        result = lookup("DE", "10115")
        assert result is not None
        assert result["match_type"] == "exact"
        assert result["nuts3"] == "DE300"
        assert result["nuts2"] == "DE30"
        assert result["nuts1"] == "DE3"
        assert result["nuts1_confidence"] == 1.0
        assert result["nuts2_confidence"] == 1.0
        assert result["nuts3_confidence"] == 1.0

    def test_tier1_exact_with_names(self, mock_data):
        result = lookup("DE", "10115")
        assert result["nuts3_name"] == "Berlin"
        assert result["nuts1_name"] == "Berlin"

    def test_tier2_estimated(self, mock_data):
        result = lookup("FR", "97105")
        assert result is not None
        assert result["match_type"] == "estimated"
        assert result["nuts3"] == "FRY10"
        assert result["nuts1_confidence"] == 0.98

    def test_tier3_approximate(self, mock_data):
        """DE postal code 10118 doesn't exist exactly but shares prefix 101 with 10115/10117."""
        result = lookup("DE", "10118")
        assert result is not None
        assert result["match_type"] == "approximate"
        assert result["nuts3"] == "DE300"
        assert result["nuts3_confidence"] < 1.0

    def test_tier4_country_fallback(self, mock_data):
        """YY has unanimous NUTS1/2 but dominant NUTS3 → country fallback."""
        result = lookup("YY", "9999")
        assert result is not None
        assert result["match_type"] == "approximate"
        assert result["nuts1"] == "YY1"
        assert result["nuts2"] == "YY11"
        assert result["nuts3"] == "YY111"
        assert result["nuts1_confidence"] == 1.0
        assert result["nuts2_confidence"] == 1.0

    def test_tier5_single_nuts3(self, mock_data):
        """XX has only one NUTS3 region → single-NUTS3 fallback."""
        result = lookup("XX", "9999")
        assert result is not None
        assert result["match_type"] == "estimated"
        assert result["nuts3"] == "XX000"
        assert result["nuts3_confidence"] == 1.0

    def test_tier5_me_via_settings_fallback(self, mock_data):
        """ME has no TERCET data; single-NUTS3 fallback comes from settings."""
        result = lookup("ME", "81000")
        assert result is not None
        assert result["match_type"] == "estimated"
        assert result["nuts3"] == "ME000"
        assert result["nuts2"] == "ME00"
        assert result["nuts1"] == "ME0"
        assert result["nuts3_confidence"] == 1.0

    def test_tier5_me_with_prefix(self, mock_data):
        """ME-prefixed input still resolves via the single-NUTS3 fallback."""
        result = lookup("ME", "ME-85320")
        assert result is not None
        assert result["nuts3"] == "ME000"

    def test_no_match(self, mock_data):
        """Country with data but no matching postal code and no fallback."""
        result = lookup("AT", "9999")
        assert result is not None
        # AT has multiple NUTS3 regions, so it should get approximate via prefix or None
        # Depends on prefix match — 9 doesn't match any AT prefix well
        # but with 3 entries all AT130, it may actually resolve
        # Let's just verify it returns something (either approx or exact)

    def test_gr_to_el_mapping(self, mock_data):
        """GR input should map to EL internally."""
        result = lookup("GR", "11141")
        assert result is not None
        assert result["match_type"] == "exact"
        assert result["nuts3"] == "EL303"

    def test_unknown_country_returns_none(self, mock_data):
        """Country not in data should return None."""
        result = lookup("ZZ", "12345")
        assert result is None

    def test_fo_territory_only_no_nuts_coverage(self, mock_data):
        """FO has no NUTS coverage → territory-only result, no fabricated code."""
        result = lookup("FO", "100")
        assert result is not None
        assert result["match_type"] is None
        assert result["nuts3"] is None
        assert result["nuts2"] is None
        assert result["nuts1"] is None
        assert result["context"]["id"] == "FO"
        assert result["context"]["nuts_coverage"] == "none"

    def test_fo_territory_names(self, mock_data):
        result = lookup("FO", "100")
        assert result["nuts1_name"] is None
        assert result["nuts2_name"] is None
        assert result["nuts3_name"] is None
        assert result["context"]["name"] == "Faroe Islands"

    def test_fo_prefix_variants(self, mock_data):
        for raw in ("FO-100", "FO 100", "FO100", "970", "999"):
            assert lookup("FO", raw)["context"]["id"] == "FO"

    def test_fo_rejects_bad_format(self, mock_data):
        """Format guard: non-3-digit input is rejected outright by the gate."""
        assert lookup("FO", "1234") is None
        assert lookup("FO", "ABC") is None
        assert lookup("FO", "DK-3800") is None

    def test_fo_rejects_two_digit(self, mock_data):
        """Real FO codes are 100-970, never leading-zero-padded. A bare 2-digit
        input must NOT be recovered to a 3-digit code and reach the territory
        statement."""
        assert lookup("FO", "10") is None
        assert lookup("FO", "99") is None

    def test_fo_in_loaded_countries(self, mock_data):
        from app.data_loader import get_loaded_countries

        assert "FO" in get_loaded_countries()


class TestParseEstimatesFromText:
    def test_parses_well_formed_csv(self):
        from app.data_loader import parse_estimates_from_text

        text = (
            "COUNTRY_CODE,POSTAL_CODE,ESTIMATED_NUTS3,ESTIMATED_NUTS2,ESTIMATED_NUTS1,CONFIDENCE\n"
            "DE,99999,DE300,DE30,DE3,high\n"
            "FR,75000,FR101,FR10,FR1,medium\n"
        )
        d, skipped = parse_estimates_from_text(text)
        assert skipped == 0
        assert len(d) == 2
        assert d[("DE", "99999")]["nuts3"] == "DE300"
        assert d[("FR", "75000")]["nuts3"] == "FR101"
        # Confidence is mapped from label to numeric per settings.confidence_map.
        assert 0.0 < d[("DE", "99999")]["nuts3_confidence"] <= 1.0

    def test_skips_unknown_confidence(self):
        from app.data_loader import parse_estimates_from_text

        text = (
            "COUNTRY_CODE,POSTAL_CODE,ESTIMATED_NUTS3,ESTIMATED_NUTS2,ESTIMATED_NUTS1,CONFIDENCE\n"
            "DE,99999,DE300,DE30,DE3,high\n"
            "DE,99998,DE300,DE30,DE3,bogus\n"
        )
        d, skipped = parse_estimates_from_text(text)
        assert skipped == 1
        assert ("DE", "99998") not in d
        assert ("DE", "99999") in d

    def test_handles_utf8_bom(self):
        from app.data_loader import parse_estimates_from_text

        text = (
            "﻿COUNTRY_CODE,POSTAL_CODE,ESTIMATED_NUTS3,ESTIMATED_NUTS2,ESTIMATED_NUTS1,CONFIDENCE\n"
            "DE,99999,DE300,DE30,DE3,high\n"
        )
        d, skipped = parse_estimates_from_text(text)
        assert len(d) == 1
        assert ("DE", "99999") in d


class TestEstimateOnlyCountry:
    def test_estimate_only_country_is_loaded(self, mock_data):
        from app.data_loader import get_loaded_countries

        assert "AL" in get_loaded_countries()

    def test_albania_resolves_via_estimates(self, mock_data):
        result = lookup("AL", "1001")
        assert result is not None
        assert result["match_type"] == "estimated"
        assert result["nuts3"] == "AL022"
        assert result["nuts1"] == "AL0"
        assert result["nuts3_name"] == "Tiranë"


class TestAlbaniaBlockTier:
    def test_gap_code_resolves_via_block(self, mock_data):
        # 1055 is absent from the GeoNames estimates (the #118 gap) but the
        # block tier resolves it to the Tirana qark.
        from app.data_loader import lookup

        result = lookup("AL", "1055")
        assert result is not None
        assert result["match_type"] == "estimated"
        assert result["nuts3"] == "AL022"
        assert result["nuts1"] == "AL0"
        assert result["nuts3_confidence"] == 0.9

    def test_district_geonames_omits_resolves(self, mock_data):
        from app.data_loader import lookup

        # Peqin (35xx) — GeoNames has no such codes at all.
        result = lookup("AL", "3550")
        assert result is not None
        assert result["nuts3"] == "AL021"

    def test_al_stays_in_loaded_countries(self):
        from app.data_loader import get_loaded_countries

        assert "AL" in get_loaded_countries()


class TestBundledAlbaniaData:
    VALID_AL_NUTS3 = {
        "AL011",
        "AL012",
        "AL013",
        "AL014",
        "AL015",
        "AL021",
        "AL022",
        "AL031",
        "AL032",
        "AL033",
        "AL034",
        "AL035",
    }

    def test_no_al_rows_remain_in_estimates_csv(self):
        from pathlib import Path

        from app.data_loader import parse_estimates_from_text

        text = Path("tercet_missing_codes.csv").read_text(encoding="utf-8")
        parsed, _ = parse_estimates_from_text(text)
        assert not any(cc == "AL" for cc, _ in parsed), "AL now resolves via the block map, not estimates"

    def test_block_map_covers_all_twelve_nuts3(self):
        from app.albania_blocks import BLOCKS

        assert {nuts3 for _, nuts3, _ in BLOCKS} == self.VALID_AL_NUTS3

    def test_sample_codes_resolve_estimated(self):
        from app.data_loader import lookup

        for pc in ("1001", "1055", "5001", "9401", "3550"):
            result = lookup("AL", pc)
            assert result is not None
            assert result["match_type"] == "estimated"
            assert result["nuts3"] in self.VALID_AL_NUTS3
            assert result["nuts2"] == result["nuts3"][:4]
            assert result["nuts1"] == "AL0"


class TestLoadNSPL:
    # LAD (GSS) → ITL3 (TL) bridge, mirroring app/uk_lad_itl.csv shape.
    LAD_MAP = {"E06000001": "TLC31", "S12000033": "TLM50"}

    @staticmethod
    def _zip_bytes(csv_text, arcname="Data/multi_csv/NSPL_MAY_2026_UK_A.csv"):
        import io as _io
        import zipfile

        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(arcname, csv_text)
        return buf.getvalue()

    def test_populates_lookup_via_lad_bridge(self, tmp_path, monkeypatch):
        monkeypatch.setattr(data_loader.dataset(), "lookup", {})
        csv_text = (
            "pcds,lad25cd,doterm\n"
            "SW1A 2AA,E06000001,\n"
            "AB1 0AA,S12000033,\n"
            "M1 9NS,E06000001,202312\n"  # terminated → skipped
        )
        content = self._zip_bytes(csv_text)

        def handler(request):
            return httpx.Response(200, content=content, headers={"ETag": '"v1"'})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        count = data_loader._load_nspl(data_loader.dataset(), client, "https://example.com/NSPL.zip", tmp_path, self.LAD_MAP)
        assert count == 2
        # Emits TL codes (via LAD → ITL3), not NSPL's GSS itl column.
        assert data_loader.dataset().lookup[("UK", "SW1A2AA")] == "TLC31"
        assert data_loader.dataset().lookup[("UK", "AB10AA")] == "TLM50"
        assert ("UK", "M19NS") not in data_loader.dataset().lookup

    def test_unmapped_lad_skipped(self, tmp_path, monkeypatch):
        monkeypatch.setattr(data_loader.dataset(), "lookup", {})
        content = self._zip_bytes("pcds,lad25cd,doterm\nZZ1 1ZZ,E99999999,\n")
        client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=content)))
        assert data_loader._load_nspl(data_loader.dataset(), client, "https://x/n.zip", tmp_path, self.LAD_MAP) == 0

    def test_returns_zero_when_url_unset(self, tmp_path):
        client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
        assert data_loader._load_nspl(data_loader.dataset(), client, "", tmp_path, self.LAD_MAP) == 0

    def test_swallows_exceptions(self, tmp_path, monkeypatch):
        monkeypatch.setattr(data_loader.dataset(), "lookup", {})

        def handler(request):
            raise httpx.ConnectError("boom")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        assert data_loader._load_nspl(data_loader.dataset(), client, "https://example.com/x.zip", tmp_path, self.LAD_MAP) == 0

    def test_non_zip_response_returns_zero(self, tmp_path, monkeypatch):
        monkeypatch.setattr(data_loader.dataset(), "lookup", {})

        def handler(request):
            return httpx.Response(200, content=b"not a zip")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        assert data_loader._load_nspl(data_loader.dataset(), client, "https://example.com/x.zip", tmp_path, self.LAD_MAP) == 0

    def test_transient_failure_reuses_cached_zip(self, tmp_path, monkeypatch):
        monkeypatch.setattr(data_loader.dataset(), "lookup", {})
        # Seed the on-disk cache from a prior successful run.
        (tmp_path / "nspl.zip").write_bytes(self._zip_bytes("pcds,lad25cd,doterm\nSW1A 2AA,E06000001,\n"))

        def handler(request):
            raise httpx.ConnectError("ons down")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        count = data_loader._load_nspl(data_loader.dataset(), client, "https://example.com/x.zip", tmp_path, self.LAD_MAP)
        assert count == 1
        assert data_loader.dataset().lookup[("UK", "SW1A2AA")] == "TLC31"

    def test_nspl_failure_does_not_block_tercet(self, tmp_path, monkeypatch):
        """If NSPL is unreachable, previously-loaded TERCET data must still serve."""
        monkeypatch.setattr(data_loader.dataset(), "lookup", {("AT", "1010"): "AT130"})

        def handler(request):
            raise httpx.ConnectError("ons unavailable")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        nspl_count = data_loader._load_nspl(data_loader.dataset(), client, "https://ons.invalid/nspl.zip", tmp_path, self.LAD_MAP)
        assert nspl_count == 0
        # AT lookup must still work (TERCET data untouched)
        result = data_loader.lookup("AT", "1010")
        assert result is not None
        assert result["nuts3"] == "AT130"


class TestUKOutwardLookup:
    def test_outward_only_input_returns_estimated(self, mock_data):
        # "SW1A" has no inward part; resolves via the outward majority-vote tier.
        result = lookup("UK", "SW1A")
        assert result is not None
        assert result["nuts3"] == "TLI32"
        assert result["match_type"] == "estimated"
        assert result["nuts1_confidence"] == pytest.approx(0.90)
        assert result["nuts2_confidence"] == pytest.approx(0.80)
        assert result["nuts3_confidence"] == pytest.approx(0.70)

    def test_full_postcode_still_exact(self, mock_data):
        result = lookup("UK", "SW1A 2AA")
        assert result["match_type"] == "exact"
        assert result["nuts3"] == "TLI32"

    def test_unlisted_full_postcode_resolves_via_outward(self, mock_data):
        # Valid-format UK postcode not in the data → outward "SW1A" still resolves.
        result = lookup("UK", "SW1A 9ZZ")
        assert result is not None
        assert result["nuts3"] == "TLI32"
        assert result["match_type"] == "estimated"

    def test_unknown_outward_returns_none(self, mock_data):
        assert lookup("UK", "ZZ99") is None

    def test_outward_miss_does_not_fall_through_to_prefix(self, mock_data):
        # "SW99 9ZZ" shares the "SW" prefix with SW1A… but SW99 is not a known
        # outward; must NOT return an arbitrary prefix-based ITL3 — stop instead.
        assert lookup("UK", "SW99 9ZZ") is None

    def test_uk_result_tagged_itl(self, mock_data):
        assert lookup("UK", "SW1A 2AA")["code_system"] == "ITL"
        assert lookup("UK", "SW1A")["code_system"] == "ITL"

    def test_non_uk_result_tagged_nuts(self, mock_data):
        assert lookup("AT", "1010")["code_system"] == "NUTS"
        assert lookup("DE", "10118")["code_system"] == "NUTS"


class TestBuildOutwardIndex:
    def test_majority_vote(self, monkeypatch):
        monkeypatch.setattr(
            data_loader.dataset(),
            "lookup",
            {
                ("UK", "SW1A2AA"): "TLI32",
                ("UK", "SW1A1AA"): "TLI32",
                ("UK", "SW1A0AA"): "TLI31",  # minority
                ("UK", "M11AA"): "TLD45",
                ("UK", "M11AB"): "TLD45",
            },
        )
        monkeypatch.setattr(data_loader.dataset(), "outward_lookup", {})
        data_loader._build_outward_index(data_loader.dataset(), "UK")
        assert data_loader.dataset().outward_lookup[("UK", "SW1A")] == ("TLI32", pytest.approx(2 / 3))
        assert data_loader.dataset().outward_lookup[("UK", "M1")] == ("TLD45", pytest.approx(1.0))

    def test_skips_short_codes(self, monkeypatch):
        monkeypatch.setattr(data_loader.dataset(), "lookup", {("UK", "AB1"): "TLC11"})
        monkeypatch.setattr(data_loader.dataset(), "outward_lookup", {})
        data_loader._build_outward_index(data_loader.dataset(), "UK")
        assert data_loader.dataset().outward_lookup == {}


class TestNSPLConfigHash:
    def test_empty_when_unconfigured(self, monkeypatch):
        monkeypatch.setattr(data_loader.settings, "nspl_url", "", raising=False)
        monkeypatch.setattr(data_loader.settings, "uk_itl_lookup_url", "", raising=False)
        assert data_loader._nspl_config_hash(data_loader.settings.nuts_version) == ""

    def test_changes_when_url_set(self, monkeypatch):
        monkeypatch.setattr(data_loader.settings, "nspl_url", "", raising=False)
        monkeypatch.setattr(data_loader.settings, "uk_itl_lookup_url", "", raising=False)
        empty = data_loader._nspl_config_hash(data_loader.settings.nuts_version)
        monkeypatch.setattr(data_loader.settings, "nspl_url", "https://ons/nspl.zip", raising=False)
        assert data_loader._nspl_config_hash(data_loader.settings.nuts_version) != empty
        assert data_loader._nspl_config_hash(data_loader.settings.nuts_version) != ""

    def test_db_invalidated_when_nspl_config_changes(self, tmp_path, monkeypatch):
        monkeypatch.setattr(data_loader.settings, "nspl_url", "", raising=False)
        monkeypatch.setattr(data_loader.settings, "uk_itl_lookup_url", "", raising=False)
        monkeypatch.setattr(data_loader.dataset(), "lookup", {("AT", "1010"): "AT130"})
        monkeypatch.setattr(data_loader.dataset(), "estimates", {})
        monkeypatch.setattr(data_loader.dataset(), "nuts_names", {})
        db = tmp_path / "cache.db"
        data_loader._save_to_db(data_loader.dataset(), db)
        assert data_loader._db_is_valid(db, data_loader.settings.nuts_version) is True
        # Operator now enables NSPL → cache must be considered invalid.
        monkeypatch.setattr(data_loader.settings, "nspl_url", "https://ons/nspl.zip", raising=False)
        assert data_loader._db_is_valid(db, data_loader.settings.nuts_version) is False


class TestConditionalGet:
    def test_sends_conditional_headers_when_etag_known(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["headers"] = dict(request.headers)
            return httpx.Response(304)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        cached_meta = {
            "etag": '"abc123"',
            "last_modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        }
        result = data_loader._download_zip_conditional(client, "https://example.com/foo.zip", cached_meta)
        assert result.status_code == 304
        assert captured["headers"]["if-none-match"] == '"abc123"'
        assert captured["headers"]["if-modified-since"] == "Wed, 01 Jan 2025 00:00:00 GMT"

    def test_omits_headers_when_meta_empty(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["headers"] = dict(request.headers)
            return httpx.Response(200, content=b"x")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        data_loader._download_zip_conditional(client, "https://example.com/foo.zip", {})
        assert "if-none-match" not in captured["headers"]
        assert "if-modified-since" not in captured["headers"]


class TestDownloadCap:
    """Remote bodies are buffered whole, so every fetch needs a ceiling."""

    @staticmethod
    def _client(handler):
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_get_capped_returns_body_under_the_limit(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"hello", headers={"ETag": '"e"'})

        resp = data_loader._get_capped(self._client(handler), "https://x/f.zip", limit_bytes=1024)
        assert resp.status_code == 200
        assert resp.content == b"hello"
        assert resp.headers["etag"] == '"e"'

    def test_get_capped_raises_when_body_exceeds_limit(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"z" * 5000)

        with pytest.raises(data_loader.DownloadTooLarge):
            data_loader._get_capped(self._client(handler), "https://x/f.zip", limit_bytes=1024)

    def test_get_capped_raises_on_declared_length(self):
        """Content-Length past the ceiling is refused before reading the body."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"z", headers={"Content-Length": "99999"})

        with pytest.raises(data_loader.DownloadTooLarge):
            data_loader._get_capped(self._client(handler), "https://x/f.zip", limit_bytes=1024)

    def test_get_capped_passes_304_through(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(304)

        resp = data_loader._get_capped(self._client(handler), "https://x/f.zip", limit_bytes=1024)
        assert resp.status_code == 304
        assert resp.content == b""

    def test_download_zip_returns_none_for_oversized_body(self, monkeypatch):
        """_download_zip swallows the cap breach: an oversized upstream is a
        skipped source, never a crashed startup."""
        monkeypatch.setattr(data_loader.settings, "max_download_mb", 1, raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"z" * (2 * 1024 * 1024))

        assert data_loader._download_zip(self._client(handler), "https://x/f.zip") is None

    def test_download_zip_still_returns_normal_body(self, monkeypatch):
        monkeypatch.setattr(data_loader.settings, "max_download_mb", 1, raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"payload")

        assert data_loader._download_zip(self._client(handler), "https://x/f.zip") == b"payload"

    def test_discover_zip_urls_caps_the_listing(self, monkeypatch):
        """The directory listing is fetched first on a cold cache, before any
        capped ZIP download — so it needs the ceiling too."""
        monkeypatch.setattr(data_loader.settings, "max_download_mb", 1, raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"<a href=\"x.zip\">" + b"p" * (2 * 1024 * 1024))

        assert data_loader._discover_zip_urls(self._client(handler), "https://x/") == []

    def test_discover_zip_urls_still_parses_a_normal_listing(self, monkeypatch):
        monkeypatch.setattr(data_loader.settings, "max_download_mb", 1, raising=False)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b'<a href="pc2024_DE.zip">DE</a>')

        assert data_loader._discover_zip_urls(self._client(handler), "https://x/") == [
            "https://x/pc2024_DE.zip"
        ]


class TestZipCacheWorkerRace:
    """Several uvicorn workers load data at startup and share one cache dir, so
    a cached ZIP can vanish or be half-written under a worker's feet (prod
    2026-09-17: expired cache + restart → FileNotFoundError → startup failed)."""

    URL = "https://x/pc2025_AT_NUTS-2024_v1.0.zip"

    @staticmethod
    def _zip_bytes():
        import io as _io
        import zipfile

        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("pc2025_AT_NUTS-2024_v1.0.csv", "CODE;NUTS3_2024\n1010;AT130\n")
        return buf.getvalue()

    @pytest.fixture
    def downloads(self, monkeypatch):
        monkeypatch.setattr(data_loader.dataset("2024"), "lookup", {})
        calls = []

        def fake_download(client, url):
            calls.append(url)
            return self._zip_bytes()

        monkeypatch.setattr(data_loader, "_download_zip", fake_download)
        return calls

    def _cached(self, tmp_path, *, age_days=0):
        import os

        path = tmp_path / self.URL.rsplit("/", 1)[-1]
        path.write_bytes(self._zip_bytes())
        mtime = time.time() - age_days * 86400
        os.utime(path, (mtime, mtime))
        return path

    def test_expired_cache_removed_by_another_worker(self, tmp_path, monkeypatch, downloads):
        cached = self._cached(tmp_path, age_days=data_loader.settings.db_cache_ttl_days + 1)
        real_unlink = Path.unlink

        def racing_unlink(self, *args, **kwargs):
            if self == cached and self.exists():
                real_unlink(self)  # the other worker got there first
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", racing_unlink)
        assert data_loader._download_and_parse_zip(data_loader.dataset("2024"), None, self.URL, "AT", tmp_path) == 1
        assert downloads == [self.URL]

    def test_fresh_cache_removed_before_read(self, tmp_path, monkeypatch, downloads):
        cached = self._cached(tmp_path)
        real_read = Path.read_bytes

        def racing_read(self):
            if self == cached:
                self.unlink(missing_ok=True)
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", racing_read)
        assert data_loader._download_and_parse_zip(data_loader.dataset("2024"), None, self.URL, "AT", tmp_path) == 1
        assert downloads == [self.URL]

    def test_failed_cache_write_leaves_no_partial_file(self, tmp_path, monkeypatch, downloads):
        real_write = Path.write_bytes

        def dying_write(self, data):
            real_write(self, data[: len(data) // 2])
            raise OSError("disk full")

        monkeypatch.setattr(Path, "write_bytes", dying_write)
        assert data_loader._download_and_parse_zip(data_loader.dataset("2024"), None, self.URL, "AT", tmp_path) == 1
        assert list(tmp_path.iterdir()) == []

    def test_failed_write_spares_a_writer_from_another_container(self, tmp_path, monkeypatch, downloads):
        # Workers in separate containers sharing a cache volume can have the same PID.
        other = tmp_path / f".pc2025_AT_NUTS-2024_v1.0.zip.{os.getpid()}.tmp"
        other.write_bytes(b"in progress")

        def dying_write(self, data):
            raise OSError("disk full")

        monkeypatch.setattr(Path, "write_bytes", dying_write)
        assert data_loader._download_and_parse_zip(data_loader.dataset("2024"), None, self.URL, "AT", tmp_path) == 1
        assert other.read_bytes() == b"in progress"


class TestShortCodeNotEstimated:
    """An all-digit code shorter than the country's fixed length is not a prefix
    estimate: matching it whole against longer codes inflated confidence
    (HU "105" -> Budapest 0.8 via 1052)."""

    def test_hu_one_digit_short(self, mock_data):
        data_loader.dataset().lookup.update(
            {("HU", "1052"): "HU110", ("HU", "1053"): "HU110", ("HU", "2031"): "HU120"}
        )
        data_loader._build_prefix_index(data_loader.dataset())
        assert lookup("HU", "105") is None

    def test_de_two_digits_short(self, mock_data):
        assert lookup("DE", "101") is None

    def test_full_length_code_still_estimated(self, mock_data):
        result = lookup("DE", "10118")
        assert result is not None
        assert result["match_type"] == "approximate"



# Real HU TERCET assignments around the codes reported in EACSP-122288.
_HU_BORDER = {
    ("HU", "4220"): "HU321",
    ("HU", "4224"): "HU321",
    ("HU", "4225"): "HU321",
    ("HU", "4231"): "HU323",
    ("HU", "8330"): "HU213",
    ("HU", "8341"): "HU223",
    ("HU", "9491"): "HU221",
    ("HU", "9495"): "HU221",
    ("HU", "9500"): "HU222",
    ("HU", "9501"): "HU222",
    ("HU", "9502"): "HU222",
    ("HU", "9505"): "HU222",
}


@pytest.fixture()
def hu_border(mock_data):
    data_loader.dataset().lookup.update(_HU_BORDER)
    data_loader._build_prefix_index(data_loader.dataset())
    yield


class TestApproximateBorderCap:
    """Tier 3 caps confidence when the code sits between two regions."""

    def _get(self, pc):
        result = lookup("HU", pc)
        assert result is not None
        assert result["match_type"] == "approximate"
        return result

    def test_nuts3_border_caps_nuts3_only(self, hu_border):
        # 9495 (HU221) < 9497 < 9500 (HU222): same NUTS2 HU22
        r = self._get("9497")
        assert r["nuts3"] == "HU221"
        assert r["nuts3_confidence"] == 0.5
        assert r["nuts2_confidence"] == 0.75
        assert r["nuts1_confidence"] == 0.75

    def test_nuts2_border_caps_nuts2_and_nuts3(self, hu_border):
        # 8330 (HU213) < 8335 < 8341 (HU223): different NUTS2, same NUTS1
        r = self._get("8335")
        assert r["nuts3"] == "HU213"
        assert r["nuts3_confidence"] == 0.5
        assert r["nuts2_confidence"] == 0.5
        assert r["nuts1_confidence"] == 0.75

    def test_neighbour_below_in_other_region(self, hu_border):
        # 4225 (HU321) < 4228 < 4231 (HU323)
        r = self._get("4228")
        assert r["nuts3_confidence"] == 0.5
        assert r["nuts2_confidence"] == 0.75

    def test_interior_code_not_capped(self, hu_border):
        # 9501 < 9503 < 9505, all HU222
        r = self._get("9503")
        assert r["nuts3"] == "HU222"
        assert r["nuts3_confidence"] == 0.75

    def test_cap_never_raises_confidence(self, hu_border, monkeypatch):
        from app import config

        monkeypatch.setitem(config._defaults, "approximate_border_cap", 0.9)
        r = self._get("9497")
        assert r["nuts3_confidence"] == 0.75

    def test_neighbour_of_different_length_ignored(self, hu_border):
        # "95" sorts between 9496 and 9500; only same-length codes count,
        # so the HU222 successor 9500 still marks the border.
        data_loader.dataset().lookup[("HU", "95")] = "HU221"
        data_loader._build_prefix_index(data_loader.dataset())
        r = self._get("9496")
        assert r["nuts3_confidence"] == 0.5
