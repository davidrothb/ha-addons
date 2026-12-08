"""Food: the household's food library, each member's food log, and Claude reading photos and text.

The library (foods) is shared by all members: a 7-Eleven onigiri whose label one member photographed
is there for everyone. Favourites and the log are each member's own. Nutrition is always for one
portion (serving: "1 balení (220 g)", "1 miska", "1 kus"); a log entry says how many portions were
eaten (amount) and keeps its own copy of the values, so editing the library later never changes
what was eaten.

Photos: the page shrinks them and uploads them first (POST /api/photo), then names them when asking
Claude, logging or saving a library item. Files are /data/photos/<random hex>.jpg; uploads nobody
used are removed after a day, a photo no row names any more right away.

Claude (claude-opus-5-5 through the Anthropic API, key in the add-on option anthropic_api_key)
gets the photos and/or the text with the library's items, and answers with a list of items in a
fixed JSON shape (structured output): exact values from a nutrition label, an estimate with a range
for a dish, or a library item when it recognises one. The member checks the list before it is saved.
In --dev mode without a key a stand-in answers with made-up items.
"""

import base64
import json
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ha import TZ, log
from store import PHOTO_NAME

MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"  # a declined request is re-run on another model
PRICE_PER_MTOK = {"input": 4.0, "cache_write": 5.0, "cache_read": 0.2, "output": 20.0}  # for the log line
MAX_PHOTO = 8 * 1024 * 1024
MAX_PHOTOS = 4            # photos in one question to Claude
ORPHAN_HOURS = 24         # an upload nobody used is removed after this
LIBRARY_IN_PROMPT = 300   # library items Claude sees (the member's most used first)
MEALS = ("breakfast", "lunch", "dinner", "snack")
SOURCES = ("label", "estimate", "manual", "library")
CONFIDENCE = ("high", "medium", "low")
# Per portion: (lowest, highest, decimals). Out of range = left empty (kcal: refused).
NUTRIENTS = {
    "kcal": (0, 5000, 0),
    "protein_g": (0, 500, 1),
    "fat_g": (0, 500, 1),
    "carbs_g": (0, 1000, 1),
    "sugar_g": (0, 1000, 1),
    "fiber_g": (0, 200, 1),
    "sodium_mg": (0, 20000, 0),
}
TEXTS = {"name": 120, "name_zh": 120, "brand": 80, "serving": 80, "note": 300}
FOOD_COLUMNS = ("name", "name_zh", "brand", "serving", "serving_g", *NUTRIENTS, "source", "photo", "note")
LOG_COLUMNS = ("meal", "food_uid", "name", "name_zh", "brand", "serving", "serving_g", "amount", *NUTRIENTS,
               "kcal_low", "kcal_high", "source", "confidence", "photo", "note")


class FoodError(ValueError):
    """Something the member should read (Czech), not a bug."""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def number(value, low: float, high: float, digits: int) -> float | None:
    try:
        n = float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None
    if n != n or not low <= n <= high:
        return None
    return round(n, digits) if digits else round(n)


def text(value, limit: int) -> str | None:
    s = " ".join(str(value or "").split())[:limit]
    return s or None


def clean_item(raw: dict, photos: set[str]) -> dict:
    """One food (library item or log entry) from the page or from Claude; FoodError when it has no
    name or no calories. photos: the photo names that exist (anything else is dropped)."""
    if not isinstance(raw, dict):
        raise FoodError("Neplatná položka.")
    item = {k: text(raw.get(k), n) for k, n in TEXTS.items()}
    if not item["name"]:
        raise FoodError("Každé jídlo potřebuje název.")
    for key, (low, high, digits) in NUTRIENTS.items():
        item[key] = number(raw.get(key), low, high, digits)
    if item["kcal"] is None:
        raise FoodError(f"{item['name']}: chybí kalorie (0–5000 kcal na porci).")
    item["serving_g"] = number(raw.get("serving_g"), 0, 5000, 0) or None
    low = number(raw.get("kcal_low"), 0, 5000, 0)
    high = number(raw.get("kcal_high"), 0, 5000, 0)
    ok = low is not None and high is not None and low <= item["kcal"] <= high and high > low
    item["kcal_low"], item["kcal_high"] = (low, high) if ok else (None, None)
    item["source"] = raw.get("source") if raw.get("source") in SOURCES else "manual"
    item["confidence"] = raw.get("confidence") if raw.get("confidence") in CONFIDENCE else None
    item["amount"] = number(raw.get("amount", 1), 0.05, 50, 2) or 1
    photo = str(raw.get("photo") or "")
    item["photo"] = photo if photo in photos else None
    uid = str(raw.get("food_uid") or "")
    item["food_uid"] = uid if len(uid) == 32 and uid.isalnum() else None
    return item


