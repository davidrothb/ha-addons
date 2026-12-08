# Changelog

## 0.7.0

- **Snědeno vs. výdej:** v Jídelníčku nahoře karta **Dnes** se snědeným, výdejem z Garminu, bilancí
  a pruhem k cíli: na cíli, kolik zbývá, nebo o kolik je den přes. Cíl je bilance, se kterou jdete
  k cílové váze tempem z profilu (bez cíle udržet váhu). Stejný verdikt má každý den v seznamu
  a nová dlaždice **Bilance za den** ukáže průměr. Dlaždice Dnes je pryč, přešla do karty.
- **Cílový tělesný tuk** v profilu: dlaždice **Tuk do cíle** s tempem a odhadem kdy, cíl i v grafu
  tělesného tuku.
- **Fotka jídla zvlášť od fotky na rozpoznání:** Claude vybere za obrázek fotku, na které je jídlo
  (etiketa ani menu jím nebudou). Při kontrole jde u každé položky vybrat jinou z poslaných fotek,
  vyfotit novou nebo nechat bez fotky. V knihovně **Vyfotit etiketu** / **Etiketa z galerie** jen
  přečte etiketu (i z víc fotek, třeba přední strana a tabulka) a fotka jídla zůstane. Kde jde jen
  jedna fotka (obrázek jídla), galerie nedovolí vybrat víc.

## 0.6.1

- Oprava: verze 0.6.0 se v Home Assistantu nesestavila (soubor food.py chyběl v sestavení).

## 0.6.0

- **Jídelníček:** **Přidat jídlo** nabídne fotku, popis textem, oblíbené a knihovnu, nebo ruční zápis.
  Z fotky (jídlo, etiketa 營養標示, menu) nebo popisu pozná jídlo Claude: z etikety hodnoty opíše,
  u jídla bez etikety je odhadne i s rozpětím. Zná tchajwanské pouliční jídlo, 7-Eleven a FamilyMart
  i čajovny. Před zápisem jde u každé položky upravit porce a hodnoty. Sleduje se energie, bílkoviny,
  tuky, sacharidy, cukry, vláknina a sodík. Dny po jídlech s dlaždicemi; klepnutím jde zápis upravit
  nebo smazat.
- **Knihovna jídel** pro celou domácnost: karty s fotkou, hledání česky i čínsky, filtry podle obchodu,
  vlastní oblíbené. Jídlo do ní jde uložit při zapisování, z fotky etikety nebo ručně.
- V energetické bilanci nová dlaždice **Zapsáno**: průměr ze dnů se zápisem a jak se liší od příjmu
  odhadnutého z váhy.
- Nová volba `anthropic_api_key` (API klíč Claude). Bez ní jde jídlo zapisovat ručně a z knihovny.
- Záloha a export obsahují jídla, knihovnu i fotky.

## 0.5.0

- **Energetická bilance:** v záložce Váha nová karta, která ze změny trendu váhy za 28 dní
  (7 700 kcal na kilo) spočítá denní přebytek nebo deficit. S Garminem ukáže i průměrný denní výdej,
  odhad skutečného příjmu a kolik jíst denně méně nebo více, abyste hubli nebo přibírali zvoleným
  tempem. Když by doporučený příjem klesl pod bazální metabolismus, karta upozorní.
- V profilu nová volba **Tempo k cíli** (0,25 až 1 kg za týden, výchozí 0,5).
- Dlaždice Tempo ukáže hodnotu už po 2 týdnech vážení. Dřív čekala na celé 4 týdny historie.

## 0.4.1

- **Oznámení po vážení:** v profilu si každý vybere telefon (aplikace Home Assistant) nebo jinou službu
  `notify`. Po novém vážení z váhy, které se uloží k němu, přijde oznámení s váhou, tukem a změnou od
  posledního vážení; klepnutí otevře FitOrFat. Tlačítko **Vyzkoušet** pošle zkušební oznámení.
- Ladicí výpisy (`debug`) skrývají v odpovědích Garminu osobní údaje: jména, ID účtu a zařízení,
  profilové fotky, GPS polohy, názvy aktivit, datum narození a IP adresu. Odpadl i dlouhý seznam
  oprávnění účtu, takže se do výpisu vejde víc užitečného.

## 0.4.0

- **Aktivity z Garminu:** záložka Aktivity ukazuje aktivity s aktivními kaloriemi (bez bazálního
  metabolismu) jako hlavním údajem, ikonou podle druhu, vzdáleností nebo délkou a štítkem zdroje.
  Nahoře aktivní kalorie a kroky dnes, průměr za den a souhrn aktivit za zvolené období; aktivity jsou
  po dnech se souhrnem dne. Jen čtení, do Garminu se nic neposílá.
- V kartě Garminu nová volba **Načítat aktivity a denní kalorie** (zapnutá). Po připojení se načte rok
  aktivit a 30 dní denních kalorií a kroků.
- Připraveno na více zdrojů: stejná aktivita z Garminu i Stravy bude jedna se dvěma štítky.
- Oprava grafu: trendová čára mohla vyletět z grafu přes celou stránku, když poslední měření před
  obdobím bylo staré a hodně jiné (typicky tuk z dávné historie z Garminu). Trend teď navazuje na
  hodnotu před obdobím, jen když není zastaralá, osa ji zahrne a čára je oříznutá na plochu grafu.
  Stejně se počítá dlaždice Za období.

