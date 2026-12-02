# HomeWizard P1 logger

Leest je slimme meter uit via de HomeWizard P1 meter en slaat de metingen op in SQLite (`p1.db`). Alleen Python 3 is nodig, geen extra packages.

## Voorbereiding

Zet in de **HomeWizard Energy app** de lokale API aan: Instellingen → Meters → jouw P1 meter → **Lokale API**.

**macOS:** krijg je `No route to host` terwijl `curl http://<ip>/api` wel werkt? Dan heeft die Python-installatie geen toestemming voor het lokale netwerk (Systeeminstellingen → Privacy en beveiliging → Lokaal netwerk). De systeem-Python (`/usr/bin/python3`) werkt wel.

## Gebruik

```bash
python3 p1logger.py discover                    # zoek de meter op je netwerk
python3 p1logger.py now --host 192.168.1.50     # huidige meting
python3 p1logger.py collect --host 192.168.1.50 # continu opslaan (elke 10 s)
python3 p1logger.py stats --days 14             # verbruik per dag
python3 p1logger.py export --out metingen.csv   # alles naar CSV
```

## Historie uit SlimmemeterPortal.nl

Maak op slimmemeterportal.nl een API-sleutel aan (Account → API-sleutel) en zet die in een bestand `.env` naast het script:

```
SMP_API_KEY=jouw-sleutel
```

```bash
/usr/bin/python3 p1logger.py import-history                     # 1 januari van dit jaar t/m vandaag
/usr/bin/python3 p1logger.py import-history --start 2025-01-01  # ander startpunt
/usr/bin/python3 p1logger.py import-history --kind gas --start 2025-01-01 --end 2025-12-31  # alleen gas
```

Je krijgt stroom per kwartier (afname/teruglevering, T1/T2, meterstanden, buitentemperatuur) en gas per uur. Door de limiet van de API (60 verzoeken per minuut) duurt een jaar ongeveer 12 minuten. Dagen die al compleet zijn worden overgeslagen, dus je kunt het commando gewoon opnieuw draaien om bij te werken. De data van een dag komt meestal pas de volgende dag beschikbaar.

Zolang `serve` draait, gaat dit vanzelf. Elke 3 uur haalt de server de dagen tot en met gisteren op die nog niet compleet zijn, tot een week terug. Dat zijn een paar verzoeken per keer. Zet je dat liever uit, gebruik dan `serve --no-history`.

Het dashboard gebruikt deze historie voor de staafjes per dag en per maand, en voor de vermogensgrafiek vóór je eerste live meting.

## Zonnepanelen (Growatt)

Zet de API-sleutel van je Growatt-omvormer in `.env`:

```
GROWATT_API_KEY=jouw-sleutel
# GROWATT_URL=https://openapi.growatt.com/v1/   (standaard; VS: openapi-us, China: openapi-cn)
```

```bash
/usr/bin/python3 p1logger.py import-solar                     # 1 januari van dit jaar t/m vandaag
/usr/bin/python3 p1logger.py import-solar --start 2025-01-01  # ander startpunt
```

Per dag komt de opwek binnen, en het vermogen per 5 minuten. Growatt bewaart die 5-minutenwaarden maar ongeveer 3 maanden; daarvoor heb je alleen de dagtotalen. Vanaf nu bewaart de database ze wel. De API laat je soms een minuut wachten, dus een heel jaar kan een tijdje duren. Dagen die al compleet zijn, worden overgeslagen. Zolang `serve` draait, wordt vandaag elke 10 minuten bijgewerkt. Wil je dat niet, gebruik dan `serve --no-solar`.

Op het dashboard:
- **Zon vandaag:** de opwek, het vermogen nu en hoeveel je daarvan zelf gebruikt.
- **Vermogen:** een gele lijn voor de opwek, naast het vermogen van het net.
- **Stroom thuis:** je echte thuisverbruik, opgesplitst in "van het net" en "eigen zon". Eigen zon is opwek min teruglevering min wat de auto met zonnestroom laadde.
- **Tabel:** opwek, eigen gebruik en het totale thuisverbruik.

## Kosten

Het dashboard rekent je verbruik om naar euro's. Daarvoor staan je tarieven in `.env`:

