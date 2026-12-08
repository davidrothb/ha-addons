"""Activities and daily calories, read-only from the services (Garmin now; Strava later).

Nothing is ever sent anywhere. Each source keeps its own rows in `activities` (one per activity on
that service) and `daily_activity` (the day's active calories and steps). The page shows one list:
merge() joins the same activity seen by several sources (a Garmin run that Garmin also uploads to
Strava) into one item with all its sources, taking each value from the best source.

Calories are active calories: what the activity (or the day) cost on top of the resting
metabolism (BMR), which the coming food balance counts separately.
"""

import json
import re
import time
from datetime import date, datetime, timedelta, timezone

from ha import TZ, log

SOURCE_ORDER = ("garmin", "strava", "hevy")   # whose value wins when sources disagree
HISTORY_DAYS = 365          # read this far back on connecting (and on "Porovnat znovu")
RECENT_DAYS = 14            # each sync reads this many days of activities again
DAILY_DAYS = 30             # daily calories and steps are read for this many recent days
DAY_PAUSE = 0.3             # seconds between per-day requests
MERGE_SECONDS = 300         # same activity from two sources: starts within this
MERGE_DURATION = 0.25       # ... and lasts within this share of the longer one

# Category of a service's activity type, by words in it (Garmin: running, trail_running,
# road_biking, indoor_cycling, lap_swimming, strength_training, hiit, hiking, ...).
CATEGORY_WORDS = (
    ("swim", ("swim",)),
    ("bike", ("cycl", "bik", "ride", "spinning")),
    ("run", ("run",)),
    ("walk", ("walk", "hik", "mountaineering")),
    ("strength", ("strength", "hiit", "weight", "fitness_equipment", "crossfit", "bootcamp", "indoor_cardio")),
)


def category(type_key: str | None) -> str:
    key = (type_key or "").lower()
    for name, words in CATEGORY_WORDS:
        if any(w in key for w in words):
            return name
    return "other"


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _utc_iso(text) -> str | None:
    """Garmin's "YYYY-MM-DD HH:MM:SS" in UTC as ISO 8601."""
    text = str(text or "")
    if not re.match(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", text):
        return None
    try:
        moment = datetime.fromisoformat(text.replace(" ", "T")[:19])
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc).isoformat()


def parse_garmin_activities(answer) -> list[dict]:
    """Garmin's activity list as activities rows (without user_id). Items without an id or a
    start time are left out (fetch counts them)."""
    out = []
    for item in answer if isinstance(answer, list) else []:
        if not isinstance(item, dict) or item.get("activityId") is None:
            continue
        started = _utc_iso(item.get("startTimeGMT"))
        local = str(item.get("startTimeLocal") or "")[:19].replace("T", " ") or None
        if not started:
            continue
        if not local:
            local = datetime.fromisoformat(started).astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")
        type_key = (item.get("activityType") or {}).get("typeKey") if isinstance(item.get("activityType"), dict) else None
        total = _number(item.get("calories"))
        bmr = _number(item.get("bmrCalories"))
        active = total - bmr if total is not None and bmr is not None else total
        out.append({
            "source": "garmin",
            "source_id": str(item["activityId"]),
            "started_at": started,
            "local_start": local,
            "local_date": local[:10],
            "type_key": type_key,
            "category": category(type_key),
            "name": str(item.get("activityName") or "").strip() or None,
            "duration_s": _number(item.get("duration")),
            "distance_m": _number(item.get("distance")) or None,
            "active_kcal": round(max(active, 0)) if active is not None else None,
            "total_kcal": round(total) if total is not None else None,
            "avg_hr": _number(item.get("averageHR")),
            "max_hr": _number(item.get("maxHR")),
            "elevation_m": _number(item.get("elevationGain")),
            "data": json.dumps(item, ensure_ascii=False, default=str),
        })
    return out


def parse_garmin_day(answer) -> dict:
    """The day's calories and steps from Garmin's daily summary (values may be missing)."""
    answer = answer if isinstance(answer, dict) else {}

    def whole(key):
        value = _number(answer.get(key))
        return round(value) if value is not None else None
    return {
        "active_kcal": whole("activeKilocalories"),
        "total_kcal": whole("totalKilocalories"),
        "bmr_kcal": whole("bmrKilocalories"),
        "steps": whole("totalSteps"),
        "step_goal": whole("dailyStepGoal"),
        "distance_m": whole("totalDistanceMeters"),
    }


