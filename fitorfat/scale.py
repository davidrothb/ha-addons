"""Xiaomi S400 scale, through the ha-xiaomi-s400 integration (https://github.com/snelstim/ha-xiaomi-s400).

Three ways a weigh-in reaches FitOrFat, all ending as weighins rows keyed by (user, measured_at),
so the same weigh-in arriving twice is stored once:

1. The event xiaomi_s400_measurement, fired once per weigh-in (live, while the add-on runs).
2. The recorder history of the per-person sensors: weigh-ins while the add-on was down. The
   integration also reads weigh-ins stored on the scale after Home Assistant starts without
   firing events for them; only the sensors show those. History is kept ~10 days by default.
3. Long-term statistics (hourly mean/min/max, kept forever): older weigh-ins, on request.

Integration facts this relies on (v0.5.x): event fields address, profile_id, person (the scale
person's name, also the name of its device), person_entity, weight, impedance, impedance_low,
heart_rate, measured_at (ISO), stored, plus the body keys in EVENT_BODY. Per-person sensors live on
one device per scale person; their translation_key is the description key in SENSOR_KEYS.
"""

from datetime import datetime, timedelta, timezone

DOMAIN = "xiaomi_s400"
EVENT = f"{DOMAIN}_measurement"

# event field -> weighins column
EVENT_BODY = {
    "weight": "weight_kg",
    "impedance": "impedance",
    "impedance_low": "impedance_low",
    "heart_rate": "heart_rate",
    "bmi": "bmi",
    "fat_percent": "fat_percent",
    "fat_mass_kg": "fat_mass_kg",
    "muscle_mass_kg": "muscle_mass_kg",
    "water_percent": "water_percent",
    "protein_percent": "protein_percent",
    "bone_mass_kg": "bone_mass_kg",
    "visceral_fat": "visceral_fat",
    "bmr_kcal_day": "bmr_kcal",
    "metabolic_age_years": "metabolic_age",
    "body_score": "body_score",
    "body_type_name": "body_type",
}
# per-person sensor key (translation_key) -> weighins column
SENSOR_KEYS = {
    "weight": "weight_kg",
    "impedance": "impedance",
    "impedance_low": "impedance_low",
    "heart_rate": "heart_rate",
    "bmi": "bmi",
    "fat_percent": "fat_percent",
    "fat_mass": "fat_mass_kg",
    "muscle_mass": "muscle_mass_kg",
    "water_percent": "water_percent",
    "protein_percent": "protein_percent",
    "bone_mass": "bone_mass_kg",
    "visceral_fat": "visceral_fat",
    "bmr": "bmr_kcal",
    "metabolic_age": "metabolic_age",
    "body_score": "body_score",
    "body_type": "body_type",
}
LAST_MEASUREMENT = "last_measurement"
# A device is a scale person (not the scale itself) when it has one of these sensors.
PERSON_ONLY_KEYS = {"bmi", "fat_percent"}
# The sensors of one weigh-in are written together; a value counts if written this soon after.
SAME_WEIGHIN = timedelta(seconds=15)
# Statistics: the series imported from long-term statistics (weight first: it finds the weigh-ins).
STAT_COLUMNS = ("weight_kg", "fat_percent", "muscle_mass_kg", "water_percent")


def utc_iso(value) -> str | None:
    """Any ISO time (or epoch seconds/ms) as ISO 8601 UTC to the second, the form stored in the database."""
    try:
        if isinstance(value, (int, float)):
            moment = datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        else:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def as_number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # NaN


def event_row(data: dict) -> dict | None:
    """weighins columns from an event's data; None when it has no weight or time."""
    measured_at = utc_iso(data.get("measured_at"))
    weight = as_number(data.get("weight"))
    if not measured_at or not weight:
        return None
    row = {"measured_at": measured_at}
    for field, column in EVENT_BODY.items():
        value = data.get(field)
        row[column] = value if column == "body_type" else as_number(value)
    row["weight_kg"] = weight
    return {k: v for k, v in row.items() if v not in (None, "")}


