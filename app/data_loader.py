"""Download and parse TERCET flat files into an in-memory lookup table."""

import bisect
import csv
import hashlib
import io
import logging
import re
import sqlite3
import threading
import time
import uuid
import zipfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx2 as httpx

from app.albania_blocks import SUPPORTED as AL_SUPPORTED
from app.albania_blocks import resolve_al_block
from app.config import settings
from app.territories import classify as classify_territory
from app.territories import load_territories, territory_iso_codes

_NUTS3_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{1,3}$")

_MAX_UNCOMPRESSED_SIZE = 100 * 1024 * 1024  # 100 MB

# The NSPL postcode CSV (~1.79M live rows) is far larger than a TERCET file; it
# needs its own, higher extraction cap. Source is operator-configured (trusted).
_MAX_NSPL_UNCOMPRESSED_SIZE = 1024 * 1024 * 1024  # 1 GB

logger = logging.getLogger(__name__)


@dataclass
class Dataset:
    """Everything needed to answer lookups in one NUTS version.

    Versions never share rows, with one exception: UK codes are ITL, which does
    not depend on the NUTS version, and at ~1.8M rows they dwarf everything
    else. Only the default version holds them; see _dataset_for().
    """

    version: str

    # postal_code -> NUTS3 code, keyed by (country_code, normalized_postal_code)
    lookup: dict[tuple[str, str], str] = field(default_factory=dict)

    # Pre-computed estimates keyed by (country_code, postal_code)
    estimates: dict[tuple[str, str], dict] = field(default_factory=dict)

    # Prefix index: country_code -> prefix -> list of nuts3 codes
    prefix_index: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    # Sorted TERCET codes per (country_code, code length), for the Tier 3 border check
    sorted_codes: dict[tuple[str, int], list[str]] = field(default_factory=dict)

    # Countries with a single NUTS3 region: country_code -> nuts3 code
    single_nuts3: dict[str, str] = field(default_factory=dict)

    # Country-level majority-vote fallback for countries where NUTS1/NUTS2
    # are unanimous but NUTS3 has a dominant winner (e.g. MT → MT0/MT00/MT001)
    country_fallback: dict[str, dict] = field(default_factory=dict)

    # NUTS region names: nuts_id -> name_latn
    nuts_names: dict[str, str] = field(default_factory=dict)

    # Outward-code index for lookup Tier 3.5 (UK): (country_code, outward) ->
    # (nuts3, agreement_ratio). Built from lookup by majority vote at load time.
    outward_lookup: dict[tuple[str, str], tuple[str, float]] = field(default_factory=dict)

    # Staleness tracking
    stale: bool = False
    loaded_at: str = ""

    @property
    def is_default(self) -> bool:
        return self.version == settings.nuts_version

    def clear(self) -> None:
        self.lookup.clear()
        self.estimates.clear()
        self.nuts_names.clear()
        self.outward_lookup.clear()
        self.stale = False


_datasets: dict[str, Dataset] = {}

# Protects against concurrent reload
_data_lock = threading.Lock()

load_territories()


def normalize_postal_code(code: str) -> str:
    """Normalize a postal code by removing spaces, dashes, and uppercasing.

    European postal codes use varied formats (PL: 00-950, SE: 111 22, UK: SW1A 1AA).
    Stripping all non-alphanumeric characters ensures consistent matching.
    """
    return re.sub(r"[^A-Za-z0-9]", "", code.strip()).upper()


def normalize_country(country_code: str) -> str:
    """Normalize a country code: uppercase + map non-canonical aliases.

    GR → EL  (ISO vs GISCO convention)
    GB → UK  (ISO vs NSPL/internal convention)
    """
    cc = country_code.strip().upper()
    if cc == "GR":
        return "EL"
    if cc == "GB":
        return "UK"
    return cc


def dataset(version: str | None = None) -> Dataset:
    """The dataset for a served NUTS version (default: the server's default)."""
    version = version or settings.nuts_version
    ds = _datasets.get(version)
    if ds is None:
        ds = _datasets.setdefault(version, Dataset(version))
    return ds


def _dataset_for(country_code: str, version: str | None) -> Dataset:
    """Dataset answering for a normalised country code in the requested version."""
    return dataset() if country_code == "UK" else dataset(version)


def get_lookup_table(version: str | None = None) -> dict[tuple[str, str], str]:
    return dataset(version).lookup


def get_estimates_table(version: str | None = None) -> dict[tuple[str, str], dict]:
    return dataset(version).estimates


def get_loaded_countries(version: str | None = None) -> set[str]:
    """Return the set of country codes that have data loaded.

    Includes estimate-only countries (e.g. AL): countries present solely in
    the estimates table with no TERCET file and no fallback entry.
    """
    ds = dataset(version)
    countries = (
        set(ds.prefix_index)
        | {cc for cc, _ in ds.estimates}
        | set(ds.single_nuts3)
        | territory_iso_codes()
        | set(AL_SUPPORTED)
    )
    if "UK" in dataset().prefix_index:
        countries.add("UK")
    return countries


def get_data_stale() -> bool:
    """True if any served version is running on stale or incomplete data."""
    return any(dataset(v).stale for v in settings.nuts_versions)


def get_data_loaded_at(version: str | None = None) -> str:
    return dataset(version).loaded_at


def get_extra_source_count() -> int:
    return len(settings.extra_source_urls)


def get_nuts_names(version: str | None = None) -> dict[str, str]:
    return dataset(version).nuts_names


def _infer_country_from_url(url: str) -> str:
    """Extract country code from a TERCET-style filename (e.g. pc2025_AT_...).

    Returns uppercase 2-letter code, or empty string if not found.
    """
    m = re.search(r"pc\d{4}_([A-Z]{2})_", url)
    return m.group(1) if m else ""


def _extra_sources_for(version: str) -> list[str]:
    """Extra source URLs whose codes belong to `version`.

    A NUTS-YYYY tag in the filename decides. An untagged source goes to the
    default version only: loading it everywhere would mix classifications.
    """
    out = []
    for url in settings.extra_source_urls:
        m = re.search(r"NUTS-(\d{4})", url.rsplit("/", 1)[-1])
        if (m.group(1) if m else settings.nuts_version) == version:
            out.append(url)
    return out


def _extra_sources_hash(version: str) -> str:
    """SHA-256 hash of the version's joined extra source URLs (16 hex chars).

    Returns empty string when no extra sources are configured.
    """
    urls = _extra_sources_for(version)
    if not urls:
        return ""
    joined = ",".join(urls)
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def _nspl_config_hash(version: str) -> str:
    """SHA-256 hash (16 hex chars) of the UK/NSPL configuration.

    Returns empty string when NSPL is unconfigured, so a TERCET-only deployment's
    cache stays valid. Enabling, disabling, or changing PC2NUTS_NSPL_URL /
    PC2NUTS_UK_ITL_LOOKUP_URL changes the hash, busting the fast-path cache so UK
    rows are added (or dropped) on the next load instead of after TTL expiry.
    Always empty for a non-default version, which holds no UK rows: changing the
    default version therefore also rebuilds both caches.
    """
    if version != settings.nuts_version:
        return ""
    if not settings.nspl_url and not settings.uk_itl_lookup_url:
        return ""
    joined = settings.nspl_url + "|" + settings.uk_itl_lookup_url
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def _load_extra_sources(ds: Dataset, client: httpx.Client, cache_dir: Path, *, deadline: float = 0) -> int:
    """Download and parse extra data source ZIPs. Returns total entries written."""
    total = 0

    for url in _extra_sources_for(ds.version):
        # Validate URL scheme and extension
        if not url.lower().startswith(("http://", "https://")):
            logger.warning("Skipping extra source with invalid scheme: %s", url)
            continue
        if not url.lower().endswith(".zip"):
            logger.warning("Skipping extra source (not a .zip URL): %s", url)
            continue

        cc = _infer_country_from_url(url)
        if not cc:
            logger.info("No country code in URL filename %s, will rely on CSV COUNTRY_CODE column", url)

        count = _download_and_parse_zip(ds, client, url, cc, cache_dir, overwrite=True, deadline=deadline)
        if count > 0:
            logger.info("Extra source %s: loaded %d entries (overwrite mode)", url, count)
        else:
            logger.warning("Extra source %s: no entries loaded", url)
        total += count

    return total


@contextmanager
def _db_connection(path: Path, *, readonly: bool = True):
    """Open a SQLite connection and ensure it is closed on exit."""
    if readonly:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(str(path))
    try:
        yield con
    finally:
        con.close()


