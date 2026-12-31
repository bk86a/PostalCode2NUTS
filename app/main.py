"""PostalCode2NUTS — Postal code to NUTS code lookup API.

Data source: GISCO TERCET flat files
(c) European Union - GISCO, 2026, postal code point dataset, Licence CC-BY-SA 4.0
"""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from logging.handlers import RotatingFileHandler

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from slowapi.errors import RateLimitExceeded
from starlette.responses import JSONResponse

from app import __version__, config as _config
from app.auth import AuthMiddleware, is_trusted_request
from app.estimates_refresh import get_refresh_stale as _get_estimates_refresh_stale
from app.config import settings
from app.docs import register_docs
from app.limiter import limiter
from app.data_loader import dataset as _dataset
from app.data_loader import (
    get_data_loaded_at,
    get_data_stale,
    get_estimates_table,
    get_extra_source_count,
    get_loaded_countries,
    get_lookup_table,
    get_nuts_names,
    load_data,
    lookup,
    normalize_country,
)
from app.models import (
    ErrorResponse,
    GeocodeInfo,
    HealthResponse,
    NUTSResult,
    PatternResponse,
    ResolveResponse,
    VersionHealth,
)
from app.nuts_polygons import load_nuts_pip
from app.photon_client import PhotonClient
from app.postal_patterns import PATTERNS_META, POSTAL_PATTERNS, narrow_to_ranges
from app.resolver import resolve as _resolve
from app.territories import (
    count as territory_count,
    get_by_iso as get_territory,
    territory_iso_codes,
)
import httpx2 as _httpx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# httpx2 logs full outbound request URLs (including query strings) at INFO.
# /resolve sends street/city to the Photon geocoder as query params, so at
# INFO level httpx2 would leak that PII into our logs — quiet it to WARNING.
# The logger name is taken from the module rather than hardcoded: it is the
# client library's own name ("httpx2"), so swapping the client again cannot
# leave this silencing a logger nobody writes to while the PII leak reopens.
logging.getLogger(_httpx.__name__).setLevel(logging.WARNING)

_nuts_pip: dict = {}  # NUTS version → app.nuts_pip.NutsPip, once polygons load
_photon_client = None  # app.photon_client.PhotonClient when PC2NUTS_PHOTON_URL set
_geo_http: _httpx.Client | None = None

# Access logger — separate from app logger.
# Propagates to the root logger so pytest caplog can capture records.
# When access_log_file is set, also writes to a dedicated rotating file.
access_logger = logging.getLogger("app.access")
access_logger.setLevel(logging.INFO)
if settings.access_log_file:
    _handler = RotatingFileHandler(
        settings.access_log_file,
        maxBytes=settings.access_log_max_mb * 1024 * 1024,
        backupCount=settings.access_log_backup_count,
    )
    _handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    access_logger.addHandler(_handler)
    access_logger.propagate = False


class AccessLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        start = time.monotonic()
        response = await call_next(request)
        duration_ms = (time.monotonic() - start) * 1000
        log_suffix = ""
        tid = getattr(request.state, "token_id", None)
        if tid:
            log_suffix = f" token_id={tid}"
        access_logger.info(
            "%s %s %s %d %.1fms%s",
            request.client.host if request.client else "-",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
            log_suffix,
        )
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Set hardening headers on every response.

    nosniff stops browsers MIME-sniffing JSON into something executable;
    Cross-Origin-Resource-Policy blocks cross-site no-cors embedding of
    responses. CORP does not apply to CORS fetches, so the CORS-enabled
    public API keeps working from other origins.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        "Loading TERCET data (NUTS %s; default %s)...",
        ", ".join(settings.nuts_versions),
        settings.nuts_version,
    )
    load_data()
    for version in settings.nuts_versions:
        logger.info(
            "Ready — NUTS %s: %d postal codes loaded, %d estimates available, %d NUTS names.",
            version,
            len(get_lookup_table(version)),
            len(get_estimates_table(version)),
            len(get_nuts_names(version)),
        )
    extra = get_extra_source_count()
    if extra:
        logger.info("Extra data sources configured: %d", extra)
    if get_data_stale():
        logger.warning("Serving STALE data — TERCET refresh failed, using expired cache")

    # ── NUTS polygons + geocoder for /resolve (#resolve-endpoint) ───────────
    # PIP is only useful with a geocoder to produce coordinates, so the ~160 MB
    # polygon load is skipped entirely in the Lite tier (no PC2NUTS_PHOTON_URL).
    global _photon_client, _geo_http
    _nuts_pip.clear()
    if _config.settings.photon_url:
        for version in _config.settings.nuts_versions:
            try:
                with _httpx.Client() as _dl_client:
                    _nuts_pip[version] = load_nuts_pip(
                        url=_config.settings.geojson_url(version),
                        path=_config.settings.geojson_path(version),
                        cache_dir=_config.settings.data_dir,
                        version=version,
                        client=_dl_client,
                        max_bytes=_config.settings.max_download_mb * 1024 * 1024,
                    )
                logger.info("NUTS %s polygons loaded — /resolve PIP ready.", version)
            except Exception:
                logger.exception(
                    "NUTS %s polygon load failed — /resolve will serve postal-only for it", version
                )
    else:
        logger.info("Lite tier: PC2NUTS_PHOTON_URL unset — geocoding + PIP disabled.")
    if _config.settings.photon_url:
        _geo_http = _httpx.Client()
        _photon_client = PhotonClient(
            _config.settings.photon_url,
            _geo_http,
            _config.settings.photon_timeout_seconds,
            total_timeout=_config.settings.photon_total_timeout_seconds,
            max_concurrency=_config.settings.photon_max_concurrency,
        )
        logger.info("Photon geocoder configured.")

    # ── Token DB refresh (#61) ──────────────────────────────────────────────
    # Use _config.settings (module-level reference) so that test reloads of the
    # config module don't cause a stale settings binding to be read here.
    refresh_task: asyncio.Task | None = None
    if _config.settings.token_db_url:
        from app import auth as auth_mod
        from app.token_db import TokenDB

        token_db = TokenDB(
            _config.settings.token_db_url,
            auth_token=_config.settings.token_db_auth_token,
        )

        async def _refresh_loop():
            interval = max(1, _config.settings.token_refresh_seconds)
            while True:
                await asyncio.to_thread(auth_mod.refresh_db_tokens, token_db)
                try:
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    return

        # Initial synchronous refresh so /lookup is correct from the first request
        await asyncio.to_thread(auth_mod.refresh_db_tokens, token_db)
        refresh_task = asyncio.create_task(_refresh_loop())
        logger.info(
            "Token DB refresh task started (interval %ds)",
            _config.settings.token_refresh_seconds,
        )

    # ── Estimates remote-refresh (#44) ──────────────────────────────────────
    estimates_refresh_task: asyncio.Task | None = None
    if _config.settings.estimates_refresh_url:
        from app import estimates_refresh as _estimates_refresh

        # Bootstrap synchronously so the worker reflects upstream before reporting ready.
        try:
            result = await _estimates_refresh.refresh_estimates_once()
            logger.info(
                "Estimates bootstrap fetch: %s (previous=%d, new=%d)",
                result.status,
                result.previous_count,
                result.new_count,
            )
        except Exception:
            logger.exception("Estimates bootstrap fetch crashed; continuing with bundled CSV")
            _estimates_refresh._stale = True

        if _config.settings.estimates_refresh_interval_seconds > 0:
            estimates_refresh_task = asyncio.create_task(_estimates_refresh.refresh_estimates_loop())
            logger.info(
                "Estimates refresh task started (interval %ds)",
                _config.settings.estimates_refresh_interval_seconds,
            )

    yield

    if refresh_task is not None:
        refresh_task.cancel()
        try:
            await refresh_task
        except asyncio.CancelledError:
            pass

    if estimates_refresh_task is not None:
        estimates_refresh_task.cancel()
        try:
            await estimates_refresh_task
        except asyncio.CancelledError:
            pass

    if _geo_http is not None:
        _geo_http.close()


