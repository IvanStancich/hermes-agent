"""Hermes-owned Telegram delivery and callback handling for Aurelia Gmail CRM approvals.

This module intentionally lives in Hermes, not Aurelia. It sends Aurelia's
approval_summaries through Hermes' Telegram bot and records button decisions by
calling Aurelia's existing SQLite-backed approval CLI. It does not poll Telegram,
schedule cron, create Gmail drafts/sends, write the vault, or mutate Twenty.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

try:
    from hermes_cli.env_loader import load_hermes_dotenv
    load_hermes_dotenv(hermes_home=get_hermes_home())
except Exception:
    # Gateway startup already loads env in normal operation. This best-effort
    # load makes the manual `python -m gateway.gmail_crm_approvals ...` path work.
    pass

KIND = "gmail_crm_approval"
CALLBACK_PREFIX = "gc:"
VALID_ACTIONS = {"approve", "reject", "edit", "details"}
DECISION_FLAGS = {"approve": "--approve", "reject": "--reject"}
CALLBACK_TTL = timedelta(days=int(os.getenv("AURELIA_GMAIL_CRM_CALLBACK_TTL_DAYS", "7")))
DEFAULT_AURELIA_REPO = Path("/Users/ivanstancich/Desktop/Aurelia")
DEFAULT_HERMES_PYTHON = Path("/Users/ivanstancich/.hermes/hermes-agent/venv/bin/python3")


@dataclass(frozen=True)
class ApprovalCallback:
    action: str
    packet_id: str
    packet_hash: str
    raw_callback_data: str


def callback_db_path() -> Path:
    return get_hermes_home() / "gmail_crm_approval_callbacks.sqlite3"


def aurelia_repo_path() -> Path:
    return Path(os.getenv("AURELIA_GMAIL_CRM_REPO", str(DEFAULT_AURELIA_REPO))).expanduser()


def aurelia_python_path() -> Path:
    return Path(os.getenv("AURELIA_GMAIL_CRM_PYTHON", str(DEFAULT_HERMES_PYTHON))).expanduser()


def connect(path: Path | None = None) -> sqlite3.Connection:
    db_path = path or callback_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_tokens (
            token TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            packet_id TEXT NOT NULL,
            packet_hash TEXT NOT NULL,
            raw_callback_data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            telegram_chat_id TEXT,
            telegram_message_id TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS delivered_cards (
            packet_id TEXT NOT NULL,
            packet_hash TEXT NOT NULL,
            telegram_chat_id TEXT,
            telegram_message_id TEXT,
            delivered_at TEXT NOT NULL,
            PRIMARY KEY (packet_id, packet_hash)
        )
        """
    )
    conn.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_callback_data(callback_data: str) -> ApprovalCallback | None:
    try:
        data = json.loads(callback_data)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("kind") != KIND:
        return None
    action = str(data.get("action") or "").strip().lower()
    packet_id = str(data.get("packet_id") or "").strip()
    packet_hash = str(data.get("packet_hash") or "").strip()
    if action not in VALID_ACTIONS or not packet_id or not packet_hash:
        return None
    return ApprovalCallback(
        action=action,
        packet_id=packet_id,
        packet_hash=packet_hash,
        raw_callback_data=json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
    )