## 0.3.1

- **Profil z Garminu:** s připojeným Garminem doplní tlačítko **Načíst z Garminu** v profilu pohlaví,
  datum narození a výšku. Formulář ukáže, co se změnilo, a uloží se až po kontrole.
- **Seznam měření na vlastní obrazovce:** v záložce Váha je místo seznamu karta **Měření** (kolik za
  období, poslední vážení); klepnutí otevře celý seznam s výběrem období a mazáním, šipka zpět vrátí.
- V logu po startu je čas poslední synchronizace s Garminem v místním čase jako ostatní řádky (byl v UTC).

## 0.3.0

- **Garmin Connect:** každý uživatel si v Nastavení → Propojení připojí svůj účet e-mailem a heslem
  (i s ověřovacím kódem). Ukládá se jen přístupový klíč od Garminu, heslo ne.
- Vážení jdou oběma směry: nová vážení z váhy (i ruční) se posílají do Garminu s tělesným složením,
  vážení, která se v Garminu objeví odjinud (váha Index, ruční zápis), se převezmou. Každých 30 minut
  a po novém vážení hned. Vážení se párují, takže nic nejde dvakrát ani tam a zpátky.
- **Srovnání s Garminem:** co je v obou, co chybí v Garminu, co chybí ve FitOrFat a co je smazané
  tady, ale v Garminu zůstalo; u každého poslat, převzít, smazat v Garminu nebo skrýt, jednotlivě
  i hromadně. Volitelně se smazání vážení promítne i do Garminu.
- Knihovna pro Garmin (garminconnect) je vždy v nejnovější verzi; správce ji může aktualizovat i
  z nastavení, když Garmin změní přihlašování.
- **Nastavení pro každého:** každý uživatel má svůj **Profil** (pohlaví, datum narození, výška, cíl,
  stažení svých dat) a **Propojení**. Správce má navíc **Uživatelé** (s přehledem, kdo má co
  propojené), **Váha** (čí vážení jsou čí, osoba v HA i osoba na váze) a **Záloha**.
- Odebraný uživatel přijde jen o přístup; profil a data zůstanou pro opětovné přidání.
- **Log pro rychlé ladění:** po startu verze knihovny Garmin a stav propojení; u každé chyby co se
  dělalo a původní chyba Garminu (HTTP stav, odpověď, u neznámých chyb traceback); souhrn úplné
  synchronizace. E-maily a tokeny se z logu mažou. Nová volba `debug` vypisuje i celé odpovědi Garminu.
- Neočekávaná chyba v synchronizaci nezastaví ostatní uživatele a ukáže se u propojení; chyba
  ve stránce vrátí srozumitelnou hlášku a traceback jde do logu.
- Když Garmin pošle vážení v nečekaném tvaru, synchronizace se zastaví místo toho, aby je brala
  za smazaná.

## 0.2.0

- Hlavní stránka má záložky **Váha**, **Jídelníček**, **Aktivity** a **Trenér** (zatím jen Váha je hotová).
- **Váha z Xiaomi S400:** doplněk poslouchá událost `xiaomi_s400_measurement` a vážení přiřadí podle
  osoby v HA, nebo podle osoby na váze. Po každém připojení k HA dočte z historie senzorů vážení,
  která přišla, když neběžel (i ta, která integrace po restartu HA načte z váhy bez události).
- **Záložka Váha:** období (měsíc až vše), výběr, co grafovat (váha, tuk, svaly, voda, BMI, …), trend
  týdenní nebo měsíční (dlouhodobý), cílová váha v grafu. Dlaždice s trendem, změnou za období, tempem
  (kg/týden) a odhadem, kdy bude cíl. Seznam měření s mazáním a ruční zadání vážení. Nová vážení se
  ukážou hned.
- **Nastavení → Váha:** stav spojení, osoba na váze pro každého uživatele, nepřiřazená vážení
  (přiřadit nebo zahodit), doplnění z historie a načtení starších vážení z dlouhodobých statistik HA.
- **Import zálohy s přiřazením uživatelů:** u každého uživatele ze zálohy jde vybrat, komu tady jeho
  data patří (návrh podle ID, pak podle jména), nebo je nepřenášet. Export proto obsahuje i jména
  uživatelů. Uživatelé, kteří data dostanou, přibudou mezi uživatele; profily jdou převzít volitelně.
- Databáze: všechny hodnoty z váhy (i druhá impedance, skóre a typ těla); smazané vážení zůstává
  skryté, aby ho historie nevrátila.

## 0.1.0

- První verze: panel v postranní liště pro všechny uživatele HA, každý vidí jen svůj přehled.
- Nastavení rozdělené do záložek. **Uživatelé:** správce přidává uživatele z Home Assistantu,
  u každého osoba v HA (pro vážení z váhy S400), pohlaví, datum narození, výška a cílová váha.
  **Záloha:** stažení všech dat jako ZIP s CSV a nahrání zálohy (sloučí se, nic se nepřepíše).
- Každý uživatel si může stáhnout svoje data.
- Data jsou v SQLite (`/data/fitorfat.db`), takže jsou i v zálohách Home Assistantu.