FIELDS = ("name", "type_key", "category", "local_start", "local_date", "started_at", "duration_s", "distance_m",
          "active_kcal", "total_kcal", "avg_hr", "max_hr", "elevation_m")


def merge(rows: list[dict]) -> list[dict]:
    """The same activity from several sources as one item (newest first): each field from the first
    source in SOURCE_ORDER that has it; sources lists them all. Rows of one source never merge."""
    rank = {s: i for i, s in enumerate(SOURCE_ORDER)}
    groups: list[list[dict]] = []
    for row in sorted(rows, key=lambda r: r["started_at"]):
        t = datetime.fromisoformat(row["started_at"]).timestamp()
        home = None
        for group in groups[-10:]:  # sorted by time: a match is among the last few
            first = group[0]
            if any(r["source"] == row["source"] for r in group):
                continue
            if abs(datetime.fromisoformat(first["started_at"]).timestamp() - t) > MERGE_SECONDS:
                continue
            a, b = first.get("duration_s"), row.get("duration_s")
            if a and b and abs(a - b) > MERGE_DURATION * max(a, b):
                continue
            home = group
            break
        if home is None:
            groups.append([row])
        else:
            home.append(row)
    items = []
    for group in groups:
        group.sort(key=lambda r: rank.get(r["source"], 99))
        item = {"id": group[0]["id"], "sources": [r["source"] for r in group]}
        for field in FIELDS:
            item[field] = next((r[field] for r in group if r.get(field) is not None), None)
        items.append(item)
    items.sort(key=lambda i: i["started_at"], reverse=True)
    return items


# --- reading from Garmin -----------------------------------------------------------------------

