# -*- coding: utf-8 -*-
"""AFTERDAY: привязка персонажа к аккаунту сайта по одноразовому коду."""
from __future__ import annotations
import json
import os
import re
import sys
import urllib.request
import urllib.error
from pathlib import Path
import tkinter as tk
from tkinter import simpledialog, messagebox

SITE = "https://thedayafter.na4u.ru"
API = SITE + "/api/game/link"
ROOT = Path(__file__).resolve().parent.parent
ID_AUTO = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "tdb_cliente" / "steamid.txt"
MANUAL = ROOT / "cliente" / "steamid.txt"
IDS_POR_CONTA = {
    "teste": "76561197960287930",
    "yan": "76561197960287931",
}

def read_id(path: Path) -> str:
    try:
        first = path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return ""
    return first if re.fullmatch(r"7656119\d{10}", first) else ""

def get_steam_id() -> str:
    env = os.environ.get("TDB_STEAMID", "").strip()
    if re.fullmatch(r"7656119\d{10}", env):
        return env
    sid = read_id(MANUAL)
    if sid:
        return sid
    sid = IDS_POR_CONTA.get(os.environ.get("USERNAME", "").lower(), "")
    if sid:
        return sid
    return read_id(ID_AUTO)

def main():
    root = tk.Tk()
    root.withdraw()
    steam_id = get_steam_id()
    if not steam_id:
        messagebox.showerror(
            "AFTERDAY — привязка аккаунта",
            "Не удалось найти SteamId персонажа.\n\n"
            "Сначала запусти игру через AFTERDAY Launcher хотя бы один раз, "
            "чтобы клиент создал файл идентификатора, затем повтори привязку."
        )
        return 2

    code = simpledialog.askstring(
        "AFTERDAY — привязка аккаунта",
        "Создай одноразовый код в профиле сайта и введи его здесь:\n"
        "https://thedayafter.na4u.ru/profile.php\n\n"
        "SteamId: " + steam_id,
        parent=root
    )
    if not code:
        return 0
    code = code.strip().upper()
    if not re.fullmatch(r"[A-F0-9]{12}", code):
        messagebox.showerror("AFTERDAY", "Код должен состоять из 12 символов A-F и 0-9.")
        return 2

    payload = json.dumps({
        "code": code,
        "steam_id": steam_id,
        "player_name": os.environ.get("TDB_NOME", os.environ.get("USERNAME", "Survivor"))[:32]
    }).encode("utf-8")
    req = urllib.request.Request(
        API, data=payload, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
        if result.get("ok"):
            messagebox.showinfo("AFTERDAY", "Персонаж успешно привязан!\n\nТеперь открой игровой профиль на сайте.")
            return 0
        messagebox.showerror("AFTERDAY", "Сайт вернул ошибку: " + str(result.get("error", "unknown")))
        return 1
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8"))
            reason = data.get("error", str(exc))
        except Exception:
            reason = str(exc)
        messagebox.showerror("AFTERDAY", "Не удалось привязать персонажа:\n" + str(reason))
        return 1
    except Exception as exc:
        messagebox.showerror("AFTERDAY", "Ошибка соединения с сайтом:\n" + str(exc))
        return 1
    finally:
        root.destroy()

if __name__ == "__main__":
    raise SystemExit(main())
