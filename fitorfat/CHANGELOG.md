# Changelog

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
