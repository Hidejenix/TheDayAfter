
# -*- coding: utf-8 -*-

"""
============================================================
AFTERDAY STATS SYNC
============================================================

Firestore Emulator -> AFTERDAY Website

Возможности:
- Самостоятельный запуск.
- Работа в фоновом потоке.
- Автоматическая проверка Firestore.
- Отправка подтверждённых данных на сайт.
- Повторные попытки при ошибках.
- Отправка только изменившихся данных.

Скрипт НЕ изменяет Firestore.
Скрипт НЕ читает инвентарь и хранилище.
============================================================
"""

import os
import sys
import json
import re
import time
import threading
import urllib.request
import urllib.error

from datetime import datetime


# ============================================================
# SETTINGS
# ============================================================

PROJECT = "the-day-before-8f438"

DEFAULT_STEAM_ID = "76561197960287930"

FIRESTORE_URL = (
    "http://127.0.0.1:8081/v1/projects/"
    + PROJECT
    + "/databases/(default)/documents/players/"
)

DEFAULT_API_URL = (
    "https://thedayafter.na4u.ru/api/game/sync"
)

DEFAULT_INTERVAL = 60

MIN_INTERVAL = 30
MAX_INTERVAL = 600

REQUEST_TIMEOUT = 15


# ============================================================
# LOGGING
# ============================================================

def log(message):

    timestamp = datetime.now().strftime("%H:%M:%S")

    print(
        "[%s] [AFTERDAY SYNC] %s"
        % (timestamp, message),
        flush=True
    )


# ============================================================
# FIRESTORE DECODER
# ============================================================

def decode_firestore_value(value):

    if not isinstance(value, dict):
        return value

    if "stringValue" in value:
        return value["stringValue"]

    if "integerValue" in value:
        return int(value["integerValue"])

    if "doubleValue" in value:
        return float(value["doubleValue"])

    if "booleanValue" in value:
        return bool(value["booleanValue"])

    if "nullValue" in value:
        return None

    if "arrayValue" in value:

        values = value["arrayValue"].get(
            "values",
            []
        )

        return [
            decode_firestore_value(item)
            for item in values
        ]

    if "mapValue" in value:

        fields = value["mapValue"].get(
            "fields",
            {}
        )

        return {
            key: decode_firestore_value(item)
            for key, item in fields.items()
        }

    return None


# ============================================================
# READ FIRESTORE
# ============================================================

def read_firestore_document(steam_id):

    url = FIRESTORE_URL + steam_id

    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json"
        }
    )

    with urllib.request.urlopen(
        request,
        timeout=REQUEST_TIMEOUT
    ) as response:

        raw = json.loads(
            response.read().decode("utf-8")
        )

    fields = raw.get("fields", {})

    return {
        key: decode_firestore_value(value)
        for key, value in fields.items()
    }


# ============================================================
# LOAD CONFIG
# ============================================================

def load_config(config_path):

    with open(
        config_path,
        "r",
        encoding="utf-8-sig"
    ) as file:

        config = json.load(file)

    steam_id = str(
        config.get(
            "steam_id",
            DEFAULT_STEAM_ID
        )
    ).strip()

    api_url = str(
        config.get(
            "api_url",
            DEFAULT_API_URL
        )
    ).strip()

    api_key = str(
        config.get(
            "api_key",
            ""
        )
    ).strip()

    interval = int(
        config.get(
            "interval_seconds",
            DEFAULT_INTERVAL
        )
    )

    interval = max(
        MIN_INTERVAL,
        min(MAX_INTERVAL, interval)
    )

    if not (
        steam_id.isdigit()
        and len(steam_id) == 17
        and steam_id.startswith("7656119")
    ):

        raise ValueError(
            "Invalid Steam ID in configuration"
        )

    if not api_url.startswith(
        ("http://", "https://")
    ):

        raise ValueError(
            "Invalid API URL"
        )

    if not api_key or api_key.startswith("CHANGE_ME"):

        raise ValueError(
            "API key is missing or not configured"
        )

    return {
        "steam_id": steam_id,
        "api_url": api_url,
        "api_key": api_key,
        "interval": interval
    }


# ============================================================
# BUILD PLAYER DATA
# ============================================================

def _safe_number(value, field_name):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s has an invalid value" % field_name)
    if number < 0 or number > 2000000000:
        raise ValueError("%s is outside the allowed range" % field_name)
    return round(number, 2)


