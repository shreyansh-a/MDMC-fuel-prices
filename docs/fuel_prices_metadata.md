# Metadati dei prezzi dei carburanti · Fuel prices metadata

| | |
|---|---|
| **File di origine / Source file** | `/mnt/user-data/uploads/226faaa0-Metadati_prezzi_carburanti_20260128.pdf` |
| **Nome originale / Original name** | `Metadati_prezzi_carburanti_20260128.pdf` |
| **Data documento / Document date** | 2026-01-28 |
| **Lingua originale / Original language** | Italiano |
| **Contesto / Context** | Dati aperti su impianti carburanti e prezzi (Osservaprezzi Carburanti, MIMIT — *dedotto / inferred*) |

---

## ⚠️ Avvertenze generali · General notes

| | 🇮🇹 Italiano | 🇬🇧 English |
|---|---|---|
| **Delimitatore** | Il delimitatore di colonna è la barra verticale **`\|`**. Disattivare altri delimitatori (es. `;` `,`). | The column delimiter is the vertical bar **`\|`**. Disable other delimiters (e.g. `;` `,`). |
| **Decimali** | Formato internazionale: il punto **`.`** è il separatore decimale. Verificare le impostazioni di Excel. | International format: period **`.`** as decimal separator. Check Excel regional settings. |
| **Coordinate** | Le coordinate sono inserite su base volontaria e **non sempre verificate**. | Coordinates are entered voluntarily and **not always verified**. |

### Parametri di lettura · Parsing parameters

| Parametro / Parameter | Valore / Value |
|---|---|
| Delimitatore / Delimiter | `\|` |
| Separatore decimale / Decimal separator | `.` |
| Righe di preambolo / Preamble rows | `1` → `Estrazione del AAAA-MM-GG` (YYYY-MM-DD) |
| Riga di intestazione / Header row | sì / yes |
| Codifica / Encoding | non specificata / not specified |

---

## 📍 `anagrafica_impianti_attivi.csv`

**🇮🇹** Anagrafica degli impianti di distribuzione carburanti attivi.
**🇬🇧** Registry of active fuel stations.

**Ordinamento / Sort order:** `Provincia` → `Comune` → `Nome Impianto` (alfabetico crescente / alphabetical ascending)
**Chiave primaria / Primary key:** `idimpianto`

| Colonna | Tipo | Etichetta IT / EN | 🇮🇹 Descrizione | 🇬🇧 Description |
|---|---|---|---|---|
| `idimpianto` | int64 | ID impianto / Station ID | Codice numerico progressivo attribuito dal sistema per identificare l'impianto. | Sequential numeric code assigned by the system to identify the station. |
| `Gestore` | string | Gestore / Operator | Ragione sociale dell'impresa che gestisce il punto vendita. | Legal name of the company operating the station. |
| `Bandiera` | string | Bandiera / Brand | Insegna del distributore: marchio identificato o generico, es. "pompe bianche".¹ | Station brand: an identified brand or generic, e.g. "pompe bianche" (unbranded).¹ |
| `Tipo Impianto` | category | Tipo impianto / Station type | Tipologia di strada: `Autostradale`, `Stradale`. | Road type: `Autostradale` (motorway), `Stradale` (ordinary road). |
| `Nome Impianto` | string | Nome impianto / Station name | Nome indicato dal gestore per identificare l'impianto. | Name given by the operator to the station. |
| `Indirizzo` | string | Indirizzo / Address | Indirizzo, numero civico e CAP. | Street, house number and postal code. |
| `Comune` | string | Comune / Municipality | Comune dell'impianto. 2° criterio di ordinamento. | Station's municipality. 2nd sort key. |
| `Provincia` | string | Provincia / Province | Provincia dell'impianto. 1° criterio di ordinamento. | Station's province. 1st sort key. |
| `Latitudine` | float64 *(nullable)* | Latitudine / Latitude | Gradi decimali [-90, 90]. Non sempre verificata. | Decimal degrees [-90, 90]. Not always verified. |
| `Longitudine` | float64 *(nullable)* | Longitudine / Longitude | Gradi decimali [-180, 180]. Non sempre verificata. | Decimal degrees [-180, 180]. Not always verified. |

¹ *Nel PDF originale: refuso "pompe banche" · Original PDF has the typo "pompe banche".*

---

## ⛽ `prezzo_alle_8.csv`

