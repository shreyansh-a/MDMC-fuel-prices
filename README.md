# MDMC-fuel-prices
MDMC project for curating fuel price data in Italy

## Activity log

- 2026-12-02 ingest: raw files to data/
- 2026-12-02 validate.py: checks vs docs yaml
- 2026-12-02 raw anagrafica: 116 rows bad '|'
- 2026-12-02 raw: idImpianto, unsorted, spaces
- 2026-12-02 curate.py: data/curated/ by extr.
- 2026-12-02 rm '| gestori.prezzibenzina.it'
- 2026-12-02 trim spaces/tabs/quotes, ''->null
- 2026-12-02 rename idimpianto, sort per docs
- 2026-12-02 curated: 0 FAIL, 6 WARN left
- 2026-12-02 open: fuel names, price outliers
- 2026-12-02 docs/actual_schema.json: observed
- 2026-12-02 metadata yaml 1.2 + md: observed
- 2026-12-02 curate: same opts as ingest (--fvg)
- 2026-12-02 raw files named by extraction date
- 2026-12-03 ingest --quarter: whole quarter, 1 pass
- 2026-12-03 2026 Q3 FVG: 91 days, no 09-05 file
- 2026-12-03 update_frequency.py: reports vs changes
- 2026-12-03 visualization/update_frequency.ipynb
- [ssenci97] download metadata, bilingual translation, machine and human readable formats. Original kept (see folder: `docs`)
- [ssenci97] Data was downloaded. Claude opus 5.5 was used to redact bilingual documents in both machine readable (.json) and human readable (.md)
