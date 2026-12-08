"""FitOrFat add-on: weight, calories and activities per Home Assistant user, through Ingress.

Inside Home Assistant the Ingress proxy is the only client. It adds headers naming the
logged-in Home Assistant user, so the add-on needs no login of its own: each member sees
their own dashboard. Admins (the `admins` option, or every HA admin) add members from the
Home Assistant users and manage the settings on the add-on page; settings are kept in
/data/settings.json, the data itself in /data/fitorfat.db (see store.py).

Weigh-ins come from the Xiaomi S400 integration (see scale.py): a websocket subscription to its
event while the add-on runs, and the recorder history for what happened while it did not. Each
member can connect their Garmin account (see garmin.py); weigh-ins then go both ways. Food is in
food.py: the household's library, each member's log, and Claude reading photos and text.

Settings: every member edits their own profile and connections; admins manage the members,
whose scale weigh-ins are whose, and backups.

With --dev the server runs on a laptop with made-up users: the user comes from ?as=<name>,
POST /api/dev/event plays a scale event and Garmin is a stand-in (fake_garmin.py) unless
--real-garmin is given.
"""

import argparse
import html
import json
import os
import re
import signal
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import activities
import food
import garmin
import notify
import scale
from food import FoodError
from garmin import GarminError
from ha import TZ, WEBSOCKET_URL, keep_running, log, supervisor_call, websocket_commands
from store import BackupError, Store

INGRESS_PROXY_IP = "172.30.32.2"
HERE = Path(__file__).parent
PAGE = HERE / "index.html"
ADMIN_GROUP = "system-admin"
CACHE_SECONDS = 60
BALANCE_DAYS = 28  # the energy balance looks at the last four weeks
MAX_UPLOAD = 500 * 1024 * 1024  # an imported backup ZIP, food photos included
WAIT_SECONDS = 25  # how long /api/wait holds a request open when nothing changes
SEXES = ("male", "female")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
DEVICE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
# How far back the recorder history is read when a member has no weigh-in from the scale yet
# (the recorder keeps 10 days by default; asking for more costs nothing).
HISTORY_DAYS = 30
STATISTICS_YEARS = 5
STATISTICS_CHUNK = timedelta(days=120)  # one websocket answer stays a few MB at most
# The scale subscription: a ping when nothing came for this long, reconnect when even that is silent.
LISTEN_PING_SECONDS = 60
LISTEN_DEAD_SECONDS = 180
LISTEN_RETRY_SECONDS = 15
# Manual weigh-ins: what the form accepts.
MANUAL_LIMITS = {"weight_kg": (20, 300), "fat_percent": (2, 75), "muscle_mass_kg": (5, 150), "water_percent": (20, 80)}

DEFAULT_SETTINGS = {
    "members": [],  # Home Assistant user ids, in the order the admin added them
    # {user_id: profile}: see clean_profile. Heights and dates feed BMR and targets later.
    "profiles": {},
    # {user_id: device_id}: scale person seen in an event that came for this member's person entity.
    "learned_scale": {},
}

DEV_USERS = [
    {"id": "dev-David", "name": "David", "username": "david", "ha_admin": True},
    {"id": "dev-Jana", "name": "Jana", "username": "jana", "ha_admin": False},
    {"id": "dev-Petr", "name": "Petr", "username": "petr", "ha_admin": False},
]
DEV_PERSONS = [
    {"entity_id": "person.david", "name": "David", "user_id": "dev-David"},
    {"entity_id": "person.jana", "name": "Jana", "user_id": None},
]
DEV_SCALE_PERSONS = [
    {"device_id": "dev-scale-david", "name": "David", "original_name": "David", "entities": {}},
    {"device_id": "dev-scale-jana", "name": "Jana", "original_name": "Jana", "entities": {}},
]


def data_dir_for(dev: bool) -> Path:
    return HERE / "dev_data" if dev else Path("/data")


def header_text(value: str) -> str:
    """Ingress sends names in UTF-8, http.server reads headers as Latin-1; undo that."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def number_or_none(value, low: float, high: float, digits: int = 1) -> float | None:
    """A number within [low, high] from form input ("" or junk = None); a comma works as a decimal point."""
    try:
        number = float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None
    return round(number, digits) if low <= number <= high else None


# A member edits their own profile; the admin decides whose scale weigh-ins are whose.
OWN_PROFILE_KEYS = ("sex", "birth_date", "height_cm", "goal_weight_kg", "goal_fat_percent", "goal_pace_kg_week", "notify")
MAPPING_KEYS = ("person", "scale_person")


def clean_profile(entry: dict) -> dict:
    """A member's profile from the settings form; anything invalid is dropped, not stored."""
    birth = str(entry.get("birth_date") or "").strip()
    try:
        birth = birth if DATE_RE.fullmatch(birth) and date.fromisoformat(birth) < date.today() else ""
    except ValueError:
        birth = ""
    person = str(entry.get("person") or "").strip()
    scale_person = str(entry.get("scale_person") or "").strip()
    service = str(entry.get("notify") or "").strip().removeprefix("notify.")
    profile = {
        # person.* entity whose weigh-ins are this member's; "" = the person linked to the HA user
        "person": person if person.startswith("person.") else "",
        # scale person (its device id) for the history; "" = found automatically, "none" = no scale
        "scale_person": scale_person if DEVICE_RE.fullmatch(scale_person) else "",
        "sex": entry.get("sex") if entry.get("sex") in SEXES else "",
        "birth_date": birth,
        "height_cm": number_or_none(entry.get("height_cm"), 100, 250),
        "goal_weight_kg": number_or_none(entry.get("goal_weight_kg"), 30, 300),
        "goal_fat_percent": number_or_none(entry.get("goal_fat_percent"), 3, 60),
        # how fast toward the goal (kg a week) for the calorie advice; none = the page's default 0.5
        "goal_pace_kg_week": number_or_none(entry.get("goal_pace_kg_week"), 0.1, 1.5, 2),
        # notify service for a notification after each new weigh-in from the scale; "" = none
        "notify": service if notify.SERVICE_RE.fullmatch(service) else "",
    }
    return {k: v for k, v in profile.items() if v not in ("", None)}