def _parse_player_stats(raw_stats):
    """
    PlayerStats format observed in Firestore:
    /Health100.0/Hunger100.0/Thirst100.0/Adrenalin0.0/
    """
    if not isinstance(raw_stats, str):
        return {}

    result = {}
    for key in ("Health", "Hunger", "Thirst", "Adrenalin"):
        match = re.search(
            r"(?:^|/)" + re.escape(key) + r"(-?\d+(?:\.\d+)?)",
            raw_stats
        )
        if match:
            result[key.lower()] = _safe_number(match.group(1), key)
    return result


def _parse_stats_array(raw_stats):
    """
    Stats entries observed as tokens such as SurvT0, KillP0, KillZ0.
    The numeric suffix is retained as-is; SurvT units are not assumed.
    """
    if not isinstance(raw_stats, list):
        return {}

    result = {}
    for item in raw_stats:
        token = str(item).strip()
        match = re.match(r"^(SurvT|KillP|KillZ)(-?\d+(?:\.\d+)?)$", token)
        if match:
            result[match.group(1)] = _safe_number(match.group(2), match.group(1))
    return result


def build_player_payload(document, steam_id):
    char = document.get("char") or {}
    if not isinstance(char, dict):
        raise ValueError("Firestore document has no valid char map")

    charlist = document.get("charlist") or []
    player_name = str(charlist[0])[:32] if isinstance(charlist, list) and charlist else ""
    if not player_name:
        player_name = str(char.get("PlayerName", ""))[:32]

    raw_rpoints = char.get("RPoints")
    if raw_rpoints is None:
        raise ValueError("RPoints is not present in Firestore")
    rpoints = int(_safe_number(raw_rpoints, "RPoints"))

    payload = {
        "steam_id": steam_id,
        "player_name": player_name,
        "rpoints": rpoints
    }

    # Survival needs / hunger / thirst / adrenaline are encoded in PlayerStats.
    player_stats = _parse_player_stats(char.get("PlayerStats", ""))
    for source_key, api_key in (
        ("health", "health"),
        ("hunger", "hunger"),
        ("thirst", "thirst"),
        ("adrenalin", "adrenalin")
    ):
        if source_key in player_stats:
            payload[api_key] = player_stats[source_key]

    # SurvT units are not confirmed, so store the raw value, not seconds.
    stats = _parse_stats_array(char.get("Stats"))
    if "SurvT" in stats:
        payload["survt_value"] = int(stats["SurvT"])
    if "KillP" in stats:
        payload["player_kills"] = int(stats["KillP"])
    if "KillZ" in stats:
        payload["zombie_kills"] = int(stats["KillZ"])

    # Money is stored in both Inventory and Stash.
    # Inventory format: Trade_Money:338!13
    # Stash format:     Trade_Money:338:220337402:...
    inventory = char.get("Inventory") or []
    stash = char.get("Stash") or []

    if not isinstance(inventory, list):
        raise ValueError("Inventory has an unexpected format")
    if not isinstance(stash, list):
        raise ValueError("Stash has an unexpected format")

    money_inventory = 0
    money_stash = 0

    for item in inventory:
        match = re.match(r"^Trade_Money:(\d+)(?:!|:)", str(item))
        if match:
            money_inventory += int(match.group(1))

    for item in stash:
        match = re.match(r"^Trade_Money:(\d+)(?:!|:)", str(item))
        if match:
            money_stash += int(match.group(1))

    money = money_inventory + money_stash

    if money > 2000000000:
        raise ValueError("Money is outside the allowed range")

    payload["money"] = money

    log(
        "Money breakdown | Inventory=%d | Stash=%d | Total=%d"
        % (money_inventory, money_stash, money)
    )

    # User-reported field; keep its meaning marked as provisional in the UI.
    successful = char.get("SuccessfulExit")
    if successful is not None:
        payload["successful_raids"] = int(_safe_number(successful, "SuccessfulExit"))

    return payload


# ============================================================
# SEND DATA TO WEBSITE
# ============================================================

