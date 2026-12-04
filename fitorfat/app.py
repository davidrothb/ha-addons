"""FitOrFat add-on: weight, calories and activities per Home Assistant user, through Ingress.

Inside Home Assistant the Ingress proxy is the only client. It adds headers naming the
logged-in Home Assistant user, so the add-on needs no login of its own: each member sees
their own dashboard. Admins (the `admins` option, or every HA admin) add members from the
Home Assistant users and manage the settings on the add-on page; settings are kept in
/data/settings.json, the data itself in /data/fitorfat.db (see store.py).

Weigh-ins come from the Xiaomi S400 integration (see scale.py): a websocket subscription to its
event while the add-on runs, and the recorder history for what happened while it did not.

With --dev the server runs on a laptop with made-up users: the user comes from ?as=<name>,
and POST /api/dev/event plays a scale event.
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
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import scale
from ha import TZ, WEBSOCKET_URL, keep_running, log, supervisor_call, websocket_commands
from store import BackupError, Store

INGRESS_PROXY_IP = "172.30.32.2"
HERE = Path(__file__).parent
PAGE = HERE / "index.html"
ADMIN_GROUP = "system-admin"
CACHE_SECONDS = 60
MAX_UPLOAD = 200 * 1024 * 1024  # an imported backup ZIP (photos will make them bigger later)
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


def clean_profile(entry: dict) -> dict:
    """A member's profile from the settings form; anything invalid is dropped, not stored."""
    birth = str(entry.get("birth_date") or "").strip()
    try:
        birth = birth if DATE_RE.fullmatch(birth) and date.fromisoformat(birth) < date.today() else ""
    except ValueError:
        birth = ""
    person = str(entry.get("person") or "").strip()
    scale_person = str(entry.get("scale_person") or "").strip()
    profile = {
        # person.* entity whose weigh-ins are this member's; "" = the person linked to the HA user
        "person": person if person.startswith("person.") else "",
        # scale person (its device id) for the history; "" = found automatically, "none" = no scale
        "scale_person": scale_person if DEVICE_RE.fullmatch(scale_person) else "",
        "sex": entry.get("sex") if entry.get("sex") in SEXES else "",
        "birth_date": birth,
        "height_cm": number_or_none(entry.get("height_cm"), 100, 250),
        "goal_weight_kg": number_or_none(entry.get("goal_weight_kg"), 30, 300),
    }
    return {k: v for k, v in profile.items() if v not in ("", None)}


class App:
    def __init__(self, dev: bool):
        self.dev = dev
        data_dir = HERE / "dev_data" if dev else Path("/data")
        data_dir.mkdir(exist_ok=True)
        self.settings_file = data_dir / "settings.json"
        options_file = data_dir / "options.json"
        self.options = json.loads(options_file.read_text()) if options_file.exists() else {}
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

    def startup(self) -> None:
        log(f"Databáze: schéma {self.store.schema_version()}, " +
            ", ".join(f"{t} {n}" for t, n in self.store.counts().items()) + ".")
        if self.dev:
            return
        try:
            self.version = supervisor_call("GET", "/addons/self/info")["data"]["version"]
        except (urllib.error.URLError, KeyError, ValueError, OSError) as exc:
            log(f"Verzi doplňku se nepodařilo zjistit: {exc}")
        try:
            self.check_admins()
        except (OSError, RuntimeError) as exc:
            log(f"Seznam uživatelů se nenačetl: {exc}")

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
        "/api/export": ("get_export", False),
        "/api/admin": ("get_admin", True),
        "/api/admin/export": ("get_export_all", True),
    }
    POST_ROUTES = {
        "/api/weight": ("post_weight", False),
        "/api/weight/delete": ("post_weight_delete", False),
        "/api/admin/settings": ("post_settings", True),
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
        except BackupError as exc:
            self.send_json(400, {"error": str(exc)})
        except ValueError:
            self.send_json(400, {"error": "Neplatný požadavek (JSON)."})
        except urllib.error.HTTPError as exc:
            self.send_json(502, {"error": f"Home Assistant vrátil chybu {exc.code}."})
        except (urllib.error.URLError, OSError, RuntimeError) as exc:
            log(f"Chyba při komunikaci s Home Assistantem: {exc}")
            self.send_json(502, {"error": f"Home Assistant není dostupný: {exc}"})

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
        self.send_json(200, {
            "weighins": app.store.weighins(user["id"]),
            "goal_weight_kg": profile.get("goal_weight_kg"),
            "height_cm": profile.get("height_cm"),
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
                                         user_names={user["id"]: user["name"]})
        self.send_zip(data, f"fitorfat-{date.today()}-moje.zip")

    def get_export_all(self, user: dict) -> None:
        app = self.app
        names = {u["id"]: u["name"] for u in app.users()}
        data = app.store.export_zip(app.settings, app.version, user_names=names)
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
        })

    def post_settings(self, user: dict) -> None:
        """Save members and their profiles: {"users": {user_id: profile}} in the page's order.

        A removed member's profile is deleted (their data stays in the database). Members whose
        Home Assistant account is gone may stay, so the admin can see and remove them.
        """
        body = self.read_json()
        users = body.get("users")
        if not isinstance(users, dict):
            self.send_json(400, {"error": "Chybí seznam uživatelů."})
            return
        app = self.app
        valid = {u["id"] for u in app.users()}
        with app.lock:
            settings = app.settings
            allowed = valid | set(settings["members"])
            members = [m for m in users if m in allowed and isinstance(users[m], dict)]
            settings["members"] = members
            settings["profiles"] = {m: clean_profile(users[m]) for m in members}
            settings["learned_scale"] = {m: d for m, d in settings["learned_scale"].items() if m in members}
            app.save_settings()
        log(f"{user['name']} uložil nastavení ({len(members)} uživatelů).")
        self.send_json(200, {"ok": True})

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
        result = app.store.import_zip(data, dry_run=dry, user_map=user_map)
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
    args = parser.parse_args()

    # The Supervisor stops the add-on with SIGTERM; exit without a traceback.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    app = App(dev=args.dev)
    app.startup()
    if not args.dev:
        threading.Thread(target=keep_running(app.listen_loop), daemon=True).start()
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
