# Fuel name map

[`fuel_name_map.csv`](fuel_name_map.csv) maps every `descCarburante` value seen in
`prezzo_alle_8.csv` (59 names, extraction 2026-12-01) to a fuel class and an
official standard fuel identifier.

| Column | Meaning |
|---|---|
| `fuel_name` | `descCarburante` exactly as published (after whitespace cleanup by `src/curate.py`); match is case-sensitive. |
| `fuel_class` | `petrol`, `diesel`, `lpg`, `natural_gas` |
| `fuel_standard_name` | EN 16942 identifier: `E5`, `B7`, `XTL`, `LPG`, `CNG`, `LNG` |

## Standard used

**EN 16942** ("Fuels - Identification of vehicle compatibility - Graphical
expression for consumer information") defines the fuel labels shown on pumps
and vehicles in the EU. It is required by Directive 2014/94/EU (DAFI),
transposed in Italy by D.Lgs. 16 dicembre 2016, n. 257; the labels are on
Italian pumps since 12 October 2018.

| Identifier | Shape | Fuel | Product specification |
|---|---|---|---|
| E5 / E10 | circle | petrol with up to 5% / 10% ethanol | EN 228 |
| B7 / B10 | square | diesel with up to 7% / 10% biodiesel (FAME) | EN 590 |
| XTL | square | paraffinic (synthetic) diesel: HVO, GTL, BTL | EN 15940 |
| LPG | diamond | liquefied petroleum gas | EN 589 |
| CNG / LNG | diamond | compressed / liquefied natural gas or biomethane | EN 16723-2 |

## Mapping rules

| Names | Class | Standard | Why |
|---|---|---|---|
| `Benzina` and brand/premium petrols (Blue Super, HiQ Perform+, WR 100, V-Power, 98-102 octane, "speciale", Verde speciale, F101) | petrol | E5 | Brand products of the same EN 228 petrol. E5 is the petrol sold in Italy by default. |
| `Gasolio` and brand/premium diesels (Blue Diesel, Hi-Q Diesel, Supreme Diesel, Excellium, DieselMax, "speciale", "Premium"…) | diesel | B7 | Brand products of EN 590 diesel. Premium diesels may contain some HVO but remain EN 590. |
| Winter diesels (Artico, Alpino, Gelo, Igloo, Blu Diesel Alpino) | diesel | B7 | EN 590 arctic/winter classes, same identifier. |
| Every name containing `HVO` (HVOlution, HVO100, REHVO, BCHVO, Diesel HVO…) | diesel | XTL | Hydrotreated vegetable oil, EN 15940 paraffinic diesel. |
| `GPL` | lpg | LPG | |
| `Metano`, `L-GNC` | natural_gas | CNG | L-GNC (L-CNG) is LNG regasified and dispensed as compressed gas. Priced per kg. |
| `GNL` | natural_gas | LNG | Liquefied natural gas, priced per kg. |

Spelling variants map to the same row values (`Gasolio artico` / `Gasolio Artico`,
`Excellium Diesel` / `Excellium diesel`, `Gasolio HVO` / `GASOLIO HVO`,
`F101` / `F-101`, `HVOvolution` = typo of `HVOlution`).

## Evidence and assumptions

The class of each brand name was checked against the data: at the same
station and service mode (median difference), premium petrols cost
0.04-0.30 €/l more than `Benzina` (most still below `Gasolio`); premium
diesels cost 0-0.30 €/l more than `Gasolio`; every HVO product costs the
same as `Gasolio` (±0.03 €/l).

- **E5 vs E10 is not in the data.** All petrol is mapped to E5, the default
  Italian grade. Some stations sell E10, and some premium petrols may be E10;
  the map cannot tell.
- **HVO products are assumed to be pure HVO (XTL).** A name like
  `Gasolio Bio HVO` could also be an EN 590 blend (B7) with an HVO share.
- **F101 / F-101** (San Marco Petroli, 49 rows) is mapped to petrol: it is
  priced like a premium petrol, and is described as a 100-octane (RON) petrol
  only by user forums, not by an official source.
- **V-Power** (12 rows, Q8 stations) is Shell's premium petrol name; mapped
  to petrol (`V-Power Diesel` is the diesel).
- **Gasolio Alpino** (Eni, 23 rows) is mapped to winter diesel although it is
  priced about 0.44 €/l below `Gasolio` at the same stations; check the
  prices, not the class.
- New names will appear over time; `src/validate.py` warns about names that
  are not in the map.

## Sources

- EN 16942 identifiers and reference specifications: [certifico.com](https://certifico.com/ambiente/news-ambiente/nuove-etichette-carburante-obbligo-dal-12-ottobre-2018), [AFNOR](https://www.afnor.org/en/news/energy-efficiency/fuel-harmonized-signage-gas-stations-europe/), [Belgian FPS Economy](https://economie.fgov.be/en/themes/energy/fuel-labelling)
- Italian transposition (D.Lgs. 257/2016) and labels from 12/10/2018: [Italy NPF, EAFO](https://alternative-fuels-observatory.ec.europa.eu/sites/default/files/documents/2022-12/Italy%20NPF%2013-01-2017.pdf), [Motor1](https://it.motor1.com/news/268841/carburanti-benzina-gasolio-diesel-nuove-etichette-e5-e10-b7-b10/)
- E5 as default Italian petrol: [Motor1](https://it.motor1.com/news/268841/carburanti-benzina-gasolio-diesel-nuove-etichette-e5-e10-b7-b10/)
- Q8 Hi Perform 100 ottani (petrol): [q8.it](https://www.q8.it/content/dam/q8italy/servizi-prodotti/q8hiperform-100ottanti.pdf)
- F-101 (forum, unofficial): [Quattroruote forum](https://forum.quattroruote.it/threads/distributori-no-logo.50362/post-968813)
