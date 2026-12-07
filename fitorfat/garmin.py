"""Garmin Connect: weigh-ins both ways, per member, through python-garminconnect.

Garmin has no public API for individuals; python-garminconnect talks to Garmin Connect as its
apps do (https://github.com/cyberjunky/python-garminconnect). The image installs its newest
release, and an admin can update it from the page (update_library) when Garmin changes its login.

How it fits together:
- Login is the member's e-mail and password (plus a code when the account has two-step
  verification). The password is used once and never stored: the library's tokens are, in
  /data/secrets/<user>/garmin_tokens.json, and they renew themselves.
- garmin_weighins is a copy of what Garmin has, refreshed on each sync (recent weeks every half
  hour, the whole history on connecting and on request). Each Garmin weigh-in is matched to a
  FitOrFat one (same time within MATCH_SECONDS, same weight within MATCH_KG) or linked when it was
  sent from here or taken over from there. Linked ones never travel again, so nothing loops.
- New weigh-ins travel by themselves (options push/pull, for weigh-ins since connecting); older
  differences are shown side by side (compare) and the member decides (act).
- Deleting a weigh-in here deletes it in Garmin only with the option delete_remote, or when the
  member asks in the comparison. A weigh-in deleted in Garmin is not sent again by itself.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import activities
from ha import TZ, log

SERVICE = "garmin"
PACKAGE = "garminconnect"
MATCH_SECONDS = 120
MATCH_KG = 0.15
SYNC_EVERY = timedelta(minutes=30)
RETRY_AFTER_ERROR = timedelta(minutes=10)
RETRY_AFTER_RATE_LIMIT = timedelta(hours=1)
RECENT_DAYS = 21                 # each sync re-reads this many days of Garmin weigh-ins
HISTORY_YEARS = 10               # a full comparison reads this far back
FETCH_CHUNK_DAYS = 180           # one request to Garmin covers at most this many days
UPLOAD_PAUSE = 1.0               # seconds between uploads, to be gentle with Garmin
MFA_TIMEOUT = 600                # a login waiting for its code is dropped after this many seconds
DEFAULT_OPTIONS = {"push": True, "pull": True, "delete_remote": False, "activities": True}
WEIGHT_COLUMNS = ("weight_kg", "bmi", "fat_percent", "water_percent", "bone_mass_kg", "muscle_mass_kg",
                  "visceral_fat", "metabolic_age")
USER_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
PYPI_URL = "https://pypi.org/pypi/garminconnect/json"


class GarminError(Exception):
    """A failure to show on the page (message in Czech). kind: auth | rate | connection."""

    def __init__(self, message: str, kind: str = "connection"):
        super().__init__(message)
        self.kind = kind


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def iso_to_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def version_tuple(version: str) -> tuple:
    return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.+-]", version or "0"))


# --- Garmin's JSON -> weigh-ins --------------------------------------------------------------

def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _kg(value, grams_above: float) -> float | None:
    """A mass that Garmin gives in grams (older answers had kilograms: small values are kept)."""
    number = _number(value)
    if number is None or number <= 0:
        return None
    return round(number / 1000 if number > grams_above else number, 2)


def _samples(node) -> list[dict]:
    """Every weigh-in object (one with a samplePk) anywhere in an answer: the range answer nests
    them in dailyWeightSummaries[].allWeightMetrics, the day answer lists them in dateWeightList."""
    found = []
    if isinstance(node, dict):
        if node.get("samplePk") is not None and node.get("weight") is not None:
            return [node]
        for value in node.values():
            found.extend(_samples(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_samples(value))
    return found


def parse_weighins(answer) -> list[dict]:
    """Garmin weigh-ins as {sample_pk, measured_at, calendar_date, source_type, values}, oldest first.

    values holds weighins columns. Garmin gives the weight and the bone and muscle mass in grams,
    timestampGMT in epoch milliseconds (UTC) and date in epoch milliseconds of local time.
    """
    out, seen = [], set()
    for sample in _samples(answer):
        pk = str(sample["samplePk"])
        if pk in seen:
            continue
        seen.add(pk)
        stamp = _number(sample.get("timestampGMT"))
        local = _number(sample.get("date"))
        if stamp:
            moment = datetime.fromtimestamp(stamp / 1000, timezone.utc)
        elif local:  # local wall time stored as if it were UTC
            moment = datetime.fromtimestamp(local / 1000, timezone.utc).replace(tzinfo=TZ)
        else:
            continue
        weight = _kg(sample.get("weight"), 500)
        if not weight:
            continue
        calendar = str(sample.get("calendarDate") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", calendar):
            calendar = (datetime.fromtimestamp(local / 1000, timezone.utc).date() if local
                        else moment.astimezone(TZ).date()).isoformat()
        values = {
            "weight_kg": weight,
            "bmi": _number(sample.get("bmi")),
            "fat_percent": _number(sample.get("bodyFat")),
            "water_percent": _number(sample.get("bodyWater")),
            "bone_mass_kg": _kg(sample.get("boneMass"), 100),
            "muscle_mass_kg": _kg(sample.get("muscleMass"), 300),
            "visceral_fat": _number(sample.get("visceralFat")),
            "metabolic_age": _number(sample.get("metabolicAge")),
        }
        if values["metabolic_age"] is not None and not 5 <= values["metabolic_age"] <= 120:
            values["metabolic_age"] = None  # Garmin has been seen to put a timestamp here
        out.append({
            "sample_pk": pk,
            "measured_at": moment.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
            "calendar_date": calendar,
            "source_type": str(sample.get("sourceType") or "") or None,
            "values": {k: v for k, v in values.items() if v is not None and v > 0},
        })
    return sorted(out, key=lambda w: w["measured_at"])


def parse_profile(answer) -> dict:
    """sex, birth_date and height_cm from Garmin's user settings (userData: gender MALE/FEMALE,
    birthDate YYYY-MM-DD, height in cm); what is missing or odd is left out."""
    data = answer.get("userData") if isinstance(answer, dict) else None
    if not isinstance(data, dict):
        data = answer if isinstance(answer, dict) else {}
    out = {}
    sex = str(data.get("gender") or "").lower()
    if sex in ("male", "female"):
        out["sex"] = sex
    birth = str(data.get("birthDate") or "")[:10]
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", birth) and date(1900, 1, 1) < date.fromisoformat(birth) < date.today():
            out["birth_date"] = birth
    except ValueError:
        pass
    height = _number(data.get("height"))
    if height and height < 3:  # metres
        height *= 100
    if height and 100 <= height <= 250:
        out["height_cm"] = round(height)
    return out


def fit_values(weighin: dict) -> dict:
    """add_body_composition arguments for a FitOrFat weigh-in (FIT weight_scale message)."""
    def whole(key, low, high):
        value = weighin.get(key)
        return int(round(value)) if value is not None and low <= value <= high else None

    args = {
        "timestamp": weighin["measured_at"],
        "weight": round(weighin["weight_kg"], 2),
        "percent_fat": weighin.get("fat_percent"),
        "percent_hydration": weighin.get("water_percent"),
        "bone_mass": weighin.get("bone_mass_kg"),
        "muscle_mass": weighin.get("muscle_mass_kg"),
        "basal_met": weighin.get("bmr_kcal"),
        "metabolic_age": whole("metabolic_age", 5, 120),
        "visceral_fat_rating": whole("visceral_fat", 1, 59),
        "bmi": weighin.get("bmi"),
    }
    return {k: v for k, v in args.items() if v is not None}


def match(local: list[dict], remote: list[dict]) -> list[tuple[int, int]]:
    """Pairs (local id, remote id) of the same weigh-in: closest in time within MATCH_SECONDS and
    weight within MATCH_KG. Each side is used once; both lists hold only unlinked rows."""
    pairs, used = [], set()
    local_sorted = sorted(local, key=lambda w: w["measured_at"])
    times = [iso_to_dt(w["measured_at"]).timestamp() for w in local_sorted]
    for item in sorted(remote, key=lambda w: w["measured_at"]):
        t = iso_to_dt(item["measured_at"]).timestamp()
        best, best_gap = None, None
        for w, wt in zip(local_sorted, times):
            gap = abs(wt - t)
            if gap > MATCH_SECONDS or w["id"] in used or abs(w["weight_kg"] - item["weight_kg"]) > MATCH_KG:
                continue
            if best_gap is None or gap < best_gap:
                best, best_gap = w, gap
        if best:
            used.add(best["id"])
            pairs.append((best["id"], item["id"]))
    return pairs


# --- the library ------------------------------------------------------------------------------

def library(dev_fake: bool):
    """The garminconnect module (or the dev stand-in), or None when it is not installed."""
    if dev_fake:
        import fake_garmin
        return fake_garmin
    try:
        import garminconnect
    except ImportError:
        return None
    return garminconnect


def installed_version(directory: Path | None = None) -> str | None:
    """Version of garminconnect in a pip --target directory, or the one Python imports."""
    if directory is not None:
        for info in directory.glob(f"{PACKAGE}-*.dist-info"):
            return info.name[len(PACKAGE) + 1:-len(".dist-info")]
        return None
    try:
        from importlib.metadata import PackageNotFoundError, version
        return version(PACKAGE)
    except (ImportError, PackageNotFoundError):
        return None


def use_updated_library(pydeps: Path) -> None:
    """Put a newer garminconnect installed by update_library ahead of the image's one; drop the
    directory when the image has caught up. Call before anything imports requests."""
    if not pydeps.exists():
        return
    updated, image = installed_version(pydeps), installed_version()
    if updated and (not image or version_tuple(updated) > version_tuple(image)):
        sys.path.insert(0, str(pydeps))
        log(f"Knihovna Garmin: aktualizovaná {updated} (v obrazu doplňku {image or 'není'}).")
    else:
        shutil.rmtree(pydeps, ignore_errors=True)
        if updated:
            log(f"Knihovna Garmin: obraz doplňku má {image}, aktualizace {updated} už není potřeba.")


class Garmin:
    """Garmin connections of all members and their sync worker. app is the App (store, settings,
    users, bump, dev)."""

    def __init__(self, app, data_dir: Path, fake: bool):
        self.app = app
        self.store = app.store
        self.secrets = data_dir / "secrets"
        self.pydeps = data_dir / "pydeps"
        self.fake = fake
        self.lib = library(fake)
        self.clients: dict[str, object] = {}       # user id -> logged-in Garmin client
        self.pending: dict[str, tuple[float, object, object]] = {}  # user id -> (since, client, mfa state)
        self.user_locks: dict[str, threading.Lock] = {}
        self.locks_lock = threading.Lock()
        self.wake = threading.Condition()
        self.poked: set[str] = set()
        self.full_wanted: set[str] = set()
        self.syncing: set[str] = set()
        self.retry_at: dict[str, datetime] = {}
        self.latest: tuple[float, str | None] = (0.0, None)  # (when looked up, newest on PyPI)
        self.checking = False
        self.updating = False
        self.debug = bool(app.options.get("debug"))

    def log_startup(self) -> None:
        """What a log reader needs first: the library, and who is connected in what state."""
        if self.lib is None:
            log("Garmin: knihovna garminconnect není nainstalovaná, propojení nepůjde.")
            return
        version = "testovací náhrada" if self.fake else (getattr(self.lib, "__version__", None) or installed_version())
        conns = self.connections()
        log(f"Garmin: knihovna {version}" + (", ladicí výpisy zapnuté" if self.debug else "") + "; propojení: "
            + (", ".join(f"{self.name(c['user_id'])} ({c['status']}, poslední synchronizace {local_time(c['last_sync_at'])}"
                         + (f", chyba: {c['last_error']}" if c["last_error"] else "") + ")" for c in conns) or "žádná"))

    # --- bookkeeping ----------------------------------------------------------------

    def lock_for(self, user_id: str) -> threading.Lock:
        with self.locks_lock:
            return self.user_locks.setdefault(user_id, threading.Lock())

    def token_file(self, user_id: str) -> Path:
        if not USER_RE.fullmatch(user_id):
            raise GarminError("Neplatné ID uživatele.")
        return self.secrets / user_id / "garmin_tokens.json"

    def connection(self, user_id: str) -> dict | None:
        rows = self.store.rows("SELECT * FROM connections WHERE user_id = ? AND service = ?", (user_id, SERVICE))
        if not rows:
            return None
        row = rows[0]
        row["options"] = DEFAULT_OPTIONS | json.loads(row["options"] or "{}")
        return row

    def connections(self) -> list[dict]:
        rows = self.store.rows("SELECT * FROM connections WHERE service = ?", (SERVICE,))
        for row in rows:
            row["options"] = DEFAULT_OPTIONS | json.loads(row["options"] or "{}")
        return rows

    def set_error(self, user_id: str, error: GarminError | None) -> None:
        if error is None:
            self.store.run("UPDATE connections SET last_error = NULL, error_at = NULL WHERE user_id = ? AND service = ?",
                           (user_id, SERVICE))
            return
        status = ", status = 'needs_login'" if error.kind == "auth" else ""
        self.store.run(f"UPDATE connections SET last_error = ?, error_at = ?{status} WHERE user_id = ? AND service = ?",
                       (str(error), now_iso(), user_id, SERVICE))

    def translate(self, exc: Exception, user_id: str, doing: str) -> GarminError:
        """A library exception as a GarminError with a Czech message. The original (class, HTTP
        status, message; with a traceback when it is not one of the library's own errors, which
        usually means the library or Garmin changed) goes to the log. Call inside the except."""
        if isinstance(exc, GarminError):
            return exc
        lib = self.lib
        name = type(exc).__name__
        if lib and isinstance(exc, getattr(lib, "GarminConnectTooManyRequestsError", ())) or "TooManyRequests" in name:
            error = GarminError("Garmin teď přihlašování nebo požadavky blokuje (příliš mnoho pokusů). "
                                "Zkus to znovu za hodinu.", "rate")
        elif lib and isinstance(exc, getattr(lib, "GarminConnectAuthenticationError", ())) or "Authentication" in name:
            error = GarminError("Garmin přihlášení odmítl. Zkontroluj e-mail a heslo, případně se přihlas "
                                "znovu.", "auth")
        else:
            text = redact(str(exc).splitlines()[0][:300]) if str(exc) else name
            error = GarminError(f"Garmin není dostupný: {text}")
        line = f"Garmin: {self.name(user_id)} – {doing} selhalo: {describe_exception(exc)}"
        if not name.startswith("GarminConnect"):
            line += "\n" + redact(traceback.format_exc().rstrip())
        log(line)
        return error

    # --- connecting -----------------------------------------------------------------

    def require_library(self) -> None:
        if self.lib is None:
            raise GarminError("Knihovna garminconnect není nainstalovaná.")

    def login(self, user_id: str, email: str, password: str) -> dict:
        """Log in with e-mail and password. Returns {"mfa": True} when Garmin sent a code (finish
        with verify), else the new connection."""
        self.require_library()
        email, password = email.strip(), password
        if not email or not password:
            raise GarminError("Vyplň e-mail i heslo.")
        with self.lock_for(user_id):
            self.pending.pop(user_id, None)
            try:
                client = self.lib.Garmin(email=email, password=password, return_on_mfa=True)
                status, state = client.login()
            except Exception as exc:  # noqa: BLE001 - the library raises many kinds
                raise self.translate(exc, user_id, "přihlášení e-mailem a heslem") from None
            if status == "needs_mfa":
                self.pending[user_id] = (time.monotonic(), client, state)
                log(f"Garmin: {self.name(user_id)} se přihlašuje, Garmin poslal ověřovací kód.")
                return {"mfa": True}
            return self.finish_login(user_id, client)

    def verify(self, user_id: str, code: str) -> dict:
        """Finish a login with the code Garmin sent (e-mail or app)."""
        self.require_library()
        code = re.sub(r"\s", "", code or "")
        with self.lock_for(user_id):
            since, client, state = self.pending.get(user_id, (0.0, None, None))
            if client is None or time.monotonic() - since > MFA_TIMEOUT:
                self.pending.pop(user_id, None)
                raise GarminError("Přihlášení vypršelo, zadej e-mail a heslo znovu.", "auth")
            if not code:
                raise GarminError("Zadej kód z e-mailu nebo z aplikace.")
            try:
                client.resume_login(state, code)
            except Exception as exc:  # noqa: BLE001
                error = self.translate(exc, user_id, "ověření kódu")
                if error.kind == "auth":
                    error = GarminError("Kód nesedí nebo už vypršel. Zkus ho zadat znovu.", "auth")
                raise error from None
            self.pending.pop(user_id, None)
            return self.finish_login(user_id, client)

    def finish_login(self, user_id: str, client) -> dict:
        """Save the tokens, open a session from them (proves they work), store the connection."""
        path = self.token_file(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        try:
            client.client.dump(str(path))
            os.chmod(path, 0o600)
            session = self.lib.Garmin()
            session.login(str(path))
        except Exception as exc:  # noqa: BLE001
            path.unlink(missing_ok=True)
            raise self.translate(exc, user_id, "uložení přihlášení a první otevření") from None
        account = getattr(session, "full_name", None) or getattr(session, "display_name", None) or ""
        self.clients[user_id] = session
        existing = self.connection(user_id)
        if existing:
            self.store.run("UPDATE connections SET status = 'connected', account = ?, last_error = NULL, error_at = NULL "
                           "WHERE user_id = ? AND service = ?", (account, user_id, SERVICE))
        else:
            self.store.run("INSERT INTO connections (user_id, service, account, status, options, connected_at) "
                           "VALUES (?, ?, ?, 'connected', ?, ?)",
                           (user_id, SERVICE, account, json.dumps(DEFAULT_OPTIONS), now_iso()))
        log(f"Garmin: {self.name(user_id)} připojen{'' if existing else ' poprvé'} ({account or 'bez jména'}).")
        self.retry_at.pop(user_id, None)
        self.poke(user_id, full=True)
        self.app.bump()
        return self.connection(user_id)

    def disconnect(self, user_id: str) -> None:
        """Forget the tokens and everything about the member's Garmin side (their weigh-ins stay)."""
        with self.lock_for(user_id):
            self.clients.pop(user_id, None)
            self.pending.pop(user_id, None)
            path = self.token_file(user_id)
            path.unlink(missing_ok=True)
            activities.forget_garmin(self.store, user_id)
            self.store.run_many([
                ("DELETE FROM connections WHERE user_id = ? AND service = ?", (user_id, SERVICE)),
                ("DELETE FROM garmin_weighins WHERE user_id = ?", (user_id,)),
                ("DELETE FROM garmin_outbox WHERE user_id = ?", (user_id,)),
            ])
        log(f"Garmin: {self.name(user_id)} odpojen.")
        self.app.bump()

    def set_options(self, user_id: str, options: dict) -> dict:
        conn = self.connection(user_id)
        if not conn:
            raise GarminError("Garmin není připojený.")
        merged = conn["options"] | {k: bool(options[k]) for k in DEFAULT_OPTIONS if k in options}
        self.store.run("UPDATE connections SET options = ? WHERE user_id = ? AND service = ?",
                       (json.dumps(merged), user_id, SERVICE))
        if conn["options"]["activities"] and not merged["activities"]:
            activities.forget_garmin(self.store, user_id)
            log(f"Garmin: {self.name(user_id)} vypnul aktivity, načtené aktivity smazány.")
        self.poke(user_id)
        self.app.bump()
        return merged

    def session(self, user_id: str):
        """A logged-in client from the saved tokens (they renew themselves and are saved again)."""
        client = self.clients.get(user_id)
        if client is not None:
            return client
        self.require_library()
        path = self.token_file(user_id)
        if not path.exists():
            raise GarminError("Přihlášení ke Garminu chybí, připoj se znovu.", "auth")
        try:
            client = self.lib.Garmin()
            client.login(str(path))
        except Exception as exc:  # noqa: BLE001
            raise self.translate(exc, user_id, "přihlášení uloženými tokeny") from None
        self.clients[user_id] = client
        return client

    def name(self, user_id: str) -> str:
        try:
            return (self.app.user(user_id) or {}).get("name") or user_id
        except Exception:  # noqa: BLE001 - only for log lines
            return user_id

    # --- the worker ----------------------------------------------------------------------

    def poke(self, user_id: str | None = None, full: bool = False) -> None:
        """Sync soon: one member (after a new weigh-in), or everybody."""
        with self.wake:
            users = [user_id] if user_id else [c["user_id"] for c in self.connections()]
            self.poked.update(users)
            if full:
                self.full_wanted.update(users)
            self.wake.notify_all()

    def loop(self) -> None:
        """Sync each connected member every SYNC_EVERY, and right away when poked."""
        while True:
            with self.wake:
                if not self.poked:  # a poke during the last round must not wait for the next tick
                    self.wake.wait(timeout=60)
                poked, self.poked = self.poked, set()
            now = datetime.now(timezone.utc)
            for conn in self.connections():
                user_id = conn["user_id"]
                if conn["status"] != "connected" or not self.app.is_member(user_id):
                    continue
                if self.retry_at.get(user_id) and now < self.retry_at[user_id]:
                    continue
                last = iso_to_dt(conn["last_sync_at"]) if conn["last_sync_at"] else None
                if user_id in poked or last is None or now - last >= SYNC_EVERY:
                    self.sync_logged(user_id)

    def sync_logged(self, user_id: str) -> None:
        full = user_id in self.full_wanted
        self.full_wanted.discard(user_id)
        started = time.monotonic()
        try:
            try:
                result = self.sync(user_id, full=full)
            except GarminError:
                raise
            except Exception as exc:  # noqa: BLE001 - a bug must not stop everybody's sync
                log(f"Garmin: neočekávaná chyba při synchronizaci pro {self.name(user_id)}:\n"
                    + redact(traceback.format_exc().rstrip()))
                raise GarminError(f"Neočekávaná chyba ({type(exc).__name__}), podrobnosti jsou v logu doplňku.") from None
        except GarminError as error:
            if error.kind == "auth":  # the saved login stopped working: no retries until a new login
                error = GarminError("Garmin přestal uložené přihlášení přijímat (vypršelo, nebo se změnilo "
                                    "heslo). Přihlas se znovu.", "auth")
                self.clients.pop(user_id, None)
                self.retry_at.pop(user_id, None)
            else:
                wait = RETRY_AFTER_RATE_LIMIT if error.kind == "rate" else RETRY_AFTER_ERROR
                self.retry_at[user_id] = datetime.now(timezone.utc) + wait
            self.set_error(user_id, error)
            if full:
                self.full_wanted.add(user_id)
            log(f"Garmin: synchronizace pro {self.name(user_id)} selhala: {error}")
            self.app.bump()
            return
        self.retry_at.pop(user_id, None)
        changes = {k: v for k, v in result.items() if v and k not in ("read", "days_read")}
        took = f"{time.monotonic() - started:.0f} s"
        if full and result:
            seen = self.compare(user_id)
            log(f"Garmin: {self.name(user_id)} – úplná synchronizace od {seen.get('mirror_from')} ({took}): "
                + ", ".join(f"{SYNC_WORDS.get(k, k)} {v}" for k, v in result.items() if v or k == "read")
                + f"; v obou {seen.get('both', 0)}, chybí v Garminu {len(seen.get('only_local', []))}, "
                  f"chybí ve FitOrFat {len(seen.get('only_garmin', []))}")
        elif changes or self.debug:
            log(f"Garmin: {self.name(user_id)} ({took}) – "
                + (", ".join(f"{SYNC_WORDS.get(k, k)} {v}" for k, v in (result if self.debug else changes).items())
                   or "nic nového"))
        self.app.bump()

    # --- syncing -----------------------------------------------------------------------------

    def sync(self, user_id: str, full: bool = False) -> dict:
        """One sync: refresh the Garmin copy, match, take over, send, delete. Returns counts."""
        with self.lock_for(user_id):
            conn = self.connection(user_id)
            if not conn or conn["status"] != "connected":
                return {}
            self.syncing.add(user_id)
            self.app.bump()
            try:
                return self._sync(user_id, conn, full)
            finally:
                self.syncing.discard(user_id)

    def _sync(self, user_id: str, conn: dict, full: bool) -> dict:
        client = self.session(user_id)
        today = datetime.now(TZ).date()
        result = {"read": 0, "removed": 0, "matched": 0, "pulled": 0, "pushed": 0, "deleted": 0, "failed": 0}
        if full or not conn["mirror_from"]:
            start = today.replace(year=today.year - HISTORY_YEARS)
            first = self.store.rows("SELECT MIN(measured_at) AS m FROM weighins WHERE user_id = ?", (user_id,))[0]["m"]
            if first:
                start = min(start, iso_to_dt(first).astimezone(TZ).date() - timedelta(days=1))
        else:
            start = today - timedelta(days=RECENT_DAYS)
        read, removed = self.refresh(user_id, client, start, today + timedelta(days=1))
        result["read"], result["removed"] = read, removed
        if full or not conn["mirror_from"]:
            mirror_from = start.isoformat()
            if conn["mirror_from"]:
                mirror_from = min(mirror_from, conn["mirror_from"])
            self.store.run("UPDATE connections SET mirror_from = ?, last_full_at = ? WHERE user_id = ? AND service = ?",
                           (mirror_from, now_iso(), user_id, SERVICE))
        result["matched"] = self.link_matches(user_id)
        options = conn["options"]
        since = conn["connected_at"]
        if options["pull"]:
            ids = [r["id"] for r in self.store.rows(
                "SELECT id FROM garmin_weighins WHERE user_id = ? AND weighin_id IS NULL AND NOT ignored "
                "AND measured_at >= ?", (user_id, since))]
            result["pulled"] = self.take_over(user_id, ids)
        pushed, failed = self.push(user_id, client, since if options["push"] else None)
        result["pushed"], result["failed"] = pushed, failed
        result["deleted"] = self.delete_requested(user_id, client)
        self.store.run("UPDATE connections SET last_sync_at = ?, last_error = NULL, error_at = NULL "
                       "WHERE user_id = ? AND service = ?", (now_iso(), user_id, SERVICE))
        if options["activities"]:  # read only; a failure here leaves the weigh-ins done
            try:
                result |= activities.sync_garmin(self, user_id, client, self.connection(user_id) or conn, full)
            except GarminError as error:
                if error.kind in ("auth", "rate"):
                    raise
                self.set_error(user_id, GarminError(f"Aktivity se nenačetly: {error}"))
        return result

    def fetch(self, user_id: str, client, start: date, end: date) -> list[dict]:
        """Garmin weigh-ins of the days start..end (inclusive), in chunks.

        An answer that carries weights but no weigh-in this code can read stops the sync (refresh
        would otherwise take the weigh-ins for deleted in Garmin) and logs the answer's shape."""
        found = []
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=FETCH_CHUNK_DAYS - 1), end)
            days = f"{chunk_start.isoformat()}..{chunk_end.isoformat()}"
            try:
                answer = client.get_weigh_ins(chunk_start.isoformat(), chunk_end.isoformat())
            except Exception as exc:  # noqa: BLE001
                raise self.translate(exc, user_id, f"načtení vážení {days}") from None
            samples = _samples(answer)
            parsed = parse_weighins(answer)
            if self.debug:
                log(f"Garmin [debug]: get_weigh_ins {days} -> {len(parsed)} vážení; odpověď: "
                    + debug_json(answer, 4000))
            if not samples and has_weights(answer):
                log(f"Garmin: odpověď na vážení {days} má nečekaný tvar, synchronizace stojí. Tvar: {shape(answer)}")
                raise GarminError("Garmin poslal vážení v nečekaném tvaru. Synchronizace stojí, aby se nic "
                                  "nesmazalo; podrobnosti jsou v logu doplňku.")
            unread = len({str(x["samplePk"]) for x in samples}) - len(parsed)
            if unread > 0:
                log(f"Garmin: {unread} vážení z {days} nejde přečíst (chybí čas nebo váha), "
                    f"třeba: {shape(next(x for x in samples if str(x['samplePk']) not in {w['sample_pk'] for w in parsed}))}")
            found.extend(parsed)
            chunk_start = chunk_end + timedelta(days=1)
        return found

    def refresh(self, user_id: str, client, start: date, end: date) -> tuple[int, int]:
        """Make the copy of the days start..end what Garmin has now. Returns (read, gone).

        A weigh-in gone from Garmin is dropped from the copy; when it was linked, the FitOrFat
        weigh-in is marked not to be sent again (it was deleted there on purpose)."""
        found = self.fetch(user_id, client, start, end)
        stored = {r["sample_pk"]: r for r in self.store.rows(
            "SELECT id, sample_pk, weighin_id FROM garmin_weighins WHERE user_id = ? AND calendar_date BETWEEN ? AND ?",
            (user_id, start.isoformat(), end.isoformat()))}
        statements = []
        seen = now_iso()
        for item in found:
            statements.append((
                "INSERT INTO garmin_weighins (user_id, sample_pk, measured_at, calendar_date, weight_kg, source_type, data, seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, sample_pk) DO UPDATE SET "
                "measured_at = excluded.measured_at, calendar_date = excluded.calendar_date, weight_kg = excluded.weight_kg, "
                "source_type = excluded.source_type, data = excluded.data, seen_at = excluded.seen_at",
                (user_id, item["sample_pk"], item["measured_at"], item["calendar_date"], item["values"]["weight_kg"],
                 item["source_type"], json.dumps(item["values"]), seen)))
        found_pks = {item["sample_pk"] for item in found}
        gone = [row for pk, row in stored.items() if pk not in found_pks]
        for row in gone:
            statements.append(("DELETE FROM garmin_weighins WHERE id = ?", (row["id"],)))
            if row["weighin_id"]:
                statements.append((
                    "INSERT INTO garmin_outbox (weighin_id, user_id, skip) VALUES (?, ?, 1) "
                    "ON CONFLICT (weighin_id) DO UPDATE SET skip = 1, requested = 0", (row["weighin_id"], user_id)))
        if statements:
            self.store.run_many(statements)
        return len(found), len(gone)

    def link_matches(self, user_id: str) -> int:
        """Link unlinked Garmin weigh-ins to the same FitOrFat ones. Deleted FitOrFat weigh-ins count
        too (to offer deleting them in Garmin), except those whose Garmin copy is already gone."""
        local = self.store.rows(
            "SELECT id, measured_at, weight_kg FROM weighins WHERE user_id = ? AND id NOT IN "
            "(SELECT weighin_id FROM garmin_weighins WHERE user_id = ? AND weighin_id IS NOT NULL) "
            "AND NOT (hidden AND id IN (SELECT weighin_id FROM garmin_outbox WHERE skip))", (user_id, user_id))
        remote = self.store.rows(
            "SELECT id, measured_at, weight_kg FROM garmin_weighins WHERE user_id = ? AND weighin_id IS NULL", (user_id,))
        pairs = match(local, remote)
        if pairs:
            self.store.run_many([("UPDATE garmin_weighins SET weighin_id = ? WHERE id = ?", pair) for pair in pairs] +
                                [("UPDATE garmin_outbox SET requested = 0, error = NULL WHERE weighin_id = ?", (pair[0],))
                                 for pair in pairs])
        return len(pairs)

    def take_over(self, user_id: str, ids: list[int]) -> int:
        """Copy Garmin weigh-ins (garmin_weighins ids) into FitOrFat and link them."""
        added = 0
        for row in self.store.rows(
                f"SELECT * FROM garmin_weighins WHERE user_id = ? AND weighin_id IS NULL AND id IN ({','.join('?' * len(ids))})",
                (user_id, *ids)) if ids else []:
            values = json.loads(row["data"]) | {"measured_at": row["measured_at"]}
            note = SOURCE_TYPES.get(row["source_type"], row["source_type"]) if row["source_type"] else None
            weighin_id = self.app.store.add_weighin(user_id, values, "garmin", note)
            if weighin_id is None:  # FitOrFat has a weigh-in at that very second: it is that one
                existing = self.store.rows("SELECT id FROM weighins WHERE user_id = ? AND measured_at = ?",
                                           (user_id, row["measured_at"]))
                weighin_id = existing[0]["id"] if existing else None
            else:
                added += 1
            if weighin_id:
                self.store.run("UPDATE garmin_weighins SET weighin_id = ?, ignored = 0 WHERE id = ?", (weighin_id, row["id"]))
        return added

    def to_push(self, user_id: str, auto_since: str | None) -> list[dict]:
        """FitOrFat weigh-ins to send: asked for, or (auto_since) new ones since connecting."""
        mirror_from = (self.connection(user_id) or {}).get("mirror_from") or "9999"
        rows = self.store.rows(
            "SELECT w.*, o.requested, o.skip, o.sent_at FROM weighins w "
            "LEFT JOIN garmin_outbox o ON o.weighin_id = w.id "
            "WHERE w.user_id = ? AND NOT w.hidden AND w.source != 'garmin' "
            "AND w.id NOT IN (SELECT weighin_id FROM garmin_weighins WHERE user_id = ? AND weighin_id IS NOT NULL) "
            "AND COALESCE(o.skip, 0) = 0 ORDER BY w.measured_at", (user_id, user_id))
        out = []
        for row in rows:
            if row["requested"]:
                out.append(row)
            elif (auto_since and not row["sent_at"] and row["measured_at"] >= auto_since
                  and row["measured_at"][:10] >= mirror_from):
                out.append(row)
        return out

    def push(self, user_id: str, client, auto_since: str | None) -> tuple[int, int]:
        """Upload weigh-ins to Garmin; then read those days back and link what arrived."""
        rows = self.to_push(user_id, auto_since)
        if not rows:
            return 0, 0
        # Days outside the regularly refreshed weeks: read them first, the weigh-in may be there.
        days = sorted({iso_to_dt(r["measured_at"]).astimezone(TZ).date() for r in rows})
        recent = datetime.now(TZ).date() - timedelta(days=RECENT_DAYS)
        old_days = [d for d in days if d < recent]
        if old_days:
            self.refresh(user_id, client, old_days[0] - timedelta(days=1), old_days[-1] + timedelta(days=1))
            self.link_matches(user_id)
            rows = self.to_push(user_id, auto_since)
        sent, failed = [], 0
        for i, row in enumerate(rows):
            if i:
                time.sleep(UPLOAD_PAUSE)
            doing = f"odeslání vážení {row['measured_at']} ({row['weight_kg']} kg)"
            try:
                values = fit_values(row)
                answer = client.add_body_composition(**values)
                if self.debug:
                    log(f"Garmin [debug]: add_body_composition {values} -> "
                        + debug_json(getattr(answer, "text", answer), 2000))
                problem = upload_problem(answer)
                if problem:
                    raise GarminError(f"Garmin vážení nepřijal: {problem}")
            except Exception as exc:  # noqa: BLE001
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status == 409:  # Garmin has that file already
                    sent.append(row)
                    continue
                error = self.translate(exc, user_id, doing)
                if error.kind in ("auth", "rate"):
                    self.mark_sent(sent, user_id)
                    raise error from None
                if isinstance(exc, GarminError):  # translate logs only the library's failures
                    log(f"Garmin: {self.name(user_id)} – {doing} selhalo: {error}")
                failed += 1
                self.store.run("INSERT INTO garmin_outbox (weighin_id, user_id, error) VALUES (?, ?, ?) "
                               "ON CONFLICT (weighin_id) DO UPDATE SET error = excluded.error",
                               (row["id"], user_id, str(error)))
                continue
            sent.append(row)
        self.mark_sent(sent, user_id)
        if sent:
            time.sleep(2 * UPLOAD_PAUSE)  # Garmin files an upload a moment later
            dates = sorted({iso_to_dt(r["measured_at"]).astimezone(TZ).date() for r in sent})
            self.refresh(user_id, client, dates[0] - timedelta(days=1), dates[-1] + timedelta(days=1))
            self.link_matches(user_id)
        return len(sent), failed

    def mark_sent(self, rows: list[dict], user_id: str) -> None:
        if rows:
            stamp = now_iso()
            self.store.run_many([(
                "INSERT INTO garmin_outbox (weighin_id, user_id, sent_at) VALUES (?, ?, ?) "
                "ON CONFLICT (weighin_id) DO UPDATE SET sent_at = excluded.sent_at, requested = 0, error = NULL",
                (row["id"], user_id, stamp)) for row in rows])

    def delete_requested(self, user_id: str, client) -> int:
        deleted = 0
        for row in self.store.rows("SELECT * FROM garmin_weighins WHERE user_id = ? AND delete_requested", (user_id,)):
            try:
                client.delete_weigh_in(row["sample_pk"], row["calendar_date"])
            except Exception as exc:  # noqa: BLE001
                if "NotFound" not in type(exc).__name__:
                    error = self.translate(exc, user_id, f"smazání vážení {row['measured_at']} (Garmin {row['sample_pk']})")
                    if error.kind in ("auth", "rate"):
                        raise error from None
                    continue
            statements = [("DELETE FROM garmin_weighins WHERE id = ?", (row["id"],))]
            if row["weighin_id"]:  # done with: never send it again, never match it again
                statements.append(("INSERT INTO garmin_outbox (weighin_id, user_id, skip) VALUES (?, ?, 1) "
                                   "ON CONFLICT (weighin_id) DO UPDATE SET skip = 1, requested = 0",
                                   (row["weighin_id"], user_id)))
            self.store.run_many(statements)
            deleted += 1
        return deleted

    # --- what the member sees and decides -------------------------------------------------------

    def weighin_deleted(self, user_id: str, weighin_id: int) -> None:
        """A FitOrFat weigh-in was deleted: with delete_remote, delete its Garmin copy too."""
        conn = self.connection(user_id)
        if conn and conn["options"]["delete_remote"]:
            if self.store.run("UPDATE garmin_weighins SET delete_requested = 1 WHERE user_id = ? AND weighin_id = ?",
                              (user_id, weighin_id)):
                self.poke(user_id)

    def profile(self, user_id: str) -> dict:
        """Sex, birth date and height as the member has them in Garmin (nothing is saved here)."""
        conn = self.connection(user_id)
        if not conn or conn["status"] != "connected":
            raise GarminError("Garmin není připojený.")
        try:
            client = self.session(user_id)
            try:
                answer = client.get_user_profile()
            except Exception as exc:  # noqa: BLE001
                raise self.translate(exc, user_id, "načtení profilu") from None
        except GarminError as error:
            if error.kind == "auth":  # as in sync_logged: the saved login is gone
                self.clients.pop(user_id, None)
                error = GarminError("Garmin přestal uložené přihlášení přijímat (vypršelo, nebo se změnilo "
                                    "heslo). Přihlas se znovu.", "auth")
                self.set_error(user_id, error)
                self.app.bump()
            raise error
        if self.debug:
            log("Garmin [debug]: get_user_profile -> " + debug_json(answer, 3000))
        found = parse_profile(answer)
        if not found:
            log(f"Garmin: v profilu {self.name(user_id)} z Garminu nic nebylo. Tvar: {shape(answer)}")
        return found

    def compare(self, user_id: str) -> dict:
        """Both sides side by side, from the copy (as fresh as the last sync)."""
        conn = self.connection(user_id)
        if not conn or not conn["mirror_from"]:
            return {"ready": False}
        mirror_from = conn["mirror_from"]
        linked = self.store.rows(
            "SELECT g.*, w.hidden FROM garmin_weighins g JOIN weighins w ON w.id = g.weighin_id WHERE g.user_id = ?",
            (user_id,))
        only_local = self.store.rows(
            "SELECT w.id, w.measured_at, w.weight_kg, w.fat_percent, w.source, o.skip, o.requested, o.sent_at, o.error "
            "FROM weighins w LEFT JOIN garmin_outbox o ON o.weighin_id = w.id "
            "WHERE w.user_id = ? AND NOT w.hidden AND substr(w.measured_at, 1, 10) >= ? "
            "AND w.id NOT IN (SELECT weighin_id FROM garmin_weighins WHERE user_id = ? AND weighin_id IS NOT NULL) "
            "ORDER BY w.measured_at DESC", (user_id, mirror_from, user_id))
        only_garmin = self.store.rows(
            "SELECT id, measured_at, weight_kg, source_type, data, ignored FROM garmin_weighins "
            "WHERE user_id = ? AND weighin_id IS NULL ORDER BY measured_at DESC", (user_id,))
        for row in only_garmin:
            row["fat_percent"] = json.loads(row.pop("data")).get("fat_percent")
        deleted_here = [
            {k: row[k] for k in ("id", "measured_at", "weight_kg", "source_type", "ignored", "delete_requested")}
            for row in linked if row["hidden"]]
        deleted_here.sort(key=lambda r: r["measured_at"], reverse=True)
        return {
            "ready": True,
            "mirror_from": mirror_from,
            "both": sum(1 for row in linked if not row["hidden"]),
            "only_local": [r for r in only_local if not r["skip"]],
            "only_local_skipped": [r for r in only_local if r["skip"]],
            "only_garmin": [r for r in only_garmin if not r["ignored"]],
            "only_garmin_ignored": [r for r in only_garmin if r["ignored"]],
            "deleted_here": [r for r in deleted_here if not r["ignored"]],
            "deleted_here_kept": [r for r in deleted_here if r["ignored"]],
        }

    def act(self, user_id: str, action: str, ids: list[int]) -> dict:
        """The member's decision about some weigh-ins of the comparison.

        send / dont_send / send_again: FitOrFat weigh-ins (weighins ids).
        take / ignore / unignore / delete_remote / keep_remote: Garmin weigh-ins (garmin_weighins ids).
        Sending and deleting happen in the worker right after; taking over is immediate.
        """
        if not self.connection(user_id):
            raise GarminError("Garmin není připojený.")
        ids = [int(i) for i in ids][:5000]
        if not ids:
            return {"changed": 0}
        marks = ",".join("?" * len(ids))
        changed = 0
        if action in ("send", "dont_send", "send_again"):
            own = [r["id"] for r in self.store.rows(
                f"SELECT id FROM weighins WHERE user_id = ? AND id IN ({marks})", (user_id, *ids))]
            skip, requested = {"send": (0, 1), "dont_send": (1, 0), "send_again": (0, 0)}[action]
            self.store.run_many([(
                "INSERT INTO garmin_outbox (weighin_id, user_id, skip, requested) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (weighin_id) DO UPDATE SET skip = excluded.skip, requested = excluded.requested, error = NULL",
                (i, user_id, skip, requested)) for i in own])
            changed = len(own)
        elif action == "take":
            changed = self.take_over(user_id, ids)
        elif action in ("ignore", "unignore", "keep_remote"):
            value = 0 if action == "unignore" else 1
            changed = self.store.run(
                f"UPDATE garmin_weighins SET ignored = ?, delete_requested = 0 WHERE user_id = ? AND id IN ({marks})",
                (value, user_id, *ids))
        elif action == "delete_remote":
            changed = self.store.run(
                f"UPDATE garmin_weighins SET delete_requested = 1, ignored = 0 WHERE user_id = ? AND id IN ({marks})",
                (user_id, *ids))
        else:
            raise GarminError("Neznámá akce.")
        if action in ("send", "delete_remote"):
            self.poke(user_id)
        self.app.bump()
        return {"changed": changed}

    def status(self, user_id: str) -> dict:
        """The member's connection for the page (no secrets)."""
        conn = self.connection(user_id)
        pending = user_id in self.pending and time.monotonic() - self.pending[user_id][0] < MFA_TIMEOUT
        base = {"available": self.lib is not None, "mfa_pending": pending, "fake": self.fake}
        if not conn:
            return base | {"connected": False}
        waiting = self.store.rows(
            "SELECT COUNT(*) AS n FROM garmin_outbox WHERE user_id = ? AND requested AND NOT skip", (user_id,))[0]["n"]
        deleting = self.store.rows(
            "SELECT COUNT(*) AS n FROM garmin_weighins WHERE user_id = ? AND delete_requested", (user_id,))[0]["n"]
        retry = self.retry_at.get(user_id)
        return base | {
            "connected": True,
            "status": conn["status"],
            "account": conn["account"],
            "options": conn["options"],
            "connected_at": conn["connected_at"],
            "last_sync_at": conn["last_sync_at"],
            "last_full_at": conn["last_full_at"],
            "activities_from": conn["activities_from"],
            "last_error": conn["last_error"],
            "error_at": conn["error_at"],
            "retry_at": retry.isoformat() if retry else None,
            "syncing": user_id in self.syncing,
            "waiting": waiting,
            "deleting": deleting,
        }

    def summary(self, user_id: str) -> dict | None:
        """For the admin's list of members: what is connected, nothing more."""
        conn = self.connection(user_id)
        if not conn:
            return None
        return {"service": SERVICE, "status": conn["status"], "account": conn["account"],
                "last_sync_at": conn["last_sync_at"], "last_error": conn["last_error"]}

    # --- the library itself (admin) -------------------------------------------------------------

    def library_info(self) -> dict:
        info = {"installed": None if self.fake else installed_version(), "fake": self.fake,
                "updated": installed_version(self.pydeps) if self.pydeps.exists() else None,
                "latest": self.latest[1], "updating": self.updating}
        if self.lib is not None and not self.fake:
            info["installed"] = getattr(self.lib, "__version__", None) or installed_version()
        return info

    def check_latest_soon(self, done) -> None:
        """Look up the newest garminconnect on PyPI in the background, at most every six hours;
        done() runs when the answer is in."""
        checked, _ = self.latest
        if self.fake or self.checking or (checked and time.monotonic() - checked < 6 * 3600):
            return
        self.checking = True

        def run() -> None:
            import urllib.request
            latest = self.latest[1]
            try:
                with urllib.request.urlopen(PYPI_URL, timeout=10) as response:
                    latest = json.load(response)["info"]["version"]
            except (OSError, ValueError, KeyError) as exc:
                log(f"Knihovna Garmin: nejnovější verzi se nepodařilo zjistit: {exc}")
            self.latest = (time.monotonic(), latest)
            self.checking = False
            done()
        threading.Thread(target=run, daemon=True).start()

    def update_library(self) -> str:
        """pip install the newest garminconnect into /data/pydeps (used from the next start)."""
        if self.updating:
            raise GarminError("Aktualizace už běží.")
        self.updating = True
        try:
            target = self.pydeps.with_name("pydeps.new")
            shutil.rmtree(target, ignore_errors=True)
            done = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", "--quiet",
                 "--target", str(target), PACKAGE],
                capture_output=True, text=True, timeout=600)
            if done.returncode != 0:
                shutil.rmtree(target, ignore_errors=True)
                raise GarminError("Instalace se nepovedla: " + (done.stderr.strip().splitlines() or ["?"])[-1][:300])
            version = installed_version(target)
            shutil.rmtree(self.pydeps, ignore_errors=True)
            target.rename(self.pydeps)
            log(f"Knihovna Garmin: nainstalována {version}, platí po restartu doplňku.")
            return version or "?"
        finally:
            self.updating = False


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
SECRET_RE = re.compile(r"(?i)((?:access_|refresh_|di_)?token|ticket|password|authorization|bearer|cookie)"
                       r"([\"']?\s*[:=]?\s*[\"']?)[^\s\"'&,;}]{6,}")


