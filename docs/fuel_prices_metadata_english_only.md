# Fuel Prices Metadata

| | |
|---|---|
| **Source file** | `/mnt/user-data/uploads/226faaa0-Metadati_prezzi_carburanti_20260128.pdf` |
| **Original name** | `Metadati_prezzi_carburanti_20260128.pdf` |
| **Document date** | 2026-01-28 |
| **Original language** | Italian |
| **Context** | Italian open data on fuel stations and prices (Osservaprezzi Carburanti, MIMIT — *publisher inferred, not stated in the PDF*) |

---

## ⚠️ General Notes

| Topic | Note |
|---|---|
| **Delimiter** | The column delimiter is the vertical bar **`\|`**. Disable any other delimiters (e.g. `;` `,`). |
| **Decimals** | Numeric values use international format, with period **`.`** as decimal separator. Check regional settings when using Excel. |
| **Coordinates** | Geographic coordinates are entered voluntarily when stations are configured and are **not always verified**. |

### Parsing Parameters

| Parameter | Value |
|---|---|
| Delimiter | `\|` |
| Decimal separator | `.` |
| Preamble rows | `1` → `Estrazione del YYYY-MM-DD` (extraction date) |
| Header row | yes |
| Encoding | not specified |

---

## 📍 `anagrafica_impianti_attivi.csv`

Registry of active fuel stations.

**Sort order:** `Provincia` → `Comune` → `Nome Impianto` (alphabetical, ascending)
**Primary key:** `idimpianto`

| Column | Type | Label | Description |
|---|---|---|---|
| `idimpianto` | int64 | Station ID | Sequential numeric code assigned by the system to identify the station. |
| `Gestore` | string | Operator | Legal name of the company operating the station. |
| `Bandiera` | string | Brand | Station brand: an identified brand or a generic label such as "pompe bianche" (unbranded/independent stations).¹ |
| `Tipo Impianto` | category | Station type | Road type the station is on: `Autostradale` (motorway) or `Stradale` (ordinary road). |
| `Nome Impianto` | string | Station name | Name given by the operator to identify the station. |
| `Indirizzo` | string | Address | Street address, house number and postal code. |
| `Comune` | string | Municipality | Municipality where the station is located. Second sort key. |
| `Provincia` | string | Province | Province where the station is located. First sort key. |
| `Latitudine` | float64 *(nullable)* | Latitude | Decimal degrees, range [-90, 90]. Not always verified. |
| `Longitudine` | float64 *(nullable)* | Longitude | Decimal degrees, range [-180, 180]. Not always verified. |

¹ *The original PDF has the typo "pompe banche".*

---

## ⛽ `prezzo_alle_8.csv`

Fuel prices in force at each station at 8:00 AM on the extraction date.

**Sort order:** `idimpianto` (ascending)
**Primary key:** `idimpianto` + `descCarburante` + `isSelf` *(inferred)*
**Foreign key:** `idimpianto` → `anagrafica_impianti_attivi.csv.idimpianto`

| Column | Type | Label | Description |
|---|---|---|---|
| `idimpianto` | int64 | Station ID | Sequential numeric code assigned by the system to identify the station. |
| `descCarburante` | string | Fuel description | Fuel type the price refers to. Standard: petrol, diesel, LPG, methane. Special fuels are named after the brand's product, or as the fuel type followed by "speciale" (special). |
| `prezzo` | float64 (3 dec.) | Price | Price in € per litre (methane: per kg), in force at 8:00 AM on the extraction date. |
| `isSelf` | int8 {0,1} | Self-service | `1` = self-service · `0` = attended service |
| `dtComu` | datetime | Communication timestamp | Date and time the operator reported the price. Format `DD/MM/YYYY hh:mm:ss`. |

### Standard Fuels

| Value in data | English | Unit |
|---|---|---|
| Benzina | Petrol (gasoline) | €/l |
| Gasolio | Diesel | €/l |
| GPL | LPG | €/l |
| Metano | Methane (CNG) | €/kg |

---

## 🔗 File Relationship

```
anagrafica_impianti_attivi.csv          prezzo_alle_8.csv
┌──────────────────────┐  1        N  ┌──────────────────────┐
│ idimpianto (PK)      │──────────────│ idimpianto (FK)      │
│ Gestore, Bandiera …  │              │ descCarburante       │
│ Latitudine/Longitud. │              │ prezzo, isSelf       │
└──────────────────────┘              │ dtComu               │
                                      └──────────────────────┘
```

---

## 🔍 Observed in the data

Checked on the 2026-12-01 extraction (published 2026-12-02). Full observed schema: [`actual_schema.json`](actual_schema.json). Curated files (`src/curate.py`) fix the format, header, whitespace and sort order; values are unchanged.

| Topic | Observed |
|---|---|
| **Encoding** | UTF-8 |
| **Header** | `idImpianto` (not `idimpianto`) |
| **Delimitatore non protetto** | 116 registry rows with `\| gestori.prezzibenzina.it` in names |
| **Quotes** | `"` is not a quote char, sometimes unbalanced: read with quoting off |
| **File date** | Archive file names: extraction date; published on extraction + 1 day |
| **Ordinamento anagrafica** | Provincia only |
| **Provincia** | 2-letter code, not the name |
| **Valori mancanti** | 16 empty Nome Impianto, 4 without coordinates; extra spaces/tabs |
| **descCarburante** | 59 values (4 standard + 55 variants); GNL/L-GNC likely per kg |
| **prezzo** | 12 outside 0.5-5 EUR (0.100, 8.888) |
| **dtComu** | 138 older than 1 year; 72 after 08:00 |

---
*Machine-readable versions:* [`fuel_prices_metadata.yaml`](fuel_prices_metadata.yaml) · [`actual_schema.json`](actual_schema.json)