class App:
    def __init__(self, dev: bool, real_garmin: bool = False, debug: bool = False):
        self.dev = dev
        data_dir = data_dir_for(dev)
        data_dir.mkdir(exist_ok=True)
        self.settings_file = data_dir / "settings.json"
        options_file = data_dir / "options.json"
        self.options = json.loads(options_file.read_text()) if options_file.exists() else {}
        if debug:
            self.options["debug"] = True
        stored = json.loads(self.settings_file.read_text()) if self.settings_file.exists() else {}
        self.settings = json.loads(json.dumps(DEFAULT_SETTINGS)) | stored  # deep copy of defaults
        self.store = Store(data_dir / "fitorfat.db")
        self.lock = threading.Lock()
        self.backfill_lock = threading.Lock()
        self.version = "dev"
        # Bumped on every change; pages long-poll /api/wait to show new weigh-ins right away.
        self.data_version = 0
        self.changed = threading.Condition()
        self.listener = {"connected": False, "since": None, "last_event": None, "error": None}
        self.last_backfill: dict | None = None
        self._users: tuple[float, list] = (0.0, [])
        self._persons: tuple[float, list] = (0.0, [])
        self._scale_persons: tuple[float, list] = (0.0, [])
        self.garmin = garmin.Garmin(self, data_dir, fake=dev and not real_garmin)
        self.notifier = notify.Notifier(self)
        self.food = food.Food(self, data_dir)

    def startup(self) -> None:
        log(f"Databáze: schéma {self.store.schema_version()}, " +
            ", ".join(f"{t} {n}" for t, n in self.store.counts().items()) + ".")
        self.garmin.log_startup()
        self.food.log_startup()
        threading.Thread(target=self.food.cleanup, daemon=True).start()
        if self.dev:
            return
        try:
            info = supervisor_call("GET", "/addons/self/info")["data"]
            self.version = info["version"]
            self.notifier.panel_url = f"/hassio/ingress/{info['slug']}"
        except (urllib.error.URLError, KeyError, ValueError, OSError) as exc:
            log(f"Verzi doplňku se nepodařilo zjistit: {exc}")
        try:
            self.check_admins()
        except (OSError, RuntimeError) as exc:
            log(f"Seznam uživatelů se nenačetl: {exc}")

    def update_profile(self, user_id: str, values: dict, keys: tuple[str, ...]) -> None:
        """Replace some keys of a member's profile (the rest stays); caller holds the lock."""
        cleaned = clean_profile({k: values.get(k) for k in keys})
        profile = {k: v for k, v in self.settings["profiles"].get(user_id, {}).items() if k not in keys}
        self.settings["profiles"][user_id] = clean_profile(profile | cleaned)

    def save_settings(self) -> None:
        tmp = self.settings_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2))
        tmp.replace(self.settings_file)
        self.bump()

    def bump(self) -> None:
        with self.changed:
            self.data_version += 1
            self.changed.notify_all()

    def wait_for_change(self, seen: int, timeout: float) -> int:
        with self.changed:
            self.changed.wait_for(lambda: self.data_version != seen, timeout=timeout)
            return self.data_version

    # --- users -----------------------------------------------------------------

    def admin_names(self) -> set[str]:
        """The `admins` option, lowercased; empty means every Home Assistant admin."""
        return {str(a).strip().lower() for a in self.options.get("admins") or [] if str(a).strip()}

    def is_admin(self, user: dict) -> bool:
        admins = self.admin_names()
        if not admins:
            return user["ha_admin"]
        return bool(admins & {str(user.get(k) or "").lower() for k in ("username", "name", "id")})

    def users(self) -> list[dict]:
        """Active, non-system Home Assistant users, cached for a minute."""
        if self.dev:
            raw_users = DEV_USERS
        else:
            fetched_at, users = self._users
            if time.monotonic() - fetched_at < CACHE_SECONDS:
                return users
            (raw,) = websocket_commands({"type": "config/auth/list"})
            raw_users = [
                {
                    "id": u["id"],
                    "name": u.get("name") or u.get("username") or u["id"],
                    "username": u.get("username") or "",
                    "ha_admin": ADMIN_GROUP in u.get("group_ids", []),
                }
                for u in raw
                if not u.get("system_generated") and u.get("is_active", True)
            ]
        users = sorted(({**u, "is_admin": self.is_admin(u)} for u in raw_users), key=lambda u: u["name"].lower())
        self._users = (time.monotonic(), users)
        return users

    def check_admins(self) -> None:
        """Log `admins` entries that match nobody, so a typo does not silently lock everyone out."""
        admins = self.admin_names()
        users = self.users()
        if admins:
            known = {str(u.get(k) or "").lower() for u in users for k in ("username", "name", "id")}
            for name in sorted(admins - known):
                log(f"Správce „{name}“ z nastavení neodpovídá žádnému uživateli Home Assistantu.")
        log("Správci: " + (", ".join(u["name"] for u in users if u["is_admin"]) or "nikdo"))

    def user(self, user_id: str) -> dict | None:
        return next((u for u in self.users() if u["id"] == user_id), None)

    def is_member(self, user_id: str) -> bool:
        return user_id in self.settings["members"]

    def persons(self) -> list[dict]:
        """person.* entities with the Home Assistant user each is linked to (or None), cached for a minute."""
        if self.dev:
            return DEV_PERSONS
        fetched_at, persons = self._persons
        if time.monotonic() - fetched_at < CACHE_SECONDS:
            return persons
        (states,) = websocket_commands({"type": "get_states"})
        persons = sorted(
            (
                {
                    "entity_id": s["entity_id"],
                    "name": s["attributes"].get("friendly_name") or s["entity_id"],
                    "user_id": s["attributes"].get("user_id"),
                }
                for s in states
                if s["entity_id"].startswith("person.")
            ),
            key=lambda p: p["name"].lower(),
        )
        self._persons = (time.monotonic(), persons)
        return persons

    def person_of(self, user_id: str) -> str:
        """The member's person entity: chosen in the profile, else the one linked to their HA user."""
        chosen = self.settings["profiles"].get(user_id, {}).get("person")
        if chosen:
            return chosen
        return next((p["entity_id"] for p in self.persons() if p["user_id"] == user_id), "")

    # --- scale -------------------------------------------------------------------

    def scale_persons(self) -> list[dict]:
        """Persons set up in the S400 integration, from the registries, cached for a minute."""
        if self.dev:
            return DEV_SCALE_PERSONS
        fetched_at, found = self._scale_persons
        if time.monotonic() - fetched_at < CACHE_SECONDS:
            return found
        entities, devices = websocket_commands(
            {"type": "config/entity_registry/list"}, {"type": "config/device_registry/list"}
        )
        found = scale.scale_persons(entities, devices)
        self._scale_persons = (time.monotonic(), found)
        return found

    def scale_person_for(self, user_id: str, auto_only: bool = False) -> dict | None:
        """The member's scale person: chosen in the profile, else learned from an event, else the
        one whose name is the member's (person entity or HA user name), if exactly one is."""
        persons = self.scale_persons()
        by_id = {p["device_id"]: p for p in persons}
        chosen = "" if auto_only else self.settings["profiles"].get(user_id, {}).get("scale_person", "")
        if chosen == "none":
            return None
        if chosen:
            return by_id.get(chosen)
        learned = by_id.get(self.settings["learned_scale"].get(user_id, ""))
        if learned:
            return learned
        person = next((p for p in self.persons() if p["entity_id"] == self.person_of(user_id)), None)
        user = self.user(user_id)
        names = {n.lower() for n in (person and person["name"], user and user["name"]) if n}
        matches = [p for p in persons if {p["name"].lower(), p["original_name"].lower()} & names]
        return matches[0] if len(matches) == 1 else None

    def member_for_event(self, data: dict) -> tuple[str | None, bool]:
        """(member, matched by person entity) for a scale event: its person entity first, then
        the scale person's name. (None, False) when no member fits."""
        person_entity = data.get("person_entity")
        name = str(data.get("person") or "").lower()
        members = self.settings["members"]
        if person_entity:
            for user_id in members:
                if self.person_of(user_id) == person_entity:
                    return user_id, True
        if name:
            for user_id in members:
                found = self.scale_person_for(user_id)
                if found and name in (found["name"].lower(), found["original_name"].lower()):
                    return user_id, False
        return None, False

    def learn_scale_person(self, user_id: str, name: str) -> None:
        """Remember which scale person an event for this member's person entity came from."""
        try:
            found = [p for p in self.scale_persons() if name.lower() in (p["name"].lower(), p["original_name"].lower())]
        except (OSError, RuntimeError, ValueError):
            return
        if len(found) == 1 and self.settings["learned_scale"].get(user_id) != found[0]["device_id"]:
            with self.lock:
                self.settings["learned_scale"][user_id] = found[0]["device_id"]
                self.save_settings()

    def handle_event(self, data: dict) -> None:
        row = scale.event_row(data)
        if not row:
            log(f"Událost váhy bez váhy nebo času: {json.dumps(data, ensure_ascii=False)[:300]}")
            return
        self.listener["last_event"] = scale.utc_iso(time.time())
        user_id, by_entity = self.member_for_event(data)
        when = datetime.fromisoformat(row["measured_at"]).astimezone(TZ).strftime("%d.%m. %H:%M")
        if user_id:
            added = self.store.add_weighin(user_id, row, "s400")
            user = self.user(user_id) or {"name": user_id}
            log(f"Vážení {when}: {user['name']} {row['weight_kg']} kg" + ("" if added else " (už uložené)"))
            if added:
                self.garmin.poke(user_id)
                self.notifier.weighin(user_id, row)
            if by_entity and data.get("person"):
                self.learn_scale_person(user_id, str(data["person"]))
        else:
            added = self.store.add_unassigned(row, data.get("person"), data.get("person_entity"))
            who = data.get("person") or "neznámý"
            log(f"Vážení {when}: {row['weight_kg']} kg ({who}) nepatří žádnému uživateli, čeká na přiřazení.")
        if added:
            self.bump()

    def listen_loop(self) -> None:
        """Keep a websocket subscription to the scale's event; reconnect whenever it drops.
        Every (re)connection also reads the history, for what came while it was down."""
        import websocket  # websocket-client; only installed in the add-on image

        while True:
            try:
                self.listen_once(websocket)
            except (websocket.WebSocketException, OSError, RuntimeError, ValueError) as exc:
                if self.listener["connected"] or self.listener["error"] != str(exc):
                    log(f"Spojení s Home Assistantem (váha) přerušeno: {exc}. Zkusím znovu.")
                self.listener.update(connected=False, error=str(exc))
            time.sleep(LISTEN_RETRY_SECONDS)

    def listen_once(self, websocket) -> None:
        ws = websocket.create_connection(WEBSOCKET_URL, timeout=20)
        try:
            ws.recv()  # auth_required
            ws.send(json.dumps({"type": "auth", "access_token": os.environ["SUPERVISOR_TOKEN"]}))
            if json.loads(ws.recv()).get("type") != "auth_ok":
                raise RuntimeError("websocket auth failed")
            ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": scale.EVENT}))
            while True:
                reply = json.loads(ws.recv())
                if reply.get("id") == 1 and reply.get("type") == "result":
                    break
            if not reply.get("success"):
                raise RuntimeError(f"subscribe_events: {reply.get('error')}")
            self.listener.update(connected=True, since=scale.utc_iso(time.time()), error=None)
            log(f"Poslouchám vážení ({scale.EVENT}).")
            threading.Thread(target=self.backfill_logged, daemon=True).start()
            ws.settimeout(LISTEN_PING_SECONDS)
            heard, ping_id = time.monotonic(), 1
            while True:
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    if time.monotonic() - heard > LISTEN_DEAD_SECONDS:
                        raise RuntimeError("Home Assistant neodpovídá") from None
                    ping_id += 1
                    ws.send(json.dumps({"id": ping_id, "type": "ping"}))
                    continue
                if not raw:
                    raise RuntimeError("Home Assistant spojení zavřel")
                heard = time.monotonic()
                message = json.loads(raw)
                if message.get("type") == "event":
                    try:
                        self.handle_event(message["event"].get("data") or {})
                    except Exception as exc:  # noqa: BLE001 - one bad event must not end the subscription
                        log(f"Událost váhy se nepodařilo zpracovat: {exc!r}")
        finally:
            ws.close()

    def backfill_logged(self) -> None:
        try:
            result = self.backfill()
        except (OSError, RuntimeError, ValueError) as exc:
            log(f"Doplnění vážení z historie se nepovedlo: {exc}")
            return
        added = sum(r.get("history", 0) for r in result.values())
        if added:
            log(f"Z historie Home Assistantu doplněno vážení: {added}.")

    def backfill(self, statistics: bool = False) -> dict:
        """Weigh-ins from the recorder history of each member's scale person (and, with statistics,
        older ones from long-term statistics). Returns {user_id: {"history": n, "statistics": n}}
        or {user_id: {"skipped": reason}}."""
        if self.dev:
            return {}
        with self.backfill_lock:
            result = {}
            now = datetime.now(timezone.utc)
            for user_id in list(self.settings["members"]):
                found = self.scale_person_for(user_id)
                if not found:
                    result[user_id] = {"skipped": "bez osoby na váze"}
                    continue
                entities = found["entities"]
                _, last = self.store.weighin_bounds(user_id, ("s400", "s400_history"))
                start = (datetime.fromisoformat(last) - timedelta(days=1)) if last else now - timedelta(days=HISTORY_DAYS)
                (history,) = websocket_commands({
                    "type": "history/history_during_period",
                    "start_time": start.isoformat(),
                    "entity_ids": sorted(entities.values()),
                    "include_start_time_state": True,
                    "significant_changes_only": False,
                    "minimal_response": False,
                    "no_attributes": True,
                })
                added = sum(1 for row in scale.history_rows(history, entities)
                            if self.store.add_weighin(user_id, row, "s400_history"))
                result[user_id] = {"history": added}
                if statistics:
                    result[user_id]["statistics"] = self.backfill_statistics(user_id, entities, now)
                if result[user_id]["history"] or result[user_id].get("statistics"):
                    self.garmin.poke(user_id)
            self.last_backfill = {"at": scale.utc_iso(time.time()), "result": result}
        if any(r.get("history") or r.get("statistics") for r in result.values()):
            self.bump()
        return result

    def backfill_statistics(self, user_id: str, entities: dict, now: datetime) -> int:
        """Weigh-ins before the member's first one, from hourly long-term statistics."""
        first, _ = self.store.weighin_bounds(user_id)
        end = datetime.fromisoformat(first) if first else now
        ids = [entities[k] for k, c in scale.SENSOR_KEYS.items() if c in scale.STAT_COLUMNS and k in entities]
        stats: dict[str, list] = {}
        chunk_start = end - timedelta(days=365 * STATISTICS_YEARS)
        while chunk_start < end:
            chunk_end = min(chunk_start + STATISTICS_CHUNK, end)
            (part,) = websocket_commands({
                "type": "recorder/statistics_during_period",
                "start_time": chunk_start.isoformat(),
                "end_time": chunk_end.isoformat(),
                "statistic_ids": ids,
                "period": "hour",
                "types": ["mean", "min", "max"],
            })
            for statistic_id, rows in (part or {}).items():
                stats.setdefault(statistic_id, []).extend(rows)
            chunk_start = chunk_end
        rows = [r for r in scale.statistics_rows(stats, entities) if not first or r["measured_at"] < first]
        return sum(1 for row in rows if self.store.add_weighin(user_id, row, "ha_statistics"))

    def import_users(self, imported: dict | None, user_map: dict[str, str], with_profiles: bool) -> int:
        """Make every user the backup's data was mapped to a member and, with_profiles, give them the
        backup user's profile unless they have one already. Returns how many members were added;
        caller holds the lock.

        A profile moved to another user id comes from another Home Assistant: its person.* entity
        and scale device mean nothing here, so those two are left for the automatic choice.
        """
        added = 0
        profiles = (imported or {}).get("profiles")
        profiles = profiles if isinstance(profiles, dict) else {}
        for source, target in user_map.items():
            if not target:
                continue
            if target not in self.settings["members"]:
                self.settings["members"].append(target)
                added += 1
            profile = profiles.get(source)
            if with_profiles and isinstance(profile, dict) and not self.settings["profiles"].get(target):
                profile = clean_profile(profile)
                if source != target:
                    profile.pop("person", None)
                    profile.pop("scale_person", None)
                    profile.pop("notify", None)
                self.settings["profiles"][target] = profile
        return added


