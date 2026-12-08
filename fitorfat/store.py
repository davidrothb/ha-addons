"""FitOrFat data: one SQLite file, plus export to and import from a ZIP of CSV files.

The database is the working store (queries by day/week/month, upserts without duplicates);
the ZIP is for backups and moving data between installations. Each table has a natural key
(UNIQUE) so an import merges: rows already there are kept, new ones are added.

The schema grows by appending to MIGRATIONS; PRAGMA user_version says how many have run.
"""

import csv
import io
import json
import re
import sqlite3
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path

# Each entry is one schema step, run once, in order. Never edit a step that has shipped: add one.
MIGRATIONS = [
    """
    CREATE TABLE weighins (
        id INTEGER PRIMARY KEY,
        user_id TEXT NOT NULL,            -- Home Assistant user id
        measured_at TEXT NOT NULL,        -- ISO 8601, UTC
        weight_kg REAL NOT NULL,
        bmi REAL,
        fat_percent REAL,
        fat_mass_kg REAL,
        muscle_mass_kg REAL,
        water_percent REAL,
        protein_percent REAL,
        bone_mass_kg REAL,
        visceral_fat REAL,
        bmr_kcal REAL,
        metabolic_age REAL,
        impedance REAL,
        heart_rate REAL,
        source TEXT NOT NULL,             -- s400 | manual | import
        note TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (user_id, measured_at)
    );
    CREATE INDEX weighins_user_time ON weighins (user_id, measured_at);
    """,
    # 0.2.0: everything the S400 sends; hidden = deleted by the user, kept so that the scale's
    # history does not bring it back; weigh-ins the scale could not give to a member.
    """
    ALTER TABLE weighins ADD COLUMN impedance_low REAL;
    ALTER TABLE weighins ADD COLUMN body_score REAL;
    ALTER TABLE weighins ADD COLUMN body_type TEXT;
    ALTER TABLE weighins ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE unassigned_weighins (
        id INTEGER PRIMARY KEY,
        measured_at TEXT NOT NULL,
        weight_kg REAL NOT NULL,
        person TEXT,                      -- the scale person's name, if the scale knew one
        person_entity TEXT,
        data TEXT NOT NULL,               -- weighins columns as JSON
        received_at TEXT NOT NULL,
        UNIQUE (measured_at, weight_kg)
    );
    """,
    # 0.3.0: connections to outside services (one row per member and service; tokens are files in
    # /data/secrets, never here) and the Garmin side of the weight sync. These tables are not in the
    # export: they describe this installation's links, and a new one rebuilds them by matching.
    """
    CREATE TABLE connections (
        user_id TEXT NOT NULL,
        service TEXT NOT NULL,            -- garmin (strava, hevy later)
        account TEXT,                     -- name of the account on the service, for the page
        status TEXT NOT NULL,             -- connected | needs_login
        options TEXT NOT NULL DEFAULT '{}',
        connected_at TEXT NOT NULL,
        last_sync_at TEXT,
        last_full_at TEXT,                -- last time the whole history was compared
        mirror_from TEXT,                 -- first day the Garmin copy below covers
        last_error TEXT,
        error_at TEXT,
        PRIMARY KEY (user_id, service)
    );
    -- What Garmin has: a copy refreshed on every sync, for comparing and so nothing goes twice.
    CREATE TABLE garmin_weighins (
        id INTEGER PRIMARY KEY,
        user_id TEXT NOT NULL,
        sample_pk TEXT NOT NULL,          -- Garmin's id of the weigh-in
        measured_at TEXT NOT NULL,        -- ISO 8601, UTC
        calendar_date TEXT NOT NULL,      -- the day Garmin files it under (needed to delete it)
        weight_kg REAL NOT NULL,
        source_type TEXT,                 -- Garmin's sourceType (INDEX_SCALE, MANUAL, ...)
        data TEXT NOT NULL,               -- weighins columns as JSON
        weighin_id INTEGER,               -- the FitOrFat weigh-in it is (matched, sent or taken over)
        ignored INTEGER NOT NULL DEFAULT 0,          -- the member said: leave it out of FitOrFat
        delete_requested INTEGER NOT NULL DEFAULT 0, -- delete it in Garmin on the next sync
        seen_at TEXT NOT NULL,
        UNIQUE (user_id, sample_pk)
    );
    CREATE INDEX garmin_weighins_user_time ON garmin_weighins (user_id, measured_at);
    -- FitOrFat weigh-ins and Garmin: never send (skip), send on the next sync (requested), sent.
    CREATE TABLE garmin_outbox (
        weighin_id INTEGER PRIMARY KEY,
        user_id TEXT NOT NULL,
        skip INTEGER NOT NULL DEFAULT 0,
        requested INTEGER NOT NULL DEFAULT 0,
        sent_at TEXT,
        error TEXT
    );
    """,
    # 4: activities and daily calories, read from the services (Garmin now, Strava later). Each
    # source keeps its own rows; the page merges the same activity from several sources. Not in
    # the export: they are copies, read again after connecting.
    """
    CREATE TABLE activities (
        id INTEGER PRIMARY KEY,
        user_id TEXT NOT NULL,
        source TEXT NOT NULL,             -- garmin (strava later)
        source_id TEXT NOT NULL,          -- the activity's id on the service
        started_at TEXT NOT NULL,         -- ISO 8601, UTC
        local_start TEXT,                 -- wall time where it took place, YYYY-MM-DD HH:MM:SS
        local_date TEXT NOT NULL,         -- the day it belongs to
        type_key TEXT,                    -- the service's type (running, strength_training, ...)
        category TEXT NOT NULL,           -- run | bike | walk | swim | strength | other
        name TEXT,
        duration_s REAL,
        distance_m REAL,
        active_kcal REAL,                 -- calories without the resting (BMR) part
        total_kcal REAL,
        avg_hr REAL,
        max_hr REAL,
        elevation_m REAL,
        data TEXT NOT NULL,               -- the service's record as JSON
        seen_at TEXT NOT NULL,
        UNIQUE (user_id, source, source_id)
    );
    CREATE INDEX activities_user_date ON activities (user_id, local_date);
    CREATE TABLE daily_activity (
        user_id TEXT NOT NULL,
        source TEXT NOT NULL,
        date TEXT NOT NULL,
        active_kcal REAL,                 -- the whole day's active calories (activities included)
        total_kcal REAL,
        bmr_kcal REAL,
        steps INTEGER,
        step_goal INTEGER,
        distance_m REAL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, source, date)
    );
    ALTER TABLE connections ADD COLUMN activities_from TEXT;
    """,
    # 5: food (see food.py). The library is the household's, shared by all members; favourites and
    # the log are each member's own. Nutrition is always for one portion; a log entry keeps its own
    # copy (a snapshot), so editing the library never changes what was eaten. Rows link by uid, which
    # stays the same in an export and import, unlike id.
    """
    CREATE TABLE foods (
        id INTEGER PRIMARY KEY,
        uid TEXT NOT NULL UNIQUE,
        user_id TEXT NOT NULL,            -- who added it
        name TEXT NOT NULL,               -- in Czech
        name_zh TEXT,                     -- as on the package or the menu
        brand TEXT,                       -- 7-Eleven, the stall, the restaurant...
        serving TEXT,                     -- one portion in words: "1 balení (220 g)"
        serving_g REAL,
        kcal REAL NOT NULL,
        protein_g REAL,
        fat_g REAL,
        carbs_g REAL,
        sugar_g REAL,
        fiber_g REAL,
        sodium_mg REAL,
        source TEXT NOT NULL,             -- label | estimate | manual
        photo TEXT,                       -- file in /data/photos
        note TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE food_favorites (
        user_id TEXT NOT NULL,
        food_uid TEXT NOT NULL,
        PRIMARY KEY (user_id, food_uid)
    );
    CREATE TABLE food_log (
        id INTEGER PRIMARY KEY,
        uid TEXT NOT NULL UNIQUE,
        user_id TEXT NOT NULL,
        eaten_at TEXT NOT NULL,           -- ISO 8601, UTC
        local_date TEXT NOT NULL,         -- the day it counts for
        meal TEXT NOT NULL,               -- breakfast | lunch | dinner | snack
        food_uid TEXT,                    -- the library item it came from, if any
        name TEXT NOT NULL,
        name_zh TEXT,
        brand TEXT,
        serving TEXT,
        serving_g REAL,
        amount REAL NOT NULL,             -- portions eaten
        kcal REAL NOT NULL,               -- this and the rest: one portion
        protein_g REAL,
        fat_g REAL,
        carbs_g REAL,
        sugar_g REAL,
        fiber_g REAL,
        sodium_mg REAL,
        kcal_low REAL,                    -- an estimate's range for one portion
        kcal_high REAL,
        source TEXT NOT NULL,             -- label | estimate | manual | library
        confidence TEXT,                  -- an estimate's: high | medium | low
        photo TEXT,
        note TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX food_log_user_date ON food_log (user_id, local_date);
    """,
]