def sync_garmin(g, user_id: str, client, conn: dict, full: bool) -> dict:
    """Read the member's Garmin activities and daily calories (g is the Garmin object: store,
    translate, debug). Returns counts {activities_added, activities_removed, days_read}."""
    store = g.store
    today = datetime.now(TZ).date()
    first = full or not conn.get("activities_from")
    start = today - timedelta(days=HISTORY_DAYS if first else RECENT_DAYS)
    end = today + timedelta(days=1)
    days = f"{start.isoformat()}..{end.isoformat()}"
    try:
        answer = client.get_activities_by_date(start.isoformat(), end.isoformat())
    except Exception as exc:  # noqa: BLE001
        raise g.translate(exc, user_id, f"načtení aktivit {days}") from None
    if g.debug:
        from garmin import debug_json
        log(f"Garmin [debug]: get_activities_by_date {days} -> {len(answer) if isinstance(answer, list) else '?'} "
            "položek; první: " + debug_json(answer[:1] if isinstance(answer, list) else answer, 3000))
    found = parse_garmin_activities(answer)
    if not isinstance(answer, list) or len(found) < len(answer):
        from garmin import GarminError, shape
        sample = answer[0] if isinstance(answer, list) and answer else answer
        if not isinstance(answer, list) or not found:
            log(f"Garmin: odpověď na aktivity {days} má nečekaný tvar, aktivity stojí. Tvar: {shape(sample)}")
            raise GarminError("Garmin poslal aktivity v nečekaném tvaru; podrobnosti jsou v logu doplňku.")
        log(f"Garmin: {len(answer) - len(found)} aktivit z {days} nejde přečíst (chybí id nebo čas), "
            f"třeba: {shape(sample)}")

    stored = {r["source_id"]: r for r in store.rows(
        "SELECT id, source_id FROM activities WHERE user_id = ? AND source = 'garmin' AND local_date BETWEEN ? AND ?",
        (user_id, start.isoformat(), end.isoformat()))}
    seen = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    columns = ("source", "source_id", "started_at", "local_start", "local_date", "type_key", "category", "name",
               "duration_s", "distance_m", "active_kcal", "total_kcal", "avg_hr", "max_hr", "elevation_m", "data")
    statements = [(
        f"INSERT INTO activities (user_id, {', '.join(columns)}, seen_at) VALUES (?, {', '.join('?' * len(columns))}, ?) "
        "ON CONFLICT (user_id, source, source_id) DO UPDATE SET "
        + ", ".join(f"{c} = excluded.{c}" for c in columns if c not in ("source", "source_id")) + ", seen_at = excluded.seen_at",
        (user_id, *[item[c] for c in columns], seen)) for item in found]
    found_ids = {item["source_id"] for item in found}
    gone = [row["id"] for sid, row in stored.items() if sid not in found_ids]
    statements += [("DELETE FROM activities WHERE id = ?", (i,)) for i in gone]
    if first:
        statements.append(("UPDATE connections SET activities_from = ? WHERE user_id = ? AND service = 'garmin'",
                           (start.isoformat(), user_id)))
    if statements:
        store.run_many(statements)
    added = [item for item in found if item["source_id"] not in stored]

    # Daily calories and steps: the last DAILY_DAYS days not read yet, today and yesterday (still
    # growing), and days that got a new activity (their total changed).
    recent = [today - timedelta(days=i) for i in range(DAILY_DAYS)]
    have = {r["date"] for r in store.rows(
        "SELECT date FROM daily_activity WHERE user_id = ? AND source = 'garmin' AND date >= ?",
        (user_id, recent[-1].isoformat()))}
    touched = {date.fromisoformat(item["local_date"]) for item in added}
    wanted = [d for d in recent if d.isoformat() not in have or d >= today - timedelta(days=1) or d in touched]
    read = 0
    for i, day in enumerate(wanted):
        if i:
            time.sleep(DAY_PAUSE)
        try:
            summary = client.get_user_summary(day.isoformat())
        except Exception as exc:  # noqa: BLE001
            error = g.translate(exc, user_id, f"načtení denního souhrnu {day.isoformat()}")
            if error.kind in ("auth", "rate"):
                raise error from None
            continue  # a day without data: Garmin answers with an error, the rest still counts
        if g.debug and i == 0:
            from garmin import debug_json
            log("Garmin [debug]: get_user_summary " + day.isoformat() + " -> " + debug_json(summary, 3000))
        values = parse_garmin_day(summary)
        store.run(
            "INSERT INTO daily_activity (user_id, source, date, active_kcal, total_kcal, bmr_kcal, steps, step_goal, "
            "distance_m, updated_at) VALUES (?, 'garmin', ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, source, date) "
            "DO UPDATE SET active_kcal = excluded.active_kcal, total_kcal = excluded.total_kcal, "
            "bmr_kcal = excluded.bmr_kcal, steps = excluded.steps, step_goal = excluded.step_goal, "
            "distance_m = excluded.distance_m, updated_at = excluded.updated_at",
            (user_id, day.isoformat(), values["active_kcal"], values["total_kcal"], values["bmr_kcal"],
             values["steps"], values["step_goal"], values["distance_m"], seen))
        read += 1
    return {"activities_added": len(added), "activities_removed": len(gone), "days_read": read}


def forget_garmin(store, user_id: str) -> None:
    """Drop the member's Garmin activities and days (disconnected, or reading them turned off)."""
    store.run_many([
        ("DELETE FROM activities WHERE user_id = ? AND source = 'garmin'", (user_id,)),
        ("DELETE FROM daily_activity WHERE user_id = ? AND source = 'garmin'", (user_id,)),
        ("UPDATE connections SET activities_from = NULL WHERE user_id = ? AND service = 'garmin'", (user_id,)),
    ])


def days_for(store, user_id: str, since: str = "") -> dict:
    """{date: the day's calories and steps} from the best source that has the day, since a date."""
    days = {}
    rank = {s: i for i, s in enumerate(SOURCE_ORDER)}
    rows = store.rows("SELECT * FROM daily_activity WHERE user_id = ? AND date >= ?", (user_id, since))
    for row in sorted(rows, key=lambda r: rank.get(r["source"], 99), reverse=True):  # the best source last, so it wins
        days[row["date"]] = {k: row[k] for k in ("active_kcal", "total_kcal", "bmr_kcal", "steps", "step_goal", "distance_m")}
        days[row["date"]]["source"] = row["source"]
    return days


def for_page(store, user_id: str) -> dict:
    """Everything the Aktivity tab shows: merged activities and the days' calories and steps."""
    rows = store.rows("SELECT * FROM activities WHERE user_id = ? ORDER BY started_at", (user_id,))
    return {"activities": merge(rows), "days": days_for(store, user_id), "today": datetime.now(TZ).date().isoformat()}
