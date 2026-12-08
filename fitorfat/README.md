# FitOrFat

Váha, kalorie a aktivity pro každého uživatele Home Assistantu. Jen pro soukromé použití.

Panel vidí všichni uživatelé Home Assistantu a každý v něm má svůj přehled. Uživatele doplněk
pozná sám: Home Assistant mu přes Ingress předává ID a jméno přihlášeného uživatele.

Hotové: váha z váhy Xiaomi S400 (integrace [ha-xiaomi-s400](https://github.com/snelstim/ha-xiaomi-s400))
, synchronizace vážení s Garmin Connect, aktivity s kaloriemi z Garminu a jídelníček s knihovnou jídel
a rozpoznáním jídla z fotky a popisu přes Claude. Plán: aktivity i ze Stravy, tréninky z Hevy a
později LLM trenér.

## Nastavení

V konfiguraci doplňku jsou tři volby:

| Volba | Popis |
| --- | --- |
| `admins` | Uživatelská jména správců doplňku (přihlašovací jméno v HA, funguje i zobrazované jméno). Prázdné = všichni administrátoři HA. Jméno, které neodpovídá žádnému uživateli, doplněk vypíše do logu. |
| `anthropic_api_key` | API klíč Claude pro rozpoznávání jídla z fotek a popisu, viz [Jídlo](#jídlo). Prázdné = jídlo jde zapisovat jen ručně a z knihovny. |
| `debug` | Ladicí výpisy: do logu jdou i odpovědi Garminu a každá synchronizace. Jen pro hledání problému (v logu pak budou vážení a kalorie; jména, polohy, IP adresy a ID účtů se skryjí), po změně restartovat. |

Do postranního panelu se doplněk přidá přepínačem **Zobrazit v postranním panelu** na kartě Informace.

### Nastavení na stránce doplňku

Ozubené kolečko v horní liště otevře nastavení. Každý uživatel FitOrFat v něm má svoje záložky,
správci navíc ty společné:

- **Profil** (každý sám sobě): pohlaví, datum narození a výška (pro výpočet bazálního metabolismu,
  když ho váha nepošle), cílová váha, cílový tělesný tuk a tempo k cílové váze (pro energetickou bilanci a jídelníček). S připojeným Garminem je doplní tlačítko **Načíst z Garminu**
  (pohlaví, datum narození, výška; uloží se až tlačítkem Uložit profil). **Oznámení po vážení:** výběr
  telefonu (aplikace Home Assistant, `notify.mobile_app_…`, případně jiná služba `notify`), na který
  přijde oznámení po každém novém vážení, viz níže; **Vyzkoušet** pošle zkušební. Pod tím, která osoba
  v HA a osoba na váze jsou jeho (mění správce), a **Stáhnout moje data**.
- **Propojení** (každý sám sobě): Garmin Connect, viz níže. Strava a Hevy přibudou.
- **Uživatelé** (správce): kdo FitOrFat používá. Přidávají se výběrem z uživatelů HA a ukládají se
  podle ID uživatele HA, takže přejmenování propojení nerozbije. U každého je vidět počet vážení,
  profil a co má propojené (služba, účet, stav), nic víc. Odebraný uživatel přijde jen o přístup;
  data, profil i propojení zůstanou pro případ, že ho správce znovu přidá. Dole verze knihovny
  pro Garmin a tlačítko na její aktualizaci.
- **Váha** (správce): stav spojení s HA, **čí vážení jsou čí** (osoba v HA a osoba na váze pro každého
  uživatele), **nepřiřazená vážení** a doplnění z historie. Viz níže.
- **Záloha** (správce): viz níže.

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

**Oznámení po vážení:** kdo si v profilu vybral telefon, dostane po každém novém vážení z váhy, které
se uloží k němu, oznámení: váha, tuk a změna od posledního vážení (např. „Zváženo: 78,0 kg – Tuk
20,4 % · −0,2 kg od 6. 12.“). Novější oznámení nahradí starší a klepnutí otevře FitOrFat. Vážení
doplněná z historie, ručně přidaná a nepřiřazená oznámení neposílají. Když se oznámení nepošle
(telefon z HA zmizel), je to v logu.

**Záložka Váha** na hlavní stránce:

- Nahoře období, výběr veličin (jen ty, pro které jsou data) a trend: týdenní, měsíční (dlouhodobý)
  nebo vypnutý. Volby si stránka pamatuje.
- Dlaždice: trend, změna trendu za období, tempo v kg/týden za poslední 4 týdny a kolik zbývá do
  cílové váhy, s odhadem kdy (když tempo míří k cíli). S cílovým tělesným tukem i **Tuk do cíle**
  (kolik procent zbývá, tempo a odhad kdy).
- **Energetická bilance** (viz níže): denní deficit nebo přebytek, výdej z Garminu, odhad příjmu
  a kolik jíst jinak, abyste šli k cíli zvoleným tempem.
- Graf pro každou vybranou veličinu: body jsou měření, čára trend, u váhy a tělesného tuku i cíl. Klepnutím nebo
  najetím se ukáže hodnota a trend v daném dni.
- Karta **Měření** s počtem za období a posledním vážením. Klepnutí otevře seznam měření na
  vlastní obrazovce (nejnovější nahoře, vlastní výběr období, šipka zpět). **Smazat** vážení skryje;
  z historie se nevrátí.
- **Přidat vážení ručně:** čas, váha, volitelně tuk a poznámka.

Trend je exponenciální klouzavý průměr, který bere ohled na mezery mezi váženími: týdenní reaguje
rychleji, měsíční ukazuje dlouhodobý směr a tlumí výkyvy z vody a jídla.

**Energetická bilance** počítá se změnou trendu váhy za posledních 28 dní a pravidlem 1 kg ≈ 7 700
kcal. Například trend −0,5 kg/týden znamená deficit asi 550 kcal denně. Potřebuje aspoň 4 vážení
za 28 dní rozložená aspoň přes 2 týdny (s kratší historií počítá od prvního vážení) a poslední
vážení ne starší než 10 dní.

- **Výdej:** průměrný denní výdej z Garminu za celé dny v tomtéž období (aspoň 7 dní).
- **Odhad příjmu:** výdej plus bilance.
- **K cíli:** o kolik kcal denně jíst méně nebo více, abyste šli k cílové váze tempem z profilu
  (**Tempo k cílové váze**, výchozí 0,5 kg/týden). Do 0,3 kg od cíle radí cíl udržet.

Rada K cíli vychází jen ze změny váhy, takže na přesnosti Garminu nezávisí. Výdej z hodinek bývá
nadhodnocený, proto je odhad příjmu jen orientační. Když by doporučený příjem klesl pod bazální
metabolismus, karta upozorní.

## Garmin Connect

Každý uživatel si v **Nastavení → Propojení** připojí svůj účet Garmin e-mailem a heslem. Když má
účet zapnuté dvoufázové ověření, Garmin pošle kód (e-mailem nebo do aplikace) a stránka si o něj řekne.
Heslo se použije jen k přihlášení a nikam se neukládá; uloží se přístupový klíč, který Garmin vydá
(`/data/secrets/<uživatel>/garmin_tokens.json`, čitelný jen pro doplněk, není v exportu, je ale v
zálohách HA). Klíč se sám obnovuje. Když ho Garmin přestane přijímat (třeba po změně hesla), karta
ukáže **přihlas se znovu**; nastavení i spárovaná vážení zůstanou.

Garmin nemá veřejné API, doplněk používá knihovnu
[python-garminconnect](https://github.com/cyberjunky/python-garminconnect) v nejnovější verzi, kterou
nainstaluje při každém sestavení. Když Garmin změní přihlašování a připojení přestane fungovat,
správce může v **Nastavení → Uživatelé** knihovnu aktualizovat (nainstaluje se do `/data/pydeps` a
doplněk se restartuje). Novější verzi v obrazu po aktualizaci doplňku použije sám.

**Co se synchronizuje** (každých 30 minut, po novém vážení hned, nebo tlačítkem **Synchronizovat teď**):

- **Posílat nová vážení do Garminu:** vážení z váhy, z historie i ruční, naměřená od připojení. Jdou
  jako soubor FIT s tělesným složením: váha, tuk, voda, svaly, kosti, BMI, bazální metabolismus,
  metabolický věk a viscerální tuk. V Garminu se pak ukážou jako vážení z váhy.
- **Přebírat nová vážení z Garminu:** vážení, která se v Garminu objeví odjinud (váha Index, ruční
  zápis v aplikaci), naměřená od připojení. Ve FitOrFat mají zdroj **Garmin**.
- **Když vážení tady smažu, smazat ho i v Garminu** (vypnuté): jinak se smazané vážení jen nabídne ke
  smazání ve srovnání.

Vážení na obou stranách se párují: stejné vážení je to, které má čas do 2 minut a váhu do 0,15 kg.
Spárované už nikam necestuje, takže se nic nezdvojí a nic se neposílá tam a zpátky. Vážení, které
někdo smazal přímo v Garminu, se tam samo znovu neposílá.

**Srovnání s Garminem** (pod kartou Garminu) ukazuje, kolik vážení je v obou, a rozdíly, o kterých
uživatel rozhodne sám (typicky starší vážení z doby před připojením):

- **Chybí v Garminu:** Poslat (jednotlivě nebo všechna) nebo Neposílat.
- **Chybí ve FitOrFat:** Převzít (jednotlivě nebo všechna) nebo Skrýt.
- **Smazané ve FitOrFat, v Garminu zůstala:** Smazat v Garminu nebo Nechat.
- **Skrytá a neposílaná:** co uživatel odmítl; jde to znovu nabízet.

Po připojení doplněk načte z Garminu vážení za posledních 10 let (a od nejstaršího vážení ve
FitOrFat), pak při každé synchronizaci poslední 3 týdny. **Porovnat znovu** načte celou historii
znovu. **Odpojit** smaže klíč a kopii vážení z Garminu, vážení na obou stranách zůstanou; po novém
připojení se znovu spárují.

### Když Garmin nefunguje

Všechno podstatné je v logu doplňku (karta Log), i bez volby `debug`:

- Po startu řádek `Garmin: knihovna 0.3.x; propojení: …` s verzí knihovny a stavem každého
  připojeného uživatele včetně poslední chyby.
- Každé selhání s tím, co se dělalo (přihlášení, ověření kódu, načtení vážení za dny, odeslání
  vážení…), a původní chybou knihovny: třída, HTTP stav a začátek odpovědi Garminu. Když chyba
  nepochází z knihovny (typicky Garmin nebo knihovna změnily rozhraní), i s tracebackem.
- Souhrn každé úplné synchronizace (po připojení, Porovnat znovu) s počty v obou, chybějícími
  a dobou běhu; u běžné synchronizace jen to, co se změnilo.
- Když Garmin pošle vážení v tvaru, kterému doplněk nerozumí, synchronizace se zastaví (aby se
  nic nebralo za smazané) a do logu jde struktura odpovědi bez hodnot.

E-maily, tokeny a hesla se z logu vymazávají, takže se dá vložit do hlášení chyby. Volba `debug`
přidá odpovědi Garminu a každou synchronizaci. Ty už obsahují vážení a kalorie; jména, ID účtu a
zařízení, profilové fotky, GPS polohy, názvy aktivit (Garmin je pojmenovává podle místa), datum
narození a IP adresa jsou v nich nahrazené `<skryto>`. Častá řešení:
přihlásit se znovu (Garmin zneplatnil přihlášení), **Aktualizovat knihovnu** v záložce Uživatelé
(Garmin změnil přihlašování), po blokaci počkat hodinu.

## Aktivity

Záložka **Aktivity** ukazuje aktivity a kalorie z Garminu (u připojeného Garminu volba **Načítat
aktivity a denní kalorie**, zapnutá). Jen se čtou, do Garminu se nic neposílá.

- **Kalorie jsou aktivní:** u aktivity celkové kalorie z Garminu bez bazálního metabolismu za tu dobu,
  u dne aktivní kalorie za celý den (aktivity i běžný pohyb). Bazální metabolismus se počítá zvlášť.
- Nahoře období (týden, měsíc, 3 měsíce, rok) a dlaždice: aktivní kalorie dnes (z toho aktivity),
  kroky dnes s cílem, průměr aktivních kalorií za den v období (celé dny, bez rozběhnutého dneška)
  a počet aktivit s jejich kaloriemi a časem.
- Pod tím dny s aktivitami, nejnovější nahoře, se souhrnem dne (kalorie, kroky). Každá aktivita má
  ikonu podle druhu, název, aktivní kalorie jako hlavní údaj, čas a vzdálenost (nebo délku a tep)
  a štítek zdroje. Když stejnou aktivitu přinese víc zdrojů (Garmin i Strava), je jednou se všemi
  štítky; připraveno pro Stravu.

Po připojení se načtou aktivity za poslední rok a denní kalorie a kroky za posledních 30 dní, pak při
každé synchronizaci poslední 2 týdny aktivit a poslední dny. **Porovnat znovu** načte znovu i rok
aktivit. Aktivita smazaná v Garminu zmizí i tady. Vypnutí volby nebo odpojení Garminu načtené
aktivity smaže, po zapnutí se načtou znovu. Aktivity nejsou v exportu, jsou to kopie z Garminu.

## Jídlo

Záložky **Jídelníček** (co kdo snědl, každý svoje) a **Knihovna** (jídla, která domácnost jí často,
společná pro všechny). Hodnoty jsou vždy na jednu porci (1 balení, 1 miska, 1 kus); u zápisu se volí,
kolik porcí to bylo. Sleduje se energie, bílkoviny, tuky, sacharidy a, kde jsou známé, cukry,
vláknina a sodík.

**Přidat jídlo** nabídne:

- **Fotka:** otevře foťák (další fotky i z galerie, nejvýš 4). Vyfotit jde jídlo, etiketu
  s výživovými hodnotami (營養標示) nebo menu, nepovinně s doplněním („velká porce“, „半糖“). Claude
  z etikety hodnoty opíše (počítá i s 每一份量 a 本包裝含 N 份, výchozí je celé balení), u jídla bez
  etikety je odhadne i s rozpětím. Zná tchajwanské pouliční jídlo, jídlo ze 7-Eleven a FamilyMart
  i nápoje z čajoven (cukr, velikost, přísady). Obrázkem jídla se stane fotka, na které je jídlo
  (ne etiketa ani menu); u každé položky jde při kontrole vybrat jinou z poslaných fotek, vyfotit
  novou nebo nechat bez fotky. Tak jde poslat etiketu na přečtení a v knihovně mít fotku celého jídla.
- **Popsat:** totéž z textu, česky, anglicky i čínsky („雞排 a 半糖珍奶“).
- **Oblíbené:** oblíbená jídla z knihovny, nedávno snědená a hledání v knihovně; klepnutí přidá.
- **Ručně:** název a hodnoty sám.

Pak se všechno ukáže ke kontrole: u každé položky porce (−/+), hodnoty k opravě a **Uložit do
knihovny** (u opsané etikety předvyplněné). Claude dostává i seznam knihovny, takže jídlo, které
už v ní je, pozná a vezme jeho hodnoty. Nakonec druh jídla (snídaně, oběd, večeře, svačina) a čas.

V Jídelníčku je nahoře karta **Dnes**: snědeno, výdej z Garminu (celkový denní, klid + pohyb)
a bilance (snědeno − výdej), pruh s ryskou u příjmu, se kterým půjdete k cílové váze tempem
z profilu, a verdikt **na cíli** (±100 kcal), **zbývá** nebo **přes cíl**. Dokud den neskončí,
počítá se výdej jako obvyklý den za poslední 4 týdny (nebo víc, když už ho Garmin ukazuje víc).
Bez cílové váhy je cílem váhu udržet. Každý den v seznamu má stejný řádek (výdej · bilance · verdikt).
Dlaždice: průměr za den, průměrná bilance za celé dny se zápisem, bílkoviny dnes a za den (i na kg
váhy). Bez Garminu karta Dnes jen řekne, kde ho připojit. Klepnutí na zapsané jídlo změní porci, druh, čas,
uloží ho do knihovny nebo ho smaže. V záložce Váha přibude v energetické bilanci **Zapsáno**
(průměr ze dnů se zápisem, od 3 dnů) s porovnáním s odhadem příjmu z váhy: když je zápis o hodně
nižší, část jídla chybí nebo je podhodnocená.

Knihovna: hledání (česky, čínsky, podle obchodu), filtry Oblíbené, Přidal jsem a podle obchodů.
U jídla fotka, názvy, obchod nebo stánek, porce, hodnoty, poznámka a hvězdička oblíbené (každý má
svoje). **Vyfotit etiketu** / **Etiketa z galerie** pošle Claudovi fotku etikety (z galerie i víc, nejvýš 4) jen k přečtení,
obrázkem jídla zůstane jeho fotka; **Odhadnout z fotky jídla** odhadne hodnoty z obrázku jídla. Zapsaný jídelníček si drží vlastní
kopii hodnot, takže úprava nebo smazání v knihovně nic zapsaného nezmění.

**Claude:** API klíč z [Claude Console](https://console.anthropic.com) (API keys) do volby
`anthropic_api_key`. API se platí zvlášť podle spotřeby, předplatné Claude Pro ho nezahrnuje. Doplněk
používá model `claude-opus-5-5`; jedno rozpoznání stojí zhruba 3–8 centů (log doplňku u každého
rozpoznání vypíše tokeny a odhad ceny). Když Claude požadavek odmítne, zkusí se automaticky záložní
model. Fotky odcházejí do Anthropicu jen při rozpoznávání; ve FitOrFat se ukládají zmenšené
(`/data/photos`), smaží se se svým záznamem a jsou v exportu i zálohách.

## Data a zálohy

Data jsou v SQLite databázi `/data/fitorfat.db`, nastavení v `/data/settings.json`, přístupové
klíče ke Garminu v `/data/secrets/`. Všechno je součástí záloh Home Assistantu.

- **Stáhnout zálohu** (správce): ZIP s jedním CSV na tabulku, fotkami jídel (`photos/`), `settings.json`
  a `manifest.json`.
  CSV jsou v UTF-8 a otevřou se v Excelu i Numbers.
- **Stáhnout moje data** (každý uživatel v Nastavení → Profil): ZIP jen s vlastními daty, bez nastavení.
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
  s přiřazením uživatelů. Správce (volba `admins`) se nastaví znovu v konfiguraci doplňku a každý
  si znovu připojí Garmin (vážení se spárují samy, nic se nezdvojí).

## Lokální vývoj

```sh
./run.sh            # http://localhost:8099/?as=David (správce), ?as=Jana
```

Data jdou do `dev_data/`. Rozpoznávání jídla bez klíče odpovídá testovacími položkami; se skutečným
Claude: `pip install anthropic` a `ANTHROPIC_API_KEY=… ./run.sh`. Garmin je v dev režimu testovací náhrada (`fake_garmin.py`, účty v
`dev_data/fake_garmin.json`): přihlásí jakýkoli e-mail, heslo `mfa` chce kód `123456`, `spatne` je
špatné heslo, `limit` je zablokované přihlašování. Se skutečným Garminem:
`pip install garminconnect` a `./run.sh --real-garmin`. `--debug` zapne ladicí výpisy jako volba `debug`.

Vážení z váhy jde v dev režimu nasimulovat:

```sh
curl -X POST localhost:8099/api/dev/event -d '{"person_entity": "person.david", "person": "David",
  "weight": 80.4, "fat_percent": 19.2, "measured_at": "2026-12-05T07:00:00+08:00"}'
```
