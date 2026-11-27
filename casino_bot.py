#!/usr/bin/env python3
"""Standalone Telegram casino bot sharing the bank's SQLite accounts."""

import json
import os
import re
import secrets
import sqlite3
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone


def load_local_env():
    try:
        with open(".env", encoding="utf-8") as env_file:
            for line in env_file:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
    except FileNotFoundError:
        pass


load_local_env()

DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data"))
CONFIGURED_DB_PATH = os.environ.get("BANK_DB_PATH", "bank.sqlite3").strip() or "bank.sqlite3"
if os.path.isabs(CONFIGURED_DB_PATH):
    requested_db_path = os.path.normpath(CONFIGURED_DB_PATH)
    app_dir = os.path.abspath(os.getcwd())
    if os.path.commonpath((DATA_DIR, requested_db_path)) == DATA_DIR and requested_db_path != DATA_DIR:
        DB_PATH = requested_db_path
    elif os.path.commonpath((app_dir, requested_db_path)) == app_dir:
        DB_PATH = os.path.join(DATA_DIR, os.path.relpath(requested_db_path, app_dir))
    else:
        DB_PATH = requested_db_path
else:
    DB_PATH = os.path.join(DATA_DIR, CONFIGURED_DB_PATH)

MAX_AMOUNT = 2_147_483_647
MAX_SQLITE_INTEGER = 9_223_372_036_854_775_807


@contextmanager
def db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def parse_amount(value):
    if not re.fullmatch(r"[0-9]{1,10}", value):
        raise ValueError("Введи целое положительное число АР не длиннее 10 цифр.")
    amount = int(value)
    if amount <= 0 or amount > MAX_AMOUNT:
        raise ValueError(f"Сумма должна быть от 1 до {MAX_AMOUNT} АР.")
    return amount


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def user_player(tid):
    with db() as c:
        return c.execute("""SELECT p.* FROM telegram_users t
            JOIN players p ON p.id=t.player_id WHERE t.telegram_id=?""", (tid,)).fetchone()

TOKEN = os.environ.get("CASINO_TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("Set CASINO_TELEGRAM_BOT_TOKEN in the environment first.")

API = f"https://api.telegram.org/bot{TOKEN}/"
WIN_CHANCE_PERCENT = 47
MAX_BET = MAX_AMOUNT // 2


def api(method, payload=None):
    data = urllib.parse.urlencode(payload or {}).encode()
    req = urllib.request.Request(API + method, data=data)
    with urllib.request.urlopen(req, timeout=40) as response:
        result = json.loads(response.read().decode())
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))
    return result["result"]


def send(chat_id, text):
    api("sendMessage", {"chat_id": chat_id, "text": text})


