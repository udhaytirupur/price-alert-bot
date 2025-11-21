#!/usr/bin/env python3
"""
sheet_telegram_alerts.py

Reads Google Sheet (A = symbol, D = live price, E = alert price)
Sends Telegram alerts when live >= alert.
Supports: /id, /stop, /resume, /snooze, /status, /list.
"""

import os
import time
import json
import threading
from datetime import datetime, timedelta
import logging
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from telegram.ext import Updater, CommandHandler
from telegram import ParseMode

# ---------------- CONFIG (ENV VARIABLES) ----------------
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID", "").strip()
SHEET_NAME = os.environ.get("SHEET_NAME", "Sheet1").strip()
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "30"))
DEFAULT_CHAT_ID = os.environ.get("DEFAULT_CHAT_ID")
GOOGLE_SERVICE_ACCOUNT_ENV = os.environ.get("GOOGLE_SERVICE_ACCOUNT")
SERVICE_JSON_PATH = "service_account.json"
STATES_FILE = "states.json"
# --------------------------------------------------------

logging.basicConfig(level=logging.INFO,
                    format='[%(asctime)s] %(levelname)s - %(message)s')

states = {}
states_lock = threading.Lock()


# ---------------- SERVICE ACCOUNT HANDLING ----------------

def write_service_account_from_env():
    if GOOGLE_SERVICE_ACCOUNT_ENV:
        try:
            with open(SERVICE_JSON_PATH, "w", encoding="utf-8") as f:
                f.write(GOOGLE_SERVICE_ACCOUNT_ENV)
            logging.info("Service account written from env var.")
        except Exception as e:
            logging.error("Failed writing service account: %s", e)


def init_gspread():
    if GOOGLE_SERVICE_ACCOUNT_ENV and not os.path.exists(SERVICE_JSON_PATH):
        write_service_account_from_env()

    if not os.path.exists(SERVICE_JSON_PATH):
        raise FileNotFoundError(
            f"service_account.json not found. Upload it or set GOOGLE_SERVICE_ACCOUNT env var."
        )

    scope = ["https://spreadsheets.google.com/feeds",
             "https://www.googleapis.com/auth/drive"]

    creds = ServiceAccountCredentials.from_json_keyfile_name(SERVICE_JSON_PATH, scope)
    return gspread.authorize(creds)


# ---------------- STATES (STOP/SNOOZE) -------------------