# --- what Claude is told -----------------------------------------------------------------------

SYSTEM = """You help a household in Taiwan keep a food diary. They photograph or describe what they \
ate; you list each item with its calories and macronutrients so it can be logged. They eat mostly \
Taiwanese food: street food and night-market stalls (雞排, 滷肉飯, 蚵仔煎, 鹽酥雞, 臭豆腐, 蔥油餅, \
小籠包, 水煎包, 刈包, 胡椒餅, 大腸包小腸, 滷味, 便當), convenience-store food from 7-Eleven, \
FamilyMart and Hi-Life (飯糰, 便當, 三明治, 茶葉蛋, 關東煮, 地瓜, microwave meals, bottled and \
cup drinks), hand-shaken tea shops (珍珠奶茶 and the like) and ordinary restaurants.

What the photos can show, and what to do:
- A Taiwanese nutrition label (營養標示): copy the values exactly; source "label", confidence \
"high". The label gives values per serving (每一份量 X 公克) and per 100 g (每100公克), and how many \
servings the package holds (本包裝含 N 份). Unless the text says otherwise, assume the whole package \
was eaten: one portion is the whole package (serving "1 balení (X g)", the per-serving values \
times N), amount 1. 熱量 = kcal (大卡); 蛋白質 protein; 脂肪 fat; 碳水化合物 carbohydrates; 糖 sugar; \
膳食纖維 fiber; 鈉 sodium in mg. If only the package front is visible and you know the product, \
estimate from what you know and say so in the note (source "estimate").
- A dish, a plate, a bowl, food in a paper bag or a box: estimate. Judge the portion from what is \
visible (bowl and box sizes, chopsticks, hands) and typical Taiwanese portions; count the frying \
oil, sugar in sauces and marinades (滷, 三杯, 糖醋), lard and rice. Give the most likely kcal and a \
realistic range (kcal_low, kcal_high) for one portion; source "estimate"; confidence by how sure \
you are of both the dish and the portion.
- A menu or a price list next to the food: use it to name the dish and the size.
- Several photos are usually the same meal from more sides, or a dish plus its label: don't count \
one thing twice.
- Drinks from tea shops: the sugar level (全糖, 少糖 ≈ 70 %, 半糖 ≈ 50 %, 微糖 ≈ 30 %, 一分糖, 無糖), \
the size (中杯 ≈ 500 ml, 大杯 ≈ 700 ml) and toppings (珍珠, 椰果, 布丁, 奶蓋, 芋圓) change the calories \
a lot. Read them from the cup's sticker or the text. If unknown, assume 中杯, 半糖, and say so in \
the note.
- The text may be in Czech, English or Chinese; it can describe the food alone or add to the photos \
(portion, what was left over, how many people shared it). Follow it.

The household's library of foods they have logged before is listed below (id | name | Chinese \
name | brand or place | portion | kcal). When an item is clearly one of them (the same product, or \
the same dish from the same place), set library_id to its id and use its portion; otherwise null. \
A similar dish from somewhere else is not the same item.

Each item:
- name: short and in Czech, what it is ("Smažené kuřecí řízek", "Čaj s mlékem a tapiokou, \
půl cukru"); name_zh: the Chinese name from the package, menu or the usual one, else ""; brand: \
7-Eleven, FamilyMart, the chain or the place if known, else "".
- serving: one natural portion in Czech ("1 balení (220 g)", "1 miska", "1 kus", "1 kelímek \
700 ml"); serving_g its weight in grams if known or estimated, else null.
- amount: how many such portions were eaten (two tea eggs: serving "1 vejce", amount 2). Usually 1.
- All nutrition values are for ONE portion: kcal, protein_g, fat_g, carbs_g, and sugar_g, fiber_g \
(g), sodium_mg (mg) when the label has them or you can estimate them reasonably, else null.
- photo_index: which photo (0 = the first) shows this item best as food: the dish, the drink, the \
package front; never a nutrition label or a menu. null when no photo shows the food itself (only \
its label, or no photos). It becomes the item's picture in the diary.
- note: one short sentence in Czech with what you assumed (portion, sugar level, what is in it), \
or "".

List items separately when they would be logged separately (the rice box and the drink), not the \
parts of one dish. If there is no food in the photos or the text, return no items and say why in \
message. message: one short sentence in Czech for the person, or "" when there is nothing to say."""

