# MDMC-fuel-prices

## Coding conventions

- This project follows standard Python PEPs (PEP 8 style, PEP 257 docstrings,
  PEP 484 type hints). Personal/global coding conventions (spacer `#` lines,
  `--yaml-in`/`--yaml-out`, `[PYTHON-INFO]` log tags, etc.) do NOT apply here.
- Match the style of existing scripts in `src/` (module docstring with usage,
  `argparse` CLI, functions importable from notebooks).

## Data

- Raw MIMIT files are downloaded by `src/ingest.py` into `data/` (gitignored)
  and are never modified.
- Column definitions: `docs/fuel_prices_metadata.yaml` (machine-readable) and
  `docs/fuel_prices_metadata_english_only.md`.
