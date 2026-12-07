"""Weigh-in notifications on a member's phone, through Home Assistant's notify services.

Each member picks a notify service in their profile (usually notify.mobile_app_<phone> of the
Home Assistant companion app). A new weigh-in from the scale stored under that member sends one
notification: the weight, body fat and the change since the previous weigh-in. Weigh-ins read
from the history later (the add-on was down) and manual ones send nothing.
"""

import re
import threading
import time
import unicodedata
from datetime import datetime

from ha import TZ, log, websocket_commands

SERVICE_RE = re.compile(r"[a-z0-9_]{1,100}")
# notify services that are not a target one picks: the entity-based action and the HA bell.
SKIP = {"send_message", "persistent_notification"}
CACHE_SECONDS = 300
TAG = "fitorfat-weighin"  # a newer weigh-in notification replaces the older one on the phone

DEV_SERVICES = [
    {"service": "mobile_app_daviduv_telefon", "name": "Davidův telefon", "phone": True},
    {"service": "mobile_app_pixel_7", "name": "Pixel 7", "phone": True},
    {"service": "family", "name": "family", "phone": False},
]


def slug(text: str) -> str:
    """Home Assistant's slugify, close enough to find a phone's device by its service name."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", plain.lower()).strip("_")


def services_from(services: dict, devices: list) -> list[dict]:
    """The notify services one can pick, phones first, named after their device when it is found."""
    names = {}
    for device in devices:
        if device.get("name"):
            names.setdefault(slug(device["name"]), device.get("name_by_user") or device["name"])
    found = []
    for service in services.get("notify") or {}:
        if service in SKIP or not SERVICE_RE.fullmatch(service):
            continue
        phone = service.startswith("mobile_app_")
        suffix = service.removeprefix("mobile_app_")
        found.append({"service": service, "name": names.get(suffix) or suffix.replace("_", " "), "phone": phone})
    return sorted(found, key=lambda s: (not s["phone"], s["name"].lower()))


def number(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def weighin_text(row: dict, previous: dict | None) -> tuple[str, str]:
    """Title and message for a new weigh-in; previous is the member's weigh-in before it (or None)."""
    title = f"Zváženo: {number(row['weight_kg'])} kg"
    parts = []
    if row.get("fat_percent") is not None:
        parts.append(f"tuk {number(row['fat_percent'])} %")
    if previous and previous.get("weight_kg") is not None:
        moment = datetime.fromisoformat(previous["measured_at"]).astimezone(TZ)
        when = f"{moment.day}. {moment.month}."
        delta = round(row["weight_kg"] - previous["weight_kg"], 1)
        if delta == 0:
            parts.append(f"stejně jako {when}")
        else:
            parts.append(f"{'+' if delta > 0 else '−'}{number(abs(delta))} kg od {when}")
    message = " · ".join(parts) or "Uloženo ve FitOrFat."
    return title, message[0].upper() + message[1:]


class Notifier:
    def __init__(self, app):
        self.app = app
        self._services: tuple[float, list] = (0.0, [])
        self.panel_url = ""  # the add-on's page in Home Assistant; tapping the notification opens it

    def services(self) -> list[dict]:
        """The notify services one can pick, cached for a few minutes."""
        if self.app.dev:
            return DEV_SERVICES
        fetched_at, found = self._services
        if time.monotonic() - fetched_at < CACHE_SECONDS:
            return found
        services, devices = websocket_commands({"type": "get_services"}, {"type": "config/device_registry/list"})
        found = services_from(services, devices)
        self._services = (time.monotonic(), found)
        return found

    def send(self, service: str, title: str, message: str) -> None:
        """One notification; RuntimeError (e.g. the service is gone) or OSError when it was not sent."""
        if not SERVICE_RE.fullmatch(service):
            raise ValueError(f"neplatná služba {service!r}")
        data = {"tag": TAG, "group": "fitorfat"}
        if self.panel_url:
            data |= {"url": self.panel_url, "clickAction": self.panel_url}
        if self.app.dev:
            log(f"[dev] oznámení notify.{service}: {title} – {message}")
            return
        websocket_commands({"type": "call_service", "domain": "notify", "service": service,
                            "service_data": {"title": title, "message": message, "data": data}})

    def weighin(self, user_id: str, row: dict) -> None:
        """Tell the member about their new weigh-in, if they chose a phone (in the background)."""
        service = self.app.settings["profiles"].get(user_id, {}).get("notify")
        if service:
            threading.Thread(target=self._weighin, args=(user_id, service, row), daemon=True).start()

    def _weighin(self, user_id: str, service: str, row: dict) -> None:
        try:
            name = (self.app.user(user_id) or {}).get("name") or user_id
        except (OSError, RuntimeError, ValueError):
            name = user_id
        try:
            previous = self.app.store.rows(
                "SELECT measured_at, weight_kg FROM weighins WHERE user_id = ? AND NOT hidden AND measured_at < ? "
                "ORDER BY measured_at DESC LIMIT 1", (user_id, row["measured_at"]))
            title, message = weighin_text(row, previous[0] if previous else None)
            self.send(service, title, message)
            log(f"Oznámení o vážení: {name} → notify.{service}")
        except (OSError, RuntimeError, ValueError) as exc:
            log(f"Oznámení o vážení pro {name} (notify.{service}) se neposlalo: {exc}")