def _read_db_created_at(db: Path) -> str:
    """Read the created_at timestamp from the DB metadata table."""
    try:
        with _db_connection(db) as con:
            row = con.execute("SELECT value FROM metadata WHERE key = 'created_at'").fetchone()
        return row[0] if row else ""
    except sqlite3.Error:
        return ""


def _discover_zip_urls(client: httpx.Client, base_url: str) -> list[str]:
    """Try to discover ZIP file URLs from the TERCET directory listing."""
    urls: list[str] = []
    try:
        # Capped like every other fetch: this one runs first on a cold cache, so
        # an unbounded listing here would exhaust the worker before any of the
        # capped ZIP downloads got a chance to.
        resp = _get_capped(client, base_url, limit_bytes=_max_download_bytes(), timeout=30)
        resp.raise_for_status()
        # Parse href attributes pointing to .zip files
        for match in re.finditer(r'href="([^"]*\.zip)"', resp.text):
            href = match.group(1)
            if href.startswith("http"):
                urls.append(href)
            else:
                urls.append(base_url.rstrip("/") + "/" + href.lstrip("/"))
    except (httpx.RequestError, httpx.HTTPStatusError, DownloadTooLarge) as exc:
        logger.debug("Could not fetch directory listing from %s: %s", base_url, exc)
    return urls


# Postal code vintages published for each NUTS version, most likely first.
_PC_YEARS = {"2024": ("2025", "2024", "2023", "2020"), "2027": ("2026", "2027", "2028")}


def _guess_zip_urls_for_country(base_url: str, country_code: str, nuts_version: str):
    """Yield candidate ZIP URLs for a single country, most likely first."""
    base = base_url.rstrip("/")
    for pc_year in _PC_YEARS[nuts_version]:
        for version in ("v1.0", "v2.0", "v3.0", "v4.0"):
            yield f"{base}/pc{pc_year}_{country_code}_NUTS-{nuts_version}_{version}.zip"


def _sniff_dialect(text: str) -> csv.Dialect | None:
    """Detect CSV dialect (delimiter + quotechar) using csv.Sniffer."""
    sample = "\n".join(text.split("\n", 10)[:10])
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        return None


def _apply_rows(ds: Dataset, rows: list[tuple[tuple[str, str], str]], *, overwrite: bool) -> int:
    """Write parsed (key, nuts3) rows into ds.lookup. Returns the number of new keys."""
    count = 0
    for key, nuts3 in rows:
        if overwrite:
            # Last-write-wins: extra sources overwrite TERCET data
            is_new = key not in ds.lookup
            ds.lookup[key] = nuts3
            if is_new:
                count += 1
        elif key not in ds.lookup:
            # First-write-wins: discovery-phase data takes priority
            ds.lookup[key] = nuts3
            count += 1
    return count


def _tercet_key(cc: str, raw: str) -> str:
    """Lookup key for a postal code as TERCET writes it.

    The NUTS-2027 files pad IE routing keys and MT locality prefixes with
    placeholders ("A75 XXXX", "ATD 0000"). User input is reduced to the bare
    key by the country's tercet_map, so the file side must be reduced too.
    """
    from app.postal_patterns import POSTAL_PATTERNS, _apply_tercet_map

    code = normalize_postal_code(raw)
    tercet_map = (POSTAL_PATTERNS.get(cc) or {}).get("tercet_map", "")
    # The other rules add to the code or drop part of it on purpose (LV prefix,
    # UK outward) and describe user input only; the files already carry the key.
    if tercet_map.startswith("truncate:") or tercet_map == "keep_alpha":
        return _apply_tercet_map(code, tercet_map)
    return code


def _parse_csv_rows(text: str, country_code: str, nuts_version: str) -> list[tuple[tuple[str, str], str]]:
    """Parse CSV/TSV content into (key, nuts3) rows without touching any dataset.

    Raises whatever the csv module raises on malformed input; callers apply
    the rows only once a whole file has parsed, so a rejected file leaves no
    partial rows behind.
    """
    rows: list[tuple[tuple[str, str], str]] = []
    skipped = 0

    dialect = _sniff_dialect(text)
    if dialect is not None:
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    else:
        # Fallback heuristic for delimiter only
        first_line = text.split("\n", 1)[0]
        delimiter = "\t" if "\t" in first_line else ";" if ";" in first_line else ","
        reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    fieldnames = [f.strip().upper() for f in (reader.fieldnames or [])]

    # Find the postal code column
    pc_col = None
    for candidate in ("CODE", "PC", "POSTAL_CODE", "POSTCODE", "PC_FMT"):
        if candidate in fieldnames:
            pc_col = candidate
            break

    # Find the NUTS3 column — prefer current version, never fall back to old versions
    nuts3_col = None
    for candidate in (f"NUTS3_{nuts_version}", "NUTS3", "NUTS_ID", "NUTS"):
        if candidate in fieldnames:
            nuts3_col = candidate
            break

    if pc_col is None or nuts3_col is None:
        logger.warning(
            "Could not identify columns in file for %s. Headers found: %s (need postal code + NUTS3 column)",
            country_code,
            fieldnames,
        )
        return rows

    # Detect optional COUNTRY_CODE column
    cc_col = None
    for candidate in ("COUNTRY_CODE", "CC", "CNTR_CODE"):
        if candidate in fieldnames:
            cc_col = candidate
            break

    # Map back to original-case field names from DictReader
    orig_fields = list(reader.fieldnames or [])
    pc_orig = orig_fields[fieldnames.index(pc_col)]
    nuts3_orig = orig_fields[fieldnames.index(nuts3_col)]
    cc_orig = orig_fields[fieldnames.index(cc_col)] if cc_col else None

    if not country_code and cc_col is None:
        logger.warning("No country code available (not in URL or CSV columns), skipping file")
        return rows

    for row in reader:
        pc = row.get(pc_orig, "")
        nuts3 = row.get(nuts3_orig, "").strip()
        if not pc or not nuts3:
            continue
        # Validate NUTS3 code format
        if not _NUTS3_RE.match(nuts3):
            skipped += 1
            continue
        # Resolve country code: per-row CSV column takes priority, then function param
        row_cc = row.get(cc_orig, "").strip().upper() if cc_orig else ""
        cc = row_cc if row_cc else country_code.upper()
        rows.append(((cc, _tercet_key(cc, pc)), nuts3))

    if skipped:
        logger.warning("Skipped %d rows with invalid NUTS3 codes for %s", skipped, country_code)
    return rows


# Describe the wire body, not the buffered copy we hand back.
_WIRE_HEADERS = frozenset({"content-length", "content-encoding", "transfer-encoding"})


class DownloadTooLarge(Exception):
    """A remote body exceeded the configured size ceiling and was abandoned."""


def _max_download_bytes() -> int:
    return settings.max_download_mb * 1024 * 1024


def _get_capped(
    client: httpx.Client,
    url: str,
    *,
    limit_bytes: int,
    headers: dict[str, str] | None = None,
    timeout: float = 60,
) -> httpx.Response:
    """GET `url`, buffering at most `limit_bytes` of body.

    Every remote body we fetch (TERCET zips, NSPL, the names CSV, the ITL
    override) is read into memory whole, so an upstream that turns hostile or
    simply misbehaves could otherwise exhaust the worker. Streaming lets us stop
    at the ceiling instead of after the damage.

    Returns a Response carrying the buffered bytes, so callers keep reading
    .status_code / .headers / .content unchanged. Raises DownloadTooLarge as
    soon as the declared or actual length passes the limit.
    """
    with client.stream("GET", url, headers=headers or {}, timeout=timeout, follow_redirects=True) as resp:
        declared = resp.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit_bytes:
            raise DownloadTooLarge(f"{url}: Content-Length {declared} exceeds {limit_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_bytes():
            total += len(chunk)
            if total > limit_bytes:
                raise DownloadTooLarge(f"{url}: body exceeds {limit_bytes} bytes")
            chunks.append(chunk)
        # content-length/-encoding describe the wire body, which iter_bytes has
        # already decoded; carrying them onto the buffered copy would misdescribe it.
        kept = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in _WIRE_HEADERS]
        status = resp.status_code
        # Carry the request across so callers can still use raise_for_status().
        request = resp.request
    return httpx.Response(status, headers=kept, content=b"".join(chunks), request=request)


def _download_zip_conditional(client: httpx.Client, url: str, cached_meta: dict) -> httpx.Response:
    """Download with conditional-GET headers; returns a buffered httpx.Response.

    cached_meta keys: 'etag' and 'last_modified' (either may be absent). The
    caller handles 200 (re-parse), 304 (keep cache), and error statuses. Applies
    to both TERCET and NSPL so an unchanged upstream ZIP is not re-fetched.

    Raises DownloadTooLarge when the body passes PC2NUTS_MAX_DOWNLOAD_MB.
    """
    headers = {}
    if cached_meta.get("etag"):
        headers["If-None-Match"] = cached_meta["etag"]
    if cached_meta.get("last_modified"):
        headers["If-Modified-Since"] = cached_meta["last_modified"]
    return _get_capped(client, url, limit_bytes=_max_download_bytes(), headers=headers, timeout=60)


