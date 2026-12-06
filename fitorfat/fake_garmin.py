"""A stand-in for python-garminconnect in --dev mode: the same calls garmin.py makes, against
accounts kept in dev_data/fake_garmin.json. Not in the add-on image.

Any e-mail logs in. Password "mfa" asks for a code (123456), "spatne" is a wrong password,
"limit" is Garmin blocking logins. An account with "revoked": true in the file rejects its tokens
(as after a password change) until the next login with a password. A new account starts with a few weigh-ins from a Garmin
scale and the app, so the comparison has something to show.
"""

import json
import random
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATE = Path(__file__).parent / "dev_data" / "fake_garmin.json"
LOCK = threading.Lock()
MFA_CODE = "123456"
__version__ = "fake"


class GarminConnectAuthenticationError(Exception):
    pass


class GarminConnectTooManyRequestsError(Exception):
    pass


class GarminConnectConnectionError(Exception):
    response = None


class GarminConnectNotFoundError(GarminConnectConnectionError):
    pass


def _load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {"accounts": {}}


def _save(state: dict) -> None:
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1))


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _sample(pk: int, moment: datetime, weight_kg: float, source: str, fat: float | None = None) -> dict:
    local = moment.astimezone()
    return {
        "samplePk": pk,
        "date": _ms(local.replace(tzinfo=timezone.utc)),
        "calendarDate": local.date().isoformat(),
        "weight": round(weight_kg * 1000),
        "bmi": round(weight_kg / 1.8 ** 2, 1),
        "bodyFat": fat,
        "bodyWater": None,
        "boneMass": None,
        "muscleMass": None,
        "physiqueRating": None,
        "visceralFat": None,
        "metabolicAge": None,
        "sourceType": source,
        "timestampGMT": _ms(moment),
        "weightDelta": None,
    }


def _seed(email: str) -> dict:
    rng = random.Random(email)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    samples, pk = [], 1000
    for days in (400, 200, 75, 40, 12, 3):
        moment = (now - timedelta(days=days)).replace(hour=6, minute=rng.randint(0, 59), second=rng.randint(0, 59))
        pk += 1
        source = "INDEX_SCALE" if days % 2 else "MANUAL"
        samples.append(_sample(pk, moment, round(80 + rng.uniform(-3, 3), 1), source,
                               round(rng.uniform(17, 22), 1) if source == "INDEX_SCALE" else None))
    return {"weighins": samples, "next_pk": pk + 1, "name": email.split("@")[0].title()}


class _Client:
    def __init__(self, owner: "Garmin"):
        self.owner = owner

    def dump(self, path: str) -> None:
        Path(path).write_text(json.dumps({"fake_email": self.owner.email}))


class Garmin:
    def __init__(self, email: str | None = None, password: str | None = None, return_on_mfa: bool = False, **_):
        self.email = email
        self.password = password
        self.return_on_mfa = return_on_mfa
        self.full_name = None
        self.display_name = None
        self.client = _Client(self)

    def _ready(self, with_password: bool = True) -> None:
        with LOCK:
            state = _load()
            account = state["accounts"].setdefault(self.email, _seed(self.email))
            if with_password:
                account.pop("revoked", None)
            elif account.get("revoked"):
                raise GarminConnectAuthenticationError("Authentication failed (401 Unauthorized)")
            _save(state)
        self.full_name = account["name"] + " (testovací Garmin)"
        self.display_name = self.email

    def login(self, tokenstore: str | None = None):
        if tokenstore:
            try:
                self.email = json.loads(Path(tokenstore).read_text())["fake_email"]
            except (OSError, ValueError, KeyError):
                raise GarminConnectAuthenticationError("no tokens") from None
            self._ready(with_password=False)
            return None, None
        if self.password == "spatne":
            raise GarminConnectAuthenticationError("401 Unauthorized")
        if self.password == "limit":
            raise GarminConnectTooManyRequestsError("429")
        if self.password == "mfa":
            return "needs_mfa", {"email": self.email}
        self._ready()
        return None, None

    def resume_login(self, client_state, code: str):
        if code != MFA_CODE:
            raise GarminConnectAuthenticationError("MFA code rejected")
        self._ready()
        return None, None

    def _account(self, state: dict) -> dict:
        if self.email not in state["accounts"] or state["accounts"][self.email].get("revoked"):
            raise GarminConnectAuthenticationError("Authentication failed (401 Unauthorized)")
        return state["accounts"][self.email]

    def get_user_profile(self) -> dict:
        with LOCK:
            self._account(_load())
        return {"id": 1, "userData": {"gender": "FEMALE", "weight": 61500.0, "height": 167.0, "timeFormat": "time_twenty_four_hr",
                                      "birthDate": "1991-04-23", "measurementSystem": "metric", "lactateThresholdHeartRate": None}}

    def get_weigh_ins(self, startdate: str, enddate: str) -> dict:
        with LOCK:
            samples = self._account(_load())["weighins"]
        days: dict[str, list] = {}
        for s in samples:
            if startdate <= s["calendarDate"] <= enddate:
                days.setdefault(s["calendarDate"], []).append(s)
        return {"dailyWeightSummaries": [{"summaryDate": d, "numOfWeightEntries": len(v), "allWeightMetrics": v}
                                         for d, v in sorted(days.items(), reverse=True)],
                "totalAverage": {"from": startdate, "until": enddate}}

    def add_body_composition(self, timestamp: str, weight: float, percent_fat=None, **_):
        moment = datetime.fromisoformat(timestamp)
        with LOCK:
            state = _load()
            account = self._account(state)
            account["weighins"].append(_sample(account["next_pk"], moment, weight, "FIT_FILE", percent_fat))
            account["next_pk"] += 1
            _save(state)
        return {"detailedImportResult": {"successes": [{"internalId": 1}], "failures": []}}

    def delete_weigh_in(self, weight_pk: str, cdate: str):
        with LOCK:
            state = _load()
            account = self._account(state)
            before = len(account["weighins"])
            account["weighins"] = [s for s in account["weighins"] if str(s["samplePk"]) != str(weight_pk)]
            if len(account["weighins"]) == before:
                raise GarminConnectNotFoundError("404")
            _save(state)
        return None
