# FitOrFat

Váha, kalorie a aktivity pro každého uživatele Home Assistantu. Jen pro soukromé použití.

Panel vidí všichni uživatelé Home Assistantu a každý v něm má svůj přehled. Uživatele doplněk
pozná sám: Home Assistant mu přes Ingress předává ID a jméno přihlášeného uživatele.

Plán: váha z váhy Xiaomi S400 (integrace [ha-xiaomi-s400](https://github.com/snelstim/ha-xiaomi-s400)),
jídlo a kalorické tabulky včetně rozpoznání jídla z fotky přes Claude, aktivity ze Stravy, přehled
za den, týden a měsíc a později LLM trenér.

## Nastavení

V konfiguraci doplňku je jediná volba:

| Volba | Popis |
| --- | --- |
| `admins` | Uživatelská jména správců doplňku (přihlašovací jméno v HA, funguje i zobrazované jméno). Prázdné = všichni administrátoři HA. Jméno, které neodpovídá žádnému uživateli, doplněk vypíše do logu. |

Do postranního panelu se doplněk přidá přepínačem **Zobrazit v postranním panelu** na kartě Informace.

### Nastavení na stránce doplňku

Správci vidí v horní liště ozubené kolečko. Nastavení je rozdělené do záložek:

- **Uživatelé:** kdo FitOrFat používá. Přidávají se výběrem z uživatelů HA a ukládají se podle ID
  uživatele HA, takže přejmenování propojení nerozbije. U každého:
  - **Osoba v HA:** čí vážení z váhy jsou jeho. Automaticky osoba (`person.*`) propojená s jeho účtem HA;
    jde vybrat i jiná (třeba osoba bez účtu).
  - **Pohlaví, datum narození, výška:** pro výpočet bazálního metabolismu, když ho váha nepošle.
  - **Cílová váha.**

  Odebráním se smaže profil, data v databázi zůstanou.
- **Váha:** stav spojení s HA, **osoba na váze** pro každého uživatele, **nepřiřazená vážení** a
  doplnění z historie. Viz níže.
- **Záloha:** viz níže.

## Váha (Xiaomi S400)

Potřebuje integraci [ha-xiaomi-s400](https://github.com/snelstim/ha-xiaomi-s400) s nastavenými osobami.

Doplněk poslouchá událost `xiaomi_s400_measurement`. Vážení patří uživateli, jehož **osoba v HA**
(`person.*`) je v události (osoba propojená v integraci), jinak tomu, komu patří **osoba na váze**
z události. Vážení, které nepatří nikomu (váha osobu nepoznala, nebo to byl host), čeká v
Nastavení → Váha, kde ho jde přiřadit nebo zahodit.

**Osoba na váze** (nastavení → Váha) určuje, odkud se čte historie. Automaticky je to ta, jejíž jméno
odpovídá osobě v HA nebo jménu uživatele, nebo ta, ze které už přišlo vážení pro uživatelovu osobu v HA.

**Historie:** integrace po restartu HA načte vážení uložená ve váze, ale událost pro ně nepošle; jsou
jen v senzorech. Proto doplněk při každém připojení k HA projde historii senzorů své osoby na váze
(od posledního vážení, jinak 30 dní; HA historii drží standardně 10 dní) a chybějící vážení doplní.
Tlačítko **Starší vážení ze statistik** projde dlouhodobé hodinové statistiky (HA je drží napořád)
a přidá vážení starší než první uložené. U nich je čas jen na hodinu a dvě vážení po sobě se stejnou
váhou splynou v jedno. Totéž vážení se nikdy neuloží dvakrát (klíč je uživatel a čas vážení).

**Záložka Váha** na hlavní stránce:

- Nahoře období, výběr veličin (jen ty, pro které jsou data) a trend: týdenní, měsíční (dlouhodobý)
  nebo vypnutý. Volby si stránka pamatuje.
- Dlaždice: trend, změna trendu za období, tempo v kg/týden za poslední 4 týdny a kolik zbývá do
  cílové váhy, s odhadem kdy (když tempo míří k cíli).
- Graf pro každou vybranou veličinu: body jsou měření, čára trend, u váhy i cíl. Klepnutím nebo
  najetím se ukáže hodnota a trend v daném dni.
- Seznam měření za období (nejnovější nahoře). **Smazat** vážení skryje; z historie se nevrátí.
- **Přidat vážení ručně:** čas, váha, volitelně tuk a poznámka.

Trend je exponenciální klouzavý průměr, který bere ohled na mezery mezi váženími: týdenní reaguje
rychleji, měsíční ukazuje dlouhodobý směr a tlumí výkyvy z vody a jídla.

## Data a zálohy

Data jsou v SQLite databázi `/data/fitorfat.db`, nastavení v `/data/settings.json`. Obojí je
součástí záloh Home Assistantu.

- **Stáhnout zálohu** (správce): ZIP s jedním CSV na tabulku, `settings.json` a `manifest.json`.
  CSV jsou v UTF-8 a otevřou se v Excelu i Numbers.
- **Stáhnout moje data** (každý uživatel na hlavní stránce): ZIP jen s vlastními daty, bez nastavení.
- **Nahrát zálohu** (správce): po výběru souboru doplněk ukáže uživatele ze zálohy (jméno a počet
  vážení) a u každého nabídne, komu v tomhle Home Assistantu jeho data patří: stejný uživatel (stejné ID),
  jinak uživatel se stejným jménem, jinak **Nepřenášet**. Kdo data dostane, přibude mezi uživatele
  FitOrFat. Zaškrtnutím se převezmou i profily (výška, datum narození, cíl), ale jen těm, kdo tu profil
  ještě nemají. Když se data přesouvají na jiné ID (jiný Home Assistant), osoba v HA a osoba na váze se
  z profilu nepřebírají a zvolí se automaticky.
  Záznamy se slučují: co už v databázi je (stejný uživatel a čas), se přeskočí, nic se nepřepíše ani nesmaže.

### Přenos na jiný Home Assistant

- **Celý Home Assistant:** plná záloha HA a obnova na novém stroji. Přenese se i složka `/data`
  doplňku a uživatelé HA se stejnými ID, takže se nic nemapuje.
- **Jen FitOrFat:** **Stáhnout zálohu** na starém HA, na novém nainstalovat doplněk a **Nahrát zálohu**
  s přiřazením uživatelů. Správce (volba `admins`) se nastaví znovu v konfiguraci doplňku.

## Lokální vývoj

```sh
./run.sh            # http://localhost:8099/?as=David (správce), ?as=Jana
```

Data jdou do `dev_data/`. Vážení z váhy jde v dev režimu nasimulovat:

```sh
curl -X POST localhost:8099/api/dev/event -d '{"person_entity": "person.david", "person": "David",
  "weight": 80.4, "fat_percent": 19.2, "measured_at": "2026-12-05T07:00:00+08:00"}'
```