def scale_persons(entities: list[dict], devices: list[dict]) -> list[dict]:
    """Scale persons from the entity and device registries: one device per person.

    Returns [{"device_id", "name", "entities": {sensor key: entity_id}}], sorted by name.
    """
    names = {d["id"]: (d.get("name_by_user") or d.get("name") or d["id"], d.get("name") or "") for d in devices}
    by_device: dict[str, dict] = {}
    for entity in entities:
        if entity.get("platform") != DOMAIN or not entity.get("device_id") or entity.get("disabled_by"):
            continue
        key = entity.get("translation_key") or str(entity.get("unique_id") or "").split("_", 2)[-1]
        by_device.setdefault(entity["device_id"], {})[key] = entity["entity_id"]
    persons = []
    for device_id, keys in by_device.items():
        if not PERSON_ONLY_KEYS & set(keys) or LAST_MEASUREMENT not in keys:
            continue
        shown, original = names.get(device_id, (device_id, ""))
        persons.append({"device_id": device_id, "name": shown, "original_name": original, "entities": keys})
    return sorted(persons, key=lambda p: p["name"].lower())


def _states(history: dict, entity_id: str) -> list[tuple[float, str]]:
    """(last_updated, state) of one entity from a compressed history answer, oldest first."""
    rows = []
    for item in history.get(entity_id) or []:
        when = item.get("lu", item.get("last_updated"))
        if isinstance(when, str):
            parsed = utc_iso(when)
            when = datetime.fromisoformat(parsed).timestamp() if parsed else None
        state = item.get("s", item.get("state"))
        if when is not None and state not in (None, "unknown", "unavailable"):
            rows.append((float(when), state))
    return sorted(rows)


def history_rows(history: dict, entities: dict[str, str]) -> list[dict]:
    """Weigh-ins rebuilt from the per-person sensors' history.

    Each new value of the last_measurement sensor is one weigh-in (its value is the measured
    time); the other sensors' values are those written at that moment (within SAME_WEIGHIN).
    A sensor not written then kept its value (same as before, or no body composition): the
    last value it had is used for the weight, others are left empty.
    """
    timeline = _states(history, entities.get(LAST_MEASUREMENT, ""))
    series = {column: _states(history, entities[key]) for key, column in SENSOR_KEYS.items() if key in entities}
    rows, seen = [], set()
    for written, value in timeline:
        measured_at = utc_iso(value)
        if not measured_at or measured_at in seen:
            continue  # restarts restore the same value
        seen.add(measured_at)
        row = {"measured_at": measured_at}
        for column, states in series.items():
            before = [(t, s) for t, s in states if t <= written + SAME_WEIGHIN.total_seconds()]
            if not before:
                continue
            t, state = before[-1]
            fresh = t >= written - SAME_WEIGHIN.total_seconds()
            if column == "weight_kg" or fresh:
                row[column] = state if column == "body_type" else as_number(state)
        if as_number(row.get("weight_kg")):
            rows.append({k: v for k, v in row.items() if v not in (None, "")})
    return rows


def statistics_rows(stats: dict, entities: dict[str, str]) -> list[dict]:
    """Weigh-ins found in hourly long-term statistics (mean/min/max per hour, forever).

    A sensor keeps its value between weigh-ins, so hours are flat; a weigh-in shows as a change.
    The weigh-in is put at the start of the hour where the value changed, with the value of the
    next flat hour (the hour of the change itself is a blend of old and new). Two weigh-ins in a
    row with the very same weight are one here.
    """
    def hours(entity_id: str) -> list[dict]:
        out = []
        for item in stats.get(entity_id) or []:
            start = utc_iso(item.get("start"))
            if start and as_number(item.get("mean")) is not None:
                out.append({"start": start, "mean": item["mean"], "min": item.get("min"), "max": item.get("max")})
        return sorted(out, key=lambda h: h["start"])

    weight = hours(entities.get("weight", ""))
    others = {c: {h["start"]: h for h in hours(entities[k])}
              for k, c in SENSOR_KEYS.items() if c in STAT_COLUMNS and c != "weight_kg" and k in entities}
    flat = lambda h: h["min"] is None or h["max"] is None or abs(h["max"] - h["min"]) < 0.05  # noqa: E731
    rows, previous, change_at = [], None, None
    for hour in weight:
        if not flat(hour):
            change_at = change_at or hour["start"]
            continue
        value = round(hour["mean"], 2)
        if previous is None or abs(value - previous) >= 0.05:
            row = {"measured_at": change_at or hour["start"], "weight_kg": value}
            for column, by_hour in others.items():
                other = by_hour.get(hour["start"])
                if other and flat(other):
                    row[column] = round(other["mean"], 2)
            rows.append(row)
            previous = value
        change_at = None
    return rows