# Columns a weigh-in may have (besides id, user_id and the bookkeeping ones).
WEIGHIN_VALUES = (
    "weight_kg", "bmi", "fat_percent", "fat_mass_kg", "muscle_mass_kg", "water_percent", "protein_percent",
    "bone_mass_kg", "visceral_fat", "bmr_kcal", "metabolic_age", "impedance", "impedance_low",
    "heart_rate", "body_score", "body_type",
)
SOURCES = ("s400", "s400_history", "ha_statistics", "manual", "import", "garmin")

# Tables in the export, with the columns that make a row unique (used when importing). Each has a
# user_id: a member's own export takes their rows (in foods, the items they added).
TABLES = {
    "weighins": ("user_id", "measured_at"),
    "foods": ("uid",),
    "food_favorites": ("user_id", "food_uid"),
    "food_log": ("uid",),
}
# Tables whose photo column names a file in the photos folder (exported along with the rows).
PHOTO_TABLES = ("foods", "food_log")
PHOTO_NAME = re.compile(r"[0-9a-f]{32}\.jpg")
EXPORT_FORMAT = 1


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class BackupError(ValueError):
    """The uploaded file is not a FitOrFat export (message is for the page, in Czech)."""


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        # One connection shared by the server threads, used only under self.lock.
        # Rollback journal (not WAL): the whole database is one file, so a Home Assistant
        # backup copying /data never sees a half-merged -wal file.
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def migrate(self) -> None:
        with self.lock:
            done = self.db.execute("PRAGMA user_version").fetchone()[0]
            for number, step in enumerate(MIGRATIONS[done:], start=done + 1):
                self.db.executescript(f"BEGIN; {step}; PRAGMA user_version = {number}; COMMIT;")

    def schema_version(self) -> int:
        with self.lock:
            return self.db.execute("PRAGMA user_version").fetchone()[0]

    # Plain SQL for feature modules (garmin.py) that keep their own tables.

    def rows(self, sql: str, args: tuple | list = ()) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def run(self, sql: str, args: tuple | list = ()) -> int:
        """Run one statement; returns the number of rows it changed."""
        with self.lock:
            return self.db.execute(sql, args).rowcount

    def run_many(self, statements: list[tuple[str, tuple | list]]) -> None:
        """Several statements as one transaction."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                for sql, args in statements:
                    self.db.execute(sql, args)
            except sqlite3.Error:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def columns(self, table: str) -> list[str]:
        return [row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")]

    def counts(self, user_id: str | None = None) -> dict[str, int]:
        """Rows per table, all users or one."""
        with self.lock:
            if user_id is None:
                counts = {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
                counts["unassigned_weighins"] = self.db.execute("SELECT COUNT(*) FROM unassigned_weighins").fetchone()[0]
                return counts
            return {t: self.db.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id = ?", (user_id,)).fetchone()[0]
                    for t in TABLES}

    def last_weighin(self, user_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM weighins WHERE user_id = ? AND NOT hidden ORDER BY measured_at DESC LIMIT 1", (user_id,)
            ).fetchone()
        return dict(row) if row else None

    # --- weigh-ins ---------------------------------------------------------------

    def add_weighin(self, user_id: str, values: dict, source: str, note: str | None = None) -> int | None:
        """Store a weigh-in unless this user already has one at that moment (also a hidden one).
        Returns the new row id, or None when it was already there."""
        row = {c: values[c] for c in WEIGHIN_VALUES if values.get(c) is not None}
        row |= {"user_id": user_id, "measured_at": values["measured_at"], "source": source,
                "note": note, "created_at": now_utc()}
        with self.lock:
            cursor = self.db.execute(
                f"INSERT OR IGNORE INTO weighins ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                list(row.values()),
            )
        return cursor.lastrowid if cursor.rowcount else None

    def weighins(self, user_id: str) -> list[dict]:
        """A user's visible weigh-ins, oldest first, without empty columns."""
        columns = ("id", "measured_at", *WEIGHIN_VALUES, "source", "note")
        with self.lock:
            rows = self.db.execute(
                f"SELECT {', '.join(columns)} FROM weighins WHERE user_id = ? AND NOT hidden ORDER BY measured_at",
                (user_id,),
            ).fetchall()
        return [{k: row[k] for k in columns if row[k] is not None} for row in rows]

    def hide_weighin(self, user_id: str, weighin_id: int) -> bool:
        with self.lock:
            cursor = self.db.execute(
                "UPDATE weighins SET hidden = 1 WHERE id = ? AND user_id = ? AND NOT hidden", (weighin_id, user_id)
            )
        return bool(cursor.rowcount)

    def weighin_bounds(self, user_id: str, sources: tuple[str, ...] | None = None) -> tuple[str | None, str | None]:
        """First and last measured_at of a user's weigh-ins (hidden too), optionally of some sources."""
        query = "SELECT MIN(measured_at), MAX(measured_at) FROM weighins WHERE user_id = ?"
        args: list = [user_id]
        if sources:
            query += f" AND source IN ({', '.join('?' * len(sources))})"
            args += sources
        with self.lock:
            first, last = self.db.execute(query, args).fetchone()
        return first, last

    # --- weigh-ins nobody was found for -----------------------------------------

    def add_unassigned(self, values: dict, person: str | None, person_entity: str | None) -> bool:
        with self.lock:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO unassigned_weighins "
                "(measured_at, weight_kg, person, person_entity, data, received_at) VALUES (?, ?, ?, ?, ?, ?)",
                (values["measured_at"], values["weight_kg"], person, person_entity,
                 json.dumps(values, ensure_ascii=False), now_utc()),
            )
        return bool(cursor.rowcount)

    def unassigned(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT id, measured_at, weight_kg, person, person_entity, data FROM unassigned_weighins "
                "ORDER BY measured_at DESC"
            ).fetchall()
        return [{**dict(row), "data": json.loads(row["data"])} for row in rows]

    def take_unassigned(self, unassigned_id: int) -> dict | None:
        """Remove an unassigned weigh-in and return its values (None if it is gone already)."""
        with self.lock:
            row = self.db.execute("SELECT data FROM unassigned_weighins WHERE id = ?", (unassigned_id,)).fetchone()
            if not row:
                return None
            self.db.execute("DELETE FROM unassigned_weighins WHERE id = ?", (unassigned_id,))
        return json.loads(row["data"])

    # --- export / import ------------------------------------------------------

    def table_csv(self, table: str, user_id: str | None = None) -> str:
        """One table as CSV (header row first), all users or one; the id column is left out."""
        with self.lock:
            columns = [c for c in self.columns(table) if c != "id"]
            query = f"SELECT {', '.join(columns)} FROM {table}"
            args: tuple = ()
            if user_id is not None:
                query, args = query + " WHERE user_id = ?", (user_id,)
            rows = self.db.execute(query + " ORDER BY rowid", args).fetchall()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(columns)
        writer.writerows(tuple(row) for row in rows)
        return out.getvalue()

    def photo_names(self, user_id: str | None = None) -> set[str]:
        """Photo files the rows name (all users or one)."""
        names: set[str] = set()
        with self.lock:
            for table in PHOTO_TABLES:
                query, args = f"SELECT DISTINCT photo FROM {table} WHERE photo IS NOT NULL", ()
                if user_id is not None:
                    query, args = query + " AND user_id = ?", (user_id,)
                names |= {row[0] for row in self.db.execute(query, args)}
        return {n for n in names if PHOTO_NAME.fullmatch(n)}

    def export_zip(self, settings: dict, app_version: str, user_id: str | None = None,
                   user_names: dict[str, str] | None = None, photos_dir: Path | None = None) -> bytes:
        """A ZIP with manifest.json, one CSV per table, the photos the rows name (photos/) and
        (whole export only) settings.json.

        user_names ({user_id: name}) goes into the manifest: another Home Assistant has other user
        ids, and the names are what lets the import map the backup's users to its own.
        """
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            manifest = {
                "app": "fitorfat",
                "format": EXPORT_FORMAT,
                "schema": self.schema_version(),
                "app_version": app_version,
                "exported_at": now_utc(),
                "user_id": user_id,
                "users": user_names or {},
                "tables": list(TABLES),
            }
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for table in TABLES:
                # utf-8-sig: Excel then opens Czech and Chinese text correctly
                archive.writestr(f"{table}.csv", self.table_csv(table, user_id).encode("utf-8-sig"))
            if photos_dir is not None:
                for name in sorted(self.photo_names(user_id)):
                    if (photos_dir / name).is_file():  # JPEGs: storing, not compressing again
                        archive.write(photos_dir / name, f"photos/{name}", compress_type=zipfile.ZIP_STORED)
            if user_id is None:
                archive.writestr("settings.json", json.dumps(settings, ensure_ascii=False, indent=2))
        return buffer.getvalue()

    @staticmethod
    def read_export(data: bytes) -> tuple[dict, zipfile.ZipFile]:
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
            manifest = json.loads(archive.read("manifest.json"))
        except (zipfile.BadZipFile, KeyError, ValueError) as exc:
            raise BackupError("Soubor není záloha FitOrFat (ZIP s manifest.json).") from exc
        if manifest.get("app") != "fitorfat":
            raise BackupError("Soubor není záloha FitOrFat.")
        if manifest.get("format", 0) > EXPORT_FORMAT:
            raise BackupError("Záloha je z novější verze doplňku; nejdřív doplněk aktualizuj.")
        return manifest, archive

    def import_zip(self, data: bytes, dry_run: bool = False, user_map: dict[str, str] | None = None,
                   photos_dir: Path | None = None) -> dict:
        """Merge an export: rows whose natural key exists are skipped. Returns counts per table
        and {"users": {backup user id: rows}}. Photos the backup has go to photos_dir unless a file
        of that name is there already (names are random, so the same name is the same photo).

        user_map ({backup user id: user id here}) moves each user's rows to another id; rows of a
        user the map leaves out (or maps to "") are not imported. Without a map ids stay as they are.
        Columns the export has but this schema does not are ignored; missing ones stay empty.
        Everything is one transaction: a bad row leaves the database as it was.
        """
        manifest, archive = self.read_export(data)
        result: dict = {}
        users: dict[str, int] = {}
        with self.lock:
            self.db.execute("BEGIN")
            try:
                for table, key in TABLES.items():
                    name = f"{table}.csv"
                    if name not in archive.namelist():
                        continue
                    text = archive.read(name).decode("utf-8-sig")
                    rows = list(csv.DictReader(io.StringIO(text)))
                    known = set(self.columns(table)) - {"id"}
                    added = skipped = excluded = 0
                    for row in rows:
                        values = {c: (v if v != "" else None) for c, v in row.items() if c in known}
                        if any(not values.get(k) for k in key):
                            raise BackupError(f"{name}: řádek bez {', '.join(key)}.")
                        if "user_id" in values:
                            source = values["user_id"]
                            users[source] = users.get(source, 0) + 1
                            if user_map is not None:
                                if not user_map.get(source):
                                    excluded += 1
                                    continue
                                values["user_id"] = user_map[source]
                        if table == "weighins":
                            values.setdefault("source", "import")
                            values.setdefault("created_at", now_utc())
                        cols = list(values)
                        cursor = self.db.execute(
                            f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) "
                            f"VALUES ({', '.join('?' * len(cols))})",
                            [values[c] for c in cols],
                        )
                        if cursor.rowcount:
                            added += 1
                        else:
                            skipped += 1
                    result[table] = {"added": added, "skipped": skipped, "excluded": excluded}
            except (sqlite3.Error, BackupError) as exc:
                self.db.execute("ROLLBACK")
                if isinstance(exc, BackupError):
                    raise
                raise BackupError(f"Import se nepovedl: {exc}") from exc
            self.db.execute("ROLLBACK" if dry_run else "COMMIT")
        if photos_dir is not None and not dry_run:
            photos_dir.mkdir(parents=True, exist_ok=True)
            added_photos = 0
            wanted = self.photo_names()  # only photos of rows that are here now (not of left-out users)
            for name in archive.namelist():
                base = name.removeprefix("photos/")
                if name.startswith("photos/") and base in wanted and not (photos_dir / base).exists():
                    (photos_dir / base).write_bytes(archive.read(name))
                    added_photos += 1
            result["photos"] = {"added": added_photos, "skipped": 0, "excluded": 0}
        settings = None
        if "settings.json" in archive.namelist():
            try:
                settings = json.loads(archive.read("settings.json"))
            except ValueError:
                settings = None
        return {"manifest": manifest, "tables": result, "settings": settings, "users": users}