```
TARIFF_ELEC_DAL=0.22154       # euro per kWh, T1 (dal: nacht en weekend)
TARIFF_ELEC_NORMAAL=0.23652   # euro per kWh, T2 (normaal)
TARIFF_GAS=1.27175            # euro per m³
```

- **Stroom:** afname per kwartier tegen het dal- of normaaltarief, uit de T1/T2-tellers van de meter.
- **Teruglevering:** wordt tegen hetzelfde tarief verrekend (saldering, geldt t/m 2026).
- **Auto:** de laadkwartieren tegen het tarief van dat moment. Voor dagen zonder kwartierdata geldt het normaaltarief.

Waar je de kosten ziet:
- de kaart **Kosten** (stroom thuis, auto laden, teruglevering, gas en totaal over de gekozen periode);
- de tegels van vandaag;
- de tooltips en de tabel.

Bij de auto staat ook wat het laden kostte tegenover de benzine aan de pomp. Vaste kosten (vastrecht, netbeheer, vermindering energiebelasting) tellen niet mee. Het tarief geldt voor alle dagen; verandert je contract, pas het dan aan in `.env`.

## Gas en buitentemperatuur

Op http://localhost:8080/gas staat een aparte pagina over je gasverbruik in relatie tot de buitentemperatuur (uit de SlimmemeterPortal-historie, t/m gisteren):

- **Gasverbruik (tijdlijn):** staafjes met dezelfde zoomknoppen als bij stroom. Bij 1 uur toont elk staafje 5 minuten, bij 6 uur een kwartier, bij 24 uur en 7 dagen een uur, bij 30 dagen en 1 jaar een dag. Uurdata komt uit de historie; vandaag (en alles korter dan een uur) komt uit de live meterstand, die de gasmeter elke 5 minuten bijwerkt. De lopende periode is lichter gekleurd. Boven de grafiek staat het totaal met de kosten tegen je gastarief. Het API-endpoint is `/api/gas/timeline?seconds=…`.
- **Energiesignatuur:** gas per dag tegen de daggemiddelde temperatuur, met een model dat de **stookgrens**, het **basisverbruik** (warm water, koken) en het extra verbruik **per graad kouder** zelf uit je data haalt.
- **Werkelijk tegen verwacht** per week en per maand: verbruik je meer of minder dan het weer verklaart?
- **m³ per gewogen graaddag** (18 °C; ×1,1 nov–feb, ×1,0 mrt/okt, ×0,8 apr–sep) per maand en per stookseizoen, om seizoenen te vergelijken.
- **Dagprofiel:** gas per uur van de dag (winter, zomer, laatste 30 dagen), zodat je je thermostaatprogramma ziet.

Koude dagen (< 10 °C) met hooguit 2 stookuren tellen niet mee in het model; dan stond de verwarming (bijna) uit.

### Voor/na een wijziging

Leg een wijziging vast (thermostaat, isolatie, nieuwe ketel) om het effect te meten:

```bash
/usr/bin/python3 p1logger.py event 2026-10-01 "Thermostaat aangepast"
/usr/bin/python3 p1logger.py event                       # lijst
/usr/bin/python3 p1logger.py event --remove 2026-10-01
```

De oorspronkelijke instelling is het model van 1 januari tot de **eerste** wijziging, in hetzelfde jaar (nu 1 januari t/m 30 september 2026). Eerdere jaren tellen niet mee, omdat het huishouden toen groter was en er meer warm water werd gebruikt. Dit model is de maatstaf voor "verwacht". Elke wijziging begint een nieuwe periode, en elke periode wordt met die oorspronkelijke instelling vergeleken.

Op de gaspagina zie je:
- een tabel met de besparing per periode;
- een lijn met de opgetelde besparing, met een markering bij elke latere wijziging;
- in de energiesignatuur het oorspronkelijke model naast het model van de nieuwste periode die al genoeg dagen heeft (minstens 20);
- het dagprofiel op koude dagen;
- een schatting per stookseizoen.

Het model van een nieuwe periode wordt pas betrouwbaar als er genoeg koude dagen zijn geweest. Tot die tijd vergelijkt de pagina met de vorige periode. De gasdata van een dag komt pas de dag erna binnen via `import-history`.

