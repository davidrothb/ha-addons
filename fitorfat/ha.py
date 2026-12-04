"""Home Assistant plumbing shared by the add-on's modules: log, Supervisor REST, websocket."""

import json
import os
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SUPERVISOR = "http://supervisor"
WEBSOCKET_URL = "ws://supervisor/core/websocket"

try:  # the Supervisor passes Home Assistant's time zone in TZ; otherwise use the system's
    TZ = ZoneInfo(os.environ["TZ"])
except (KeyError, ValueError, ZoneInfoNotFoundError):
    TZ = datetime.now().astimezone().tzinfo

LOG_LOCK = threading.Lock()


def log(*parts) -> None:
    """One line in the add-on log, with local time (the Supervisor log has no timestamps)."""
    line = " ".join([datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), *map(str, parts)]) + "\n"
    with LOG_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def supervisor_call(method: str, path: str, body: dict | None = None):
    request = urllib.request.Request(
        f"{SUPERVISOR}{path}",
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def websocket_commands(*commands: dict) -> list:
    """Run Home Assistant websocket commands and return their results in order."""
    import websocket  # websocket-client; only installed in the add-on image

    try:
        ws = websocket.create_connection(WEBSOCKET_URL, timeout=15)
    except websocket.WebSocketException as exc:  # e.g. 502 while Home Assistant (re)starts
        raise RuntimeError(f"Home Assistant websocket: {exc}") from exc
    try:
        ws.recv()  # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": os.environ["SUPERVISOR_TOKEN"]}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            raise RuntimeError("websocket auth failed")
        results = []
        for number, command in enumerate(commands, start=1):
            ws.send(json.dumps({"id": number, **command}))
            while True:  # skip events and other replies
                reply = json.loads(ws.recv())
                if reply.get("id") == number and reply.get("type") == "result":
                    break
            if not reply.get("success"):
                raise RuntimeError(f"{command['type']}: {reply.get('error')}")
            results.append(reply["result"])
        return results
    except websocket.WebSocketException as exc:
        raise RuntimeError(f"Home Assistant websocket: {exc}") from exc
    finally:
        ws.close()



def keep_running(loop):
    """Run a background loop forever; an unexpected error is logged and the loop restarts."""
    def run() -> None:
        while True:
            try:
                loop()
            except Exception:  # noqa: BLE001 - a dead thread would silently stop the scale
                log(f"Neočekávaná chyba ve smyčce {loop.__name__}, za minutu znovu:\n{traceback.format_exc()}")
                time.sleep(60)
    return run
