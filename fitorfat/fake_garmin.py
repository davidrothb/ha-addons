"""A stand-in for python-garminconnect in --dev mode: the same calls garmin.py makes, against
accounts kept in dev_data/fake_garmin.json. Not in the add-on image.

Any e-mail logs in; a new account also has a year of activities and daily summaries. Password "mfa" asks for a code (123456), "spatne" is a wrong password,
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


FAKE_TYPES = (  # typeKey, name, minutes, km per hour (0: no distance), active kcal per minute
    ("running", "Běh", 35, 10.5, 11),
    ("road_biking", "Kolo", 75, 24, 8),
    ("walking", "Procházka", 50, 5, 4),
    ("strength_training", "Posilovna", 60, 0, 5),
    ("lap_swimming", "Plavání", 40, 2.4, 9),
    ("yoga", "Jóga", 30, 0, 3),
)


def _activity(aid: int, moment: datetime, kind: tuple, rng: random.Random) -> dict:
    type_key, name, minutes, speed, per_minute = kind
    minutes = round(minutes * rng.uniform(0.7, 1.3))
    active = round(minutes * per_minute * rng.uniform(0.85, 1.15))
    bmr = round(minutes * 1.2)
    local = moment.astimezone()
    return {
        "activityId": aid,
        "activityName": name,
        "startTimeLocal": local.strftime("%Y-%m-%d %H:%M:%S"),
        "startTimeGMT": moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "activityType": {"typeId": 1, "typeKey": type_key, "parentTypeId": 17},
        "distance": round(speed * minutes / 60 * 1000, 1) if speed else 0.0,
        "duration": minutes * 60.0 + rng.randint(0, 59),
        "elevationGain": round(rng.uniform(5, 300)) if type_key in ("running", "road_biking") else None,
        "averageHR": rng.randint(95, 160),
        "maxHR": rng.randint(160, 185),
        "calories": float(active + bmr),
        "bmrCalories": float(bmr),
        "steps": minutes * 150 if type_key in ("running", "walking") else None,
        "manufacturer": "GARMIN",
    }


def _seed_activities(email: str) -> tuple[list, int]:
    rng = random.Random(email + "activities")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    out, aid = [], 20000000000
    days = 400
    while days > 0:
        days -= rng.choice((1, 2, 2, 3))
        moment = (now - timedelta(days=days)).replace(hour=rng.choice((6, 7, 12, 17, 18)), minute=rng.randint(0, 59))
        if moment > now:
            continue
        aid += 1
        out.append(_activity(aid, moment, rng.choice(FAKE_TYPES), rng))
    return out, aid + 1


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

    def _activities(self, state: dict) -> dict:
        account = self._account(state)
        if "activities" not in account:
            account["activities"], account["next_activity"] = _seed_activities(self.email)
        return account

    def get_activities_by_date(self, startdate: str, enddate: str | None = None, activitytype=None, sortorder=None) -> list:
        with LOCK:
            state = _load()
            account = self._activities(state)
            _save(state)
        end = enddate or "9999-12-31"
        found = [a for a in account["activities"] if startdate <= a["startTimeLocal"][:10] <= end]
        return sorted(found, key=lambda a: a["startTimeLocal"], reverse=sortorder != "asc")

    def get_user_summary(self, cdate: str) -> dict:
        with LOCK:
            state = _load()
            account = self._activities(state)
            _save(state)
        if cdate > datetime.now().date().isoformat():
            raise GarminConnectConnectionError("No data received from server")
        rng = random.Random(self.email + cdate)
        steps = rng.randint(3000, 14000)
        from_activities = sum(a["calories"] - a["bmrCalories"] for a in account["activities"]
                              if a["startTimeLocal"][:10] == cdate)
        active = round(steps * 0.035 + from_activities)
        return {"calendarDate": cdate, "totalSteps": steps, "dailyStepGoal": 8000,
                "totalDistanceMeters": round(steps * 0.75), "activeKilocalories": float(active),
                "bmrKilocalories": 1750.0, "totalKilocalories": float(active + 1750),
                "wellnessActiveKilocalories": float(active)}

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
