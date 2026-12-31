import json
import re
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings

_settings_path = Path(__file__).parent / "settings.json"
try:
    _defaults = json.loads(_settings_path.read_text())
except (json.JSONDecodeError, OSError) as _exc:
    raise SystemExit(f"Fatal: failed to load {_settings_path}: {_exc}") from _exc


# NUTS versions this code knows how to serve.
SUPPORTED_NUTS_VERSIONS = ("2024", "2027")

# Trusted tokens shorter than this are refused at startup. Matches the floor the
# operator CLI already enforces on `scripts.tokens add --value`.
MIN_TRUSTED_TOKEN_LENGTH = 32


_TERCET_YEAR = re.compile(r"NUTS-\d{4}")
_GEOJSON_YEAR = re.compile(r"nuts-(\d{4})", re.IGNORECASE)


def _fatal(message: str) -> None:
    """Refuse to start, without pydantic's error echo.

    A ValueError raised from a model validator becomes a ValidationError whose
    rendering includes the whole settings input dict — which holds
    PC2NUTS_TRUSTED_TOKENS and PC2NUTS_TOKEN_DB_AUTH_TOKEN verbatim. That would
    print live credentials into container logs and crash reports on an unrelated
    misconfiguration, so validation failures exit with their own message instead.
    """
    raise SystemExit(f"Fatal: {message}")


def _parse_token_list(raw: str) -> frozenset[str]:
    if not raw.strip():
        return frozenset()
    return frozenset(t.strip() for t in raw.split(",") if t.strip())