class Handler(BaseHTTPRequestHandler):
    app: App

    def log_message(self, fmt, *args):  # quieter than the default access log
        if self.app.dev:
            super().log_message(fmt, *args)

    def allowed(self) -> bool:
        """Outside dev mode accept only the Ingress proxy, which authenticates the user."""
        if self.app.dev or self.client_address[0] == INGRESS_PROXY_IP:
            return True
        self.send_error(403)
        return False

    def query(self) -> dict:
        return {k: urllib.request.unquote(v) for k, _, v in
                (p.partition("=") for p in self.path.partition("?")[2].split("&") if p)}

    def header_user(self) -> dict:
        """Id and name of the logged-in user, from Ingress headers (or ?as= in dev mode)."""
        if self.app.dev:
            name = self.query().get("as", "David")
            return {"id": f"dev-{name}", "name": name}
        h = self.headers
        return {
            "id": header_text(h.get("X-Remote-User-Id", "")),
            "name": header_text(h.get("X-Remote-User-Display-Name") or h.get("X-Remote-User-Name") or "") or "neznámý",
        }

    def current_user(self) -> dict:
        """header_user plus is_admin, which needs the Home Assistant user list."""
        user = self.header_user()
        known = self.app.user(user["id"]) or {}
        return {**user, "name": known.get("name") or user["name"], "is_admin": known.get("is_admin", False)}

    def send_bytes(self, status: int, data: bytes, kind: str, extra: dict | None = None) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page went away meanwhile

    def send_json(self, status: int, body) -> None:
        if status >= 400:  # whatever the page shows as an error is in the log too
            error = body.get("error") if isinstance(body, dict) else body
            log(f"{self.command} {self.route()} -> {status}: {error}")
        self.send_bytes(status, json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            raise BackupError("Soubor je moc velký.")
        return self.rfile.read(length)

    def read_json(self):
        return json.loads(self.read_body() or b"{}")

    def route(self) -> str:
        return self.path.partition("?")[0]

    GET_ROUTES = {
        "/api/me": ("get_me", False),
        "/api/wait": ("get_wait", False),
        "/api/weight": ("get_weight", False),
        "/api/activities": ("get_activities", False),
        "/api/food": ("get_food", False),
        "/api/foods": ("get_foods", False),
        "/api/export": ("get_export", False),
        "/api/profile": ("get_profile", False),
        "/api/connections": ("get_connections", False),
        "/api/connections/garmin/compare": ("get_garmin_compare", False),
        "/api/connections/garmin/profile": ("get_garmin_profile", False),
        "/api/admin": ("get_admin", True),
        "/api/admin/export": ("get_export_all", True),
    }
    POST_ROUTES = {
        "/api/weight": ("post_weight", False),
        "/api/weight/delete": ("post_weight_delete", False),
        "/api/profile": ("post_profile", False),
        "/api/notify/test": ("post_notify_test", False),
        "/api/photo": ("post_photo", False),
        "/api/food/analyze": ("post_food_analyze", False),
        "/api/food/log": ("post_food_log", False),
        "/api/food/log/update": ("post_food_update", False),
        "/api/food/log/delete": ("post_food_delete", False),
        "/api/foods/save": ("post_foods_save", False),
        "/api/foods/delete": ("post_foods_delete", False),
        "/api/foods/favorite": ("post_foods_favorite", False),
        "/api/connections/garmin/login": ("post_garmin_login", False),
        "/api/connections/garmin/verify": ("post_garmin_verify", False),
        "/api/connections/garmin/disconnect": ("post_garmin_disconnect", False),
        "/api/connections/garmin/options": ("post_garmin_options", False),
        "/api/connections/garmin/sync": ("post_garmin_sync", False),
        "/api/connections/garmin/act": ("post_garmin_act", False),
        "/api/admin/members": ("post_members", True),
        "/api/admin/mapping": ("post_mapping", True),
        "/api/admin/garmin-library": ("post_garmin_library", True),
        "/api/admin/import": ("post_import", True),
        "/api/admin/assign": ("post_assign", True),
        "/api/admin/discard": ("post_discard", True),
        "/api/admin/backfill": ("post_backfill", True),
    }

    def do_GET(self):
        if not self.allowed():
            return
        route = self.route()
        if route in ("/", "/index.html"):
            self.get_page()
        elif route in self.GET_ROUTES:
            name, admin = self.GET_ROUTES[route]
            self.guarded(getattr(self, name), admin=admin)
        elif route.startswith("/api/photo/"):
            self.guarded(self.get_photo)
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.allowed():
            return
        route = self.route()
        if route in self.POST_ROUTES:
            name, admin = self.POST_ROUTES[route]
            self.guarded(getattr(self, name), admin=admin)
        elif route == "/api/dev/event" and self.app.dev:
            self.app.handle_event(self.read_json())
            self.send_json(200, {"ok": True})
        else:
            self.send_error(404)

    def guarded(self, handler, admin: bool = False) -> None:
        """Run an API handler, turning Home Assistant failures into JSON errors."""
        try:
            user = self.current_user()
            if admin and not user["is_admin"]:
                self.send_json(403, {"error": "Tohle může jen správce doplňku."})
                return
            handler(user)
        except (BackupError, GarminError, FoodError) as exc:
            self.send_json(400, {"error": str(exc)})
        except ValueError:
            self.send_json(400, {"error": "Neplatný požadavek (JSON)."})
        except urllib.error.HTTPError as exc:
            self.send_json(502, {"error": f"Home Assistant vrátil chybu {exc.code}."})
        except (urllib.error.URLError, OSError, RuntimeError) as exc:
            log(f"Chyba při komunikaci s Home Assistantem: {exc}")
            self.send_json(502, {"error": f"Home Assistant není dostupný: {exc}"})
        except Exception as exc:  # noqa: BLE001 - a bug: the page gets an answer, the log the traceback
            log(f"Neočekávaná chyba v {self.command} {self.route()}:\n" + garmin.redact(traceback.format_exc().rstrip()))
            self.send_json(500, {"error": f"Neočekávaná chyba ({type(exc).__name__}), podrobnosti jsou v logu doplňku."})

    def member_only(self, user: dict) -> bool:
        if self.app.is_member(user["id"]):
            return True
        self.send_json(403, {"error": "Nejsi mezi uživateli FitOrFat."})
        return False

    # --- pages ---------------------------------------------------------------

    def get_page(self) -> None:
        user = self.header_user()
        try:
            user = self.current_user()
        except (urllib.error.URLError, OSError, RuntimeError, ValueError):
            user = {**user, "is_admin": False}
        member = self.app.is_member(user["id"])
        page = (
            PAGE.read_text()
            .replace("{{NAME}}", html.escape(user["name"]))
            .replace("{{MEMBER_HIDDEN}}", "" if member else "hidden")
            .replace("{{NOT_MEMBER_HIDDEN}}", "hidden" if member else "")
        )
        self.send_bytes(200, page.encode(), "text/html; charset=utf-8")

    def get_me(self, user: dict) -> None:
        self.send_json(200, {**user, "is_member": self.app.is_member(user["id"])})

    # --- own settings: profile and connections ------------------------------------------

    def get_profile(self, user: dict) -> None:
        """The caller's profile, and (read only) whose scale weigh-ins are theirs."""
        if not self.member_only(user):
            return
        app = self.app
        profile = app.settings["profiles"].get(user["id"], {})
        person_id = scale_name = ""
        try:
            person_id = app.person_of(user["id"])
            found = app.scale_person_for(user["id"])
            scale_name = found["name"] if found else ""
        except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
            log(f"Osoby pro profil se nenačetly: {exc}")
        person = next((p for p in self.safe_persons() if p["entity_id"] == person_id), None)
        self.send_json(200, {
            "profile": {k: profile[k] for k in OWN_PROFILE_KEYS if k in profile},
            "person": {"entity_id": person_id, "name": person["name"] if person else ""} if person_id else None,
            "scale_person": "none" if profile.get("scale_person") == "none" else scale_name,
            "counts": app.store.counts(user["id"]),
            "notify_services": self.safe_notify_services(),
        })

    def safe_notify_services(self) -> list[dict]:
        try:
            return self.app.notifier.services()
        except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
            log(f"Služby pro oznámení se nenačetly: {exc}")
            return []

    def post_notify_test(self, user: dict) -> None:
        """A test notification to the service picked in the form (not necessarily saved yet)."""
        if not self.member_only(user):
            return
        service = str(self.read_json().get("service") or "").removeprefix("notify.")
        if service not in {s["service"] for s in self.safe_notify_services()}:
            self.send_json(400, {"error": "Tahle služba pro oznámení v Home Assistantu není."})
            return
        try:
            self.app.notifier.send(service, "FitOrFat: zkušební oznámení", "Takhle přijde oznámení po vážení.")
        except (OSError, RuntimeError, ValueError) as exc:
            log(f"Zkušební oznámení pro {user['name']} (notify.{service}) se neposlalo: {exc}")
            self.send_json(502, {"error": f"Oznámení se neposlalo: {exc}"})
            return
        log(f"{user['name']} poslal zkušební oznámení na notify.{service}.")
        self.send_json(200, {"ok": True})

    def safe_persons(self) -> list[dict]:
        try:
            return self.app.persons()
        except (urllib.error.URLError, OSError, RuntimeError, ValueError):
            return []

    def post_profile(self, user: dict) -> None:
        if not self.member_only(user):
            return
        body = self.read_json()
        if not isinstance(body, dict):
            raise ValueError
        app = self.app
        with app.lock:
            app.update_profile(user["id"], body, OWN_PROFILE_KEYS)
            app.save_settings()
        log(f"{user['name']} uložil svůj profil.")
        self.send_json(200, {"ok": True})

    def get_connections(self, user: dict) -> None:
        if not self.member_only(user):
            return
        body = {"garmin": self.app.garmin.status(user["id"])}
        if user["is_admin"]:
            body["library"] = self.garmin_library_info()
        self.send_json(200, body)

    def post_garmin_login(self, user: dict) -> None:
        if not self.member_only(user):
            return
        body = self.read_json()
        result = self.app.garmin.login(user["id"], str(body.get("email") or ""), str(body.get("password") or ""))
        self.send_json(200, {"mfa": bool(result.get("mfa"))})

    def post_garmin_verify(self, user: dict) -> None:
        if not self.member_only(user):
            return
        self.app.garmin.verify(user["id"], str(self.read_json().get("code") or ""))
        self.send_json(200, {"ok": True})

    def post_garmin_disconnect(self, user: dict) -> None:
        if not self.member_only(user):
            return
        self.app.garmin.disconnect(user["id"])
        self.send_json(200, {"ok": True})

    def post_garmin_options(self, user: dict) -> None:
        if not self.member_only(user):
            return
        body = self.read_json()
        self.send_json(200, {"options": self.app.garmin.set_options(user["id"], body if isinstance(body, dict) else {})})

    def post_garmin_sync(self, user: dict) -> None:
        """Sync now (in the worker); {"full": true} compares the whole history."""
        if not self.member_only(user):
            return
        if not self.app.garmin.connection(user["id"]):
            raise GarminError("Garmin není připojený.")
        self.app.garmin.retry_at.pop(user["id"], None)
        self.app.garmin.poke(user["id"], full=bool(self.read_json().get("full")))
        self.send_json(200, {"ok": True})

    def get_garmin_compare(self, user: dict) -> None:
        if not self.member_only(user):
            return
        self.send_json(200, self.app.garmin.compare(user["id"]))

    def get_activities(self, user: dict) -> None:
        """The Aktivity tab: merged activities, days' calories and steps, and where they come from."""
        if not self.member_only(user):
            return
        g = self.app.garmin.status(user["id"])
        body = activities.for_page(self.app.store, user["id"])
        body["garmin"] = {k: g.get(k) for k in ("connected", "status", "last_sync_at", "activities_from", "syncing")}
        body["garmin"]["enabled"] = bool(g.get("connected") and g["options"].get("activities"))
        self.send_json(200, body)

    # --- food ----------------------------------------------------------------------------

    def get_food(self, user: dict) -> None:
        """The Jídelníček tab: the caller's log since ?from= (a day; default the last 30 days)."""
        if not self.member_only(user):
            return
        since = self.query().get("from", "")
        if not DATE_RE.fullmatch(since):
            since = (datetime.now(TZ).date() - timedelta(days=30)).isoformat()
        body = self.app.food.for_page(user["id"], since)
        # each day's burn from Garmin (and the 4 weeks before, for the average burn)
        start = (date.fromisoformat(min(since, body["today"])) - timedelta(days=BALANCE_DAYS)).isoformat()
        body["days"] = activities.days_for(self.app.store, user["id"], start)
        self.send_json(200, body)

    def get_foods(self, user: dict) -> None:
        """The household's food library, with the caller's favourites."""
        if not self.member_only(user):
            return
        self.send_json(200, self.app.food.library(user["id"]))

    def get_photo(self, user: dict) -> None:
        if not self.member_only(user):
            return
        data = self.app.food.photo(self.route().removeprefix("/api/photo/"))
        if data is None:
            self.send_json(404, {"error": "Fotka není."})
            return
        # names are random and a file never changes: the browser may keep it
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=31536000, immutable")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def post_photo(self, user: dict) -> None:
        """A photo (JPEG body) for analysing, logging or the library; answers its name."""
        if not self.member_only(user):
            return
        self.send_json(200, {"photo": self.app.food.save_photo(self.read_body())})

    def post_food_analyze(self, user: dict) -> None:
        """{"photos": [names], "text"}: what Claude sees in them, for the member to check."""
        if not self.member_only(user):
            return
        body = self.read_json()
        photos = body.get("photos") or []
        if not isinstance(photos, list):
            raise ValueError
        self.send_json(200, self.app.food.analyze(user, photos, str(body.get("text") or "")))

    def post_food_log(self, user: dict) -> None:
        """{"eaten_at", "meal", "items": [...]}: log checked items."""
        if not self.member_only(user):
            return
        body = self.read_json()
        count = self.app.food.log_items(user, body.get("eaten_at"), str(body.get("meal") or ""), body.get("items"))
        self.app.bump()
        self.send_json(200, {"logged": count})

    def post_food_update(self, user: dict) -> None:
        if not self.member_only(user):
            return
        self.app.food.update_entry(user, self.read_json())
        self.app.bump()
        self.send_json(200, {"ok": True})

    def post_food_delete(self, user: dict) -> None:
        if not self.member_only(user):
            return
        self.app.food.delete_entry(user, int(self.read_json().get("id") or 0))
        self.app.bump()
        self.send_json(200, {"ok": True})

    def post_foods_save(self, user: dict) -> None:
        if not self.member_only(user):
            return
        body = self.read_json()
        if not isinstance(body, dict):
            raise ValueError
        row = self.app.food.save_food(user, body)
        self.app.bump()
        self.send_json(200, {"food": row})

    def post_foods_delete(self, user: dict) -> None:
        if not self.member_only(user):
            return
        self.app.food.delete_food(user, int(self.read_json().get("id") or 0))
        self.app.bump()
        self.send_json(200, {"ok": True})

    def post_foods_favorite(self, user: dict) -> None:
        if not self.member_only(user):
            return
        body = self.read_json()
        uid = str(body.get("uid") or "")
        if not self.app.store.rows("SELECT 1 FROM foods WHERE uid = ?", (uid,)):
            raise FoodError("Jídlo v knihovně už není.")
        self.app.food.set_favorite(user["id"], uid, bool(body.get("favorite")))
        self.app.bump()
        self.send_json(200, {"ok": True})

    def get_garmin_profile(self, user: dict) -> None:
        if not self.member_only(user):
            return
        found = self.app.garmin.profile(user["id"])
        log(f"{user['name']} načetl profil z Garminu: " + (", ".join(found) or "nic"))
        self.send_json(200, {"profile": found})

    def post_garmin_act(self, user: dict) -> None:
        if not self.member_only(user):
            return
        body = self.read_json()
        ids = body.get("ids")
        if not isinstance(ids, list):
            raise ValueError
        result = self.app.garmin.act(user["id"], str(body.get("action") or ""), ids)
        log(f"{user['name']}: Garmin {body.get('action')} – {result['changed']} vážení.")
        self.send_json(200, result)

    def get_wait(self, user: dict) -> None:
        """Long poll: answers {"v": version} once anything changed since ?v=, or after WAIT_SECONDS."""
        try:
            seen = int(self.query().get("v", "-1"))
        except ValueError:
            seen = -1
        self.send_json(200, {"v": self.app.wait_for_change(seen, WAIT_SECONDS)})

    # --- weight --------------------------------------------------------------------

    def get_weight(self, user: dict) -> None:
        """The caller's weigh-ins (oldest first) and what the charts need from the profile."""
        if not self.member_only(user):
            return
        app = self.app
        profile = app.settings["profiles"].get(user["id"], {})
        today = datetime.now(TZ).date()
        self.send_json(200, {
            "weighins": app.store.weighins(user["id"]),
            "goal_weight_kg": profile.get("goal_weight_kg"),
            "goal_fat_percent": profile.get("goal_fat_percent"),
            "goal_pace_kg_week": profile.get("goal_pace_kg_week"),
            "height_cm": profile.get("height_cm"),
            # the days' calories for the energy balance (the last BALANCE_DAYS before today count)
            "days": activities.days_for(app.store, user["id"], (today - timedelta(days=BALANCE_DAYS + 7)).isoformat()),
            # {day: kcal} logged, to compare with the intake the weight says
            "food_days": app.food.daily_kcal(user["id"], (today - timedelta(days=BALANCE_DAYS + 7)).isoformat()),
            "today": today.isoformat(),
            "v": app.data_version,
        })

    def post_weight(self, user: dict) -> None:
        """A weigh-in typed in by the member: {"measured_at": ISO with offset, "weight_kg", optional others}."""
        if not self.member_only(user):
            return
        body = self.read_json()
        measured_at = scale.utc_iso(body.get("measured_at"))
        if not measured_at or datetime.fromisoformat(measured_at) > datetime.now(timezone.utc) + timedelta(minutes=5):
            self.send_json(400, {"error": "Neplatný čas vážení (nesmí být v budoucnosti)."})
            return
        values = {"measured_at": measured_at}
        for column, (low, high) in MANUAL_LIMITS.items():
            raw = body.get(column)
            if raw in (None, ""):
                continue
            number = number_or_none(raw, low, high, digits=2)
            if number is None:
                self.send_json(400, {"error": f"Hodnota {raw} je mimo rozsah {low}–{high}."})
                return
            values[column] = number
        if "weight_kg" not in values:
            self.send_json(400, {"error": "Chybí váha."})
            return
        note = str(body.get("note") or "").strip()[:200] or None
        if not self.app.store.add_weighin(user["id"], values, "manual", note):
            self.send_json(409, {"error": "V tenhle čas už vážení máš."})
            return
        log(f"{user['name']} zadal vážení ručně: {values['weight_kg']} kg.")
        self.app.garmin.poke(user["id"])
        self.app.bump()
        self.send_json(200, {"ok": True})

    def post_weight_delete(self, user: dict) -> None:
        """Hide one of the caller's weigh-ins (kept, so the scale's history does not bring it back)."""
        if not self.member_only(user):
            return
        body = self.read_json()
        try:
            weighin_id = int(body.get("id"))
        except (TypeError, ValueError):
            self.send_json(400, {"error": "Chybí id vážení."})
            return
        if not self.app.store.hide_weighin(user["id"], weighin_id):
            self.send_json(404, {"error": "Vážení nenalezeno."})
            return
        self.app.garmin.weighin_deleted(user["id"], weighin_id)
        self.app.bump()
        self.send_json(200, {"ok": True})

    # --- backup -------------------------------------------------------------------

    def send_zip(self, data: bytes, name: str) -> None:
        self.send_bytes(200, data, "application/zip", {"Content-Disposition": f'attachment; filename="{name}"'})

    def get_export(self, user: dict) -> None:
        """A member's own data (no settings, nobody else's rows)."""
        if not self.member_only(user):
            return
        data = self.app.store.export_zip({}, self.app.version, user_id=user["id"],
                                         user_names={user["id"]: user["name"]}, photos_dir=self.app.food.photos)
        self.send_zip(data, f"fitorfat-{date.today()}-moje.zip")

    def get_export_all(self, user: dict) -> None:
        app = self.app
        names = {u["id"]: u["name"] for u in app.users()}
        data = app.store.export_zip(app.settings, app.version, user_names=names, photos_dir=app.food.photos)
        log(f"{user['name']} stáhl zálohu všech dat.")
        self.send_zip(data, f"fitorfat-{date.today()}.zip")

    # --- settings ----------------------------------------------------------------

    def get_admin(self, user: dict) -> None:
        app = self.app
        ha_users = {u["id"]: u for u in app.users()}
        members = app.settings["members"]
        problems = []
        try:
            persons = app.persons()
        except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
            problems.append(f"Seznam osob se nenačetl: {exc}")
            persons = []
        try:
            scale_persons = app.scale_persons()
        except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
            problems.append(f"Osoby z váhy se nenačetly: {exc}")
            scale_persons = []
        for problem in problems:
            log(problem)

        def auto_scale(user_id: str) -> str:
            try:
                found = app.scale_person_for(user_id, auto_only=True)
            except (OSError, RuntimeError, ValueError):
                return ""
            return found["name"] if found else ""

        self.send_json(200, {
            # Members are stored by Home Assistant user id; the name is looked up fresh, so
            # renaming someone in Home Assistant never breaks the link.
            "members": [
                {
                    **ha_users.get(user_id, {"id": user_id, "name": "smazaný uživatel", "is_admin": False}),
                    "missing": user_id not in ha_users,
                    "profile": app.settings["profiles"].get(user_id, {}),
                    "linked_person": next((p["entity_id"] for p in persons if p["user_id"] == user_id), ""),
                    "auto_scale_person": auto_scale(user_id),
                    "counts": app.store.counts(user_id),
                    "connections": [c for c in (app.garmin.summary(user_id),) if c],
                }
                for user_id in members
            ],
            "candidates": [{"id": u["id"], "name": u["name"]} for u in ha_users.values() if u["id"] not in members],
            "persons": persons,
            "scale_persons": [{"device_id": p["device_id"], "name": p["name"]} for p in scale_persons],
            "unassigned": app.store.unassigned(),
            "listener": {**app.listener, "dev": app.dev},
            "last_backfill": app.last_backfill,
            "problems": problems,
            "admins_from_option": bool(app.admin_names()),
            "admins": [u["name"] for u in ha_users.values() if u["is_admin"]],
            "database": {"schema": app.store.schema_version(), "counts": app.store.counts()},
            "garmin_library": self.garmin_library_info(),
        })

    def garmin_library_info(self) -> dict:
        """Installed and newest garminconnect (the newest is looked up in the background)."""
        self.app.garmin.check_latest_soon(self.app.bump)
        return self.app.garmin.library_info()

    def post_members(self, user: dict) -> None:
        """Who uses FitOrFat: {"members": [user ids]} in the page's order.

        A removed member keeps their profile, data and Garmin link (unused until added back, so a
        removal by mistake loses nothing). Members whose Home Assistant account is gone may stay, so
        the admin can see and remove them.
        """
        members = self.read_json().get("members")
        if not isinstance(members, list):
            self.send_json(400, {"error": "Chybí seznam uživatelů."})
            return
        app = self.app
        valid = {u["id"] for u in app.users()}
        with app.lock:
            settings = app.settings
            allowed = valid | set(settings["members"])
            members = list(dict.fromkeys(str(m) for m in members if str(m) in allowed))
            settings["members"] = members
            app.save_settings()
        log(f"{user['name']} uložil uživatele ({len(members)}).")
        self.send_json(200, {"ok": True})

    def post_mapping(self, user: dict) -> None:
        """Whose scale weigh-ins are whose: {"users": {user_id: {"person", "scale_person"}}}."""
        users = self.read_json().get("users")
        if not isinstance(users, dict):
            self.send_json(400, {"error": "Chybí přiřazení."})
            return
        app = self.app
        with app.lock:
            for user_id, values in users.items():
                if app.is_member(user_id) and isinstance(values, dict):
                    app.update_profile(user_id, values, MAPPING_KEYS)
            app.save_settings()
        log(f"{user['name']} uložil přiřazení vážení z váhy.")
        self.send_json(200, {"ok": True})

    def post_garmin_library(self, user: dict) -> None:
        """Install the newest garminconnect into /data and restart the add-on to use it."""
        app = self.app
        if app.dev:
            self.send_json(400, {"error": "V dev režimu se knihovna neaktualizuje."})
            return
        log(f"{user['name']} aktualizuje knihovnu Garmin.")
        version = app.garmin.update_library()
        self.send_json(200, {"version": version, "restarting": True})

        def restart() -> None:
            time.sleep(2)
            try:
                supervisor_call("POST", "/addons/self/restart")
            except (urllib.error.URLError, OSError, ValueError) as exc:
                log(f"Restart doplňku se nepovedl, restartuj ho ručně: {exc}")
        threading.Thread(target=restart, daemon=True).start()

    def post_assign(self, user: dict) -> None:
        """Give an unassigned weigh-in to a member: {"id", "user_id"}."""
        body = self.read_json()
        app = self.app
        target = str(body.get("user_id") or "")
        if not app.is_member(target):
            self.send_json(400, {"error": "Vyber uživatele."})
            return
        values = app.store.take_unassigned(int(body.get("id") or 0))
        if values is None:
            self.send_json(404, {"error": "Vážení už mezi nepřiřazenými není."})
            return
        added = app.store.add_weighin(target, values, "s400")
        name = (app.user(target) or {"name": target})["name"]
        log(f"{user['name']} přiřadil vážení {values['weight_kg']} kg uživateli {name}.")
        if added:
            app.garmin.poke(target)
        app.bump()
        self.send_json(200, {"ok": True, "duplicate": not added})

    def post_discard(self, user: dict) -> None:
        values = self.app.store.take_unassigned(int(self.read_json().get("id") or 0))
        if values is None:
            self.send_json(404, {"error": "Vážení už mezi nepřiřazenými není."})
            return
        log(f"{user['name']} zahodil nepřiřazené vážení {values['weight_kg']} kg.")
        self.app.bump()
        self.send_json(200, {"ok": True})

    def post_backfill(self, user: dict) -> None:
        """Read the history now; {"statistics": true} also imports older weigh-ins from statistics."""
        statistics = bool(self.read_json().get("statistics"))
        if self.app.dev:
            self.send_json(400, {"error": "V dev režimu není Home Assistant."})
            return
        result = self.app.backfill(statistics=statistics)
        names = {u["id"]: u["name"] for u in self.app.users()}
        log(f"{user['name']} spustil doplnění z historie" + (" a statistik" if statistics else "") + ": " +
            json.dumps(result, ensure_ascii=False))
        self.send_json(200, {"result": {names.get(k, k): v for k, v in result.items()}})

    def post_import(self, user: dict) -> None:
        """Merge a backup ZIP (raw body).

        ?dry=1 changes nothing and lists the backup's users, each with a suggested user here (same
        id, else same name). ?map={backup id: user id here or ""} (JSON) says whose data goes where;
        "" or a missing user is not imported. Mapped users become members; ?profiles=1 also gives
        them the backup's profile when they have none.
        """
        query = self.query()
        app = self.app
        data = self.read_body()
        dry = query.get("dry") == "1"
        ha_users = app.users()
        valid = {u["id"] for u in ha_users}
        user_map = None
        if not dry:
            try:
                user_map = json.loads(query.get("map") or "{}")
            except ValueError:
                user_map = None
            if not isinstance(user_map, dict):
                self.send_json(400, {"error": "Chybí přiřazení uživatelů."})
                return
            user_map = {str(k): str(v or "") for k, v in user_map.items()}
            unknown = [v for v in user_map.values() if v and v not in valid]
            if unknown:
                self.send_json(400, {"error": "Uživatel, kterému mají data patřit, v Home Assistantu není."})
                return
        result = app.store.import_zip(data, dry_run=dry, user_map=user_map, photos_dir=app.food.photos)
        added_members = 0
        if not dry:
            with app.lock:
                added_members = app.import_users(result["settings"], user_map, query.get("profiles") == "1")
                app.save_settings()
            names = {u["id"]: u["name"] for u in ha_users}
            log(f"{user['name']} importoval zálohu: " + ", ".join(
                f"{t} +{r['added']} (už bylo {r['skipped']}, vynecháno {r['excluded']})"
                for t, r in result["tables"].items()) + "; uživatelé: " + ", ".join(
                f"{k} → {names.get(v, 'nepřenášet')}" for k, v in user_map.items()))
            app.bump()
        self.send_json(200, {
            "dry": dry,
            "manifest": result["manifest"],
            "tables": result["tables"],
            "users": self.backup_users(result, ha_users),
            "ha_users": [{"id": u["id"], "name": u["name"]} for u in ha_users],
            "has_settings": isinstance(result["settings"], dict),
            "added_members": added_members,
        })

    @staticmethod
    def backup_users(result: dict, ha_users: list[dict]) -> list[dict]:
        """The backup's users (with data or in its settings): name, rows and a suggested user here."""
        settings = result["settings"] if isinstance(result["settings"], dict) else {}
        names = result["manifest"].get("users") or {}
        ids = list(dict.fromkeys([*(settings.get("members") or []), *result["users"]]))
        by_id = {u["id"]: u for u in ha_users}
        by_name: dict[str, list] = {}
        for u in ha_users:
            by_name.setdefault(u["name"].lower(), []).append(u["id"])
        out = []
        for user_id in ids:
            name = names.get(user_id) or (by_id[user_id]["name"] if user_id in by_id else "")
            same_name = by_name.get(name.lower(), []) if name else []
            suggested = user_id if user_id in by_id else (same_name[0] if len(same_name) == 1 else "")
            out.append({"id": user_id, "name": name, "rows": result["users"].get(user_id, 0), "suggested": suggested})
        return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dev", action="store_true", help="local run without Home Assistant")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--real-garmin", action="store_true", help="dev mode with the real Garmin Connect")
    parser.add_argument("--debug", action="store_true", help="log Garmin answers (the add-on option debug)")
    args = parser.parse_args()
    if not args.dev:
        garmin.use_updated_library(data_dir_for(False) / "pydeps")

    # The Supervisor stops the add-on with SIGTERM; exit without a traceback.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    app = App(dev=args.dev, real_garmin=args.real_garmin, debug=args.debug)
    app.startup()
    if not args.dev:
        threading.Thread(target=keep_running(app.listen_loop), daemon=True).start()
    threading.Thread(target=keep_running(app.garmin.loop), daemon=True).start()
    Handler.app = app
    host = args.host or ("127.0.0.1" if args.dev else "0.0.0.0")
    server = ThreadingHTTPServer((host, args.port), Handler)
    log(f"Běží na http://{host}:{args.port}" + (" (dev)" if args.dev else ""))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