def create_callback_token(conn: sqlite3.Connection, callback_data: str) -> str:
    parsed = parse_callback_data(callback_data)
    if parsed is None:
        raise ValueError("approval button callback_data is not a valid Gmail CRM approval payload")
    for _ in range(10):
        token = secrets.token_urlsafe(12)
        try:
            conn.execute(
                """
                INSERT INTO callback_tokens (
                    token, action, packet_id, packet_hash, raw_callback_data, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token, parsed.action, parsed.packet_id, parsed.packet_hash, parsed.raw_callback_data, now_iso()),
            )
            conn.commit()
            return f"{CALLBACK_PREFIX}{token}"
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("failed to allocate unique Gmail CRM callback token")


def resolve_callback(
    conn: sqlite3.Connection,
    callback_data: str,
    *,
    chat_id: str | None = None,
    message_id: str | None = None,
) -> ApprovalCallback | None:
    if callback_data.startswith(CALLBACK_PREFIX):
        token = callback_data[len(CALLBACK_PREFIX) :]
        row = conn.execute(
            """
            SELECT action, packet_id, packet_hash, raw_callback_data, created_at, telegram_chat_id, telegram_message_id
            FROM callback_tokens
            WHERE token = ? AND status = 'active'
            """,
            (token,),
        ).fetchone()
        if row is None:
            return None
        try:
            created_at = datetime.fromisoformat(str(row["created_at"]))
        except ValueError:
            return None
        if datetime.now(timezone.utc) - created_at > CALLBACK_TTL:
            return None
        stored_chat_id = str(row["telegram_chat_id"] or "")
        stored_message_id = str(row["telegram_message_id"] or "")
        if stored_chat_id and chat_id is not None and stored_chat_id != str(chat_id):
            return None
        if stored_message_id and message_id is not None and stored_message_id != str(message_id):
            return None
        return ApprovalCallback(
            action=str(row["action"]),
            packet_id=str(row["packet_id"]),
            packet_hash=str(row["packet_hash"]),
            raw_callback_data=str(row["raw_callback_data"]),
        )
    return parse_callback_data(callback_data)


def mark_callback_resolved(conn: sqlite3.Connection, callback_data: str, *, chat_id: str | None = None, message_id: str | None = None) -> None:
    if not callback_data.startswith(CALLBACK_PREFIX):
        return
    token = callback_data[len(CALLBACK_PREFIX) :]
    conn.execute(
        """
        UPDATE callback_tokens
        SET status = 'resolved', resolved_at = ?, telegram_chat_id = COALESCE(?, telegram_chat_id), telegram_message_id = COALESCE(?, telegram_message_id)
        WHERE token = ?
        """,
        (now_iso(), chat_id, message_id, token),
    )
    conn.commit()


def claim_card_tokens(conn: sqlite3.Connection, callback_data: str, packet_id: str, packet_hash: str) -> bool:
    """Atomically claim every button on a card before an external decision write."""
    if not callback_data.startswith(CALLBACK_PREFIX):
        return True
    token = callback_data[len(CALLBACK_PREFIX) :]
    cur = conn.execute(
        """
        UPDATE callback_tokens
        SET status = 'resolving', resolved_at = ?
        WHERE packet_id = ?
          AND packet_hash = ?
          AND status = 'active'
          AND EXISTS (
              SELECT 1 FROM callback_tokens clicked
              WHERE clicked.token = ? AND clicked.status = 'active'
          )
        """,
        (now_iso(), packet_id, packet_hash, token),
    )
    conn.commit()
    return cur.rowcount > 0


def release_card_tokens(conn: sqlite3.Connection, packet_id: str, packet_hash: str) -> None:
    conn.execute(
        "UPDATE callback_tokens SET status = 'active', resolved_at = NULL WHERE packet_id = ? AND packet_hash = ? AND status = 'resolving'",
        (packet_id, packet_hash),
    )
    conn.commit()


def mark_card_resolved(conn: sqlite3.Connection, packet_id: str, packet_hash: str, *, chat_id: str | None = None, message_id: str | None = None) -> None:
    """Resolve all active sibling buttons for a card after approve/reject."""
    conn.execute(
        """
        UPDATE callback_tokens
        SET status = 'resolved', resolved_at = ?, telegram_chat_id = COALESCE(?, telegram_chat_id), telegram_message_id = COALESCE(?, telegram_message_id)
        WHERE packet_id = ? AND packet_hash = ? AND status IN ('active', 'resolving')
        """,
        (now_iso(), chat_id, message_id, packet_id, packet_hash),
    )
    conn.commit()


def bind_card_tokens(conn: sqlite3.Connection, packet_id: str, packet_hash: str, chat_id: str, message_id: str) -> None:
    conn.execute(
        """
        UPDATE callback_tokens
        SET telegram_chat_id = ?, telegram_message_id = ?
        WHERE packet_id = ? AND packet_hash = ? AND status = 'active'
        """,
        (str(chat_id), str(message_id), packet_id, packet_hash),
    )
    conn.commit()


def delivered_card_exists(conn: sqlite3.Connection, packet_id: str, packet_hash: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM delivered_cards WHERE packet_id = ? AND packet_hash = ?",
        (packet_id, packet_hash),
    ).fetchone()
    return row is not None


def record_delivered_card(conn: sqlite3.Connection, packet_id: str, packet_hash: str, chat_id: str, message_id: str) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO delivered_cards (packet_id, packet_hash, telegram_chat_id, telegram_message_id, delivered_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (packet_id, packet_hash, chat_id, message_id, now_iso()),
    )
    conn.commit()


class AureliaCliError(RuntimeError):
    def __init__(self, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.data = data or {}


def _run_aurelia_cli(args: list[str], *, timeout: int = 180) -> dict[str, Any]:
    repo = aurelia_repo_path()
    python = aurelia_python_path()
    cmd = [str(python), "tools/gmail_crm_orchestrator.py", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(repo),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    try:
        data = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Aurelia CLI returned non-JSON output (exit {proc.returncode}): {stdout[:500]}") from exc
    if proc.returncode != 0:
        reason = data.get("reason") if isinstance(data, dict) else None
        raise AureliaCliError(
            f"Aurelia CLI failed: {' '.join(args)} exit={proc.returncode} reason={reason or stderr or stdout[:500]}",
            data if isinstance(data, dict) else {},
        )
    if not isinstance(data, dict):
        raise RuntimeError("Aurelia CLI returned JSON that is not an object")
    return data


def run_propose_tick() -> dict[str, Any]:
    try:
        return _run_aurelia_cli(["tick", "--mode", "propose"], timeout=300)
    except AureliaCliError as exc:
        # A propose tick can fail on read-side Gmail churn (for example, a message
        # disappearing between sync and fetch). If Aurelia still guarantees no
        # writes executed, do not block manual Telegram review of already-pending
        # local packets; drop any partial summaries and let the pending fallback
        # render stable cards from SQLite instead.
        if exc.data.get("writes_executed") is False:
            return {
                "ok": False,
                "writes_executed": False,
                "approval_summaries": [],
                "propose_error": exc.data,
            }
        raise


def pending_approval_summaries() -> list[dict[str, Any]]:
    """Render cards for already-pending packets when propose has no new cards."""
    repo = aurelia_repo_path()
    python = aurelia_python_path()
    code = r"""
import json
import sys
from pathlib import Path
repo = Path.cwd()
tools = repo / 'tools'
sys.path.insert(0, str(tools))
import gmail_crm_orchestrator as orch
conn = orch._default_conn()
pending = orch.approvals_pending(conn).get('pending') or []
packet_ids = [str(item.get('packet_id') or '') for item in pending if item.get('packet_id')]
print(json.dumps({'approval_summaries': orch.approval_summaries_for_packets(conn, packet_ids)}, sort_keys=True, separators=(',', ':'), ensure_ascii=True, default=str))
"""
    proc = subprocess.run(
        [str(python), "-c", code],
        cwd=str(repo),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"Aurelia pending summary fallback failed: {proc.stderr.strip() or stdout[:500]}")
    data = json.loads(stdout) if stdout else {}
    summaries = data.get("approval_summaries") if isinstance(data, dict) else None
    return summaries if isinstance(summaries, list) else []


def approval_details(packet_id: str) -> dict[str, Any]:
    return _run_aurelia_cli(["approvals", "details", "--packet-id", packet_id])


def fetch_gmail_thread_context(thread_id: str, *, message_limit: int = 1, excerpt_chars: int = 900) -> dict[str, Any]:
    """Read-only Gmail preview for approval context; default to latest email only."""
    if not thread_id:
        return {}
    repo = aurelia_repo_path()
    python = aurelia_python_path()
    code = r"""
import json
import re
import sys
from pathlib import Path
repo = Path.cwd()
tools = repo / 'tools'
sys.path.insert(0, str(tools))
from gmail_twenty_matcher import GmailReadOnlyClient
thread_id = sys.argv[1]
message_limit = int(sys.argv[2])
excerpt_chars = int(sys.argv[3])

def clean(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()

def redact_sensitive(value):
    text = clean(value)
    # Email bodies are untrusted content and may contain credentials. Keep context,
    # but never forward obvious passwords/tokens into Telegram approval details.
    patterns = [
        r'(?i)\b(pass(?:word)?|geslo|pwd)\s*[:=]\s*[^\s,;)]{3,}',
        r'(?i)\b(token|api[_ -]?key|secret)\s*[:=]\s*[^\s,;)]{6,}',
        r'(?i)\b(verifikacij(?:a|ska)?\s*koda|verification\s*code|code)\s*[:=]\s*[^\s,;)]{3,}',
    ]
    for pattern in patterns:
        text = re.sub(pattern, lambda m: f"{m.group(1)}: [redacted]", text)
    return text

def excerpt(message):
    text = redact_sensitive(message.get('body') or message.get('snippet') or '')
    if len(text) > excerpt_chars:
        return text[:excerpt_chars].rstrip() + '…'
    return text
thread = GmailReadOnlyClient().get_thread(thread_id)
messages = thread.get('messages') or []
selected = messages[-message_limit:] if len(messages) > message_limit else messages
print(json.dumps({
    'thread_id': thread.get('id') or thread_id,
    'message_count': len(messages),
    'messages': [
        {
            'from': clean(m.get('from')),
            'to': clean(m.get('to')),
            'subject': clean(m.get('subject')),
            'date': clean(m.get('date')),
            'snippet': clean(m.get('snippet')),
            'excerpt': excerpt(m),
        }
        for m in selected
    ],
}, sort_keys=True, separators=(',', ':'), ensure_ascii=True))
"""
    proc = subprocess.run(
        [str(python), "-c", code, thread_id, str(message_limit), str(excerpt_chars)],
        cwd=str(repo),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"Aurelia Gmail read-only thread preview failed: {proc.stderr.strip() or stdout[:500]}")
    data = json.loads(stdout) if stdout else {}
    return data if isinstance(data, dict) else {}


def record_decision(packet_id: str, packet_hash: str, action: str) -> dict[str, Any]:
    decision = {"approve": "approved", "reject": "rejected"}.get(action)
    if decision is None:
        raise ValueError(f"action {action!r} is not an approval decision")
    repo = aurelia_repo_path()
    python = aurelia_python_path()
    code = r"""
import json
import sys
from pathlib import Path
repo = Path.cwd()
tools = repo / 'tools'
sys.path.insert(0, str(tools))
import gmail_crm_paths
import gmail_crm_store
packet_id, packet_hash, decision = sys.argv[1], sys.argv[2], sys.argv[3]
conn = gmail_crm_store.connect(gmail_crm_paths.STATE_DB_PATH)
gmail_crm_store.init_db(conn)
row = gmail_crm_store.record_approval(
    conn,
    packet_id=packet_id,
    packet_hash=packet_hash,
    decision=decision,
    channel='telegram_button',
    actor='operator',
    decision_payload={'packet_id': packet_id, 'packet_hash': packet_hash, 'decision': decision, 'source': 'hermes_telegram_callback'},
)
print(json.dumps({'ok': True, 'mode': 'approval_decision', 'packet_id': packet_id, 'packet_hash': packet_hash, 'decision': row['decision'], 'writes_executed': False}, sort_keys=True, separators=(',', ':'), ensure_ascii=True, default=str))
"""
    proc = subprocess.run(
        [str(python), "-c", code, packet_id, packet_hash, decision],
        cwd=str(repo),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"Aurelia exact approval recording failed: {proc.stderr.strip() or stdout[:500]}")
    data = json.loads(stdout) if stdout else {}
    if not isinstance(data, dict) or data.get("writes_executed") is not False:
        raise RuntimeError("Aurelia exact approval recording returned an invalid result")
    return data


def verify_packet_hash(packet_id: str, expected_hash: str) -> dict[str, Any]:
    details = approval_details(packet_id)
    packet = details.get("packet") if isinstance(details.get("packet"), dict) else {}
    actual = str(packet.get("packet_hash") or "")
    if actual != expected_hash:
        raise RuntimeError(f"packet hash mismatch for {packet_id}: expected {expected_hash}, got {actual or '<missing>'}")
    return details


def _strip_email_noise(text: str) -> str:
    value = str(text or "")
    value = re.sub(r"<mailto:[^>]+>", "", value, flags=re.IGNORECASE)
    value = re.sub(r"https?://\S+", "", value)
    value = re.sub(r"\bOn .+ wrote:\s*.*", "", value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r"\n?>\s?.*", "", value, flags=re.DOTALL)
    value = re.sub(r"\b(Prijave|Logins?|Accounts?)\s*[:：].*", "", value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r"\b(Lep pozdrav|Best regards|Kind regards|Sent from my iPhone)\b.*", "", value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def _shorten(text: str, limit: int = 420) -> str:
    value = _strip_email_noise(text)
    if len(value) <= limit:
        return value
    cut = value[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}…"


def _latest_message(thread_context: dict[str, Any] | None) -> dict[str, Any]:
    if not thread_context:
        return {}
    messages = thread_context.get("messages") if isinstance(thread_context.get("messages"), list) else []
    for message in reversed(messages):
        if isinstance(message, dict):
            return message
    return {}


def _urgency_for_email(packet: dict[str, Any], latest: dict[str, Any]) -> str:
    text = " ".join(
        str(latest.get(key) or "") for key in ("subject", "snippet", "excerpt")
    ).lower()
    high_terms = ("urgent", "asap", "nujno", "takoj", "danes", "deadline", "rok", "blocked", "blokira")
    medium_terms = (
        "prosim", "please", "potreb", "potrd", "confirm", "dns", "code", "koda",
        "verification", "verifik", "login", "račun", "account", "sprememb", "poprav",
    )
    if any(term in text for term in high_terms):
        return "High — asks for quick action or mentions a deadline/blocker."
    if any(term in text for term in medium_terms):
        return "Medium — contains an actionable request, but no explicit emergency."
    risk = str(packet.get("risk_level") or "").lower()
    if risk == "high":
        return "Medium — needs your approval before any client-data action."
    return "Low — informational or routine."


def _suggested_action_label(packet: dict[str, Any], target: dict[str, Any]) -> str:
    action = str(packet.get("proposed_action_type") or "").replace("_", " ").strip()
    target_slug = str(target.get("slug") or target.get("suggested_slug") or "").strip()
    target_type = str(target.get("type") or "").replace("_", " ").strip()
    if action == "save thread to client data" and target_slug:
        return f"Save this email to {target_slug} client data."
    if action:
        suffix = f" for {target_slug or target_type}" if (target_slug or target_type) else ""
        return f"{action.capitalize()}{suffix}."
    return "Review this approval request."


def format_packet_details(
    details: dict[str, Any],
    packet_id: str,
    packet_hash: str,
    *,
    thread_context: dict[str, Any] | None = None,
) -> str:
    """Ivan-facing Telegram details: who, about, urgency, action."""
    packet = details.get("packet") if isinstance(details.get("packet"), dict) else {}
    preview = packet.get("payload_preview") if isinstance(packet.get("payload_preview"), dict) else {}
    sender = packet.get("sender") if isinstance(packet.get("sender"), dict) else {}
    target = packet.get("target_crm_object") if isinstance(packet.get("target_crm_object"), dict) else {}
    latest = _latest_message(thread_context)

    subject = str(preview.get("subject") or latest.get("subject") or packet.get("subject") or "").strip()
    sender_name = str(preview.get("sender_name") or sender.get("name") or latest.get("from") or "").strip()
    sender_email = str(preview.get("sender_email") or sender.get("email") or "").strip()
    raw_about = str(latest.get("excerpt") or latest.get("snippet") or "").strip()
    about = _shorten(raw_about, 420)
    urgency = _urgency_for_email(packet, latest)
    suggested_action = _suggested_action_label(packet, target)

    lines = []
    if sender_name and sender_email and sender_email not in sender_name:
        lines.append(f"From: {sender_name} <{sender_email}>")
    elif sender_name:
        lines.append(f"From: {sender_name}")
    elif sender_email:
        lines.append(f"From: {sender_email}")
    if subject:
        lines.append(f"Subject: {subject}")
    if about:
        lines.append(f"About: {about}")
    else:
        lines.append("About: No readable email preview available.")
    lines.append(f"Urgency: {urgency}")
    lines.append(f"Suggested action: {suggested_action}")
    return "\n".join(lines)


def compact_buttons(conn: sqlite3.Connection, buttons: list[dict[str, Any]]) -> tuple[list[list[Any]], ApprovalCallback]:
    from telegram import InlineKeyboardButton

    row: list[Any] = []
    first_callback: ApprovalCallback | None = None
    for button in buttons:
        text = str(button.get("text") or "").strip() or "Action"
        callback_data = str(button.get("callback_data") or "")
        parsed = parse_callback_data(callback_data)
        if parsed is None:
            raise ValueError("button callback_data is not a Gmail CRM approval payload")
        if first_callback is None:
            first_callback = parsed
        token = create_callback_token(conn, callback_data)
        row.append(InlineKeyboardButton(text, callback_data=token))
    if first_callback is None:
        raise ValueError("approval summary has no buttons")
    return [row], first_callback


def _target_chat_from_config(target: str | None = None) -> tuple[str, str | None]:
    from gateway.config import Platform, load_gateway_config
    from tools.send_message_tool import _parse_target_ref

    target = target or os.getenv("AURELIA_GMAIL_CRM_TELEGRAM_TARGET")
    if target:
        platform_name, _, ref = target.partition(":")
        if platform_name.strip().lower() != "telegram":
            raise ValueError("Gmail CRM approval delivery only supports Telegram targets")
        if ref:
            chat_id, thread_id, is_explicit = _parse_target_ref("telegram", ref)
            if not is_explicit:
                try:
                    from gateway.channel_directory import resolve_channel_name
                    resolved = resolve_channel_name("telegram", ref)
                except Exception:
                    resolved = None
                if resolved:
                    chat_id, thread_id, is_explicit = _parse_target_ref("telegram", resolved)
            if not is_explicit or not chat_id:
                raise ValueError(
                    "Telegram target must be explicit or resolvable, e.g. "
                    "telegram:<chat_id>:<thread_id> or telegram:STANCICH.AI HQ / topic 9"
                )
            return str(chat_id), str(thread_id) if thread_id is not None else None

    config = load_gateway_config()
    home = config.get_home_channel(Platform.TELEGRAM)
    if not home:
        raise RuntimeError("No Telegram home channel configured; pass --target telegram:<chat_id>")
    return str(home.chat_id), str(home.thread_id) if getattr(home, "thread_id", None) else None


async def send_approval_summaries(target: str | None = None, *, dry_run: bool = False) -> dict[str, Any]:
    from gateway.config import Platform, load_gateway_config
    from telegram import Bot, InlineKeyboardMarkup
    from telegram.constants import ParseMode

    tick = run_propose_tick()
    if tick.get("writes_executed") is not False:
        raise RuntimeError("Aurelia propose tick reported writes_executed; refusing Telegram delivery")
    summaries = tick.get("approval_summaries") or []
    summary_source = "propose_tick"
    if not summaries:
        summaries = pending_approval_summaries()
        summary_source = "pending_fallback_after_propose_error" if tick.get("propose_error") else "pending_fallback"
    if not isinstance(summaries, list):
        raise RuntimeError("Aurelia tick did not return approval_summaries as a list")

    config = load_gateway_config()
    pconfig = config.platforms.get(Platform.TELEGRAM)
    if not pconfig or not pconfig.enabled or not pconfig.token:
        raise RuntimeError("Telegram is not configured/enabled in Hermes gateway config")
    chat_id, thread_id = _target_chat_from_config(target)

    sent: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    bot = Bot(token=pconfig.token)
    conn = connect()
    try:
        for summary in summaries:
            if not isinstance(summary, dict):
                continue
            buttons = summary.get("buttons") or []
            if not buttons:
                skipped.append({"reason": "no_buttons"})
                continue
            parsed = parse_callback_data(str(buttons[0].get("callback_data") or ""))
            if parsed is None:
                raise ValueError("button callback_data is not a Gmail CRM approval payload")
            if delivered_card_exists(conn, parsed.packet_id, parsed.packet_hash):
                skipped.append({"packet_id": parsed.packet_id, "packet_hash": parsed.packet_hash, "reason": "already_delivered"})
                continue
            text = str(summary.get("text") or "").strip()
            if not text:
                skipped.append({"packet_id": parsed.packet_id, "packet_hash": parsed.packet_hash, "reason": "empty_text"})
                continue
            if dry_run:
                sent.append({"packet_id": parsed.packet_id, "packet_hash": parsed.packet_hash, "dry_run": True})
                continue
            keyboard_rows, parsed = compact_buttons(conn, buttons)
            kwargs: dict[str, Any] = {
                "chat_id": int(chat_id),
                "text": text,
                "reply_markup": InlineKeyboardMarkup(keyboard_rows),
                "parse_mode": None,
                "read_timeout": 60,
                "write_timeout": 60,
                "connect_timeout": 20,
            }
            if thread_id is not None:
                kwargs["message_thread_id"] = int(thread_id)
            message = await bot.send_message(**kwargs)
            bind_card_tokens(conn, parsed.packet_id, parsed.packet_hash, chat_id, str(message.message_id))
            record_delivered_card(conn, parsed.packet_id, parsed.packet_hash, chat_id, str(message.message_id))
            sent.append({"packet_id": parsed.packet_id, "packet_hash": parsed.packet_hash, "message_id": str(message.message_id)})
    finally:
        conn.close()

    return {
        "ok": True,
        "mode": "gmail_crm_telegram_send_pending",
        "cards_seen": len(summaries),
        "summary_source": summary_source,
        "sent": sent,
        "skipped": skipped,
        "writes_executed": False,
    }


async def handle_telegram_callback(query: Any, callback_data: str) -> dict[str, Any]:
    conn = connect()
    try:
        chat_id = str(getattr(getattr(query, "message", None), "chat_id", "") or "")
        message_id = str(getattr(getattr(query, "message", None), "message_id", "") or "")
        callback = resolve_callback(conn, callback_data, chat_id=chat_id, message_id=message_id)
        if callback is None:
            await query.answer(text="Approval callback expired or unknown.")
            return {"ok": False, "reason": "unknown_callback"}

        try:
            details = verify_packet_hash(callback.packet_id, callback.packet_hash)
        except Exception as exc:
            await query.answer(text="Packet hash check failed; no decision recorded.")
            return {"ok": False, "reason": "packet_hash_mismatch", "error": str(exc)}

        user_display = getattr(getattr(query, "from_user", None), "first_name", None) or "User"

        if callback.action in DECISION_FLAGS:
            if not claim_card_tokens(conn, callback_data, callback.packet_id, callback.packet_hash):
                await query.answer(text="This approval has already been resolved.")
                return {"ok": False, "reason": "already_resolved"}
            try:
                result = record_decision(callback.packet_id, callback.packet_hash, callback.action)
            except Exception:
                release_card_tokens(conn, callback.packet_id, callback.packet_hash)
                raise
            decision = str(result.get("decision") or callback.action)
            label = "✅ Approved" if decision == "approved" else "❌ Rejected"
            await query.answer(text=label)
            try:
                await query.edit_message_text(
                    text=f"{label} by {user_display}\n\nRecorded locally. No Gmail, Twenty, or vault action executed.",
                    reply_markup=None,
                )
            except Exception:
                pass
            mark_card_resolved(conn, callback.packet_id, callback.packet_hash, chat_id=chat_id, message_id=message_id)
            return {"ok": True, "action": callback.action, "packet_id": callback.packet_id, "result": result}

        if callback.action == "details":
            await query.answer(text="Details opened.")
            packet = details.get("packet") if isinstance(details.get("packet"), dict) else {}
            thread_context: dict[str, Any] = {}
            try:
                thread_context = fetch_gmail_thread_context(str(packet.get("gmail_thread_id") or ""), message_limit=1, excerpt_chars=900)
            except Exception:
                thread_context = {}
            detail_text = format_packet_details(details, callback.packet_id, callback.packet_hash, thread_context=thread_context)
            try:
                await query.message.reply_text(detail_text[:3900])
            except Exception:
                pass
            return {"ok": True, "action": "details", "packet_id": callback.packet_id}

        if callback.action == "edit":
            await query.answer(text="Edit requested; no approval recorded. Buttons remain active.")
            try:
                await query.message.reply_text(
                    f"✏️ Edit requested by {user_display}\n\nNo approval recorded. Buttons remain active until the packet is corrected, then use Approve/Reject."
                )
            except Exception:
                pass
            return {"ok": True, "action": "edit", "packet_id": callback.packet_id}

        await query.answer(text="Unsupported approval action.")
        return {"ok": False, "reason": "unsupported_action"}
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send Aurelia Gmail CRM approval cards via Hermes Telegram")
    sub = parser.add_subparsers(dest="command", required=True)
    send = sub.add_parser("send-pending", help="Run Aurelia propose tick and deliver approval_summaries to Telegram")
    send.add_argument("--target", help="telegram:<chat_id> or telegram:<chat_id>:<thread_id>; defaults to Telegram home channel")
    send.add_argument("--dry-run", action="store_true", help="Build callback tokens but do not send Telegram messages")
    args = parser.parse_args(argv)

    if args.command == "send-pending":
        result = asyncio.run(send_approval_summaries(args.target, dry_run=args.dry_run))
        print(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str))
        return 0 if result.get("ok") else 1
    raise ValueError(args.command)


if __name__ == "__main__":
    raise SystemExit(main())
