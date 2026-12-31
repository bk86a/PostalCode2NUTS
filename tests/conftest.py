"""Shared fixtures for PostalCode2NUTS tests."""

from unittest.mock import patch

import pytest

from app import data_loader


# ── Minimal mock TERCET data ─────────────────────────────────────────────────
# DE: 3 entries → DE300, DE600  (tests exact + approximate via prefix)
# AT: 3 entries → AT130        (tests exact)
# EL: 1 entry  → EL303        (tests GR→EL mapping)
# FR: 1 estimate entry         (tests tier 2)
# XX: 2 entries → XX000        (single NUTS3, tests tier 5)
# YY: 4 entries → YY111 (3) + YY112 (1)  (unanimous NUTS1/2, dominant NUTS3, tests tier 4)

MOCK_LOOKUP = {
    ("DE", "10115"): "DE300",
    ("DE", "60311"): "DE712",
    ("DE", "10117"): "DE300",
    ("AT", "1010"): "AT130",
    ("AT", "1020"): "AT130",
    ("AT", "1030"): "AT130",
    ("EL", "11141"): "EL303",
    ("XX", "0001"): "XX000",
    ("XX", "0002"): "XX000",
    ("YY", "1001"): "YY111",
    ("YY", "1002"): "YY111",
    ("YY", "1003"): "YY111",
    ("YY", "2001"): "YY112",
    # UK (ITL via NSPL): SW1A → TLI32 majority, EC1A → TLI32, M1 → TLD45
    ("UK", "SW1A2AA"): "TLI32",
    ("UK", "SW1A1AA"): "TLI32",
    ("UK", "EC1A1BB"): "TLI32",
    ("UK", "M11AA"): "TLD45",
}

MOCK_ESTIMATES = {
    ("FR", "97105"): {
        "nuts3": "FRY10",
        "nuts2": "FRY1",
        "nuts1": "FRY",
        "nuts3_confidence": 0.90,
        "nuts2_confidence": 0.95,
        "nuts1_confidence": 0.98,
    },
    ("AL", "1001"): {
        "nuts3": "AL022",
        "nuts2": "AL02",
        "nuts1": "AL0",
        "nuts3_confidence": 0.90,
        "nuts2_confidence": 0.95,
        "nuts1_confidence": 0.98,
    },
}

MOCK_NUTS_NAMES = {
    "DE3": "Berlin",
    "DE30": "Berlin",
    "DE300": "Berlin",
    "DE7": "Hessen",
    "DE71": "Darmstadt",
    "DE712": "Frankfurt am Main, Kreisfreie Stadt",
    "AT1": "Ostösterreich",
    "AT13": "Wien",
    "AT130": "Wien",
    "EL3": "Attiki",
    "EL30": "Attiki",
    "EL303": "Kentrikos Tomeas Athinon",
    "FRY": "Départements d'outre-mer",
    "FRY1": "Guadeloupe",
    "FRY10": "Guadeloupe",
    "XX0": "XX Region",
    "XX00": "XX Sub-Region",
    "XX000": "XX District",
    "YY1": "YY Region",
    "YY11": "YY Sub-Region",
    "YY111": "YY District A",
    "YY112": "YY District B",
    "AL0": "Shqipëria",
    "AL02": "Qender",
    "AL022": "Tiranë",
    "TLI": "London",
    "TLI3": "Inner London - East",
    "TLI32": "Tower Hamlets and Newham",
    "TLD": "North West (England)",
    "TLD4": "Greater Manchester",
    "TLD45": "Manchester",
}


@pytest.fixture(autouse=True)
def _no_startup_download(monkeypatch):
    """Starting the app in a test must never fetch or build the real tables.

    Tests of load_data() itself call data_loader.load_data directly, against a
    mock upstream. Tests that reload app.main have to patch it again.
    """
    import app.main

    monkeypatch.setattr(app.main, "load_data", lambda: None)