## Laadpaal (auto)

Download het transactierapport van je laadpaal (.xlsx met kolommen *Datum*, *Energie (kWh)*, *Transacties*, *Te ontvangen*) en importeer het:

```bash
/usr/bin/python3 p1logger.py import-ev ~/Downloads/report_20261124_163302.xlsx
/usr/bin/python3 p1logger.py import-ev        # pakt het nieuwste ~/Downloads/report_*.xlsx
```

### Ophalen vanaf het dashboard

Inloggen bij het laadpaalportaal (50five / EVC-net) gaat met een verificatiemail, dus dat doe je zelf. Zodra er laaddata ontbreekt (de laatste dag is ouder dan gisteren), toont het dashboard een melding met twee knoppen:

1. **Inloggen bij 50five:** opent het portaal in een nieuw tabblad. Log daar in.
2. **Ik ben ingelogd, ophalen:** je browser downloadt het rapport "Transacties per eigen oplaadpunt per dag" over de ontbrekende dagen, voor alle kaarten en oplaadpunten. De server wacht tot het bestand in `~/Downloads` staat (maximaal 5 minuten) en importeert het meteen.

Bij het starten van `serve` staat in de terminal ook of er laaddata ontbreekt. Bewaart je browser downloads ergens anders, zet dan `EV_DOWNLOAD_DIR=/pad/naar/map` in `.env`. Een ander portaaladres zet je met `EVC_URL`.

Het rapport is leidend voor zijn hele periode: bestaande dagen in die periode worden vervangen, dus je kunt steeds een volledig of overlappend rapport importeren.

Het dashboard toont de auto los van je thuisverbruik. De grafiek "Stroom thuis" laat de auto weg. De kaart **Auto** laat zien hoeveel je hebt geladen, hoeveel kilometer dat ongeveer is, en hoeveel benzine (liters en euro aan de pomp) en CO₂ je daarmee hebt vermeden. Bij de CO₂ is de uitstoot van de stroom van het net er al vanaf; eigen zonnestroom telt als 0. De aannames kun je aanpassen in `.env` (de getallen hieronder zijn de standaardwaarden):

```
EV_KWH_PER_100KM=18        # verbruik van je auto, inclusief laadverlies
PETROL_L_PER_100KM=6.5     # verbruik van een vergelijkbare benzineauto
PETROL_EUR_PER_L=1.95
PETROL_CO2_KG_PER_L=2.78
GRID_CO2_KG_PER_KWH=0.27
```

### ERE-vergoeding

Voor elke kWh die je thuis laadt, krijg je ERE-credits (emissiereductie-eenheden). Je inboekdienstverlener verkoopt die en betaalt per kalenderjaar uit. Voor 2026 komt de eerste betaling begin 2027. Onder de auto-kaart staat een tracker die je verwachte vergoeding bijhoudt:

- **Prijs:** de wekelijkse ERE-marktprijs (LRE-E spotmarkt) uit de open feed van Joulo, `https://joulo.nl/api/ere-price`. Er is geen sleutel nodig. De server haalt de prijs elke 6 uur op en slaat hem op in de tabel `ere_price`. Handmatig kan ook met `p1logger.py import-ere`. Uitzetten doe je met `serve --no-ere`.
- **Berekening per ISO-week:** geladen kWh uit het laadpaalrapport × ERE per kWh × middenprijs van die week × (100% − fee). Niet elke week wordt een prijs gemeld. Ontbreekt die, dan geldt de laatst bekende prijs.
- **Op het dashboard:**
  - het verwachte bedrag bij de weekprijzen;
  - de gemiddelde prijs;
  - een staafgrafiek van de netto vergoeding per geladen kWh per week (in cent). Hiermee zie je hoe de marktprijs verloopt.

Wat je echt krijgt, hangt af van de prijs waarvoor je inboeker verkoopt. De aannames staan in `.env` (hieronder de standaardwaarden):

```
ERE_PER_KWH=0.3327   # 2026: 50,5% hernieuwbaar aandeel van het net × 0,6588
ERE_FEE_PCT=19       # wat de inboekdienstverlener inhoudt (je houdt 81% over)
```