_NUMBER_OR_NULL = {"anyOf": [{"type": "number"}, {"type": "null"}]}
ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "name_zh": {"type": "string"},
        "brand": {"type": "string"},
        "serving": {"type": "string"},
        "serving_g": _NUMBER_OR_NULL,
        "amount": {"type": "number"},
        "kcal": {"type": "number"},
        "kcal_low": {"type": "number"},
        "kcal_high": {"type": "number"},
        "protein_g": {"type": "number"},
        "fat_g": {"type": "number"},
        "carbs_g": {"type": "number"},
        "sugar_g": _NUMBER_OR_NULL,
        "fiber_g": _NUMBER_OR_NULL,
        "sodium_mg": _NUMBER_OR_NULL,
        "source": {"type": "string", "enum": ["label", "estimate"]},
        "confidence": {"type": "string", "enum": list(CONFIDENCE)},
        "library_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "photo_index": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "note": {"type": "string"},
    },
    "required": ["name", "name_zh", "brand", "serving", "serving_g", "amount", "kcal", "kcal_low", "kcal_high",
                 "protein_g", "fat_g", "carbs_g", "sugar_g", "fiber_g", "sodium_mg", "source", "confidence",
                 "library_id", "photo_index", "note"],
    "additionalProperties": False,
}
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": ITEM_SCHEMA}, "message": {"type": "string"}},
    "required": ["items", "message"],
    "additionalProperties": False,
}


