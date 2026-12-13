"""Notifications when a run is done, failed, blocked or paused: the desktop (macOS Notification Center, a Windows
toast, notify-send on Linux), a Microsoft Teams incoming webhook and a Telegram bot, each if the user set it up.
A failed notification is logged and never stops the factory.
"""
from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request

import plat
import settings


TG_SERVICE, TG_ACCOUNT = "katana", "telegram"   # the bot token lives in the system secret store, never in the config
_TG_LOCK = threading.Lock()


def telegram_token() -> str | None:
    return plat.secret_get(TG_SERVICE, TG_ACCOUNT)


def telegram_configured(n: dict) -> bool:
    return bool(n.get("telegram_chat_id")) and bool(telegram_token())


def telegram_call(token: str, method: str, payload: dict) -> dict:
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", method="POST",
                                 data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            return json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as e:  # Telegram explains itself in the body; the URL (with the token) stays out
        try:
            detail = json.loads(e.read()).get("description", "")
        except (ValueError, OSError):
            detail = ""
        raise OSError(f"HTTP {e.code} {detail}".strip()) from None
    except urllib.error.URLError as e:
        raise OSError(str(e.reason)) from None


def telegram_text(title: str, subtitle: str, message: str) -> str:
    return f"{title}\n{subtitle}\n{message}"[:4000]


def telegram_progress(conf: dict, run: dict, text: str) -> list:
    """Keeps one message per run up to date: sends it the first time, then edits it in place as steps move.
    Remembers the message id on the run. Returns a list of problems."""
    n = conf.get("notify") or {}
    if not n.get("telegram_steps") or not telegram_configured(n):
        return []
    token, chat, text = telegram_token(), n["telegram_chat_id"], text[:4000]
    with _TG_LOCK:
        if run.get("tg_text") == text:
            return []
        try:
            if run.get("tg_message"):
                try:
                    telegram_call(token, "editMessageText", {"chat_id": chat, "message_id": run["tg_message"], "text": text})
                except OSError as e:
                    if "not modified" not in str(e):
                        raise
            else:
                res = telegram_call(token, "sendMessage", {"chat_id": chat, "text": text, "disable_notification": True})
                run["tg_message"] = (res.get("result") or {}).get("message_id")
            run["tg_text"] = text
        except OSError as e:
            return [f"Telegram failed: {e}"]
    return []


def teams_payload(title: str, subtitle: str, message: str) -> dict:
    """An Adaptive Card message, which both classic incoming webhooks and Workflows webhooks accept."""
    card = {"type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True},
                     {"type": "TextBlock", "text": subtitle, "isSubtle": True, "spacing": "None", "wrap": True},
                     {"type": "TextBlock", "text": message, "wrap": True}]}
    return {"type": "message", "text": f"{title}: {message}",
            "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


def post(url: str, payload: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as res:  # the caller checks the URL with settings.valid_webhook
        res.read()


def send(conf: dict, event: str, subtitle: str, message: str, force: bool = False) -> list:
    """Sends one notification on every enabled channel. Returns a list of problems, empty if all went well.
    `force` ignores the per-event toggles (for the dashboard's test button)."""
    n = conf.get("notify") or {}
    if not force and not (n.get("events") or {}).get(event):
        return []
    title, problems = f"{conf.get('project') or 'Katana'}: {event}", []
    if n.get("macos"):  # the key keeps its old name so saved settings still work; it means desktop notifications
        try:
            plat.desktop_notify(title, subtitle, message)
        except (OSError, subprocess.SubprocessError) as e:
            problems.append(f"{plat.notification_name()} failed: {e}")
    url = n.get("teams_webhook") or ""
    if url:
        if not settings.valid_webhook(url):
            problems.append("Teams webhook URL is not allowed; skipped.")
        else:
            try:
                post(url, teams_payload(title, subtitle, message))
            except (OSError, ValueError) as e:
                problems.append(f"Teams webhook failed: {e}")
    if telegram_configured(n):
        try:
            telegram_call(telegram_token(), "sendMessage",
                          {"chat_id": n["telegram_chat_id"], "text": telegram_text(title, subtitle, message)})
        except OSError as e:
            problems.append(f"Telegram failed: {e}")
    return problems
