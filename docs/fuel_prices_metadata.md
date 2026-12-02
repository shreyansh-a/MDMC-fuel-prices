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
*Versioni machine-readable / Machine-readable versions:* `metadati_prezzi_carburanti_20260128.yaml` · `metadati_prezzi_carburanti_20260128.json`