def load_states():
    global states
    try:
        if os.path.exists(STATES_FILE):
            with open(STATES_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for k, v in raw.items():
                if v.get("snooze_until"):
                    try:
                        v["snooze_until"] = datetime.fromisoformat(v["snooze_until"])
                    except:
                        v["snooze_until"] = None
            states = raw
            logging.info("Loaded states.json")
        else:
            states = {}
    except:
        states = {}


def save_states():
    try:
        tmp = {}
        with states_lock:
            for k, v in states.items():
                tmp[k] = v.copy()
                if tmp[k].get("snooze_until"):
                    tmp[k]["snooze_until"] = tmp[k]["snooze_until"].isoformat()

        with open(STATES_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(tmp, f)

        os.replace(STATES_FILE + ".tmp", STATES_FILE)
    except Exception as e:
        logging.error("Failed saving states: %s", e)


# ---------------- GOOGLE SHEET READER --------------------

def fetch_rows(sheet):
    try:
        rows = sheet.get_all_values()
    except Exception as e:
        logging.error("Sheet read failed: %s", e)
        return []

    if len(rows) <= 1:
        return []

    result = []
    for r in rows[1:]:
        while len(r) < 5:
            r.append("")

        sym = r[0].strip()
        if not sym:
            continue

        live_raw = r[3]
        alert_raw = r[4]

        try:
            live = float(live_raw) if live_raw else None
        except:
            live = None

        try:
            alert = float(alert_raw) if alert_raw else None
        except:
            alert = None

        result.append({
            "symbol": sym.upper(),
            "live": live,
            "alert": alert
        })
    return result


# ---------------- ALERT MESSAGE BUILDER ------------------

def build_alert_message(row):
    sym = row['symbol']
    live = row['live']
    alert = row['alert']
    t = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    return (
        "📢 *PRICE ALERT*\n"
        f"*SYMBOL:* `{sym}`\n"
        f"*LIVE:* `{live}`\n"
        f"*ALERT:* `{alert}`\n"
        "TARGET REACHED ✔\n"
        f"TIME: {t}"
    )


# ---------------- MONITOR LOOP ---------------------------

def monitor_loop(updater):
    bot = updater.bot
    gc = None
    sheet = None

    while True:
        try:
            if gc is None:
                gc = init_gspread()
                sh = gc.open_by_key(GOOGLE_SHEET_ID)
                sheet = sh.worksheet(SHEET_NAME)
                logging.info("Connected to Google Sheet: %s / %s",
                             GOOGLE_SHEET_ID, SHEET_NAME)

            rows = fetch_rows(sheet)

            for row in rows:
                sym = row["symbol"]
                live = row["live"]
                alert = row["alert"]

                if live is None or alert is None:
                    continue

                with states_lock:
                    if sym not in states:
                        states[sym] = {"enabled": True, "snooze_until": None}
                    st = states[sym]

                snoozed = False
                if st["snooze_until"]:
                    if datetime.utcnow() < st["snooze_until"]:
                        snoozed = True
                    else:
                        st["snooze_until"] = None

                if st["enabled"] and not snoozed and live >= alert:

                    msg = build_alert_message(row)

                    if DEFAULT_CHAT_ID:
                        allowed = [int(DEFAULT_CHAT_ID)]
                    else:
                        allowed = list(updater.dispatcher.bot_data.get("allowed_chats", []))

                    if allowed:
                        for chat in allowed:
                            try:
                                bot.send_message(chat_id=chat, text=msg,
                                                 parse_mode=ParseMode.MARKDOWN)
                                logging.info("Alert sent: %s", sym)
                            except Exception as e:
                                logging.error("Send failed: %s", e)
                    else:
                        logging.warning("No chat registered. Use /id first.")

            save_states()

        except Exception as e:
            logging.exception("Monitor error: %s", e)
            gc = None
            sheet = None

        time.sleep(CHECK_INTERVAL)


# ---------------- TELEGRAM COMMANDS -----------------------

def cmd_id(update, context):
    chat_id = update.effective_chat.id

    with states_lock:
        s = context.dispatcher.bot_data.get("allowed_chats", set())
        s.add(chat_id)
        context.dispatcher.bot_data["allowed_chats"] = s

    update.message.reply_text(
        f"Your chat id: {chat_id}. Registered for alerts."
    )


def cmd_stop(update, context):
    if len(context.args) < 1:
        update.message.reply_text("Usage: /stop SYMBOL or /stop ALL")
        return

    sym = context.args[0].upper()

    with states_lock:
        if sym == "ALL":
            for k in states:
                states[k]["enabled"] = False
            update.message.reply_text("All alerts stopped.")
            save_states()
            return

        if sym not in states:
            states[sym] = {"enabled": False, "snooze_until": None}
        else:
            states[sym]["enabled"] = False

    save_states()
    update.message.reply_text(f"{sym} alerts stopped.")


def cmd_resume(update, context):
    if len(context.args) < 1:
        update.message.reply_text("Usage: /resume SYMBOL or /resume ALL")
        return

    sym = context.args[0].upper()

    with states_lock:
        if sym == "ALL":
            for k in states:
                states[k]["enabled"] = True
            update.message.reply_text("All alerts resumed.")
            save_states()
            return

        if sym not in states:
            states[sym] = {"enabled": True, "snooze_until": None}
        else:
            states[sym]["enabled"] = True

    save_states()
    update.message.reply_text(f"{sym} alerts resumed.")


def cmd_snooze(update, context):
    if len(context.args) < 2:
        update.message.reply_text("Usage: /snooze SYMBOL MINUTES")
        return

    sym = context.args[0].upper()
    try:
        mins = int(context.args[1])
    except:
        update.message.reply_text("Invalid minutes.")
        return

    until = datetime.utcnow() + timedelta(minutes=mins)

    with states_lock:
        if sym not in states:
            states[sym] = {"enabled": True, "snooze_until": until}
        else:
            states[sym]["snooze_until"] = until

    save_states()
    update.message.reply_text(f"{sym} snoozed for {mins} minutes.")


def cmd_status(update, context):
    if len(context.args) < 1:
        update.message.reply_text("Usage: /status SYMBOL")
        return

    sym = context.args[0].upper()

    with states_lock:
        st = states.get(sym)

    if not st:
        update.message.reply_text("Symbol not tracked yet.")
        return

    sno = st["snooze_until"]
    sno_text = sno.strftime("%Y-%m-%d %H:%M:%S UTC") if sno else "none"

    update.message.reply_text(
        f"{sym}\nEnabled: {st['enabled']}\nSnooze until: {sno_text}"
    )


def cmd_list(update, context):
    with states_lock:
        if not states:
            update.message.reply_text("No symbols tracked yet.")
            return
        lines = []
        for k, v in states.items():
            sno = v["snooze_until"]
            sno_str = sno.strftime("%Y-%m-%d %H:%M:%S UTC") if sno else "-"
            lines.append(f"{k}: enabled={v['enabled']} snooze={sno_str}")
        update.message.reply_text("\n".join(lines))


def cmd_help(update, context):
    update.message.reply_text(
        "/id\n"
        "/stop SYMBOL\n"
        "/resume SYMBOL\n"
        "/snooze SYMBOL MINUTES\n"
        "/status SYMBOL\n"
        "/list"
    )


# ---------------- MAIN ------------------------------------

def main():
    if not TELEGRAM_BOT_TOKEN:
        print("ERROR: Set TELEGRAM_BOT_TOKEN")
        return
    if not GOOGLE_SHEET_ID:
        print("ERROR: Set GOOGLE_SHEET_ID")
        return

    if GOOGLE_SERVICE_ACCOUNT_ENV and not os.path.exists(SERVICE_JSON_PATH):
        write_service_account_from_env()

    load_states()

    updater = Updater(token=TELEGRAM_BOT_TOKEN, use_context=True)
    dp = updater.dispatcher

    dp.add_handler(CommandHandler("id", cmd_id))
    dp.add_handler(CommandHandler("stop", cmd_stop, pass_args=True))
    dp.add_handler(CommandHandler("resume", cmd_resume, pass_args=True))
    dp.add_handler(CommandHandler("snooze", cmd_snooze, pass_args=True))
    dp.add_handler(CommandHandler("status", cmd_status, pass_args=True))
    dp.add_handler(CommandHandler("list", cmd_list))
    dp.add_handler(CommandHandler("help", cmd_help))

    updater.start_polling()
    logging.info("Telegram bot started. Waiting for /id")

    t = threading.Thread(target=monitor_loop, args=(updater,), daemon=True)
    t.start()

    updater.idle()


if __name__ == "__main__":
    main()