def init_db():
    with db() as c:
        tables = {row["name"] for row in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not {"players", "telegram_users", "cards", "ledger", "withdrawal_requests"}.issubset(tables):
            raise SystemExit(
                "Bank tables not found. Set BANK_DB_PATH to the same persistent SQLite database used by bot.py."
            )
        c.execute("""CREATE TABLE IF NOT EXISTS casino_wallets (
            player_id INTEGER PRIMARY KEY REFERENCES players(id) ON DELETE CASCADE,
            balance INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS casino_wallet_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            amount INTEGER NOT NULL CHECK(amount > 0),
            balance_after INTEGER NOT NULL,
            telegram_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS casino_updates (
            update_id INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL
        )""")


def process_money_action(update_id, tid, action, raw_amount):
    """Apply deposit, withdrawal, or bet once, atomically with its audit record."""
    try:
        amount = parse_amount(raw_amount)
    except ValueError as exc:
        return str(exc)
    if action == "bet" and amount > MAX_BET:
        return f"Максимальная ставка — {MAX_BET} АР."
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM casino_updates WHERE update_id=?", (update_id,)).fetchone():
            return None
        player = c.execute("""SELECT p.id,p.minecraft_name FROM telegram_users t
            JOIN players p ON p.id=t.player_id WHERE t.telegram_id=?""", (tid,)).fetchone()
        if not player:
            return "Сначала привяжи аккаунт в банковском боте командой /start."
        stamp = now()
        wallet = c.execute("SELECT balance FROM casino_wallets WHERE player_id=?", (player["id"],)).fetchone()
        wallet_balance = int(wallet["balance"]) if wallet else 0
        won = action == "bet" and secrets.randbelow(100) < WIN_CHANCE_PERCENT
        payout = amount * 2 if won else 0

        if action in ("deposit", "bet"):
            if action == "deposit":
                source = c.execute("SELECT id,number FROM cards WHERE player_id=? AND active=1 ORDER BY id LIMIT 1",
                                   (player["id"],)).fetchone()
                if not source:
                    return "У тебя нет активной банковской карты. Выпусти её в банковском боте."
                card_balance = c.execute("""SELECT COALESCE(SUM(CASE WHEN to_card_id=? THEN amount ELSE 0 END),0)-
                    COALESCE(SUM(CASE WHEN from_card_id=? THEN amount ELSE 0 END),0) FROM ledger
                    WHERE kind IN ('deposit','withdraw','transfer','correction','casino_deposit','casino_withdraw')""",
                    (source["id"], source["id"])).fetchone()[0]
                held = c.execute("SELECT COALESCE(SUM(amount),0) FROM withdrawal_requests WHERE source_card_id=? AND status='pending'",
                                 (source["id"],)).fetchone()[0]
                available = int(card_balance) - int(held)
                if available < amount:
                    return f"Недостаточно средств на банковской карте. Доступно: {available} АР."
                c.execute("""INSERT INTO ledger(kind,from_player,from_card_id,amount,actor_telegram_id,note,created_at)
                    VALUES('casino_deposit',?,?,?,?,?,?)""",
                    (player["id"], source["id"], amount, tid, "Перевод на баланс казино", stamp))
                new_balance = wallet_balance + amount
                wallet_kind = "deposit"
            else:
                if wallet_balance < amount:
                    return f"Недостаточно средств на балансе казино. Доступно: {wallet_balance} АР."
                new_balance = wallet_balance - amount + payout
                wallet_kind = "win" if won else "bet"
        else:
            if wallet_balance < amount:
                return f"Недостаточно средств на балансе казино. Доступно: {wallet_balance} АР."
            target = c.execute("SELECT id,number FROM cards WHERE player_id=? AND active=1 ORDER BY id LIMIT 1",
                               (player["id"],)).fetchone()
            if not target:
                return "У тебя нет активной банковской карты для вывода."
            new_balance = wallet_balance - amount
            wallet_kind = "withdraw"
            c.execute("""INSERT INTO ledger(kind,to_player,to_card_id,amount,actor_telegram_id,note,created_at)
                VALUES('casino_withdraw',?,?,?,?,?,?)""",
                (player["id"], target["id"], amount, tid, "Вывод с баланса казино", stamp))

        if new_balance > MAX_SQLITE_INTEGER:
            c.rollback()
            return "Баланс казино достиг технического лимита."
        c.execute("""INSERT INTO casino_wallets(player_id,balance) VALUES(?,?)
            ON CONFLICT(player_id) DO UPDATE SET balance=excluded.balance""",
            (player["id"], new_balance))
        c.execute("""INSERT INTO casino_wallet_events(player_id,kind,amount,balance_after,telegram_id,created_at)
            VALUES(?,?,?,?,?,?)""", (player["id"], wallet_kind, payout or amount, new_balance, tid, stamp))
        c.execute("INSERT INTO casino_updates(update_id,created_at) VALUES(?,?)", (update_id, stamp))
    if action == "deposit":
        return f"✅ На баланс казино внесено {amount} АР. Теперь там {new_balance} АР."
    if action == "withdraw":
        return f"✅ Выведено {amount} АР на банковскую карту {target['number']}. На балансе казино осталось {new_balance} АР."
    result = f"🎉 Победа! Выплата x2: {payout} АР." if won else "😔 Не повезло: ставка сгорела."
    return f"{result}\nБаланс казино: {new_balance} АР.\nШанс победы — {WIN_CHANCE_PERCENT}%."


def wallet_balance(tid):
    player = user_player(tid)
    if not player:
        return None
    with db() as c:
        row = c.execute("SELECT balance FROM casino_wallets WHERE player_id=?", (player["id"],)).fetchone()
    return int(row["balance"]) if row else 0


def handle(update):
    message = update.get("message") or {}
    if message.get("chat", {}).get("type") != "private":
        return
    text = (message.get("text") or "").strip()
    tid = message.get("from", {}).get("id")
    chat_id = message["chat"]["id"]
    if not tid:
        return
    if text in ("/start", "/help"):
        player = user_player(tid)
        if not player:
            send(chat_id, "🎰 Казино Minecraft\nСначала привяжи аккаунт в банковском боте командой /start.")
        else:
            send(chat_id, f"🎰 Привет, {player['minecraft_name']}!\nОтдельный баланс казино: {wallet_balance(tid)} АР. Сначала пополни его командой /deposit СУММА, затем играй /bet СУММА. Вывод на банковскую карту: /withdraw СУММА.\nРежим: удвой ставку или потеряй её. Шанс победы — {WIN_CHANCE_PERCENT}%.")
        return
    if text == "/balance":
        current = wallet_balance(tid)
        send(chat_id, f"Баланс казино: {current} АР." if current is not None else "Сначала привяжи аккаунт в банковском боте командой /start.")
        return
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text.startswith("/") else ""
    if command in ("/bet", "/deposit", "/withdraw"):
        parts = text.split()
        action = command[1:]
        limit = MAX_BET if action == "bet" else MAX_AMOUNT
        if len(parts) != 2:
            send(chat_id, f"Формат: /{action} СУММА (1–{limit} АР).")
            return
        result = process_money_action(update["update_id"], tid, action, parts[1])
        if result:
            send(chat_id, result)
        return
    send(chat_id, f"Команды: /balance, /deposit СУММА, /bet СУММА, /withdraw СУММА. Максимальная ставка — {MAX_BET} АР.")


def main():
    init_db()
    offset = 0
    print(f"Minecraft casino bot is polling. Shared SQLite database: {os.path.abspath(DB_PATH)}")
    while True:
        try:
            updates = api("getUpdates", {"offset": offset, "timeout": 30,
                                         "allowed_updates": json.dumps(["message"])})
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    handle(update)
                except Exception as exc:
                    print(f"Update handler error: {exc}")
        except KeyboardInterrupt:
            break
        except Exception as exc:
            print(f"Polling error: {exc}")
            time.sleep(3)


if __name__ == "__main__":
    main()