@pytest.fixture()
def mock_data_2024(mock_data):
    """A NUTS 2024 dataset next to the default one, differing for BE 2000."""
    ds = data_loader.dataset("2024")
    ds.lookup.update({("BE", "1000"): "BE100", ("BE", "2000"): "BE211", ("DE", "10115"): "DE300"})
    ds.nuts_names.update({"BE211": "Arr. Antwerpen (2024)"})
    data_loader._build_prefix_index(ds)
    default = data_loader.dataset()
    default.lookup.update({("BE", "1000"): "BE100", ("BE", "2000"): "BE261"})
    default.nuts_names.update({"BE261": "Arr. Antwerpen (2027)"})
    data_loader._build_prefix_index(default)
    yield
    data_loader._datasets.pop("2024")


@pytest.fixture()
def mock_data():
    """Populate data_loader module globals with minimal test data.

    Calls _build_prefix_index() to set up _prefix_index, _single_nuts3,
    and _country_fallback. Restores original state on teardown.
    """
    # Save originals
    orig_lookup = data_loader.dataset().lookup.copy()
    orig_estimates = data_loader.dataset().estimates.copy()
    orig_names = data_loader.dataset().nuts_names.copy()
    orig_prefix = {k: dict(v) for k, v in data_loader.dataset().prefix_index.items()}
    orig_single = data_loader.dataset().single_nuts3.copy()
    orig_fallback = data_loader.dataset().country_fallback.copy()
    orig_outward = data_loader.dataset().outward_lookup.copy()
    orig_sorted = data_loader.dataset().sorted_codes.copy()

    from app import territories

    territories.load_territories()

    # Populate
    data_loader.dataset().lookup.clear()
    data_loader.dataset().lookup.update(MOCK_LOOKUP)
    data_loader.dataset().estimates.clear()
    data_loader.dataset().estimates.update(MOCK_ESTIMATES)
    data_loader.dataset().nuts_names.clear()
    data_loader.dataset().nuts_names.update(MOCK_NUTS_NAMES)
    data_loader._build_prefix_index(data_loader.dataset())
    data_loader.dataset().outward_lookup.clear()
    data_loader._build_outward_index(data_loader.dataset(), "UK")

    yield

    # Restore
    data_loader.dataset().lookup.clear()
    data_loader.dataset().lookup.update(orig_lookup)
    data_loader.dataset().estimates.clear()
    data_loader.dataset().estimates.update(orig_estimates)
    data_loader.dataset().nuts_names.clear()
    data_loader.dataset().nuts_names.update(orig_names)
    data_loader.dataset().prefix_index.clear()
    data_loader.dataset().prefix_index.update(orig_prefix)
    data_loader.dataset().single_nuts3.clear()
    data_loader.dataset().single_nuts3.update(orig_single)
    data_loader.dataset().country_fallback.clear()
    data_loader.dataset().country_fallback.update(orig_fallback)
    data_loader.dataset().outward_lookup.clear()
    data_loader.dataset().outward_lookup.update(orig_outward)
    data_loader.dataset().sorted_codes.clear()
    data_loader.dataset().sorted_codes.update(orig_sorted)


@pytest.fixture()
def client(mock_data):
    """FastAPI TestClient with mock data loaded (load_data patched out)."""
    from fastapi.testclient import TestClient

    with patch.object(data_loader, "load_data"):
        from app.main import app

        with TestClient(app) as tc:
            yield tc


@pytest.fixture()
def trusted_client(mock_data, monkeypatch):
    """TestClient with one bypass token ('test-token-aaa') and one admin token ('test-admin-bbb')."""
    from unittest.mock import patch

    from app import auth, data_loader

    monkeypatch.setattr(auth, "_get_trusted_tokens", lambda: frozenset({"test-token-aaa"}))
    monkeypatch.setattr(auth, "_get_admin_tokens", lambda: frozenset({"test-admin-bbb"}))

    from fastapi.testclient import TestClient

    with patch.object(data_loader, "load_data"):
        from app.main import app

        with TestClient(app) as tc:
            yield tc
