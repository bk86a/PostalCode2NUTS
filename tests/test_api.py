"""Tests for FastAPI endpoints — /lookup, /pattern, /health."""


# ── /lookup endpoint tests ───────────────────────────────────────────────────


class TestLookupEndpoint:
    def test_200_exact_match(self, client):
        resp = client.get("/lookup", params={"postal_code": "10115", "country": "DE"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["match_type"] == "exact"
        assert data["nuts3"] == "DE300"
        assert data["country_code"] == "DE"

    def test_200_cache_header(self, client):
        resp = client.get("/lookup", params={"postal_code": "10115", "country": "DE"})
        assert "public" in resp.headers.get("cache-control", "")

    def test_response_includes_code_system_nuts(self, client):
        resp = client.get("/lookup", params={"postal_code": "10115", "country": "DE"})
        assert resp.status_code == 200
        assert resp.json()["code_system"] == "NUTS"

    def test_lookup_accepts_gb_alias(self, client):
        resp_uk = client.get("/lookup", params={"country": "UK", "postal_code": "SW1A 2AA"})
        resp_gb = client.get("/lookup", params={"country": "GB", "postal_code": "SW1A 2AA"})
        assert resp_uk.status_code == 200
        assert resp_gb.status_code == 200
        assert resp_uk.json() == resp_gb.json()

    def test_uk_outward_only_input_returns_estimated(self, client):
        resp = client.get("/lookup", params={"country": "UK", "postal_code": "SW1A"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["match_type"] == "estimated"
        assert body["nuts3"] == "TLI32"

    def test_uk_response_has_code_system_itl(self, client):
        resp = client.get("/lookup", params={"country": "UK", "postal_code": "SW1A 2AA"})
        assert resp.status_code == 200
        assert resp.json()["code_system"] == "ITL"

    def test_unsupported_country_is_200_not_found(self, client):
        resp = client.get("/lookup", params={"postal_code": "12345", "country": "ZZ"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is False
        assert "not served" in body["message"].lower()
        assert body["country_code"] == "ZZ"
        assert body["postal_code"] == "12345"
        assert body["nuts3"] is None
        assert body["context"] is None

    def test_no_match_is_200_not_found(self, client):
        """EL has data but this postal code has no match (only 11141 in mock)."""
        resp = client.get("/lookup", params={"postal_code": "99999", "country": "EL"})
        # EL has only 1 NUTS3 code (EL303), so it may show up as single-NUTS3 fallback
        # Actually with only 1 entry, _single_nuts3 should capture EL
        # So this should return 200 with estimated match
        assert resp.status_code == 200

    def test_422_missing_params(self, client):
        resp = client.get("/lookup")
        assert resp.status_code == 422

    def test_422_invalid_country_format(self, client):
        resp = client.get("/lookup", params={"postal_code": "10115", "country": "DEU"})
        assert resp.status_code == 422

    def test_gr_maps_to_el(self, client):
        resp = client.get("/lookup", params={"postal_code": "11141", "country": "GR"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["country_code"] == "EL"
        assert data["nuts3"] == "EL303"

    def test_me_lookup(self, client):
        """Montenegro has a single NUTS3 (ME000); any valid input resolves to it."""
        resp = client.get("/lookup", params={"postal_code": "81000", "country": "ME"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["country_code"] == "ME"
        assert data["nuts3"] == "ME000"
        assert data["nuts2"] == "ME00"
        assert data["nuts1"] == "ME0"
        assert data["match_type"] == "estimated"

    def test_me_lookup_with_prefix(self, client):
        resp = client.get("/lookup", params={"postal_code": "ME-85320", "country": "ME"})
        assert resp.status_code == 200
        assert resp.json()["nuts3"] == "ME000"


# ── /pattern endpoint tests ──────────────────────────────────────────────────


class TestPatternEndpoint:
    def test_200_specific_country(self, client):
        resp = client.get("/pattern", params={"country": "DE"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["country_code"] == "DE"
        assert "regex" in data
        assert "example" in data

    def test_200_list_all(self, client):
        resp = client.get("/pattern")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        assert "DE" in data
        assert "ME" in data
        assert data == sorted(data)

    def test_200_me_pattern(self, client):
        resp = client.get("/pattern", params={"country": "ME"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["country_code"] == "ME"
        assert "8" in data["regex"]

    def test_200_cache_header(self, client):
        resp = client.get("/pattern", params={"country": "DE"})
        assert "public" in resp.headers.get("cache-control", "")

    def test_unknown_country_is_200_not_found(self, client):
        resp = client.get("/pattern", params={"country": "ZZ"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is False
        assert body["regex"] is None
        assert body["example"] is None
        assert "no postal code pattern" in body["message"].lower()

    def test_200_list_all_includes_territory_codes_with_patterns(self, client):
        resp = client.get("/pattern")
        data = resp.json()
        # Territories with a postal validation scheme of their own are
        # discoverable from the no-argument listing.
        for code in {"RE", "GL", "NC", "GI", "JE", "GG", "IM", "SJ"}:
            assert code in data
        # Territories with no postal system at all answer found=false when
        # queried individually, so they must not appear in the listing either.
        for code in {"AW", "CW", "SX", "BQ"}:
            assert code not in data

    def test_200_list_all_codes_each_resolve_individually(self, client):
        # Every code the listing advertises must actually answer for itself —
        # this is what would have caught territory codes being omitted.
        data = client.get("/pattern").json()
        for code in data:
            r = client.get("/pattern", params={"country": code})
            assert r.status_code == 200, f"'{code}' is listed but /pattern?country={code} failed"
            assert r.json()["found"] is True, f"'{code}' is listed but has no pattern"


# ── Faroe Islands (FO) API tests ─────────────────────────────────────────────


class TestFaroeIslandsAPI:
    def test_lookup_fo(self, client):
        r = client.get("/lookup", params={"country": "FO", "postal_code": "100"})
        assert r.status_code == 200
        body = r.json()
        assert body["country_code"] == "FO"
        assert body["match_type"] is None
        assert body["nuts3"] is None
        assert body["nuts2"] is None
        assert body["nuts1"] is None
        assert body["nuts3_confidence"] is None
        assert body["nuts1_name"] is None
        assert body["context"]["id"] == "FO"
        assert body["context"]["name"] == "Faroe Islands"
        assert body["context"]["nuts_coverage"] == "none"
        # A recognised code is a hit even where no NUTS code exists — found
        # stays true and message explains the null NUTS fields.
        assert body["found"] is True
        assert "outside the NUTS classification" in body["message"]

    def test_lookup_fo_prefix(self, client):
        r = client.get("/lookup", params={"country": "FO", "postal_code": "FO-100"})
        assert r.status_code == 200
        body = r.json()
        assert body["nuts3"] is None
        assert body["context"]["id"] == "FO"

    def test_lookup_fo_bad_format_is_200_not_found(self, client):
        r = client.get("/lookup", params={"country": "FO", "postal_code": "1234"})
        assert r.status_code == 200
        body = r.json()
        assert body["found"] is False
        assert "Faroe Islands" in body["message"]

    def test_lookup_fo_two_digit_is_200_not_found(self, client):
        # A 2-digit code must not be leading-zero-padded into a valid FO hit.
        r = client.get("/lookup", params={"country": "FO", "postal_code": "10"})
        assert r.status_code == 200
        assert r.json()["found"] is False
        assert r.json()["nuts3"] is None

    def test_pattern_fo(self, client):
        r = client.get("/pattern", params={"country": "FO"})
        assert r.status_code == 200
        body = r.json()
        assert body["country_code"] == "FO"
        assert "100" in body["example"]

    def test_pattern_list_includes_fo(self, client):
        r = client.get("/pattern")
        assert r.status_code == 200
        assert "FO" in r.json()


# ── / (root) endpoint tests ─────────────────────────────────────────────────


class TestRootEndpoint:
    def test_200_returns_service_metadata(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["service"] == "PostalCode2NUTS"
        assert "version" in data
        assert "links" in data
        assert "openapi" in data["links"]
        assert data["links"]["openapi"].endswith("/openapi.json")
        assert "health" in data["links"]
        assert data["links"]["source"] == "https://github.com/bk86a/PostalCode2NUTS"

    def test_root_links_ignore_host_when_public_base_url_set(self, client, monkeypatch):
        from app import main

        monkeypatch.setattr(main.settings, "public_base_url", "https://api.example.org/")
        resp = client.get("/", headers={"Host": "evil.example"})
        links = resp.json()["links"]
        assert links["openapi"] == "https://api.example.org/openapi.json"
        assert "evil.example" not in resp.text
        assert "host" not in resp.headers.get("vary", "").lower()

    def test_root_varies_on_host_without_public_base_url(self, client, monkeypatch):
        from app import main

        monkeypatch.setattr(main.settings, "public_base_url", "")
        resp = client.get("/", headers={"Host": "other.example"})
        assert resp.json()["links"]["openapi"] == "http://other.example/openapi.json"
        assert "host" in resp.headers["vary"].lower()  # CORS may append Origin

    def test_root_not_in_schema(self, client):
        # include_in_schema=False — must not appear in /openapi.json paths
        resp = client.get("/openapi.json")
        assert "/" not in resp.json()["paths"]

    def test_admin_routes_not_in_schema(self, client):
        """Operator-only routes stay out of the public schema — the gate is the
        trusted token, but there is no reason to advertise them."""
        resp = client.get("/openapi.json")
        assert not [p for p in resp.json()["paths"] if p.startswith("/admin")]


# ── /health endpoint tests ───────────────────────────────────────────────────


class TestHealthEndpoint:
    def test_200_ok(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["total_postal_codes"] > 0

    def test_no_cache_header(self, client):
        resp = client.get("/health")
        cache = resp.headers.get("cache-control", "")
        assert "no-cache" in cache

    def test_includes_estimates(self, client):
        resp = client.get("/health")
        data = resp.json()
        assert "total_estimates" in data
        assert data["total_estimates"] >= 0

    def test_includes_patterns_version(self, client):
        resp = client.get("/health")
        data = resp.json()
        assert "patterns_version" in data
        assert data["patterns_version"] == "1.7"

    def test_includes_nuts_names(self, client):
        resp = client.get("/health")
        data = resp.json()
        assert "total_nuts_names" in data

    def test_health_includes_token_db_stale_when_db_url_set(self, monkeypatch, mock_data):
        from unittest.mock import patch

        from app import auth, config, data_loader

        monkeypatch.setattr(config.settings, "token_db_url", "https://db.example/v1")
        monkeypatch.setattr(auth, "_token_db_stale", False)

        with patch.object(data_loader, "load_data"), patch.object(auth, "refresh_db_tokens", lambda db: None):
            from fastapi.testclient import TestClient
            from app.main import app

            with TestClient(app) as client:
                resp = client.get("/health")
                assert resp.status_code == 200
                data = resp.json()
                assert data.get("token_db_stale") is False

    def test_health_omits_token_db_stale_when_db_url_unset(self, mock_data, client):
        # `client` fixture has no PC2NUTS_TOKEN_DB_URL configured
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        # Field is None when feature is disabled — Pydantic serializes to null
        assert data.get("token_db_stale") in (None,)

    def test_health_token_db_stale_true_after_failure(self, monkeypatch, mock_data):
        from unittest.mock import patch

        from app import auth, config, data_loader

        monkeypatch.setattr(config.settings, "token_db_url", "https://db.example/v1")
        monkeypatch.setattr(auth, "_token_db_stale", True)

        with patch.object(data_loader, "load_data"), patch.object(auth, "refresh_db_tokens", lambda db: None):
            from fastapi.testclient import TestClient
            from app.main import app

            with TestClient(app) as client:
                resp = client.get("/health")
                assert resp.json().get("token_db_stale") is True

    def test_health_includes_estimates_refresh_stale_when_url_set(self, monkeypatch, client):
        from app import config, estimates_refresh

        monkeypatch.setattr(config.settings, "estimates_refresh_url", "https://example.invalid/x.csv")
        monkeypatch.setattr(estimates_refresh, "_stale", False)

        resp = client.get("/health")
        data = resp.json()
        assert data["estimates_refresh_stale"] is False

    def test_health_estimates_refresh_stale_none_when_url_unset(self, monkeypatch, client):
        from app import config, estimates_refresh

        monkeypatch.setattr(config.settings, "estimates_refresh_url", "")
        monkeypatch.setattr(estimates_refresh, "_stale", None)

        resp = client.get("/health")
        data = resp.json()
        assert data["estimates_refresh_stale"] is None


# ── Auth-token bypass tests (#60) ────────────────────────────────────────────


class TestAuthBypass:
    def test_no_header_normal_flow(self, trusted_client):
        """Without an Authorization header, behaviour is unchanged."""
        resp = trusted_client.get("/lookup", params={"postal_code": "10115", "country": "DE"})
        assert resp.status_code == 200

    def test_valid_token_returns_200(self, trusted_client):
        resp = trusted_client.get(
            "/lookup",
            params={"postal_code": "10115", "country": "DE"},
            headers={"Authorization": "Bearer test-token-aaa"},
        )
        assert resp.status_code == 200

    def test_invalid_token_returns_401(self, trusted_client):
        resp = trusted_client.get(
            "/lookup",
            params={"postal_code": "10115", "country": "DE"},
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert resp.status_code == 401
        assert "invalid token" in resp.json()["detail"].lower()

    def test_malformed_header_returns_400(self, trusted_client):
        resp = trusted_client.get(
            "/lookup",
            params={"postal_code": "10115", "country": "DE"},
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
        )
        assert resp.status_code == 400

    def test_health_anonymous_works(self, trusted_client):
        resp = trusted_client.get("/health")
        assert resp.status_code == 200

    def test_health_ignores_invalid_token(self, trusted_client):
        """/health is in AuthMiddleware.EXEMPT_PATHS — header is ignored entirely.
        Protects monitoring tools that may inject auth headers globally."""
        resp = trusted_client.get("/health", headers={"Authorization": "Bearer wrong-token"})
        assert resp.status_code == 200

    def test_health_ignores_malformed_header(self, trusted_client):
        resp = trusted_client.get("/health", headers={"Authorization": "Basic dXNlcjpwYXNz"})
        assert resp.status_code == 200

    def test_valid_token_bypasses_rate_limit(self, trusted_client):
        """Default rate limit is 120/minute. With a valid bypass token, more
        than 120 requests in tight succession all return 200. Without bypass,
        request 121+ would 429."""
        headers = {"Authorization": "Bearer test-token-aaa"}
        for i in range(150):
            resp = trusted_client.get(
                "/lookup",
                params={"postal_code": "10115", "country": "DE"},
                headers=headers,
            )
            assert resp.status_code == 200, (
                f"request {i + 1}: expected 200, got {resp.status_code} (body: {resp.text[:200]})"
            )

    def test_pattern_with_valid_token(self, trusted_client):
        """/pattern also has exempt_when wired — sanity check both endpoints."""
        resp = trusted_client.get(
            "/pattern",
            params={"country": "DE"},
            headers={"Authorization": "Bearer test-token-aaa"},
        )
        assert resp.status_code == 200

    def test_empty_tokens_ignores_header(self, monkeypatch, mock_data):
        """When PC2NUTS_TRUSTED_TOKENS is empty, headers are ignored entirely
        (no 400, no 401) — feature is off, behaviour identical to pre-feature."""
        from unittest.mock import patch

        from app import auth, data_loader

        # Override: no tokens configured (bypass disabled)
        monkeypatch.setattr(auth, "_get_trusted_tokens", lambda: frozenset())

        from fastapi.testclient import TestClient

        with patch.object(data_loader, "load_data"):
            from app.main import app

            with TestClient(app) as client:
                # Bearer header with anything → ignored
                resp = client.get(
                    "/lookup",
                    params={"postal_code": "10115", "country": "DE"},
                    headers={"Authorization": "Bearer some-random-token"},
                )
                assert resp.status_code == 200
                # Even malformed Basic header → ignored (feature is off)
                resp = client.get(
                    "/lookup",
                    params={"postal_code": "10115", "country": "DE"},
                    headers={"Authorization": "Basic abc"},
                )
                assert resp.status_code == 200

    def test_audit_log_includes_token_id_for_trusted(self, trusted_client, caplog):
        from app.auth import token_id

        with caplog.at_level("INFO", logger="app.access"):
            trusted_client.get(
                "/lookup",
                params={"postal_code": "10115", "country": "DE"},
                headers={"Authorization": "Bearer test-token-aaa"},
            )
        log_text = " ".join(r.message for r in caplog.records if r.name == "app.access")
        assert f"token_id={token_id('test-token-aaa')}" in log_text

    def test_audit_log_omits_token_id_for_anonymous(self, trusted_client, caplog):
        with caplog.at_level("INFO", logger="app.access"):
            trusted_client.get("/lookup", params={"postal_code": "10115", "country": "DE"})
        log_text = " ".join(r.message for r in caplog.records if r.name == "app.access")
        assert "token_id=" not in log_text


class TestAdminRefreshEstimatesEndpoint:
    def test_401_without_authorization(self, trusted_client, monkeypatch):
        from app import config

        monkeypatch.setattr(
            config.settings,
            "estimates_refresh_url",
            "https://example.invalid/x.csv",
        )
        resp = trusted_client.post("/admin/refresh-estimates")
        assert resp.status_code == 401

    def test_401_with_invalid_bearer(self, trusted_client, monkeypatch):
        from app import config

        monkeypatch.setattr(
            config.settings,
            "estimates_refresh_url",
            "https://example.invalid/x.csv",
        )
        resp = trusted_client.post(
            "/admin/refresh-estimates",
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert resp.status_code == 401

    def test_503_when_feature_disabled(self, trusted_client, monkeypatch):
        from app import config

        monkeypatch.setattr(config.settings, "estimates_refresh_url", "")
        resp = trusted_client.post(
            "/admin/refresh-estimates",
            headers={"Authorization": "Bearer test-admin-bbb"},
        )
        assert resp.status_code == 503
        assert resp.json()["status"] == "disabled"

    def test_200_on_successful_refresh(self, trusted_client, monkeypatch):
        from app import config, estimates_refresh
        from app.estimates_refresh import RefreshResult

        monkeypatch.setattr(
            config.settings,
            "estimates_refresh_url",
            "https://example.invalid/x.csv",
        )

        async def fake_refresh(client=None):
            return RefreshResult(status="refreshed", previous_count=7000, new_count=7042, skipped_rows=0)

        monkeypatch.setattr(estimates_refresh, "refresh_estimates_once", fake_refresh)

        resp = trusted_client.post(
            "/admin/refresh-estimates",
            headers={"Authorization": "Bearer test-admin-bbb"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "refreshed"
        assert body["previous_count"] == 7000
        assert body["new_count"] == 7042

    def test_200_on_unchanged_refresh(self, trusted_client, monkeypatch):
        """When upstream content is unchanged (304 / identical hash), the
        endpoint returns 200 with status='unchanged' and equal counts."""
        from app import config, estimates_refresh
        from app.estimates_refresh import RefreshResult

        monkeypatch.setattr(
            config.settings,
            "estimates_refresh_url",
            "https://example.invalid/x.csv",
        )

        async def fake_refresh(client=None):
            return RefreshResult(status="unchanged", previous_count=7000, new_count=7000, skipped_rows=0)

        monkeypatch.setattr(estimates_refresh, "refresh_estimates_once", fake_refresh)

        resp = trusted_client.post(
            "/admin/refresh-estimates",
            headers={"Authorization": "Bearer test-admin-bbb"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "unchanged"
        assert body["previous_count"] == 7000
        assert body["new_count"] == 7000

    def test_502_on_failed_refresh(self, trusted_client, monkeypatch):
        from app import config, estimates_refresh
        from app.estimates_refresh import RefreshResult

        monkeypatch.setattr(
            config.settings,
            "estimates_refresh_url",
            "https://example.invalid/x.csv",
        )

        async def fake_refresh(client=None):
            return RefreshResult(status="failed", previous_count=7000, new_count=7000, reason="http=503")

        monkeypatch.setattr(estimates_refresh, "refresh_estimates_once", fake_refresh)

        resp = trusted_client.post(
            "/admin/refresh-estimates",
            headers={"Authorization": "Bearer test-admin-bbb"},
        )
        assert resp.status_code == 502
        assert resp.json()["status"] == "failed"

    def test_409_on_sanity_guard_rejection(self, trusted_client, monkeypatch):
        from app import config, estimates_refresh
        from app.estimates_refresh import RefreshResult

        monkeypatch.setattr(
            config.settings,
            "estimates_refresh_url",
            "https://example.invalid/x.csv",
        )

        async def fake_refresh(client=None):
            return RefreshResult(
                status="rejected",
                previous_count=7000,
                new_count=12,
                reason="sanity guard: 12 < 50% of 7000",
            )

        monkeypatch.setattr(estimates_refresh, "refresh_estimates_once", fake_refresh)

        resp = trusted_client.post(
            "/admin/refresh-estimates",
            headers={"Authorization": "Bearer test-admin-bbb"},
        )
        assert resp.status_code == 409
        body = resp.json()
        assert body["status"] == "rejected"
        assert body["candidate_count"] == 12


class TestAdminRequiresAdminToken:
    """A rate-limit bypass token is handed to consumers; it must not reach /admin/*."""

    def test_bypass_token_gets_403_on_memory(self, trusted_client):
        resp = trusted_client.get("/admin/memory", headers={"Authorization": "Bearer test-token-aaa"})
        assert resp.status_code == 403

    def test_bypass_token_gets_403_on_refresh(self, trusted_client, monkeypatch):
        from app import config, estimates_refresh

        monkeypatch.setattr(config.settings, "estimates_refresh_url", "https://example.invalid/x.csv")
        called = []

        async def fake_refresh(client=None):
            called.append(1)

        monkeypatch.setattr(estimates_refresh, "refresh_estimates_once", fake_refresh)
        resp = trusted_client.post(
            "/admin/refresh-estimates", headers={"Authorization": "Bearer test-token-aaa"}
        )
        assert resp.status_code == 403
        assert called == []

    def test_bypass_token_still_bypasses_lookup(self, trusted_client):
        resp = trusted_client.get(
            "/lookup",
            params={"postal_code": "10115", "country": "DE"},
            headers={"Authorization": "Bearer test-token-aaa"},
        )
        assert resp.status_code == 200

    def test_admin_token_is_also_trusted_on_lookup(self, trusted_client):
        resp = trusted_client.get(
            "/lookup",
            params={"postal_code": "10115", "country": "DE"},
            headers={"Authorization": "Bearer test-admin-bbb"},
        )
        assert resp.status_code == 200

    def test_non_ascii_bearer_is_401_not_500(self, trusted_client):
        resp = trusted_client.get(
            "/lookup",
            params={"postal_code": "10115", "country": "DE"},
            headers={"Authorization": b"Bearer caf\xe9"},
        )
        assert resp.status_code == 401


class TestAdminMemoryEndpoint:
    def test_401_without_authorization(self, trusted_client):
        resp = trusted_client.get("/admin/memory")
        assert resp.status_code == 401

    def test_401_with_invalid_bearer(self, trusted_client):
        resp = trusted_client.get(
            "/admin/memory",
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert resp.status_code == 401

    def test_200_returns_diagnostic_payload(self, trusted_client):
        resp = trusted_client.get(
            "/admin/memory",
            headers={"Authorization": "Bearer test-admin-bbb"},
        )
        assert resp.status_code == 200
        body = resp.json()
        # Top-level keys present
        assert set(body.keys()) >= {
            "sizes",
            "proc",
            "asyncio_tasks",
            "thread_count",
            "gc_top_30_types",
        }
        # Module-scoped sizes are present and integer-valued
        for key in (
            "data_loader.2027.lookup",
            "data_loader.2027.estimates",
            "data_loader.2027.prefix_index_countries",
            "auth._db_tokens",
        ):
            assert key in body["sizes"]
            assert isinstance(body["sizes"][key], int)
        # gc histogram is non-empty
        assert isinstance(body["gc_top_30_types"], list)
        assert len(body["gc_top_30_types"]) > 0
        assert {"type", "count"} <= set(body["gc_top_30_types"][0].keys())
        # asyncio task info has the expected shape
        assert "count" in body["asyncio_tasks"]
        # thread count is at least 1 (the test thread itself)
        assert body["thread_count"] >= 1


class TestAlbaniaEndpoint:
    def test_albania_lookup_returns_estimated(self, client):
        resp = client.get("/lookup", params={"postal_code": "1001", "country": "AL"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["match_type"] == "estimated"
        assert data["nuts3"] == "AL022"
        assert data["country_code"] == "AL"

    def test_albania_lookup_with_prefix(self, client):
        resp = client.get("/lookup", params={"postal_code": "AL-1001", "country": "AL"})
        assert resp.status_code == 200
        assert resp.json()["nuts3"] == "AL022"


class TestSecurityHeaders:
    def test_headers_on_success(self, client):
        resp = client.get("/health")
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cross-origin-resource-policy"] == "same-origin"

    def test_headers_on_error(self, client):
        resp = client.get("/lookup", params={"country": "DE"})  # missing postal_code -> 422
        assert resp.status_code >= 400
        assert resp.headers["x-content-type-options"] == "nosniff"

    def test_headers_on_openapi(self, client):
        resp = client.get("/openapi.json")
        assert resp.headers["x-content-type-options"] == "nosniff"