def send_to_website(api_url, api_key, payload):

    body = json.dumps(
        payload,
        ensure_ascii=False
    ).encode("utf-8")

    request = urllib.request.Request(
        api_url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-Afterday-Key": api_key
        },
        method="POST"
    )

    with urllib.request.urlopen(
        request,
        timeout=REQUEST_TIMEOUT
    ) as response:

        status = response.status

        response_text = response.read().decode(
            "utf-8",
            errors="replace"
        )

    try:

        result = json.loads(response_text)

    except json.JSONDecodeError:

        raise RuntimeError(
            "Invalid JSON from website. HTTP %s: %s"
            % (status, response_text[:300])
        )

    if not isinstance(result, dict):

        raise RuntimeError(
            "Website returned unexpected response"
        )

    if status < 200 or status >= 300:

        raise RuntimeError(
            "Website HTTP error: %s" % status
        )

    if not result.get("ok"):

        raise RuntimeError(
            "Website rejected sync: %s"
            % result.get("error", "Unknown error")
        )

    return result


# ============================================================
# SINGLE SYNC CYCLE
# ============================================================

def sync_once(config_path, state):

    config = load_config(config_path)

    steam_id = config["steam_id"]

    # Read local Firestore.

    document = read_firestore_document(
        steam_id
    )

    # Build verified payload.

    payload = build_player_payload(
        document,
        steam_id
    )

    # Do not send unchanged data.

    if payload == state.get("last_payload"):

        log(
            "No changes | %s | RPoints=%d | Money=%d"
            % (
                payload["player_name"] or steam_id,
                payload["rpoints"],
                payload["money"]
            )
        )

        return config["interval"]

    log(
        "Player found: %s | RPoints=%d | Money=%d"
        % (
            payload["player_name"] or steam_id,
            payload["rpoints"],
            payload["money"]
        )
    )

    log("Sending data to AFTERDAY website...")

    result = send_to_website(
        config["api_url"],
        config["api_key"],
        payload
    )

    # Save state only after successful API response.

    state["last_payload"] = payload

    log(
        "SYNC SUCCESS | %s"
        % json.dumps(
            result,
            ensure_ascii=False
        )
    )

    return config["interval"]


# ============================================================
# WORKER
# ============================================================

def worker(config_path, stop_event=None):

    state = {
        "last_payload": None
    }

    log("Worker started")

    log(
        "Config: " + config_path
    )

    log(
        "Firestore: " + FIRESTORE_URL
    )

    # First check starts immediately.

    while stop_event is None or not stop_event.is_set():

        interval = DEFAULT_INTERVAL

        try:

            interval = sync_once(
                config_path,
                state
            )

        except urllib.error.HTTPError as error:

            try:

                response_text = error.read().decode(
                    "utf-8",
                    errors="replace"
                )

            except Exception:

                response_text = ""

            log(
                "HTTP ERROR %s | %s"
                % (
                    error.code,
                    response_text[:500]
                )
            )

        except urllib.error.URLError as error:

            log(
                "CONNECTION ERROR | %s"
                % str(error.reason)
            )

        except Exception as error:

            log(
                "WAITING/ERROR | %s"
                % str(error)[:500]
            )

        # Wait until next check.

        if stop_event is not None:

            stop_event.wait(interval)

        else:

            time.sleep(interval)

    log("Worker stopped")


# ============================================================
# BACKGROUND MODE
# ============================================================

def start_afterday_sync(project_root):

    config_path = os.path.join(
        project_root,
        "afterday_sync_config.json"
    )

    if not os.path.isfile(config_path):

        log(
            "Config not found: " + config_path
        )

        return None

    stop_event = threading.Event()

    thread = threading.Thread(
        target=worker,
        args=(
            config_path,
            stop_event
        ),
        name="AfterdayStatsSync",
        daemon=True
    )

    thread.start()

    log("Background synchronization started")

    return thread


# ============================================================
# STANDALONE MODE
# ============================================================

def main():

    project_root = os.path.dirname(
        os.path.abspath(__file__)
    )

    config_path = os.path.join(
        project_root,
        "afterday_sync_config.json"
    )

    log("Standalone mode started")

    log(
        "Project directory: " + project_root
    )

    if not os.path.isfile(config_path):

        log(
            "ERROR: Configuration not found: "
            + config_path
        )

        return 1

    log("Configuration found")

    try:

        worker(config_path)

    except KeyboardInterrupt:

        log("Synchronization stopped by user")

    return 0


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":

    sys.exit(main())