**🇮🇹** Prezzi in vigore presso ciascun impianto alle ore 8 del giorno di estrazione.
**🇬🇧** Prices in force at each station at 8:00 AM on the extraction date.

**Ordinamento / Sort order:** `idimpianto` crescente / ascending
**Chiave primaria / Primary key:** `idimpianto` + `descCarburante` + `isSelf` *(dedotta / inferred)*
**Chiave esterna / Foreign key:** `idimpianto` → `anagrafica_impianti_attivi.csv.idimpianto`

| Colonna | Tipo | Etichetta IT / EN | 🇮🇹 Descrizione | 🇬🇧 Description |
|---|---|---|---|---|
| `idimpianto` | int64 | ID impianto / Station ID | Codice numerico progressivo dell'impianto. | Sequential numeric station code. |
| `descCarburante` | string | Descrizione carburante / Fuel description | Tipo di carburante. Standard: benzina, gasolio, GPL, metano. Speciali: nome della bandiera oppure tipologia + "speciale". | Fuel type. Standard: petrol, diesel, LPG, methane. Special: brand product name or type + "speciale". |
| `prezzo` | float64 (3 dec.) | Prezzo / Price | Prezzo in € per litro (metano: per kg), in vigore alle ore 8. | Price in € per litre (methane: per kg), in force at 8:00 AM. |
| `isSelf` | int8 {0,1} | Self-service | `1` = self-service · `0` = servito | `1` = self-service · `0` = attended |
| `dtComu` | datetime | Data comunicazione / Communication timestamp | Data e ora di comunicazione del prezzo da parte del gestore. Formato `GG/MM/AAAA hh:mm:ss`. | Date and time the operator reported the price. Format `DD/MM/YYYY hh:mm:ss`. |

### Carburanti standard · Standard fuels

| 🇮🇹 | 🇬🇧 | Unità / Unit |
|---|---|---|
| Benzina | Petrol (gasoline) | €/l |
| Gasolio | Diesel | €/l |
| GPL | LPG | €/l |
| Metano | Methane (CNG) | €/kg |

---

## 🔗 Relazione tra file · File relationship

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

## 🔍 Osservato nei dati · Observed in the data

Verificato su / checked on `prezzo_alle_8` + `anagrafica_impianti_attivi` del 2026-12-01 (pubblicati 2026-12-02). Schema completo / full schema: [`actual_schema.json`](actual_schema.json). I file curati (`src/curate.py`) correggono formato, intestazione, spazi e ordinamento; i valori restano invariati. · Curated files (`src/curate.py`) fix format, header, whitespace and sort order; values are unchanged.

| Tema / Topic | 🇮🇹 Italiano | 🇬🇧 English |
|---|---|---|
| **Codifica / Encoding** | UTF-8 | UTF-8 |
| **Intestazione / Header** | `idImpianto` (non `idimpianto`) | `idImpianto` (not `idimpianto`) |
| **Delimitatore non protetto** | 116 righe in anagrafica con `\| gestori.prezzibenzina.it` nei nomi | 116 registry rows with `\| gestori.prezzibenzina.it` in names |
| **Virgolette / Quotes** | `"` non è delimitatore di testo, a volte sbilanciato: leggere senza quoting | `"` is not a quote char, sometimes unbalanced: read with quoting off |
| **Data nel nome file / File date** | Archivio: data di estrazione; pubblicazione = estrazione + 1 giorno | Archive: extraction date; publication = extraction + 1 day |
| **Ordinamento anagrafica** | Solo per Provincia | Provincia only |
| **Provincia** | Sigla a 2 lettere, non il nome | 2-letter code, not the name |
| **Valori mancanti** | 16 Nome Impianto vuoti, 4 senza coordinate; spazi e tab superflui | 16 empty Nome Impianto, 4 without coordinates; extra spaces/tabs |
| **descCarburante** | 59 valori (4 standard + 55 varianti); GNL/L-GNC probabilmente al kg | 59 values (4 standard + 55 variants); GNL/L-GNC likely per kg |
| **prezzo** | 12 fuori da 0,5-5 EUR (0.100, 8.888) | 12 outside 0.5-5 EUR (0.100, 8.888) |
| **dtComu** | 138 più vecchi di 1 anno; 72 dopo le 08:00 | 138 older than 1 year; 72 after 08:00 |

---
*Versioni machine-readable / Machine-readable versions:* [`fuel_prices_metadata.yaml`](fuel_prices_metadata.yaml) · [`actual_schema.json`](actual_schema.json)