class Settings(BaseSettings):
    # Only the host and path matter: the NUTS-YYYY part is replaced by each
    # served version, see tercet_url().
    tercet_base_url: str = _defaults["tercet_base_url"]
    # Comma-separated versions to load; the first is what callers get when they
    # do not pass nuts_version.
    nuts_versions_raw: str = Field(
        default=_defaults["nuts_versions"], validation_alias="PC2NUTS_NUTS_VERSIONS"
    )
    data_dir: str = "./data"
    db_cache_ttl_days: int = 30
    # A cache saved from an incomplete rebuild (some upstream files failed and
    # their countries were carried forward) is retried after this many hours
    # instead of after the full TTL — but not on every restart, so one
    # permanently broken upstream file cannot make each boot re-download all.
    db_partial_retry_hours: int = Field(default=24, ge=0)
    # The NUTS 2024 estimates; other versions sit next to it, see estimates_path().
    estimates_csv: str = "./tercet_missing_codes.csv"
    extra_sources: str = ""
    trusted_tokens_raw: str = Field(default="", validation_alias="PC2NUTS_TRUSTED_TOKENS")
    # Operator credentials for /admin/*. Kept apart from the bypass tokens above,
    # which are handed to API consumers and must not reach operator endpoints.
    admin_tokens_raw: str = Field(default="", validation_alias="PC2NUTS_ADMIN_TOKENS")
    token_db_url: str = ""
    token_db_auth_token: str = ""
    token_refresh_seconds: int = Field(default=60, ge=1)
    rate_limit: str = _defaults.get("rate_limit", "120/minute")
    rate_limit_headers: bool = _defaults.get("rate_limit_headers", True)
    workers: int = Field(default=_defaults.get("workers", 1), ge=1)
    rate_limit_storage_uri: str | None = _defaults.get("rate_limit_storage_uri", None)
    estimates_refresh_url: str = ""
    # The version the refresh URL's codes are in. 2024 by default, because that is
    # what the long-published tercet_missing_codes.csv holds: applying it to
    # another version would serve codes that do not exist there.
    estimates_refresh_nuts_version: str = "2024"
    estimates_refresh_interval_seconds: int = Field(default=86400, ge=0)
    cache_max_age: int = _defaults.get("cache_max_age", 3600)
    startup_timeout: int = 300
    # Ceilings on remote bodies we buffer in memory. A hijacked or misbehaving
    # upstream must not be able to drive the worker out of memory: downloads
    # abort as soon as they pass the limit. The NUTS polygon zip (~160 MB) is
    # the largest thing we legitimately fetch; the estimates CSV is ~0.2 MB.
    max_download_mb: int = Field(default=512, ge=1)
    max_estimates_download_mb: int = Field(default=64, ge=1)
    docs_enabled: bool = True
    # Canonical external URL (e.g. https://api.example.org) used for links in GET /.
    # When unset, links follow the request Host header and the response is marked Vary: Host.
    public_base_url: str = ""
    # NSPL (UK postcode → ITL3) — optional, no-op when unset (TERCET-only deployment)
    nspl_url: str = _defaults.get("nspl_url", "")
    # Override for the bundled LAD→ITL bridge (app/uk_lad_itl.csv). Point at a
    # refreshed ONS export in the same shape when the ITL vintage changes; empty
    # → use the bundled map.
    uk_itl_lookup_url: str = ""
    photon_url: str = ""
    photon_timeout_seconds: float = 5.0
    # Whole-call budget for one /resolve geocode across its fallback queries,
    # and how many geocodes may run at once per worker (the rest answer
    # postal-only rather than queue on the shared threadpool, 40 threads).
    photon_total_timeout_seconds: float = Field(default=10.0, gt=0)
    photon_max_concurrency: int = Field(default=16, ge=1)
    # As with tercet_base_url, the year is replaced by each served version.
    nuts_geojson_url: str = (
        "https://gisco-services.ec.europa.eu/distribution/v2/nuts/download/ref-nuts-2027-01m.geojson.zip"
    )
    nuts_geojson_path: str = ""
    resolve_confidence_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    # Max distance (km) to snap a geocoded point that fell just outside every NUTS
    # polygon to the nearest same-country NUTS-3 region (coastline/border rescue).
    # 0 disables snapping.
    pip_snap_km: float = Field(default=2.0, ge=0.0)
    docs_url: str = "/documentation"
    cors_origins: str = "*"
    access_log_file: str = ""
    access_log_max_mb: int = 10
    access_log_backup_count: int = 5

    # Countries with TERCET flat files available
    countries: list[str] = _defaults["countries"]

    model_config = {"env_prefix": "PC2NUTS_"}

    @model_validator(mode="after")
    def _check_workers_have_shared_storage(self) -> "Settings":
        if self.workers > 1 and not self.rate_limit_storage_uri:
            _fatal(
                "PC2NUTS_WORKERS > 1 requires PC2NUTS_RATE_LIMIT_STORAGE_URI to be set "
                "(e.g. 'redis://host:6379/0'). Without shared storage the per-IP rate "
                "limit would silently loosen by a factor of WORKERS."
            )
        return self

    @model_validator(mode="after")
    def _check_nuts_versions(self) -> "Settings":
        versions = self.nuts_versions
        unknown = [v for v in versions if v not in SUPPORTED_NUTS_VERSIONS]
        if not versions or unknown:
            _fatal(
                f"PC2NUTS_NUTS_VERSIONS must list one or more of {', '.join(SUPPORTED_NUTS_VERSIONS)} "
                f"(got '{self.nuts_versions_raw}')."
            )
        if len(versions) > 1 and not _TERCET_YEAR.search(self.tercet_base_url):
            _fatal(
                "PC2NUTS_TERCET_BASE_URL has no NUTS-YYYY part, so it cannot supply more than "
                "one NUTS version. Set PC2NUTS_NUTS_VERSIONS to the single version it holds."
            )
        if self.estimates_refresh_url and self.estimates_refresh_nuts_version not in versions:
            _fatal(
                "PC2NUTS_ESTIMATES_REFRESH_NUTS_VERSION "
                f"('{self.estimates_refresh_nuts_version}') is not in PC2NUTS_NUTS_VERSIONS."
            )
        return self

    @model_validator(mode="after")
    def _check_trusted_token_length(self) -> "Settings":
        for var, tokens in (
            ("PC2NUTS_TRUSTED_TOKENS", self.trusted_tokens),
            ("PC2NUTS_ADMIN_TOKENS", self.admin_tokens),
        ):
            weak = sum(1 for t in tokens if len(t) < MIN_TRUSTED_TOKEN_LENGTH)
            if not weak:
                continue
            _fatal(
                f"{var} contains {weak} token(s) shorter than "
                f"{MIN_TRUSTED_TOKEN_LENGTH} characters. An invalid token is rejected "
                "before the rate limiter runs, so a short one can be guessed without "
                "limit. Generate a strong token with "
                "`python -m scripts.tokens add --label <name>` (48 hex chars)."
            )
        return self

    @property
    def extra_source_urls(self) -> list[str]:
        """Parse PC2NUTS_EXTRA_SOURCES comma-separated list into URL list."""
        if not self.extra_sources.strip():
            return []
        return [u.strip() for u in self.extra_sources.split(",") if u.strip()]

    @property
    def trusted_tokens(self) -> frozenset[str]:
        """Parse PC2NUTS_TRUSTED_TOKENS comma-separated list into a frozenset.

        Whitespace around tokens is stripped; empty entries are dropped.
        Returns an empty frozenset when unset or empty (auth bypass disabled).
        """
        return _parse_token_list(self.trusted_tokens_raw)

    @property
    def admin_tokens(self) -> frozenset[str]:
        """Parse PC2NUTS_ADMIN_TOKENS (same format as PC2NUTS_TRUSTED_TOKENS).

        Empty → /admin/* is unreachable (every caller gets 401/403).
        """
        return _parse_token_list(self.admin_tokens_raw)

    @property
    def nuts_version(self) -> str:
        """The default NUTS version: the first one listed."""
        return self.nuts_versions[0]

    @property
    def nuts_versions(self) -> list[str]:
        """Served NUTS versions, default first, without duplicates."""
        return list(dict.fromkeys(v.strip() for v in self.nuts_versions_raw.split(",") if v.strip()))

    def tercet_url(self, version: str) -> str:
        """TERCET base URL for one version."""
        return _TERCET_YEAR.sub(f"NUTS-{version}", self.tercet_base_url)

    def geojson_path(self, version: str) -> str:
        """Pre-seeded polygon file for one version, or '' to download it.

        A file named for a year is used for that version only: a deployment that
        still points at its 2024 file must not have 2027 answered from it. A name
        without a year is taken to be the default version.
        """
        m = _GEOJSON_YEAR.search(Path(self.nuts_geojson_path).name)
        return self.nuts_geojson_path if (m.group(1) if m else self.nuts_version) == version else ""

    def geojson_url(self, version: str) -> str:
        """Polygon download URL for one version."""
        return _GEOJSON_YEAR.sub(lambda m: m.group(0)[:-4] + version, self.nuts_geojson_url)

    def estimates_path(self, version: str) -> Path:
        """Estimates CSV for one version: the configured file is NUTS 2024, the
        others carry the version as a suffix (tercet_missing_codes_2027.csv)."""
        base = Path(self.estimates_csv)
        return base if version == "2024" else base.with_name(f"{base.stem}_{version}{base.suffix}")

    @property
    def confidence_map(self) -> dict:
        return _defaults["confidence_map"]

    @property
    def approximate_confidence_caps(self) -> dict:
        return _defaults["approximate_confidence_caps"]

    @property
    def approximate_border_cap(self) -> float:
        return _defaults.get("approximate_border_cap", 0.5)

    @property
    def approximate_min_confidence(self) -> float:
        return _defaults["approximate_min_confidence"]

    @property
    def single_nuts3_fallback(self) -> dict[str, str]:
        """Country → NUTS3 code mapping for territories Eurostat treats as a single
        nationwide unit at every NUTS level (e.g. ME → ME000). Merged into the
        auto-detected single-NUTS3 set so countries with no TERCET data still
        resolve via the Tier 5 fallback."""
        return _defaults.get("single_nuts3_fallback", {})


settings = Settings()