Bron van de prijzen: Joulo, ERE-marktprijs per week (joulo.nl/status), CC BY 4.0.

Zo wordt de afname per dag verdeeld over **thuis** en **auto**:
- Het totaal per laadsessie komt uit het rapport. De verdeling over de dagen volgt de kwartierdata van de slimme meter (kwartieren met ≥ 2 kW). Het rapport noemt alleen de startdag, dus elke sessie vult in tijdsvolgorde de laadkwartieren vanaf die dag, tot en met de dag erna. Kwartieren die een eerdere sessie al gebruikte, tellen niet nog eens mee. Zo komt een sessie die over middernacht doorloopt bij de juiste dag terecht. Zolang SlimmemeterPortal een dag nog niet heeft, komen de kwartieren uit de eigen live-metingen. Laden dat nog niet in het rapport staat (meestal vannacht en vandaag), telt tot de volgende ophaalactie als verbruik thuis.
- Leverde de laadpaal meer dan er extra van het net kwam, dan is dat verschil met eigen zonnestroom geladen. Dat staat als "auto via zon" in de tabel en tooltip en telt niet mee in de afname.
- Voor dagen waarvan nog geen kwartierdata is (vandaag), staat de lading op de dag uit het rapport.

## Dashboard

```bash
/usr/bin/python3 p1logger.py serve --host 192.168.1.50
```

Open http://localhost:8080. `serve` meet zelf ook door, dus `collect` hoeft dan niet apart te draaien. Draait `collect` al wel, gebruik dan `serve --no-collect`. Met `--bind 0.0.0.0` kun je het dashboard ook op je telefoon openen via het IP-adres van deze computer.

Op het dashboard zie je het actuele vermogen (per fase), het verbruik van vandaag, een grafiek van het vermogen (1 uur t/m 30 dagen) en per dag de stroom en het gas, ook als tabel. Het ververst vanzelf.

Zonder `--host` zoekt het script de meter zelf via mDNS (macOS). Je kunt ook `P1_HOST` instellen.

Opties voor `collect`:
- `--interval 10` seconden tussen metingen (de meter ververst elke 1 s bij DSMR 5, elke 10 s bij oudere meters)
- `--raw` bewaart ook de volledige JSON per meting (kost veel meer ruimte)
- `--quiet` geen uitvoer per meting

## Databronnen en verversing

Het dashboard gebruikt vijf databronnen. De meeste werkt de server zelf bij zolang `serve` draait. Alleen de laaddata van de auto haal je zelf op via een knop.

| Data | Bron | Wat erin zit | Hoe vaak de server ververst | Opgeslagen in |
|---|---|---|---|---|
| **Live meter** | HomeWizard P1-meter, lokale API | Actueel vermogen (totaal en per fase), spanning, stroom, meterstanden afname/teruglevering (T1/T2), gasstand | Elke **10 s** (`--interval`). De meter geeft gas zelf maar eens per 5 min door. | `readings` |
| **Historie meter** | SlimmemeterPortal.nl API (`SMP_API_KEY`) | Stroom per kwartier (afname, teruglevering, T1/T2, meterstanden), gas per uur, buitentemperatuur | Elke **3 uur**: dagen t/m gisteren die nog niet compleet zijn, tot 7 dagen terug. De data van een dag komt pas de dag erna. | `history_elec`, `history_gas` |
| **Zonnepanelen** | Growatt OpenAPI (`GROWATT_API_KEY`) | Opwek per dag (kWh) en vermogen per 5 minuten | Elke **10 min** (vandaag), met een paar minuten vertraging. Growatt bewaart de 5-minutenwaarden maar ~3 maanden; de database houdt ze wel. | `solar_daily`, `solar_power` |
| **Laadpaal (auto)** | 50five / EVC-net, rapport "Transacties per eigen oplaadpunt per dag" (.xlsx) | Geladen kWh per dag, aantal transacties, vergoeding | **Handmatig**: ontbreekt er data, dan toont het dashboard een melding. Jij logt in (verificatiemail), daarna haalt de server het rapport in één keer op. | `ev_daily` |
| **ERE-prijs** | Joulo, open feed (`joulo.nl/api/ere-price`) | Bied-, laat- en middenprijs per ERE per ISO-week (LRE-E spotmarkt) | Elke **6 uur**; de prijs verandert wekelijks | `ere_price` |