def local_time(value: str | None) -> str:
    """A stored UTC time as the log writes times (local, to the second), or 'žádná'."""
    return iso_to_dt(value).astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S") if value else "žádná"


def redact(text: str) -> str:
    """A log line without e-mail addresses, tokens or passwords (logs get pasted into issues)."""
    return SECRET_RE.sub(r"\1\2***", EMAIL_RE.sub("<e-mail>", text))


# Keys of Garmin answers that say who and where someone is: hidden in debug dumps (names, account
# ids, profile pictures, GPS positions, activity names (Garmin names them after the place), the uploader's IP, birth date, device ids). userRoles is
# only long noise. Matched case-insensitively against the whole key.
PRIVATE_KEY_RE = re.compile(
    r"(?i)(.*(latitude|longitude|location|activityname|fullname|displayname|profileimage|ipaddress|birthdate|uuid).*"
    r"|owner.*|userprofileid|userid|userdailysummaryid|profileid|id|deviceid|userroles|lat|lon|lng|polyline)")


def scrub(value):
    """A copy of a Garmin answer with the private keys' values replaced by '<skryto>'."""
    if isinstance(value, dict):
        return {k: "<skryto>" if PRIVATE_KEY_RE.fullmatch(str(k)) and v is not None else scrub(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def debug_json(value, limit: int) -> str:
    """A Garmin answer for a debug line: private keys hidden, secrets redacted, at most limit chars."""
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return redact(str(value)[:limit])
    return redact(json.dumps(scrub(value), ensure_ascii=False, default=str)[:limit])


def describe_exception(exc: Exception) -> str:
    """Class, HTTP status and message of a library failure, for the log."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    body = ""
    if response is not None and status and status >= 400:
        try:
            body = " – odpověď: " + " ".join(str(response.text).split())[:300]
        except Exception:  # noqa: BLE001 - only for the log line
            body = ""
    cause = exc.__cause__ or exc.__context__
    caused = f" (příčina: {type(cause).__name__}: {str(cause)[:200]})" if cause and cause is not exc else ""
    return redact(f"{type(exc).__module__}.{type(exc).__name__}" + (f" HTTP {status}" if status else "")
                  + f": {str(exc)[:500]}{body}{caused}")


def has_weights(node) -> bool:
    """Whether an answer holds any weight value (to notice weigh-ins this code cannot find)."""
    if isinstance(node, dict):
        return any((k.lower() == "weight" and _number(v)) or has_weights(v) for k, v in node.items())
    if isinstance(node, list):
        return any(has_weights(v) for v in node)
    return False


def shape(node, depth: int = 0) -> str:
    """The structure of an answer without its values: keys, types, first item of lists."""
    if depth > 4:
        return "…"
    if isinstance(node, dict):
        return "{" + ", ".join(f"{k}: {shape(v, depth + 1)}" for k, v in list(node.items())[:40]) + "}"
    if isinstance(node, list):
        return f"[{len(node)}× {shape(node[0], depth + 1)}]" if node else "[]"
    return type(node).__name__


SYNC_WORDS = {"read": "načteno z Garminu", "removed": "v Garminu mezitím smazáno", "matched": "spárováno",
              "pulled": "převzato", "pushed": "odesláno", "deleted": "smazáno v Garminu", "failed": "neodesláno",
              "activities_added": "nových aktivit", "activities_removed": "aktivit smazaných v Garminu",
              "days_read": "dní s kaloriemi"}
SOURCE_TYPES = {"INDEX_SCALE": "váha Index", "MANUAL": "ručně", "FIT_FILE": "soubor", "TACX": "Tacx"}


def upload_problem(answer) -> str | None:
    """The reason in an upload answer when Garmin turned the file down, else None."""
    if hasattr(answer, "json"):
        try:
            answer = answer.json()
        except ValueError:
            return None
    if not isinstance(answer, dict):
        return None
    result = answer.get("detailedImportResult") or {}
    failures = result.get("failures") or []
    if failures and not result.get("successes"):
        messages = [m.get("content") for f in failures for m in (f.get("messages") or []) if isinstance(m, dict)]
        if any("duplicate" in str(m).lower() for m in messages):
            return None  # Garmin has it already: fine
        return "; ".join(str(m) for m in messages if m) or "neznámý důvod"
    return None