def _download_zip(client: httpx.Client, url: str) -> bytes | None:
    """Download a ZIP with one retry on transient network errors.

    Returns raw bytes on success, None on failure or 404.
    """
    for attempt in range(2):
        try:
            resp = _get_capped(client, url, limit_bytes=_max_download_bytes(), timeout=60)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.content
        except DownloadTooLarge as exc:
            logger.warning("Refusing oversized download: %s", exc)
            return None
        except httpx.HTTPStatusError:
            return None
        except httpx.RequestError as exc:
            if attempt == 0:
                logger.debug("Transient error downloading %s, retrying: %s", url, exc)
                time.sleep(2)
            else:
                logger.warning("Failed to download %s after 2 attempts: %s", url, exc)
    return None


# What the stdlib zip/csv parsers raise on broken or hostile input that still
# passes zipfile.is_zipfile(): over-long CSV fields (csv.Error), encrypted
# members (RuntimeError), unsupported compression (NotImplementedError),
# truncated streams (EOFError) and bad member data (ValueError).
_UPSTREAM_PARSE_ERRORS = (
    zipfile.BadZipFile,
    csv.Error,
    RuntimeError,
    NotImplementedError,
    EOFError,
    ValueError,
)


def _write_atomic(path: Path, content: bytes) -> None:
    """Write via a uniquely named temp file and rename, so workers sharing the
    cache dir never read a half-written file. Not PID-based: workers in separate
    containers on one cache volume can share a PID."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(content)
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _download_and_parse_zip(
    ds: Dataset,
    client: httpx.Client,
    url: str,
    country_code: str,
    cache_dir: Path,
    *,
    overwrite: bool = False,
    deadline: float = 0,
) -> int:
    """Download a single ZIP, extract CSVs, parse them. Returns row count."""
    if deadline and time.monotonic() > deadline:
        logger.warning("Startup timeout reached, skipping download of %s", url)
        return 0
    filename = url.rsplit("/", 1)[-1]
    cached = cache_dir / filename

    content: bytes | None = None

    if cached.exists():
        # Every worker loads at startup from the same cache dir, so another one
        # may delete the file (expired or corrupt) between any two of these calls.
        try:
            # Check cache TTL — re-download if older than 30 days
            age = time.time() - cached.stat().st_mtime
            if age > settings.db_cache_ttl_days * 86400:
                logger.info("Cache expired for %s (%.0f days old), re-downloading", cached.name, age / 86400)
                cached.unlink(missing_ok=True)
            else:
                content = cached.read_bytes()
                # Validate cached file is a real ZIP
                if not zipfile.is_zipfile(io.BytesIO(content)):
                    logger.warning("Corrupt cached file %s, deleting and re-downloading", cached.name)
                    cached.unlink(missing_ok=True)
                    content = None
                else:
                    logger.info("Using cached file %s", cached)
        except FileNotFoundError:
            logger.info("Cached file %s removed by another worker, re-downloading", cached.name)
            content = None

    if content is None:
        logger.info("Downloading %s", url)
        content = _download_zip(client, url)
        if content is None:
            return 0
        # Validate before caching
        if not zipfile.is_zipfile(io.BytesIO(content)):
            logger.warning("Downloaded file from %s is not a valid ZIP, skipping", url)
            return 0
        try:
            _write_atomic(cached, content)
        except OSError as exc:
            logger.error("Failed to cache %s: %s", cached, exc)

    staged: list[tuple[tuple[str, str], str]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            for name in zf.namelist():
                if name.lower().endswith((".csv", ".tsv", ".txt")):
                    file_size = zf.getinfo(name).file_size
                    if file_size > _MAX_UNCOMPRESSED_SIZE:
                        logger.warning(
                            "Skipping %s in %s: uncompressed size %d bytes exceeds limit",
                            name,
                            url,
                            file_size,
                        )
                        continue
                    raw = zf.read(name)
                    # Try common encodings; latin-1 always succeeds so no else needed
                    for enc in ("utf-8-sig", "utf-8", "latin-1"):
                        try:
                            text = raw.decode(enc)
                            break
                        except UnicodeDecodeError:
                            continue
                    staged += _parse_csv_rows(text, country_code, ds.version)
    except _UPSTREAM_PARSE_ERRORS as exc:
        # Drop the cached copy so a restart re-downloads instead of failing on
        # the same file for the rest of the cache TTL.
        logger.warning("Unusable ZIP from %s (%s); discarding cached copy", url, exc)
        cached.unlink(missing_ok=True)
        return 0
    # Apply only once every member parsed: a file rejected half-way must not
    # leave some of its rows in place (that would also hide the country from
    # the carry-forward of an incomplete rebuild).
    return _apply_rows(ds, staged, overwrite=overwrite)


def _parse_nspl_csv(ds: Dataset, text: str, lad_to_itl3: dict[str, str]) -> int:
    """Parse one NSPL CSV: postcode (pcds) + LAD (lad25cd) → ITL3 TL code.

    NSPL's own ``itl`` column holds ONS GSS entity codes, not the Eurostat ``TL``
    codes we emit — so we resolve via the LAD instead: each live postcode's LAD is
    translated to its ITL3 code through ``lad_to_itl3`` (see app.uk_itl). Only live
    postcodes (blank DOTERM) are kept; rows whose LAD is unmapped are skipped.
    Returns the number of rows added to ds.lookup.
    """
    reader = csv.DictReader(io.StringIO(text))
    fieldnames = [f.strip().upper() for f in (reader.fieldnames or [])]
    orig = list(reader.fieldnames or [])

    def find(candidates: tuple[str, ...]) -> str | None:
        for c in candidates:
            if c in fieldnames:
                return orig[fieldnames.index(c)]
        return None

    pc_col = find(("PCDS", "PCD8", "PCD7"))
    lad_col = find(("LAD25CD", "LAD24CD", "LAD23CD", "LAD21CD", "OSLAUA"))
    doterm_col = find(("DOTERM",))
    if not pc_col or not lad_col:
        return 0

    count = 0
    for row in reader:
        if doterm_col and (row.get(doterm_col) or "").strip():
            continue
        pc = row.get(pc_col, "")
        lad = (row.get(lad_col) or "").strip().upper()
        itl3 = lad_to_itl3.get(lad)
        if not pc or not itl3:
            continue
        key = ("UK", normalize_postal_code(pc))
        if key not in ds.lookup:
            ds.lookup[key] = itl3
            count += 1
    return count


def _parse_nspl_zip(ds: Dataset, content: bytes, lad_to_itl3: dict[str, str]) -> int:
    """Parse NSPL ZIP bytes and load live UK postcode → ITL3 rows into ds.lookup.

    Returns the number of rows added. Raises zipfile.BadZipFile for invalid input.
    """
    total = 0
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        for name in zf.namelist():
            # NSPL ships the postcode data as per-area "NSPL*.csv" files under
            # Data/multi_csv/; other bundled CSVs (user guide, code lookups) lack
            # the pcds/lad columns and _parse_nspl_csv returns 0 for them.
            if not name.lower().endswith(".csv") or "nspl" not in name.lower():
                continue
            file_size = zf.getinfo(name).file_size
            if file_size > _MAX_NSPL_UNCOMPRESSED_SIZE:
                logger.warning(
                    "Skipping %s: uncompressed size %d exceeds NSPL limit %d",
                    name,
                    file_size,
                    _MAX_NSPL_UNCOMPRESSED_SIZE,
                )
                continue
            raw = zf.read(name)
            for enc in ("utf-8-sig", "utf-8", "latin-1"):
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            total += _parse_nspl_csv(ds, text, lad_to_itl3)
    return total


def _load_nspl(
    ds: Dataset, client: httpx.Client, url: str, cache_dir: Path, lad_to_itl3: dict[str, str]
) -> int:
    """Fetch the NSPL ZIP and load UK postcode → ITL3 entries into ds.lookup.

    Returns the number of rows added. Returns 0 when url is empty. An NSPL
    failure must never block TERCET-only operation, so on a fetch/parse failure
    the previously-cached nspl.zip is reused when present (a transient ONS outage
    must not silently drop UK support for a configured deployment). Terminated
    postcodes (non-blank DOTERM) are filtered out. UK registers in the loaded
    country set automatically because its rows land in ds.lookup.
    """
    if not url:
        return 0
    cache_path = cache_dir / "nspl.zip"
    try:
        resp = _download_zip_conditional(client, url, {})
        if resp.status_code == 304:
            # Unchanged upstream — reload from the cached copy if we have one.
            return _load_nspl_from_cache(ds, cache_path, lad_to_itl3)
        resp.raise_for_status()
        content = resp.content
        if not zipfile.is_zipfile(io.BytesIO(content)):
            logger.warning("NSPL response from %s is not a valid ZIP", url)
            return _load_nspl_from_cache(ds, cache_path, lad_to_itl3)
        try:
            _write_atomic(cache_path, content)
        except OSError as exc:
            logger.warning("Failed to cache NSPL ZIP: %s", exc)
        total = _parse_nspl_zip(ds, content, lad_to_itl3)
        logger.info("NSPL loaded: %d live UK postcodes", total)
        return total
    except (httpx.HTTPError, DownloadTooLarge, OSError, *_UPSTREAM_PARSE_ERRORS) as exc:
        logger.warning("NSPL fetch failed (%s); trying cached copy", exc)
        return _load_nspl_from_cache(ds, cache_path, lad_to_itl3)


def _load_nspl_from_cache(ds: Dataset, cache_path: Path, lad_to_itl3: dict[str, str]) -> int:
    """Load UK rows from a previously-cached nspl.zip. Returns 0 if unavailable."""
    if not cache_path.is_file():
        return 0
    try:
        content = cache_path.read_bytes()
        if not zipfile.is_zipfile(io.BytesIO(content)):
            return 0
        total = _parse_nspl_zip(ds, content, lad_to_itl3)
        logger.info("NSPL loaded from cache: %d live UK postcodes", total)
        return total
    except (OSError, *_UPSTREAM_PARSE_ERRORS) as exc:
        logger.warning("Cached NSPL ZIP unusable: %s", exc)
        return 0


def _db_path(version: str | None = None) -> Path:
    """Return the path for the SQLite cache DB, scoped by NUTS version."""
    return Path(settings.data_dir) / f"postalcode2nuts_NUTS-{version or settings.nuts_version}.db"


def _db_is_valid(db: Path, version: str) -> bool:
    """Check if the SQLite cache DB exists, matches current version, and is fresh."""
    if not db.is_file():
        return False
    try:
        with _db_connection(db) as con:
            cur = con.execute("SELECT key, value FROM metadata")
            meta = dict(cur.fetchall())
        if meta.get("nuts_version") != version:
            logger.info("DB cache version mismatch, will rebuild")
            return False
        if int(meta.get("entry_count", "0")) == 0:
            logger.info("DB cache is empty, will rebuild")
            return False
        created = datetime.fromisoformat(meta["created_at"])
        age_days = (datetime.now(timezone.utc) - created).total_seconds() / 86400
        if meta.get("partial") == "1" and age_days * 24 >= settings.db_partial_retry_hours:
            logger.info("DB cache is from an incomplete rebuild (%.1f h old), will retry", age_days * 24)
            return False
        if age_days > settings.db_cache_ttl_days:
            logger.info("DB cache expired (%.0f days old), will rebuild", age_days)
            return False
        # Check if extra sources configuration changed
        stored_hash = meta.get("extra_sources_hash", "")
        if stored_hash != _extra_sources_hash(version):
            logger.info("Extra sources configuration changed, will rebuild")
            return False
        # Check if NSPL / ITL-names configuration changed (enable/disable/URL swap)
        if meta.get("nspl_config_hash", "") != _nspl_config_hash(version):
            logger.info("NSPL configuration changed, will rebuild")
            return False
        return True
    except (sqlite3.Error, KeyError, ValueError) as exc:
        logger.info("DB cache unusable (%s), will rebuild", exc)
        return False


def _load_estimates_from_db(ds: Dataset, db: Path) -> bool:
    """Load pre-computed estimates from the DB. Graceful if table is missing."""
    try:
        with _db_connection(db) as con:
            # Check if estimates table exists
            cur = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='estimates'")
            if cur.fetchone() is None:
                return False
            rows = con.execute(
                "SELECT country_code, postal_code, nuts3, nuts2, nuts1, "
                "nuts3_confidence, nuts2_confidence, nuts1_confidence FROM estimates"
            ).fetchall()
        if not rows:
            return False
        for cc, pc, n3, n2, n1, c3, c2, c1 in rows:
            ds.estimates[(cc, pc)] = {
                "nuts3": n3,
                "nuts2": n2,
                "nuts1": n1,
                "nuts3_confidence": c3,
                "nuts2_confidence": c2,
                "nuts1_confidence": c1,
            }
        logger.info("Loaded %d estimates from SQLite cache %s", len(rows), db.name)
        return True
    except sqlite3.Error as exc:
        logger.warning("Failed to load estimates from DB: %s", exc)
        return False


def parse_estimates_from_text(text: str) -> tuple[dict[tuple[str, str], dict], int]:
    """Parse an estimates CSV from a string into a fresh dict.

    Returns (parsed_dict, skipped_count). Rows with unknown confidence labels
    are counted in skipped_count and not included in the dict. Used both by
    _load_estimates_from_csv (file path) and app.estimates_refresh (HTTP body).
    """
    out: dict[tuple[str, str], dict] = {}
    skipped = 0
    reader = csv.DictReader(io.StringIO(text.removeprefix("﻿")))
    for row in reader:
        cc = row["COUNTRY_CODE"].strip().upper()
        pc = normalize_postal_code(row["POSTAL_CODE"])
        n3 = row["ESTIMATED_NUTS3"].strip()
        n2 = row["ESTIMATED_NUTS2"].strip()
        n1 = row["ESTIMATED_NUTS1"].strip()
        label = row["CONFIDENCE"].strip().lower()
        conf = settings.confidence_map.get(label)
        if conf is None:
            skipped += 1
            continue
        out[(cc, pc)] = {
            "nuts3": n3,
            "nuts2": n2,
            "nuts1": n1,
            "nuts3_confidence": conf["nuts3"],
            "nuts2_confidence": conf["nuts2"],
            "nuts1_confidence": conf["nuts1"],
        }
    return out, skipped


def _load_estimates_from_csv(ds: Dataset, csv_path: Path) -> bool:
    """Load pre-computed estimates from a file into the live in-memory dict."""
    if not csv_path.is_file():
        return False
    try:
        text = csv_path.read_text(encoding="utf-8-sig")
        parsed, skipped = parse_estimates_from_text(text)
    except (OSError, KeyError, ValueError, csv.Error) as exc:
        logger.warning("Failed to load estimates from CSV: %s", exc)
        return False
    ds.estimates.update(parsed)
    if skipped:
        logger.warning("Skipped %d estimate rows with unknown confidence labels", skipped)
    if parsed:
        logger.info("Loaded %d estimates from %s", len(parsed), csv_path)
    return len(parsed) > 0


def _revalidate_estimates(ds: Dataset) -> int:
    """Remove estimates that now have exact matches and warn about inconsistencies.

    Mutates ds.estimates in place, so only call it while no request is being
    served (startup); runtime swaps go through publish_estimates().
    Returns count removed.
    """
    return _drop_exact_matches(ds, ds.estimates)


def publish_estimates(new_table: dict, version: str | None = None) -> int:
    """Replace the served estimates table while requests are in flight.

    The new table is filtered off to the side and published with a single
    reference rebind, so a concurrent reader sees either the whole old table
    or the whole new one, never one that changes while it iterates.
    Returns the size of the published table.
    """
    ds = dataset(version)
    table = dict(new_table)
    _drop_exact_matches(ds, table)
    with _data_lock:
        ds.estimates = table
    return len(table)


def _drop_exact_matches(ds: Dataset, table: dict) -> int:
    to_remove = []
    inconsistent = 0
    for key, est in table.items():
        exact = ds.lookup.get(key)
        if exact is not None:
            to_remove.append(key)
            # Warn if the estimate pointed to a different NUTS3 than the exact match
            if est["nuts3"] != exact:
                inconsistent += 1
    for key in to_remove:
        del table[key]
    if to_remove:
        logger.info("Removed %d estimates that now have exact TERCET matches", len(to_remove))
    if inconsistent:
        logger.warning(
            "%d removed estimates had NUTS3 codes inconsistent with current exact data "
            "(estimates CSV may need updating)",
            inconsistent,
        )
    return len(to_remove)


def _download_nuts_names(ds: Dataset, client: httpx.Client) -> int:
    """Download NUTS region names CSV from GISCO and populate ds.nuts_names.

    Returns the number of names loaded, or 0 on failure.
    """
    url = f"https://gisco-services.ec.europa.eu/distribution/v2/nuts/csv/NUTS_AT_{ds.version}.csv"
    try:
        resp = _get_capped(client, url, limit_bytes=_max_download_bytes(), timeout=30)
        resp.raise_for_status()
    except (httpx.RequestError, httpx.HTTPStatusError, DownloadTooLarge) as exc:
        logger.warning("Failed to download NUTS names from %s: %s", url, exc)
        return 0

    text = resp.text
    reader = csv.DictReader(io.StringIO(text))
    fieldnames = [f.strip().upper() for f in (reader.fieldnames or [])]
    orig_fields = list(reader.fieldnames or [])

    # Find NUTS_ID and NAME_LATN columns
    nuts_id_col = None
    name_col = None
    for candidate in ("NUTS_ID", "NUTS_CODE", "CODE"):
        if candidate in fieldnames:
            nuts_id_col = orig_fields[fieldnames.index(candidate)]
            break
    for candidate in ("NAME_LATN", "NUTS_NAME", "NAME"):
        if candidate in fieldnames:
            name_col = orig_fields[fieldnames.index(candidate)]
            break

    if nuts_id_col is None or name_col is None:
        logger.warning("NUTS names CSV missing expected columns. Headers: %s", fieldnames)
        return 0

    count = 0
    try:
        for row in reader:
            nuts_id = (row.get(nuts_id_col) or "").strip()
            name = (row.get(name_col) or "").strip()
            if nuts_id and name:
                ds.nuts_names[nuts_id] = name
                count += 1
    except csv.Error as exc:
        logger.warning("NUTS names CSV from %s unparseable after %d rows: %s", url, count, exc)

    logger.info("Loaded %d NUTS region names from %s", count, url)
    return count


def _load_uk_itl_bridge(ds: Dataset, client: httpx.Client) -> dict[str, str]:
    """Load the LAD→ITL3 bridge and merge ITL region names into ds.nuts_names.

    Uses the bundled ONS map (app/uk_lad_itl.csv) by default; if
    PC2NUTS_UK_ITL_LOOKUP_URL is set, fetches a refreshed export in the same
    shape and falls back to the bundle on any error. Returns the LAD→ITL3 map
    (empty only if both bundle and override are unusable).
    """
    from app import uk_itl

    lad_to_itl3: dict[str, str] = {}
    itl_names: dict[str, str] = {}
    url = settings.uk_itl_lookup_url
    if url:
        try:
            resp = _get_capped(client, url, limit_bytes=_max_download_bytes(), timeout=30)
            resp.raise_for_status()
            lad_to_itl3, itl_names = uk_itl.parse_lad_itl(resp.text)
        except (httpx.HTTPError, DownloadTooLarge, csv.Error) as exc:
            logger.warning("UK ITL lookup override failed (%s); using bundled map", exc)
    if not lad_to_itl3:
        lad_to_itl3, itl_names = uk_itl.load_bundled()
    # ITL region names join into the shared NUTS names table (TL codes resolve
    # via the same _resolve_names path; truncation gives ITL2/ITL1).
    ds.nuts_names.update(itl_names)
    logger.info("UK ITL bridge: %d LADs, %d ITL names", len(lad_to_itl3), len(itl_names))
    return lad_to_itl3


def _load_nuts_names_from_db(ds: Dataset, db: Path) -> bool:
    """Load NUTS region names from SQLite cache. Graceful if table is missing."""
    try:
        with _db_connection(db) as con:
            cur = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='nuts_names'")
            if cur.fetchone() is None:
                return False
            rows = con.execute("SELECT nuts_id, name_latn FROM nuts_names").fetchall()
        if not rows:
            return False
        for nuts_id, name in rows:
            ds.nuts_names[nuts_id] = name
        logger.info("Loaded %d NUTS region names from SQLite cache %s", len(rows), db.name)
        return True
    except sqlite3.Error as exc:
        logger.warning("Failed to load NUTS names from DB: %s", exc)
        return False


def _resolve_names(ds: Dataset, nuts1: str, nuts2: str, nuts3: str) -> dict:
    """Return a dict with nuts1_name, nuts2_name, nuts3_name from ds.nuts_names."""
    return {
        "nuts1_name": ds.nuts_names.get(nuts1),
        "nuts2_name": ds.nuts_names.get(nuts2),
        "nuts3_name": ds.nuts_names.get(nuts3),
    }


def _build_prefix_index(ds: Dataset) -> None:
    """Build a prefix index over all TERCET codes for runtime estimation."""
    ds.prefix_index.clear()
    for (cc, pc), nuts3 in ds.lookup.items():
        if cc not in ds.prefix_index:
            ds.prefix_index[cc] = {}
        idx = ds.prefix_index[cc]
        # Index all prefixes from length 1 to len(pc)-1
        for length in range(1, len(pc)):
            prefix = pc[:length]
            if prefix not in idx:
                idx[prefix] = []
            idx[prefix].append(nuts3)
    ds.sorted_codes.clear()
    for cc, pc in ds.lookup:
        ds.sorted_codes.setdefault((cc, len(pc)), []).append(pc)
    for codes in ds.sorted_codes.values():
        codes.sort()
    total_prefixes = sum(len(v) for v in ds.prefix_index.values())
    logger.info("Built prefix index: %d prefixes across %d countries", total_prefixes, len(ds.prefix_index))

    # Detect countries with a single NUTS3 region (e.g. LI → LI000)
    ds.single_nuts3.clear()
    country_nuts3: dict[str, set[str]] = {}
    for (cc, _pc), nuts3 in ds.lookup.items():
        country_nuts3.setdefault(cc, set()).add(nuts3)
    for cc, nuts3_set in country_nuts3.items():
        if len(nuts3_set) == 1:
            ds.single_nuts3[cc] = next(iter(nuts3_set))
    # Merge in countries Eurostat treats as a single nationwide unit but for which
    # no TERCET file is published (e.g. ME → ME000).
    for cc, nuts3 in settings.single_nuts3_fallback.items():
        ds.single_nuts3.setdefault(cc, nuts3)
    if ds.single_nuts3:
        logger.info("Single-NUTS3 countries: %s", ", ".join(sorted(ds.single_nuts3)))

    # Country-level majority-vote fallback for countries NOT in ds.single_nuts3
    # where NUTS1 and NUTS2 are unanimous but NUTS3 has a dominant winner
    ds.country_fallback.clear()
    caps = settings.approximate_confidence_caps
    for cc, nuts3_set in country_nuts3.items():
        if cc in ds.single_nuts3:
            continue
        nuts1_set = {n[:3] for n in nuts3_set}
        nuts2_set = {n[:4] for n in nuts3_set}
        if len(nuts1_set) != 1 or len(nuts2_set) != 1:
            continue
        # Count postal codes per NUTS3 to find dominant region
        nuts3_counts: Counter[str] = Counter()
        for (c, _), n3 in ds.lookup.items():
            if c == cc:
                nuts3_counts[n3] += 1
        total = sum(nuts3_counts.values())
        if total == 0:
            continue
        winner, winner_count = nuts3_counts.most_common(1)[0]
        ratio = winner_count / total
        ds.country_fallback[cc] = {
            "nuts1": next(iter(nuts1_set)),
            "nuts1_confidence": 1.0,
            "nuts2": next(iter(nuts2_set)),
            "nuts2_confidence": 1.0,
            "nuts3": winner,
            "nuts3_confidence": round(min(ratio, caps["nuts3"]), 2),
        }
    if ds.country_fallback:
        logger.info(
            "Country-level fallback: %s",
            ", ".join(f"{cc}→{v['nuts3']}" for cc, v in sorted(ds.country_fallback.items())),
        )


def _build_outward_index(ds: Dataset, country_code: str) -> None:
    """Populate ds.outward_lookup for one country by majority vote per outward code.

    Outward = the full normalised postcode minus its last three characters (UK
    convention). Codes shorter than four characters are skipped (no meaningful
    split). Used by lookup Tier 3.5 for outward-only or otherwise-unmatched input.
    """
    groups: dict[str, list[str]] = {}
    for (cc, code), nuts3 in ds.lookup.items():
        if cc != country_code or len(code) < 4:
            continue
        outward = code[:-3]
        groups.setdefault(outward, []).append(nuts3)

    for outward, nuts3_list in groups.items():
        counts = Counter(nuts3_list)
        winner, count = counts.most_common(1)[0]
        agreement = count / len(nuts3_list)
        ds.outward_lookup[(country_code, outward)] = (winner, agreement)
    if groups:
        logger.info("Built outward index for %s: %d outward codes", country_code, len(groups))


def _code_neighbours(ds: Dataset, cc: str, postal_code: str) -> list[str]:
    """NUTS3 of the nearest TERCET codes below and above *postal_code*.

    Only codes of the same length count, so sort order matches numeric order
    for digit-only codes.
    """
    codes = ds.sorted_codes.get((cc, len(postal_code)))
    if not codes:
        return []
    lo = bisect.bisect_left(codes, postal_code)
    hi = bisect.bisect_right(codes, postal_code)
    keys = []
    if lo > 0:
        keys.append(codes[lo - 1])
    if hi < len(codes):
        keys.append(codes[hi])
    # .get(): a refresh may swap ds.lookup before this index is rebuilt
    return [n3 for pc in keys if (n3 := ds.lookup.get((cc, pc)))]


def _estimate_by_prefix(ds: Dataset, cc: str, postal_code: str) -> dict | None:
    """Runtime estimation via longest prefix match + majority vote.

    Returns a result dict with match_type='approximate' or None.
    """
    idx = ds.prefix_index.get(cc)
    if not idx:
        return None

    # Find the longest matching prefix
    best_prefix = None
    for length in range(len(postal_code), 0, -1):
        prefix = postal_code[:length]
        if prefix in idx:
            best_prefix = prefix
            break

    if best_prefix is None:
        return None

    neighbors = idx[best_prefix]
    prefix_ratio = len(best_prefix) / len(postal_code)

    # Majority vote at each NUTS level
    nuts3_counts = Counter(neighbors)
    nuts2_counts = Counter(n[:4] for n in neighbors)
    nuts1_counts = Counter(n[:3] for n in neighbors)

    total = len(neighbors)

    nuts3_winner, nuts3_count = nuts3_counts.most_common(1)[0]
    nuts2_winner, nuts2_count = nuts2_counts.most_common(1)[0]
    nuts1_winner, nuts1_count = nuts1_counts.most_common(1)[0]

    # Confidence = agreement_ratio * prefix_ratio, capped per level
    caps = settings.approximate_confidence_caps
    c3 = round(min((nuts3_count / total) * prefix_ratio, caps["nuts3"]), 2)
    c2 = round(min((nuts2_count / total) * prefix_ratio, caps["nuts2"]), 2)
    c1 = round(min((nuts1_count / total) * prefix_ratio, caps["nuts1"]), 2)

    # Border check: the prefix block can agree unanimously while the nearest
    # existing code just above or below lies in another region (HU 9497 sits
    # between 9495/HU221 and 9500/HU222). Cap every level at which a
    # neighbour disagrees with the winner.
    neighbours = _code_neighbours(ds, cc, postal_code)
    if neighbours:
        border_cap = settings.approximate_border_cap
        if any(n != nuts3_winner for n in neighbours):
            c3 = min(c3, border_cap)
        if any(n[:4] != nuts2_winner for n in neighbours):
            c2 = min(c2, border_cap)
        if any(n[:3] != nuts1_winner for n in neighbours):
            c1 = min(c1, border_cap)

    # Skip if NUTS1 confidence is too low to be useful
    if c1 < settings.approximate_min_confidence:
        return None

    return _build_result(
        ds,
        "approximate",
        nuts3_winner,
        nuts1=nuts1_winner,
        nuts2=nuts2_winner,
        nuts1_confidence=c1,
        nuts2_confidence=c2,
        nuts3_confidence=c3,
    )


def _load_from_db(ds: Dataset, db: Path) -> bool:
    """Load the lookup table from SQLite cache. Returns True on success."""
    try:
        with _db_connection(db) as con:
            rows = con.execute("SELECT country_code, postal_code, nuts3 FROM lookup").fetchall()
        if not rows:
            return False
        for cc, pc, nuts3 in rows:
            ds.lookup[(cc, pc)] = nuts3
        logger.info("Loaded %d entries from SQLite cache %s", len(rows), db.name)
        return True
    except sqlite3.Error as exc:
        logger.warning("Failed to load from DB cache: %s", exc)
        ds.lookup.clear()
        return False


def _db_is_partial(db: Path) -> bool:
    try:
        with _db_connection(db) as con:
            row = con.execute("SELECT value FROM metadata WHERE key = 'partial'").fetchone()
    except sqlite3.Error:
        return False
    return row is not None and row[0] == "1"


def _carry_forward_missing_countries(ds: Dataset, db: Path) -> set[str]:
    """Copy rows for countries the previous cache had but this rebuild lacks.

    A rebuild where some upstream files failed must not shrink the served
    mapping: the previous snapshot's rows for those countries are kept until a
    later rebuild fetches them again. Returns the carried-forward countries.
    """
    if not db.is_file():
        return set()
    have = {cc for cc, _ in ds.lookup}
    try:
        with _db_connection(db) as con:
            meta = dict(con.execute("SELECT key, value FROM metadata").fetchall())
            rows = con.execute("SELECT country_code, postal_code, nuts3 FROM lookup").fetchall()
    except sqlite3.Error as exc:
        logger.warning("Previous DB cache unreadable, nothing to carry forward: %s", exc)
        return set()
    # Only countries the current configuration still asks for: a source the
    # operator removed (NSPL unset, extra source dropped, country delisted)
    # must not be resurrected from the old snapshot.
    wanted = set(settings.countries)
    if settings.nspl_url and ds.is_default:
        wanted.add("UK")
    extra_hash = _extra_sources_hash(ds.version)
    if extra_hash and meta.get("extra_sources_hash") == extra_hash:
        # Unchanged extra sources may supply any country.
        wanted |= {cc for cc, _, _ in rows}
    missing: set[str] = set()
    for cc, pc, nuts3 in rows:
        if cc not in have and cc in wanted:
            ds.lookup[(cc, pc)] = nuts3
            missing.add(cc)
    if missing:
        logger.warning("Rebuild incomplete: carried forward %s from the previous cache", sorted(missing))
    return missing


def _save_to_db(ds: Dataset, db: Path, *, partial: bool = False) -> None:
    """Persist the lookup table and estimates to SQLite cache with atomic rename.

    partial=True marks a snapshot from an incomplete rebuild: _db_is_valid()
    trusts it only for db_partial_retry_hours, so the download is retried soon
    rather than after the whole TTL, and it is served as stale meanwhile.
    """
    # Unique per writer: workers cold-starting together must not unlink or
    # rename each other's in-progress file.
    tmp = db.with_name(f".{db.name}.{uuid.uuid4().hex}.tmp")
    try:
        with _db_connection(tmp, readonly=False) as con:
            con.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            con.execute(
                "CREATE TABLE lookup ("
                "country_code TEXT NOT NULL, "
                "postal_code TEXT NOT NULL, "
                "nuts3 TEXT NOT NULL, "
                "PRIMARY KEY (country_code, postal_code))"
            )
            con.execute(
                "CREATE TABLE estimates ("
                "country_code TEXT NOT NULL, "
                "postal_code TEXT NOT NULL, "
                "nuts3 TEXT NOT NULL, "
                "nuts2 TEXT NOT NULL, "
                "nuts1 TEXT NOT NULL, "
                "nuts3_confidence REAL NOT NULL, "
                "nuts2_confidence REAL NOT NULL, "
                "nuts1_confidence REAL NOT NULL, "
                "PRIMARY KEY (country_code, postal_code))"
            )
            con.executemany(
                "INSERT INTO lookup (country_code, postal_code, nuts3) VALUES (?, ?, ?)",
                [(cc, pc, nuts3) for (cc, pc), nuts3 in ds.lookup.items()],
            )
            con.executemany(
                "INSERT INTO estimates "
                "(country_code, postal_code, nuts3, nuts2, nuts1, "
                "nuts3_confidence, nuts2_confidence, nuts1_confidence) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        cc,
                        pc,
                        est["nuts3"],
                        est["nuts2"],
                        est["nuts1"],
                        est["nuts3_confidence"],
                        est["nuts2_confidence"],
                        est["nuts1_confidence"],
                    )
                    for (cc, pc), est in ds.estimates.items()
                ],
            )
            con.execute("CREATE TABLE nuts_names (nuts_id TEXT PRIMARY KEY, name_latn TEXT NOT NULL)")
            con.executemany(
                "INSERT INTO nuts_names (nuts_id, name_latn) VALUES (?, ?)",
                list(ds.nuts_names.items()),
            )
            con.executemany(
                "INSERT INTO metadata (key, value) VALUES (?, ?)",
                [
                    ("nuts_version", ds.version),
                    ("created_at", datetime.now(timezone.utc).isoformat()),
                    ("entry_count", str(len(ds.lookup))),
                    ("estimate_count", str(len(ds.estimates))),
                    ("nuts_names_count", str(len(ds.nuts_names))),
                    ("extra_sources_hash", _extra_sources_hash(ds.version)),
                    ("nspl_config_hash", _nspl_config_hash(ds.version)),
                    ("partial", "1" if partial else "0"),
                ],
            )
            con.commit()
        tmp.replace(db)
        logger.info(
            "Saved %d entries + %d estimates + %d names to SQLite cache %s",
            len(ds.lookup),
            len(ds.estimates),
            len(ds.nuts_names),
            db.name,
        )
    except (sqlite3.Error, OSError) as exc:
        logger.error("Failed to save DB cache: %s", exc)
        tmp.unlink(missing_ok=True)


class _DownloadTimeout(Exception):
    """startup_timeout passed while fetching upstream files."""


def _fetch_all(
    ds: Dataset, base_url: str, countries: list[str], cache_dir: Path, deadline: float, loaded: set[str]
) -> None:
    """Fetch and parse every upstream source of one NUTS version into its dataset.

    Raises _DownloadTimeout once the deadline passes; rows parsed so far stay in
    place. `loaded` collects the TERCET countries that produced rows.
    """
    with httpx.Client() as client:
        # Strategy 1: discover files from directory listing
        discovered = _discover_zip_urls(client, base_url)
        if discovered:
            logger.info("Discovered %d ZIP files from directory listing", len(discovered))
            for url in discovered:
                if time.monotonic() > deadline:
                    logger.warning("Startup timeout reached during discovery downloads")
                    raise _DownloadTimeout
                cc = _infer_country_from_url(url)
                if not cc:
                    continue
                count = _download_and_parse_zip(ds, client, url, cc, cache_dir, deadline=deadline)
                if count > 0:
                    loaded.add(cc)
                    logger.info("Loaded %d entries for %s", count, cc)

        # Strategy 2: for countries not yet loaded, try guessed URLs per-country
        remaining = [c for c in countries if c not in loaded]
        if remaining:
            logger.info("Trying guessed URLs for %d remaining countries", len(remaining))
            for cc in remaining:
                if time.monotonic() > deadline:
                    logger.warning("Startup timeout reached during country downloads")
                    raise _DownloadTimeout
                for url in _guess_zip_urls_for_country(base_url, cc, ds.version):
                    count = _download_and_parse_zip(ds, client, url, cc, cache_dir, deadline=deadline)
                    if count > 0:
                        loaded.add(cc)
                        logger.info("Loaded %d entries for %s", count, cc)
                        break

        # Extra data sources (overwrite TERCET entries)
        extra_count = _load_extra_sources(ds, client, cache_dir, deadline=deadline)
        if extra_count:
            logger.info("Extra sources added %d entries (overwrite mode)", extra_count)

        # NSPL (UK postcodes → ITL via the LAD bridge) — no-op when nspl_url unset.
        # ITL is independent of the NUTS version, so only the default holds it.
        if settings.nspl_url and ds.is_default:
            lad_to_itl3 = _load_uk_itl_bridge(ds, client)
            nspl_count = _load_nspl(ds, client, settings.nspl_url, cache_dir, lad_to_itl3)
            if nspl_count > 0:
                logger.info("Loaded %d entries for UK from NSPL", nspl_count)

        # NUTS region names
        _download_nuts_names(ds, client)


def load_data() -> None:
    """Load every served NUTS version, the default first."""
    with _data_lock:
        if settings.db_cache_ttl_days < 1:
            logger.warning(
                "PC2NUTS_DB_CACHE_TTL_DAYS=%d is less than 1, cache will always be considered expired.",
                settings.db_cache_ttl_days,
            )
        for version in settings.nuts_versions:
            _load_dataset(dataset(version))


def _load_dataset(ds: Dataset) -> None:
    """Load one version from its SQLite cache, or download and build it."""
    ds.clear()

    start_time = time.monotonic()
    deadline = start_time + settings.startup_timeout

    # Ensure data directory exists
    data_dir = Path(settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    estimates_csv = settings.estimates_path(ds.version)

    # Fast path: load from SQLite cache if valid
    db = _db_path(ds.version)
    if _db_is_valid(db, ds.version) and _load_from_db(ds, db):
        ds.loaded_at = _read_db_created_at(db)
        # Still within the retry window of an incomplete rebuild: serve it,
        # but keep reporting it as stale.
        ds.stale = _db_is_partial(db)
        if not _load_estimates_from_csv(ds, estimates_csv):
            _load_estimates_from_db(ds, db)
        _revalidate_estimates(ds)
        _load_nuts_names_from_db(ds, db)
        _build_prefix_index(ds)
        _build_outward_index(ds, "UK")
        return

    ds.lookup.clear()
    cache_dir = data_dir / f"NUTS-{ds.version}"
    cache_dir.mkdir(parents=True, exist_ok=True)

    base_url = settings.tercet_url(ds.version)
    countries = settings.countries
    timed_out = False
    failed = False
    loaded_countries: set[str] = set()

    try:
        _fetch_all(ds, base_url, countries, cache_dir, deadline, loaded_countries)
    except _DownloadTimeout:
        timed_out = True
    except Exception:  # noqa: BLE001 — any upstream surprise must still reach the stale-cache fallback
        logger.exception("TERCET refresh aborted by an unexpected error")
        failed = True

    elapsed = time.monotonic() - start_time
    logger.info(
        "NUTS %s data loading complete: %d postal codes across %d countries (%.1fs)",
        ds.version,
        len(ds.lookup),
        len(loaded_countries),
        elapsed,
    )

    if ds.lookup:
        # Fresh download succeeded, possibly only in part (timeout, failed
        # files, aborted run). Keep the previous snapshot's countries rather
        # than shrinking the mapping, and mark the result so it is retried.
        carried = _carry_forward_missing_countries(ds, db)
        # A first build has no snapshot to carry rows from, so a country whose
        # file failed shows up only as absent. ME and the like have no file.
        absent = set(countries) - {cc for cc, _ in ds.lookup} - set(settings.single_nuts3_fallback)
        if absent:
            logger.warning("NUTS %s: no data for %s", ds.version, ", ".join(sorted(absent)))
        incomplete = timed_out or failed or bool(carried) or bool(absent)
        ds.loaded_at = datetime.now(timezone.utc).isoformat()
        if not _load_estimates_from_csv(ds, estimates_csv):
            _load_estimates_from_db(ds, db)
        _revalidate_estimates(ds)
        _save_to_db(ds, db, partial=incomplete)
        if incomplete:
            ds.stale = True
            logger.warning(
                "Rebuild incomplete — serving partial data, retrying after %d h",
                settings.db_partial_retry_hours,
            )
    elif db.is_file():
        # Download failed but stale DB exists — fallback
        _load_from_db(ds, db)
        ds.loaded_at = _read_db_created_at(db)
        if not _load_estimates_from_csv(ds, estimates_csv):
            _load_estimates_from_db(ds, db)
        _revalidate_estimates(ds)
        _load_nuts_names_from_db(ds, db)
        ds.stale = True
        logger.warning("TERCET refresh failed — serving stale cache")

    _build_prefix_index(ds)
    _build_outward_index(ds, "UK")


def _build_result(
    ds: Dataset, match_type: str, nuts3: str, nuts1: str = "", nuts2: str = "", **confidence
) -> dict:
    """Construct a lookup result dict with names resolved.

    If nuts1/nuts2 are not provided, they are derived from nuts3.
    Confidence keys: nuts1_confidence, nuts2_confidence, nuts3_confidence.

    code_system is derived from the code itself: ITL codes are the UK's
    NUTS successor and uniquely carry the "TL" prefix (no NUTS country code is
    "TL"), so every "TL…" result is tagged "ITL" and all others "NUTS".
    """
    n1 = nuts1 or nuts3[:3]
    n2 = nuts2 or nuts3[:4]
    code_system = "ITL" if nuts3[:2] == "TL" else "NUTS"
    return {
        "code_system": code_system,
        "match_type": match_type,
        "nuts1": n1,
        "nuts1_confidence": confidence.get("nuts1_confidence", 1.0),
        "nuts2": n2,
        "nuts2_confidence": confidence.get("nuts2_confidence", 1.0),
        "nuts3": nuts3,
        "nuts3_confidence": confidence.get("nuts3_confidence", 1.0),
        **_resolve_names(ds, n1, n2, nuts3),
    }


def _matches_pattern(cc: str, raw: str) -> bool:
    """True if raw input matches the country's compiled postal pattern.

    Used as a format guard for territory input. Imported locally to avoid the
    postal_patterns ↔ data_loader circular import.
    """
    from app.postal_patterns import _COMPILED, _preprocess, POSTAL_PATTERNS

    pat = _COMPILED.get(cc)
    if pat is None:
        return False
    cleaned = _preprocess(raw.strip(), POSTAL_PATTERNS.get(cc))
    return pat.match(cleaned.upper()) is not None


def _lookup_cascade(country_code: str, postal_code: str, version: str | None = None) -> dict | None:
    """Look up NUTS codes for a given country + postal code.

    Tiered fall-through:
    1. Exact TERCET match → confidence 1.0
    2. Pre-computed estimate → stored confidence per level
    2b. Albania block map → district-block NUTS3, match_type='estimated' (#118)
    3.5. Outward-code lookup (UK) → majority-vote ITL3 for the outward code,
       match_type='estimated', medium confidence (before generic prefix)
    3. Runtime prefix-based estimation → calculated confidence
    4. Country-level majority vote → unanimous NUTS1/2, dominant NUTS3 (e.g. MT)
    5. Single-NUTS3 country fallback → confidence 1.0 (e.g. LI, CY, LU)

    Returns a dict with nuts1/2/3, match_type, and per-level confidence, or None.
    """
    from app.postal_patterns import POSTAL_PATTERNS, extract_outward, extract_postal_code

    cc = normalize_country(country_code)
    ds = _dataset_for(cc, version)

    extracted = extract_postal_code(cc, postal_code)
    key = (cc, extracted)

    # Tier 1: Exact TERCET match
    nuts3 = ds.lookup.get(key)
    if nuts3 is not None:
        return _build_result(ds, "exact", nuts3)

    # Tier 2: Pre-computed estimate
    est = ds.estimates.get(key)
    if est is not None:
        return _build_result(
            ds,
            "estimated",
            est["nuts3"],
            nuts1=est["nuts1"],
            nuts2=est["nuts2"],
            nuts1_confidence=est["nuts1_confidence"],
            nuts2_confidence=est["nuts2_confidence"],
            nuts3_confidence=est["nuts3_confidence"],
        )

    # Tier 2b: Albania authoritative block map (#118). AL has no TERCET and no
    # estimate rows; the official postal-district block scheme resolves any
    # well-formed 4-digit code to its NUTS3.
    if cc in AL_SUPPORTED:
        al_nuts3 = resolve_al_block(extracted)
        if al_nuts3 is not None:
            conf = settings.confidence_map["high"]
            return _build_result(
                ds,
                "estimated",
                al_nuts3,
                nuts1_confidence=conf["nuts1"],
                nuts2_confidence=conf["nuts2"],
                nuts3_confidence=conf["nuts3"],
            )

    # Tier 3.5: Outward-code lookup (UK and any country flagged outward_only).
    # Placed before generic prefix estimation because the outward code is the
    # meaningful UK boundary: a curated majority vote over the whole outward
    # beats an arbitrary prefix match, and it yields match_type='estimated' with
    # medium confidence. extract_outward returns None for non-outward countries,
    # so this tier is inert for everything except UK.
    outward = extract_outward(cc, postal_code)
    if outward is not None:
        outward_hit = ds.outward_lookup.get((cc, outward))
        if outward_hit is not None:
            o_nuts3, _agreement = outward_hit
            conf = settings.confidence_map["medium"]
            return _build_result(
                ds,
                "estimated",
                o_nuts3,
                nuts1_confidence=conf["nuts1"],
                nuts2_confidence=conf["nuts2"],
                nuts3_confidence=conf["nuts3"],
            )
        # Outward is the authoritative boundary for outward_only countries. A
        # miss means the code isn't in NSPL — stop here rather than fall through
        # to generic prefix estimation, which would answer from an arbitrary 1–2
        # character prefix (e.g. "SW" for an unknown SW99, mixing distinct ITL3s).
        return None

    # Tier 3: Runtime prefix-based estimation. Skipped for an all-digit code
    # shorter than the country's fixed length: it would match whole as a prefix
    # of longer codes (HU "105" of "1052") and score a prefix ratio of 1.
    expected = (POSTAL_PATTERNS.get(cc) or {}).get("expected_digits")
    if not (expected and extracted.isdigit() and len(extracted) < expected):
        approx = _estimate_by_prefix(ds, cc, extracted)
        if approx is not None:
            return approx

    # Tier 4: Country-level majority vote (unanimous NUTS1/2, dominant NUTS3)
    fallback = ds.country_fallback.get(cc)
    if fallback is not None:
        return _build_result(
            ds,
            "approximate",
            fallback["nuts3"],
            nuts1=fallback["nuts1"],
            nuts2=fallback["nuts2"],
            nuts1_confidence=fallback["nuts1_confidence"],
            nuts2_confidence=fallback["nuts2_confidence"],
            nuts3_confidence=fallback["nuts3_confidence"],
        )

    # Tier 5: Single-NUTS3 country fallback (e.g. LI → LI000)
    nuts3 = ds.single_nuts3.get(cc)
    if nuts3 is not None:
        return _build_result(ds, "estimated", nuts3)

    return None


def _territory_payload(t, nuts_coverage: str) -> dict:
    return {
        "id": t.id,
        "iso": t.iso,
        "name": t.name,
        "status": t.status,
        "administering_country": t.administering_country,
        "legal_basis": t.legal_basis,
        "note": t.note,
        "nuts_coverage": nuts_coverage,
    }


def _territory_only_result(t) -> dict:
    """A 200-shaped result stating the territory and the absence of a NUTS code."""
    return {
        "code_system": "NUTS",
        "match_type": None,
        "nuts1": None,
        "nuts1_name": None,
        "nuts1_confidence": None,
        "nuts2": None,
        "nuts2_name": None,
        "nuts2_confidence": None,
        "nuts3": None,
        "nuts3_name": None,
        "nuts3_confidence": None,
        "context": _territory_payload(t, "none"),
    }


def lookup(country_code: str, postal_code: str, version: str | None = None) -> dict | None:
    """Look up NUTS codes for a given country + postal code.

    `version` is a served NUTS version; None means the server's default.

    Territory gate first (see app/territories.py), then the tier cascade:

    - Not a territory → the cascade runs unchanged.
    - Territory Eurostat classifies (``in_nuts``) → the full cascade runs against
      the administering country, and the result is labelled ``full``.
    - Territory outside NUTS → tier 1 (exact TERCET) only. A hit is labelled
      ``tercet_entry_only``; a miss returns a territory-only result. No
      approximation, prefix chain or fabricated code can be reached.

    Returns None when the input is unusable — an unknown code, or a postal code
    submitted under a territory ISO code it does not belong to.
    """
    from app.postal_patterns import extract_postal_code

    cc = normalize_country(country_code)
    probe_cc = cc
    t = None
    cls = classify_territory(cc, postal_code, extract_postal_code)
    if cls is not None:
        t = cls.territory
        probe_cc = t.validate_as or t.administering_country
        # An ISO-route code outside the territory's own ranges must not be
        # answered from the administering country's data: GL/2100 is a
        # well-formed Danish code, but it is not Greenlandic.
        if t.has_postal_system and not cls.postal_in_territory:
            return None

    if t is None:
        return _lookup_cascade(cc, postal_code, version)

    # Extracted once, reused by the pattern guard and the tier-1 probe below —
    # validating the guard against the raw string let wide-prefix territories
    # (e.g. ES-CN, PT-20) reject input (spacing, punctuation) that the cascade
    # itself would have accepted after extraction.
    extracted = extract_postal_code(probe_cc, postal_code)
    if t.has_postal_system and not _matches_pattern(probe_cc, extracted):
        return None

    if t.in_nuts:
        result = _lookup_cascade(probe_cc, postal_code, version)
        if result is None:
            return None
        result["context"] = _territory_payload(t, "full")
        return result

    # Outside NUTS: tier 1 only. A territory with no postal system
    # (has_postal_system is False, e.g. the Dutch OCTs) cannot have a
    # postal-keyed Eurostat row by construction, so the probe never runs for
    # it — probe_cc would otherwise fall back to the administering country and
    # the raw code could key straight into that country's real data (e.g.
    # AW/1012 must never resolve as NL's Amsterdam row). whole_country
    # territories likewise have no Eurostat rows by construction — an
    # attributed code would be listed as exact or prefix.
    if t.has_postal_system and not t.whole_country:
        ds = _dataset_for(probe_cc, version)
        nuts3 = ds.lookup.get((probe_cc, extracted))
        if nuts3 is not None:
            result = _build_result(ds, "exact", nuts3)
            result["context"] = _territory_payload(t, "tercet_entry_only")
            return result
    return _territory_only_result(t)