### Soort koppeling per bron

| Bron | Soort | Adres | Toegang | Formaat |
|---|---|---|---|---|
| HomeWizard P1-meter | **Lokale API** in je eigen netwerk, geen internet nodig | `http://<ip-meter>/api/v1/data` (en `/api` voor de apparaatinfo); de meter wordt gevonden via mDNS (`_hwenergy._tcp`) of `--host` / `P1_HOST` | Geen sleutel; "Lokale API" aanzetten in de HomeWizard Energy app | JSON |
| SlimmemeterPortal.nl | **Cloud-API** (officieel, REST) | `https://app.slimmemeterportal.nl/userapi/v1` | API-sleutel in header `API-Key` (`SMP_API_KEY`); max. 60 verzoeken per minuut | JSON |
| Growatt | **Cloud-API** (Growatt OpenAPI v1, REST) | `https://openapi.growatt.com/v1/` (`GROWATT_URL`) | Token in header `token` (`GROWATT_API_KEY`); bij te veel verzoeken (fout 10012) een minuut wachten | JSON |
| Joulo (ERE-prijs) | **Open API** (REST, CC BY 4.0) | `https://joulo.nl/api/ere-price?weeks_back=104` (`ERE_URL`) | Geen sleutel | JSON |
| 50five / EVC-net | **Website**, geen API: de export die je ook zelf via de knop "Exporteren" krijgt | `https://50five-snl.evc-net.com/Transactions/List` (`EVC_URL`) | Je eigen login met verificatiemail. De server logt niet in: je browser downloadt het rapport en de server leest het uit `~/Downloads` (`EV_DOWNLOAD_DIR`) | Excel (.xlsx) |

Alle sleutels staan alleen in `.env` (niet delen). Het dashboard haalt zijn data alleen bij de lokale server (`/api/...`). De enige uitzondering zijn de twee 50five-knoppen: die openen het portaal en starten de download in je eigen browser.

Daarnaast vul je zelf in:
- **Wijzigingen** (`event`), zoals een aangepaste thermostaat. Ze dienen als ijkpunten voor het gasmodel.
- **Aannames voor de auto** in `.env`: verbruik per 100 km, benzineprijs en CO₂-factoren.

Hoe vaak de pagina in je browser ververst:

| Onderdeel | Ververst |
|---|---|
| Tegels (vermogen, vandaag, zon) | elke 5 s |
| Vermogensgrafiek, bereik ≤ 24 uur | elke 10 s |
| Vermogensgrafiek, langere bereiken | elke 2 min |
| Staafjes per dag/maand, auto en tabel | elke 5 min |
| ERE-vergoeding | elke 30 min |
| Melding over de laaddata (alleen tijdens het ophalen) | elke 2 s |
| Gaspagina | alleen bij het laden; herlaad hem zelf |

Welke bron waar wordt gebruikt:
- **Vermogensgrafiek:** live metingen. Vóór je eerste live meting komt de data uit de kwartierhistorie. De zonnelijn komt van Growatt.
- **Vandaag:** de tegels gebruiken live metingen plus de opwek van Growatt.
- **Staafjes per dag/maand en de tabel:** de kwartierhistorie, aangevuld met zon en laadpaal. Laadsessies worden verdeeld over de kwartieren met ≥ 2 kW afname. Gaat er meer in de auto dan er extra van het net kwam, dan telt het verschil als "auto via zon". Eigen gebruik = opwek − teruglevering.
- **Gaspagina:** alleen de SlimmemeterPortal-historie (gas per uur en temperatuur), dus t/m gisteren.

## Wat wordt opgeslagen

Tabel `readings`: tijdstip, actueel vermogen (totaal en per fase), spanning en stroom per fase, meterstanden afname/teruglevering (T1/T2), actief tarief, gasstand en wifi-sterkte. Tabel `device` houdt bij met welke meter is verbonden.

Bij een interval van 10 s is dat ongeveer 300 MB per jaar.