app = FastAPI(
    title="PostalCode2NUTS",
    description=(
        "Look up European NUTS codes (levels 1-3) for a given postal code "
        "and country. Data sourced from GISCO TERCET flat files."
    ),
    version=__version__,
    lifespan=lifespan,
    # Docs pages are served by app.docs (pinned, SRI-checked CDN assets).
    docs_url=None,
    redoc_url=None,
)
if settings.docs_enabled:
    register_docs(app, settings.docs_url, "/redoc")
app.state.limiter = limiter


def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    headers = {}
    if settings.rate_limit_headers:
        window_seconds = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
        retry_after = "60"
        for unit, secs in window_seconds.items():
            if unit in settings.rate_limit:
                retry_after = str(secs)
                break
        headers = {
            "Retry-After": retry_after,
            "X-RateLimit-Limit": settings.rate_limit,
            "X-RateLimit-Remaining": "0",
        }
    return JSONResponse(
        status_code=429,
        content={"detail": "Rate limit exceeded. Try again later."},
        headers=headers,
    )


app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)


def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Return 422 like FastAPI's default handler, but strip the raw `input`
    from any error whose loc ends in `street`/`city` — /resolve accepts free-text
    street/city and FastAPI's default handler would otherwise echo an
    over-long value verbatim into the response body (PII leak)."""
    redacted = False
    errors = []
    for err in exc.errors():
        item = dict(err)
        loc = item.get("loc", ())
        if loc and loc[-1] in ("street", "city") and "input" in item:
            item.pop("input", None)
            redacted = True
        errors.append(item)
    headers = {"Cache-Control": "no-store"} if redacted else None
    try:
        return JSONResponse(status_code=422, content={"detail": errors}, headers=headers)
    except TypeError:
        # exc.errors() items may contain non-JSON-serializable values (e.g. a
        # `ctx` dict holding a raw ValueError) — coerce to string as a fallback.
        safe_errors = jsonable_encoder(errors, custom_encoder={Exception: str})
        return JSONResponse(status_code=422, content={"detail": safe_errors}, headers=headers)


app.add_exception_handler(RequestValidationError, _validation_error_handler)

# CORS middleware
if settings.cors_origins:
    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET"],
            allow_headers=["*"],
            # Never reflect cookies or HTTP auth on a cross-origin read. The
            # default is already False; it is pinned here because the default
            # origin list is "*", and the pair (wildcard origin, credentials)
            # is the combination that turns a public read API into a CSRF-ish
            # data leak if a future deployment adds cookie auth.
            allow_credentials=False,
        )


app.add_middleware(AuthMiddleware)
app.add_middleware(AccessLogMiddleware)
app.add_middleware(SecurityHeadersMiddleware)


NutsVersionParam = Annotated[
    Literal["2024", "2027"],
    Query(
        description=(
            "NUTS classification to answer in. NUTS 2027 applies from 1 January 2027; "
            "pass 2024 for the previous one."
        ),
    ),
]


def _require_version(version: str) -> None:
    """503 when a valid version is not available here; never answer from another one."""
    if version not in settings.nuts_versions:
        raise HTTPException(status_code=503, detail=f"NUTS {version} is not served by this instance.")
    if version != settings.nuts_version and not get_lookup_table(version):
        raise HTTPException(status_code=503, detail=f"NUTS {version} data is not loaded.")


def _available_countries_str(version: str) -> str:
    """Sorted comma-separated list of country codes with loaded data."""
    return ", ".join(sorted(get_loaded_countries(version)))


def _not_found(postal_code: str, cc: str, message: str, version: str) -> NUTSResult:
    """A 200 'no data' answer.

    Absence of data is not an HTTP error: the request was well-formed and the
    service answered it. Only a genuinely unknown route yields a 404.
    """
    return NUTSResult(
        found=False, message=message, postal_code=postal_code, country_code=cc, nuts_version=version
    )


def _partial_hit_message(result: dict) -> str | None:
    """Explain a hit that carries no NUTS code (a territory outside NUTS)."""
    if result.get("nuts3") is not None:
        return None
    terr = result.get("context")
    if terr is None:
        return None
    return f"{terr['name']} is outside the NUTS classification, so no NUTS code exists for this postal code."


@app.get(
    "/lookup",
    response_model=NUTSResult,
    responses={
        200: {
            "model": NUTSResult,
            "description": (
                "Always 200 for a well-formed query, whether or not data exists. "
                "`found` is false and `message` explains when the country is not "
                "served or the postal code has no mapping."
            ),
        },
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        503: {"model": ErrorResponse, "description": "The requested NUTS version is not available"},
    },
    summary="Look up NUTS codes for a postal code",
)
@limiter.limit(settings.rate_limit, exempt_when=is_trusted_request)
def lookup_postal_code(
    request: Request,
    response: Response,
    postal_code: str = Query(
        ...,
        max_length=20,
        description="Postal code to look up (e.g. '00-950', '1010', '10115')",
        examples=["00-950", "1010", "10115"],
    ),
    country: str = Query(
        ...,
        min_length=2,
        max_length=2,
        pattern=r"^[A-Za-z]{2}$",
        description="ISO 3166-1 alpha-2 country code (e.g. 'PL', 'AT', 'DE')",
        examples=["PL", "AT", "DE"],
    ),
    nuts_version: NutsVersionParam = settings.nuts_version,
):
    _require_version(nuts_version)
    cc = normalize_country(country)
    response.headers["Cache-Control"] = f"public, max-age={settings.cache_max_age}"

    if cc not in get_loaded_countries(nuts_version):
        return _not_found(
            postal_code,
            cc,
            f"Country '{cc}' is not served by this instance. "
            f"Available countries: {_available_countries_str(nuts_version)}",
            nuts_version,
        )

    result = lookup(country, postal_code, nuts_version)
    if result is None:
        terr = get_territory(cc)
        if terr is not None:
            scheme_clause = (
                f"{terr.name} uses the {terr.validate_as} postal scheme; codes outside "
                f"its range belong to another territory or to {terr.administering_country} itself."
                if terr.validate_as
                else f"{terr.name} has no postal codes of its own."
            )
            return _not_found(
                postal_code,
                cc,
                f"Postal code '{postal_code}' is not a {terr.name} code. {scheme_clause}",
                nuts_version,
            )
        pattern = POSTAL_PATTERNS.get(cc)
        hint = f" Expected format: {pattern['example']}" if pattern else ""
        return _not_found(
            postal_code,
            cc,
            f"No NUTS mapping found for postal code '{postal_code}' in country '{cc}'.{hint}",
            nuts_version,
        )
    return NUTSResult(
        postal_code=postal_code,
        country_code=cc,
        nuts_version=nuts_version,
        message=_partial_hit_message(result),
        **result,
    )


@app.get(
    "/pattern",
    response_model=PatternResponse | list[str],
    responses={
        200: {
            "description": (
                "Always 200 for a well-formed query. `found` is false and `message` "
                "explains when the country has no postal code pattern."
            ),
        },
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    },
    summary="Get postal code regex pattern for a country",
)
@limiter.limit(settings.rate_limit, exempt_when=is_trusted_request)
def get_pattern(
    request: Request,
    response: Response,
    country: str | None = Query(
        default=None,
        min_length=2,
        max_length=2,
        pattern=r"^[A-Za-z]{2}$",
        description="ISO 3166-1 alpha-2 country code. Omit to list all available codes.",
        examples=["AT", "DE", "NL"],
    ),
):
    response.headers["Cache-Control"] = f"public, max-age={settings.cache_max_age}"
    if country is None:
        territory_codes = {iso for iso in territory_iso_codes() if get_territory(iso).has_postal_system}
        return sorted(set(POSTAL_PATTERNS.keys()) | territory_codes)
    cc = country.upper()
    terr = get_territory(cc)
    if terr is not None:
        if not terr.has_postal_system:
            return PatternResponse(
                found=False,
                message=f"{terr.name} uses no postal codes.",
                country_code=cc,
            )
        pattern = POSTAL_PATTERNS.get(terr.validate_as)
        # A territory Eurostat classifies resolves to a NUTS code of its own, so
        # the pattern it advertises must describe its own range rather than the
        # administering country's whole numbering space: FR's pattern would call
        # Paris's 75001 a valid Réunion code, which /lookup already refuses.
        if pattern is not None and terr.in_nuts:
            pattern = narrow_to_ranges(pattern, terr.exact, terr.prefixes) or pattern
    else:
        pattern = POSTAL_PATTERNS.get(cc)
    if pattern is None:
        return PatternResponse(
            found=False,
            message=(
                f"No postal code pattern defined for country '{cc}'. "
                f"Available countries: {', '.join(sorted(POSTAL_PATTERNS.keys()))}"
            ),
            country_code=cc,
        )
    return PatternResponse(
        country_code=cc,
        regex=pattern["regex"],
        example=pattern["example"],
    )


@app.get(
    "/resolve",
    response_model=ResolveResponse,
    responses={
        200: {
            "model": ResolveResponse,
            "description": (
                "Always 200 for a well-formed query. `found` is false and `message` "
                "explains when the country is not served or nothing resolved."
            ),
        },
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        503: {"model": ErrorResponse, "description": "The requested NUTS version is not available"},
    },
    summary="Resolve NUTS with a geocoding fallback for weak postal results",
)
@limiter.limit(settings.rate_limit, exempt_when=is_trusted_request)
def resolve_endpoint(
    request: Request,
    response: Response,
    country: str = Query(
        ...,
        min_length=2,
        max_length=2,
        pattern=r"^[A-Za-z]{2}$",
        examples=["BE", "DE"],
    ),
    postal_code: str = Query(..., max_length=20, examples=["3080", "10115"]),
    street: str | None = Query(default=None, max_length=200),
    city: str | None = Query(default=None, max_length=120),
    nuts_version: NutsVersionParam = settings.nuts_version,
):
    _require_version(nuts_version)
    cc = normalize_country(country)
    if cc not in get_loaded_countries(nuts_version):
        # /resolve carries PII → do not cache.
        response.headers["Cache-Control"] = "no-store"
        return ResolveResponse(
            found=False,
            message=(
                f"Country '{cc}' is not served by this instance. "
                f"Available countries: {_available_countries_str(nuts_version)}"
            ),
            country_code=cc,
            postal_code=postal_code,
            nuts_version=nuts_version,
            resolved_via="none",
            match_type=None,
            geocode=GeocodeInfo(status="not_attempted"),
        )
    geocode_fn = _photon_client.geocode if _photon_client is not None else None
    pip = _nuts_pip.get(nuts_version)
    if pip is None:
        geocode_fn = None  # PIP unavailable → cannot resolve a coordinate
    result = _resolve(
        cc,
        postal_code,
        street,
        city,
        lookup_fn=lambda c, p: lookup(c, p, nuts_version),
        geocode_fn=geocode_fn,
        pip=pip,
        name_fn=lambda code: get_nuts_names(nuts_version).get(code),
        threshold=settings.resolve_confidence_threshold,
        snap_km=settings.pip_snap_km,
    )
    # /resolve carries PII → do not cache.
    response.headers["Cache-Control"] = "no-store"
    found = result.get("resolved_via") != "none" or result.get("context") is not None
    return ResolveResponse(
        found=found,
        message=None
        if found
        else (
            f"No NUTS region could be resolved for postal code '{postal_code}' "
            f"in country '{cc}'. Neither the postal lookup nor the geocoding "
            f"fallback produced a match."
        ),
        nuts_version=nuts_version,
        **result,
    )


@app.get(
    "/",
    summary="Service entry point",
    include_in_schema=False,
)
def root(request: Request, response: Response):
    response.headers["Cache-Control"] = f"public, max-age={settings.cache_max_age}"
    if settings.public_base_url:
        base = settings.public_base_url.rstrip("/")
    else:
        # Links derive from the client-supplied Host header: keep shared caches
        # from serving one Host's links to clients using another.
        response.headers["Vary"] = "Host"
        base = str(request.base_url).rstrip("/")
    return {
        "service": "PostalCode2NUTS",
        "version": __version__,
        "links": {
            "openapi": f"{base}/openapi.json",
            "docs": f"{base}{settings.docs_url}" if settings.docs_enabled else None,
            "redoc": f"{base}/redoc" if settings.docs_enabled else None,
            "health": f"{base}/health",
            "lookup_example": f"{base}/lookup?country=DE&postal_code=10115",
            "pattern_example": f"{base}/pattern?country=DE",
            "source": "https://github.com/bk86a/PostalCode2NUTS",
        },
    }


@app.get(
    "/health",
    response_model=HealthResponse,
    summary="Health check and data statistics",
)
def health(response: Response):
    response.headers["Cache-Control"] = "no-cache, no-store"
    table = get_lookup_table()
    estimates = get_estimates_table()
    stale = get_data_stale()

    # Token DB staleness — only meaningful when the feature is enabled.
    from app import auth as auth_mod

    token_db_stale = auth_mod._token_db_stale if _config.settings.token_db_url else None

    return HealthResponse(
        status="ok" if len(table) > 0 else "no_data",
        total_postal_codes=len(table),
        total_estimates=len(estimates),
        total_nuts_names=len(get_nuts_names()),
        nuts_version=settings.nuts_version,
        nuts_versions={
            v: VersionHealth(
                postal_codes=len(get_lookup_table(v)),
                estimates=len(get_estimates_table(v)),
                nuts_names=len(get_nuts_names(v)),
                data_stale=_dataset(v).stale,
                last_updated=get_data_loaded_at(v),
                pip_ready=v in _nuts_pip,
            )
            for v in settings.nuts_versions
        },
        extra_sources=get_extra_source_count(),
        patterns_version=PATTERNS_META.get("version", "unknown"),
        data_stale=stale,
        last_updated=get_data_loaded_at(),
        token_db_stale=token_db_stale,
        estimates_refresh_stale=_get_estimates_refresh_stale(),
        geocoder_configured=bool(_config.settings.photon_url),
        pip_ready=all(v in _nuts_pip for v in settings.nuts_versions),
        territories=territory_count(),
    )


def _require_admin(request: Request) -> None:
    """401 without a valid token; 403 for a bypass token that is not an admin token."""
    if not getattr(request.state, "trusted", False):
        raise HTTPException(status_code=401, detail="Admin token required")
    if not getattr(request.state, "admin", False):
        raise HTTPException(status_code=403, detail="Admin token required")


@app.post(
    "/admin/refresh-estimates",
    summary="Force-refresh estimates from the configured remote URL",
    description=(
        "Operator-only — requires `Authorization: Bearer <admin-token>` (PC2NUTS_ADMIN_TOKENS). "
        "Synchronously fetches the configured `PC2NUTS_ESTIMATES_REFRESH_URL` and, "
        "if the content has changed and passes the sanity guard, replaces the "
        "in-memory estimates table. No body."
    ),
    responses={
        200: {"description": "Refresh succeeded (content changed and applied)"},
        401: {"description": "Missing or invalid bearer token"},
        403: {"description": "Bearer token is a rate-limit bypass token, not an admin token"},
        409: {"description": "Sanity guard rejected the candidate CSV"},
        502: {"description": "Upstream fetch or parse failed"},
        503: {"description": "Feature disabled (PC2NUTS_ESTIMATES_REFRESH_URL unset)"},
    },
    # Operator-only: kept out of the public schema, as /admin/memory already is.
    include_in_schema=False,
)
async def admin_refresh_estimates(request: Request) -> JSONResponse:
    _require_admin(request)

    from app import estimates_refresh as _estimates_refresh

    result = await _estimates_refresh.refresh_estimates_once()

    if result.status == "disabled":
        return JSONResponse(status_code=503, content={"status": "disabled"})
    if result.status == "rejected":
        return JSONResponse(
            status_code=409,
            content={
                "status": "rejected",
                "reason": result.reason,
                "previous_count": result.previous_count,
                "candidate_count": result.new_count,
            },
        )
    if result.status == "failed":
        return JSONResponse(
            status_code=502,
            content={"status": "failed", "reason": result.reason},
        )

    # "refreshed" or "unchanged"
    return JSONResponse(
        status_code=200,
        content={
            "status": result.status,
            "previous_count": result.previous_count,
            "new_count": result.new_count,
            "skipped_rows": result.skipped_rows,
            "source_url": settings.estimates_refresh_url,
        },
    )


@app.get(
    "/admin/memory",
    summary="Memory and runtime diagnostics",
    description=(
        "Operator-only — requires `Authorization: Bearer <admin-token>` (PC2NUTS_ADMIN_TOKENS). "
        "Returns sizes of in-memory state, /proc process counters, asyncio task / "
        "thread / file-descriptor counts, and a `gc.get_objects()` type histogram. "
        "Intended for one-off leak investigations; safe to call repeatedly but "
        "the gc walk takes ~hundreds of ms on large heaps."
    ),
    include_in_schema=False,
)
async def admin_memory(request: Request) -> JSONResponse:
    _require_admin(request)

    import asyncio
    import gc
    import os
    import threading
    from collections import Counter

    from app import auth as _auth
    from app import data_loader as _dl
    from app.limiter import limiter as _limiter

    sizes: dict[str, int] = {"auth._db_tokens": len(_auth._db_tokens)}
    for version in settings.nuts_versions:
        ds = _dl.dataset(version)
        for name in ("lookup", "estimates", "nuts_names", "single_nuts3", "country_fallback"):
            sizes[f"data_loader.{version}.{name}"] = len(getattr(ds, name))
        sizes[f"data_loader.{version}.prefix_index_countries"] = len(ds.prefix_index)
        sizes[f"data_loader.{version}.prefix_index_total_entries"] = sum(
            sum(len(v) for v in idx.values()) for idx in ds.prefix_index.values()
        )
    storage = getattr(_limiter, "_storage", None)
    if storage is not None:
        for attr in ("storage", "expirations", "events", "locks"):
            d = getattr(storage, attr, None)
            if d is not None:
                try:
                    sizes[f"limiter._storage.{attr}"] = len(d)
                except TypeError:
                    pass

    proc: dict[str, str | int] = {}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                key, _, val = line.partition(":")
                if key in {"VmRSS", "VmSize", "VmHWM", "RssAnon", "RssFile", "Threads"}:
                    proc[key] = val.strip()
    except OSError:
        pass
    try:
        proc["fd_count"] = len(os.listdir("/proc/self/fd"))
    except OSError:
        pass

    # asyncio.all_tasks() must run on the event loop, so capture it before
    # offloading anything else.
    try:
        tasks = asyncio.all_tasks()
        task_info: dict[str, object] = {
            "count": len(tasks),
            "sample": sorted({str(t.get_coro())[:160] for t in tasks})[:15],
        }
    except RuntimeError:
        task_info = {"count": -1, "sample": []}

    # The gc.get_objects() walk is the expensive part — on a multi-GB heap it
    # iterates 10M+ objects. Offload to a thread so the GIL releases between
    # iterations of the pure-Python Counter loop and other coroutines on this
    # worker can interleave. gc.collect() is intentionally omitted: on a heap
    # this size it costs seconds and holds the GIL throughout, while
    # transient-cycle noise is negligible compared to anything worth diagnosing.
    def _gc_type_histogram() -> list[dict[str, object]]:
        type_counts = Counter(type(o).__name__ for o in gc.get_objects())
        return [{"type": t, "count": c} for t, c in type_counts.most_common(30)]

    top_types = await asyncio.to_thread(_gc_type_histogram)

    return JSONResponse(
        status_code=200,
        content={
            "sizes": sizes,
            "proc": proc,
            "asyncio_tasks": task_info,
            "thread_count": threading.active_count(),
            "gc_top_30_types": top_types,
        },
    )
