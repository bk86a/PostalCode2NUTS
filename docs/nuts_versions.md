# NUTS versions: 2027 by default, 2024 on request

NUTS 2027 (Delegated Regulation (EU) 2026/195) applies from 1 January 2027. From release 4.0.0
the service answers in it by default and keeps NUTS 2024 available behind `nuts_version=2024`.

Figures below were measured on 2026-12-31 against the files GISCO published that day.

## Behaviour

- `nuts_version` on `/lookup` and `/resolve` accepts `2027` or `2024`. Without it, the first version
  in `PC2NUTS_NUTS_VERSIONS` applies (`2027`).
- Every response states its version in `nuts_version`; `/health` lists all served versions.
- An unknown version is a 422. A known version that this instance does not serve, or for which no
  data loaded, is a 503. The service never answers from another version instead.
- UK results are ITL codes, which do not depend on the NUTS version. They are held once, by the
  default version, because they are by far the largest table.
- Albania (block map) and Montenegro (single region) have no TERCET file in either version. Their
  region codes are the same in both.

## Sources

| Source | NUTS 2024 | NUTS 2027 |
|---|---|---|
| TERCET postal codes | `pc2025_*_NUTS-2024`, 34 countries | `pc2026_*_NUTS-2027`, the same 34 countries |
| Region names | `NUTS_AT_2024.csv` | `NUTS_AT_2027.csv` |
| Polygons (`/resolve`) | `ref-nuts-2024-01m.geojson.zip` | `ref-nuts-2027-01m.geojson.zip` |
| Estimates | `tercet_missing_codes.csv`, 7,158 rows | `tercet_missing_codes_2027.csv`, 2,605 rows |

## What changes for postal codes

Comparing the two TERCET releases, UK excluded: 830,033 codes in 2024 and 859,077 in 2027. Of the
codes in both, **11,709 (1.4 %) have a different NUTS3 region**; 29,057 are new and 13 are gone.

Countries whose NUTS3 codes changed:

| Country | Postal codes affected | Change |
|---|---|---|
| BG | 4,880 (100 %) | all 28 regions recoded, BG3xx/BG4xx -> BG5xx |
| NO | 3,776 (73 %) | 12 regions recoded, NO020/NO06x-NO09x -> NO0Cx-NO0Ex |
| PL | 929 (4 %) | PL613 split into PL61A and PL61B |
| BE | 285 (24 %) | Antwerpen BE21x -> BE26x, Oost-Vlaanderen BE23x -> BE27x, Limburg BE223/BE224 -> BE226/BE227 |
| DE | 270 (3 %) | DE719 -> DE71F/DE71G; DEG06/DEG09/DEG0R -> DEG0W/DEG0X/DEG0Y |
| IT | 143 (3 %) | Sardinia: ITG2D/E/F/H -> ITG2I-ITG2O; ITG2G unchanged |

The affected counts include individual codes reassigned between regions that did not change. There
are 1,817 of those across all countries, 711 of them in NL.

## File format

The 2027 files pad IE routing keys and MT locality prefixes with placeholders (`A75 XXXX`,
`ATD 0000`; `A75` and `ATD` in 2024). The loader reduces them to the bare key with the country's
`tercet_map` rule, so user input matches in both versions. Without this every IE and MT lookup
would miss.

An earlier analysis (2026-11-19) listed defects in the first 2027 files: unquoted and invalid BG
rows, a DE region without postal codes, wrong regions for some DE and SE border codes, and no names
or polygons. The files published since no longer have malformed rows, invalid codes or empty
regions, and the DE and SE examples checked are correct.

## Estimates

`scripts/derive_estimates.py` derives the 2027 file from the 2024 one. Of the 7,158 rows, 4,466 now
have an exact 2027 entry and are left out, 2,539 are kept, 51 are translated to a recoded region,
15 are assigned within a split region with at most medium confidence, and 87 are dropped because
their new region is ambiguous. Dropped codes are still answered by prefix estimation.

`PC2NUTS_ESTIMATES_REFRESH_URL` feeds one version, `PC2NUTS_ESTIMATES_REFRESH_NUTS_VERSION`. It
defaults to 2024 because existing deployments point the URL at the 2024 file.

## Loading

- `Dataset` in `app/data_loader.py` holds all tables of one version; each version has its own
  SQLite cache and download directory. The default version loads first.
- A version whose build misses a configured country is saved as incomplete: it is served as
  `data_stale` and the download is retried on a restart after `PC2NUTS_DB_PARTIAL_RETRY_HOURS`.
- The second version adds about 270 MB per worker for the tables and 25 MB for the polygons. A cold
  start for both versions took 26 s without UK data and polygons.