class Food:
    def __init__(self, app, data_dir: Path):
        self.app = app
        self.store = app.store
        self.dev = app.dev
        self.photos = data_dir / "photos"
        self.photos.mkdir(exist_ok=True)
        self.cleanup_lock = threading.Lock()
        self.last_cleanup = 0.0

    # --- Claude --------------------------------------------------------------------------------

    def api_key(self) -> str:
        key = str(self.app.options.get("anthropic_api_key") or "").strip()
        return key or (os.environ.get("ANTHROPIC_API_KEY", "").strip() if self.dev else "")

    def ai_status(self) -> str:
        """"claude" (a key is set), "fake" (dev without a key) or "" (no key: photos and text are off)."""
        return "claude" if self.api_key() else "fake" if self.dev else ""

    def log_startup(self) -> None:
        status = self.ai_status()
        log("Jídlo: " + {"claude": f"rozpoznávání přes Claude ({MODEL})", "fake": "rozpoznávání testovací (dev, bez klíče)",
                         "": "bez klíče Claude (volba anthropic_api_key), z fotky a textu nejde zapisovat"}[status]
            + f"; knihovna {self.store.rows('SELECT COUNT(*) AS n FROM foods')[0]['n']} jídel.")

    def library_lines(self, user_id: str) -> str:
        rows = self.store.rows(
            "SELECT f.id, f.name, f.name_zh, f.brand, f.serving, f.kcal, "
            "(SELECT COUNT(*) FROM food_log l WHERE l.food_uid = f.uid AND l.user_id = ?) AS uses "
            "FROM foods f ORDER BY uses DESC, f.updated_at DESC LIMIT ?", (user_id, LIBRARY_IN_PROMPT))
        if not rows:
            return "The library is empty."
        return "\n".join(" | ".join(str(v) for v in (r["id"], r["name"], r["name_zh"] or "", r["brand"] or "",
                                                     r["serving"] or "", f"{r['kcal']:.0f} kcal")) for r in rows)

    def analyze(self, user: dict, photos: list, note: str) -> dict:
        """Ask Claude what the photos and/or the text show. Returns {"items": [...], "message"} with
        items ready for the page to check (library matches filled in from the library)."""
        names = [str(p) for p in photos if PHOTO_NAME.fullmatch(str(p)) and (self.photos / str(p)).is_file()]
        if len(names) != len(photos):
            raise FoodError("Fotka se nenašla, nahraj ji znovu.")
        if len(names) > MAX_PHOTOS:
            raise FoodError(f"Najednou jde nejvýš {MAX_PHOTOS} fotky.")
        note = " ".join(str(note or "").split())[:1000]
        if not names and not note:
            raise FoodError("Přidej fotku nebo napiš, co jsi jedl.")
        status = self.ai_status()
        if not status:
            raise FoodError("Rozpoznávání jídla potřebuje API klíč Claude; správce ho zadá v konfiguraci doplňku.")
        started = time.monotonic()
        answer = self.ask_claude(names, note, user["id"]) if status == "claude" else self.fake_answer(names, note)
        items = []
        known = {r["id"]: r for r in self.store.rows("SELECT * FROM foods")}
        for raw in answer.get("items") or []:
            if not isinstance(raw, dict):
                continue
            found = known.get(raw.get("library_id")) if isinstance(raw.get("library_id"), int) else None
            if found:
                item = self.from_library(found)
                item["amount"] = number(raw.get("amount"), 0.05, 50, 2) or 1
                item["note"] = "Podle knihovny."
            else:
                # the photo of the food itself, not of its label (none when only the label was sent)
                index = raw.get("photo_index")
                photo = names[index] if isinstance(index, int) and 0 <= index < len(names) else None
                raw = {**raw, "photo": photo}
                try:
                    item = clean_item(raw, set(names))
                except FoodError:
                    continue
            items.append(item)
        message = text(answer.get("message"), 300) or ""
        log(f"Jídlo: {user['name']} – rozpoznané položky: {len(items)} (fotky: {len(names)}"
            + (", s textem" if note else "") + f"), {time.monotonic() - started:.0f} s.")
        return {"items": items, "message": message}

    def ask_claude(self, photos: list[str], note: str, user_id: str) -> dict:
        try:
            import anthropic
        except ImportError:
            raise FoodError("Knihovna anthropic v doplňku chybí.") from None
        content: list[dict] = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode((self.photos / p).read_bytes()).decode()}}
            for p in photos
        ]
        when = datetime.now(TZ).strftime("%A %H:%M")
        ask = (f"Photos: {len(photos)}. " if photos else "No photo, only the text. ") + f"Local time now: {when}."
        if note:
            ask += f"\nWhat the person wrote: {note}"
        content.append({"type": "text", "text": ask})
        client = anthropic.Anthropic(api_key=self.api_key(), timeout=180.0, max_retries=2)
        try:
            response = client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": ANSWER_SCHEMA}},
                system=[
                    {"type": "text", "text": SYSTEM},
                    {"type": "text", "text": "The library:\n" + self.library_lines(user_id),
                     "cache_control": {"type": "ephemeral"}},
                ],
                messages=[{"role": "user", "content": content}],
            )
        except anthropic.AuthenticationError:
            raise FoodError("Claude nepřijal API klíč. Zkontroluj ho v konfiguraci doplňku.") from None
        except anthropic.PermissionDeniedError as exc:
            raise FoodError(f"Claude odmítl přístup: {exc.message}") from None
        except anthropic.RateLimitError:
            raise FoodError("Claude má moc požadavků, zkus to za chvíli.") from None
        except anthropic.BadRequestError as exc:  # also a used-up credit balance
            log(f"Jídlo: Claude vrátil 400: {exc.message}")
            raise FoodError(f"Claude požadavek odmítl: {exc.message}") from None
        except anthropic.APIStatusError as exc:
            log(f"Jídlo: Claude vrátil {exc.status_code}: {exc.message}")
            raise FoodError(f"Claude teď nefunguje (chyba {exc.status_code}), zkus to za chvíli.") from None
        except anthropic.APIConnectionError as exc:
            log(f"Jídlo: Claude nedostupný: {exc}")
            raise FoodError("Claude není dostupný (síť). Zkus to znovu.") from None
        usage = response.usage
        cost = (usage.input_tokens * PRICE_PER_MTOK["input"] + usage.output_tokens * PRICE_PER_MTOK["output"]
                + (usage.cache_creation_input_tokens or 0) * PRICE_PER_MTOK["cache_write"]
                + (usage.cache_read_input_tokens or 0) * PRICE_PER_MTOK["cache_read"]) / 1e6
        log(f"Jídlo: Claude {response.model}, tokeny {usage.input_tokens} + {usage.output_tokens} "
            f"(cache {usage.cache_read_input_tokens or 0}), asi ${cost:.3f}, request {response._request_id}.")
        if response.stop_reason == "refusal":
            raise FoodError("Claude tohle odmítl zpracovat.")
        if response.stop_reason == "max_tokens":
            raise FoodError("Odpověď Clauda byla moc dlouhá. Zkus méně fotek.")
        body = next((b.text for b in response.content if b.type == "text"), "")
        try:
            answer = json.loads(body)
        except ValueError:
            log(f"Jídlo: odpověď Clauda není JSON: {body[:300]!r}")
            raise FoodError("Claude odpověděl v nečekaném tvaru, zkus to znovu.") from None
        if self.app.options.get("debug"):
            log("Jídlo [debug]: " + json.dumps(answer, ensure_ascii=False)[:3000])
        return answer if isinstance(answer, dict) else {}

    def fake_answer(self, photos: list[str], note: str) -> dict:
        """Dev stand-in: an item per part of the text (split by + or ,), else a dish and a drink."""
        time.sleep(1)
        parts = [p.strip() for p in note.replace("+", ",").split(",") if p.strip()] if note else []
        if not parts:
            return {"message": "Testovací odpověď (dev bez klíče).", "items": [
                {"name": "Rýže s dušeným vepřovým", "name_zh": "滷肉飯", "brand": "", "serving": "1 miska",
                 "serving_g": 250, "amount": 1, "kcal": 520, "kcal_low": 420, "kcal_high": 650, "protein_g": 16,
                 "fat_g": 22, "carbs_g": 64, "sugar_g": 6, "fiber_g": 1, "sodium_mg": 900, "source": "estimate",
                 "confidence": "medium", "library_id": None, "photo_index": 0, "note": "Střední miska, porce rýže asi 200 g."},
                {"name": "Čaj s mlékem a tapiokou, půl cukru", "name_zh": "珍珠奶茶 半糖", "brand": "",
                 "serving": "1 kelímek 700 ml", "serving_g": 700, "amount": 1, "kcal": 450, "kcal_low": 380,
                 "kcal_high": 560, "protein_g": 4, "fat_g": 12, "carbs_g": 80, "sugar_g": 40, "fiber_g": None,
                 "sodium_mg": None, "source": "estimate", "confidence": "low", "library_id": None,
                 "photo_index": None, "note": "Předpokládám 大杯 a 半糖."},
            ]}
        return {"message": "Testovací odpověď (dev bez klíče).", "items": [
            {"name": p[:60], "name_zh": "", "brand": "", "serving": "1 porce", "serving_g": None, "amount": 1,
             "kcal": 300 + 50 * i, "kcal_low": 220 + 50 * i, "kcal_high": 400 + 50 * i, "protein_g": 12, "fat_g": 10,
             "carbs_g": 40, "sugar_g": None, "fiber_g": None, "sodium_mg": None, "source": "estimate",
             "confidence": "low", "library_id": None, "photo_index": None, "note": "Testovací odhad."}
            for i, p in enumerate(parts)]}

    # --- photos ----------------------------------------------------------------------------------

    def save_photo(self, data: bytes) -> str:
        if not data.startswith(b"\xff\xd8") or len(data) > MAX_PHOTO:
            raise FoodError("Fotka musí být JPEG do 8 MB.")
        name = secrets.token_hex(16) + ".jpg"
        (self.photos / name).write_bytes(data)
        if time.monotonic() - self.last_cleanup > 6 * 3600:
            threading.Thread(target=self.cleanup, daemon=True).start()
        return name

    def photo(self, name: str) -> bytes | None:
        path = self.photos / name
        return path.read_bytes() if PHOTO_NAME.fullmatch(name) and path.is_file() else None

    def existing_photos(self, names) -> set[str]:
        return {str(n) for n in names if n and PHOTO_NAME.fullmatch(str(n)) and (self.photos / str(n)).is_file()}

    def cleanup(self, names: list[str] | None = None) -> int:
        """Remove photo files no row names: the given ones (just let go of), else every such file
        older than ORPHAN_HOURS (an upload that was never used)."""
        with self.cleanup_lock:
            used = self.store.photo_names()
            if names is not None:
                candidates = [self.photos / n for n in names if n and PHOTO_NAME.fullmatch(n)]
            else:
                self.last_cleanup = time.monotonic()
                limit = time.time() - ORPHAN_HOURS * 3600
                candidates = [p for p in self.photos.glob("*.jpg") if p.stat().st_mtime < limit]
            removed = 0
            for path in candidates:
                if path.name not in used and path.is_file():
                    path.unlink()
                    removed += 1
        if removed and names is None:
            log(f"Jídlo: smazáno {removed} nepoužitých fotek.")
        return removed

    # --- library ---------------------------------------------------------------------------------

    @staticmethod
    def from_library(row: dict) -> dict:
        """A library item as an item to log."""
        item = {k: row.get(k) for k in ("name", "name_zh", "brand", "serving", "serving_g", *NUTRIENTS, "photo", "note")}
        return item | {"food_uid": row["uid"], "source": "library", "amount": 1, "kcal_low": None, "kcal_high": None,
                       "confidence": None, "library_source": row["source"]}

    def library(self, user_id: str) -> dict:
        """The whole library for the page, with the member's favourites and how often they log each."""
        foods = self.store.rows(
            "SELECT f.*, (fav.food_uid IS NOT NULL) AS favorite, "
            "(SELECT COUNT(*) FROM food_log l WHERE l.food_uid = f.uid AND l.user_id = ?) AS uses, "
            "(SELECT MAX(eaten_at) FROM food_log l WHERE l.food_uid = f.uid AND l.user_id = ?) AS last_used "
            "FROM foods f LEFT JOIN food_favorites fav ON fav.food_uid = f.uid AND fav.user_id = ? "
            "ORDER BY f.name COLLATE NOCASE", (user_id, user_id, user_id))
        for f in foods:
            f["favorite"] = bool(f["favorite"])
            f["mine"] = f.pop("user_id") == user_id
        return {"foods": foods, "ai": self.ai_status()}

    def save_food(self, user: dict, raw: dict) -> dict:
        """Add a library item, or change one (raw has its id). Returns the row."""
        values = clean_item({**raw, "source": raw.get("source") if raw.get("source") in ("label", "estimate") else "manual"},
                            self.existing_photos([raw.get("photo")]))
        now = now_utc()
        columns = {k: values[k] for k in FOOD_COLUMNS}
        food_id = raw.get("id")
        if food_id:
            old = self.store.rows("SELECT * FROM foods WHERE id = ?", (int(food_id),))
            if not old:
                raise FoodError("Jídlo v knihovně už není.")
            self.store.run(f"UPDATE foods SET {', '.join(f'{k} = ?' for k in columns)}, updated_at = ? WHERE id = ?",
                           (*columns.values(), now, int(food_id)))
            if old[0]["photo"] and old[0]["photo"] != values["photo"]:
                self.cleanup([old[0]["photo"]])
            uid = old[0]["uid"]
            log(f"Jídlo: {user['name']} upravil v knihovně jídlo č. {food_id}.")
        else:
            uid = uuid.uuid4().hex
            self.store.run(
                f"INSERT INTO foods (uid, user_id, {', '.join(columns)}, created_at, updated_at) "
                f"VALUES (?, ?, {', '.join('?' * len(columns))}, ?, ?)", (uid, user["id"], *columns.values(), now, now))
            log(f"Jídlo: {user['name']} přidal jídlo do knihovny.")
        if "favorite" in raw:
            self.set_favorite(user["id"], uid, bool(raw["favorite"]))
        return self.store.rows("SELECT * FROM foods WHERE uid = ?", (uid,))[0]

    def delete_food(self, user: dict, food_id: int) -> None:
        row = self.store.rows("SELECT uid, photo FROM foods WHERE id = ?", (food_id,))
        if not row:
            raise FoodError("Jídlo v knihovně už není.")
        self.store.run_many([("DELETE FROM foods WHERE id = ?", (food_id,)),
                             ("DELETE FROM food_favorites WHERE food_uid = ?", (row[0]["uid"],))])
        if row[0]["photo"]:
            self.cleanup([row[0]["photo"]])
        log(f"Jídlo: {user['name']} smazal z knihovny jídlo č. {food_id}.")

    def set_favorite(self, user_id: str, uid: str, favorite: bool) -> None:
        if favorite:
            self.store.run("INSERT OR IGNORE INTO food_favorites (user_id, food_uid) VALUES (?, ?)", (user_id, uid))
        else:
            self.store.run("DELETE FROM food_favorites WHERE user_id = ? AND food_uid = ?", (user_id, uid))

    # --- the log ---------------------------------------------------------------------------------

    @staticmethod
    def when(value) -> tuple[str, str]:
        """(UTC ISO, local day) of a time from the page; FoodError when it is not a time or in the future."""
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise FoodError("Neplatný čas jídla.") from None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=TZ)
        if moment > datetime.now(timezone.utc) + timedelta(minutes=10):
            raise FoodError("Čas jídla nesmí být v budoucnosti.")
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds"), moment.astimezone(TZ).date().isoformat()

    def log_items(self, user: dict, eaten_at, meal: str, raw_items: list) -> int:
        """Log what the member checked: [{...item, "save": bool}]. An item with save (and not from
        the library) also goes into the library. Returns how many were logged."""
        if meal not in MEALS:
            raise FoodError("Vyber, jaké je to jídlo (snídaně, oběd…).")
        if not isinstance(raw_items, list) or not raw_items:
            raise FoodError("Není co zapsat.")
        at, day = self.when(eaten_at)
        photos = self.existing_photos(r.get("photo") for r in raw_items if isinstance(r, dict))
        items = [(clean_item(r, photos), bool(r.get("save"))) for r in raw_items]
        known = {r["uid"] for r in self.store.rows("SELECT uid FROM foods")}
        now = now_utc()
        statements = []
        for item, save in items:
            if item["food_uid"] not in known:
                item["food_uid"] = None
            if save and not item["food_uid"]:
                saved = self.save_food(user, {**item, "source": item["source"]})
                item["food_uid"] = saved["uid"]
            columns = {k: item.get(k) for k in LOG_COLUMNS} | {"meal": meal}
            statements.append((
                f"INSERT INTO food_log (uid, user_id, eaten_at, local_date, {', '.join(columns)}, created_at) "
                f"VALUES (?, ?, ?, ?, {', '.join('?' * len(columns))}, ?)",
                (uuid.uuid4().hex, user["id"], at, day, *columns.values(), now)))
        self.store.run_many(statements)
        kcal = sum(item["kcal"] * item["amount"] for item, _ in items)
        log(f"Jídlo: {user['name']} zapsal položky: {len(items)}, {kcal:.0f} kcal.")
        return len(items)

    def update_entry(self, user: dict, body: dict) -> None:
        entry_id = int(body.get("id") or 0)
        row = self.store.rows("SELECT * FROM food_log WHERE id = ? AND user_id = ?", (entry_id, user["id"]))
        if not row:
            raise FoodError("Záznam už není.")
        amount = number(body.get("amount"), 0.05, 50, 2)
        meal = body.get("meal")
        if amount is None or meal not in MEALS:
            raise FoodError("Neplatné množství nebo jídlo dne.")
        at, day = self.when(body.get("eaten_at") or row[0]["eaten_at"])
        self.store.run("UPDATE food_log SET amount = ?, meal = ?, eaten_at = ?, local_date = ? WHERE id = ?",
                       (amount, meal, at, day, entry_id))

    def delete_entry(self, user: dict, entry_id: int) -> None:
        row = self.store.rows("SELECT photo FROM food_log WHERE id = ? AND user_id = ?", (entry_id, user["id"]))
        if not row:
            raise FoodError("Záznam už není.")
        self.store.run("DELETE FROM food_log WHERE id = ?", (entry_id,))
        if row[0]["photo"]:
            self.cleanup([row[0]["photo"]])

    def for_page(self, user_id: str, since: str) -> dict:
        """The Jídelníček tab: the member's log since a day (newest first)."""
        rows = self.store.rows(
            "SELECT * FROM food_log WHERE user_id = ? AND local_date >= ? ORDER BY eaten_at DESC, id", (user_id, since))
        for r in rows:
            del r["user_id"]
        return {"log": rows, "today": datetime.now(TZ).date().isoformat(), "ai": self.ai_status()}

    def daily_kcal(self, user_id: str, since: str) -> dict[str, float]:
        """{day: kcal logged} for the energy balance."""
        rows = self.store.rows(
            "SELECT local_date, SUM(kcal * amount) AS kcal FROM food_log WHERE user_id = ? AND local_date >= ? "
            "GROUP BY local_date", (user_id, since))
        return {r["local_date"]: round(r["kcal"]) for r in rows}
