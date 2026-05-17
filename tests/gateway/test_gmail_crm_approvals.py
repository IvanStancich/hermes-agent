from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import gmail_crm_approvals as approvals


def callback_payload(action="approve", packet_id="ap-t1-draft_reply-b55f55f0", packet_hash=None):
    return json.dumps(
        {
            "kind": "gmail_crm_approval",
            "action": action,
            "packet_id": packet_id,
            "packet_hash": packet_hash or "a" * 64,
            "created_at": "2026-05-08T00:00:00+00:00",
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def test_callback_tokens_preserve_action_packet_id_and_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()
    payload = callback_payload(action="reject")

    compact = approvals.create_callback_token(conn, payload)

    assert compact.startswith("gc:")
    assert len(compact.encode("utf-8")) <= 64
    resolved = approvals.resolve_callback(conn, compact)
    assert resolved is not None
    assert resolved.action == "reject"
    assert resolved.packet_id == "ap-t1-draft_reply-b55f55f0"
    assert resolved.packet_hash == "a" * 64
    assert resolved.raw_callback_data == payload


def test_callback_tokens_bind_to_delivered_chat_and_message(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()
    compact = approvals.create_callback_token(conn, callback_payload())
    approvals.bind_card_tokens(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64, "8437813605", "42")

    assert approvals.resolve_callback(conn, compact, chat_id="8437813605", message_id="42") is not None
    assert approvals.resolve_callback(conn, compact, chat_id="999", message_id="42") is None
    assert approvals.resolve_callback(conn, compact, chat_id="8437813605", message_id="99") is None


def test_claim_card_tokens_resolves_sibling_race(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()
    approve = approvals.create_callback_token(conn, callback_payload(action="approve"))
    reject = approvals.create_callback_token(conn, callback_payload(action="reject"))

    assert approvals.claim_card_tokens(conn, approve, "ap-t1-draft_reply-b55f55f0", "a" * 64) is True
    assert approvals.claim_card_tokens(conn, reject, "ap-t1-draft_reply-b55f55f0", "a" * 64) is False
    approvals.release_card_tokens(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64)
    assert approvals.claim_card_tokens(conn, reject, "ap-t1-draft_reply-b55f55f0", "a" * 64) is True


def test_direct_json_callback_is_supported_for_backwards_compatibility(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()

    resolved = approvals.resolve_callback(conn, callback_payload(action="details"))

    assert resolved is not None
    assert resolved.action == "details"
    assert resolved.packet_id == "ap-t1-draft_reply-b55f55f0"
    assert resolved.packet_hash == "a" * 64


def test_run_propose_tick_returns_safe_empty_summaries_on_read_side_failure(monkeypatch):
    def fail_tick(*args, **kwargs):
        raise approvals.AureliaCliError(
            "Gmail message disappeared",
            {"ok": False, "writes_executed": False, "approval_summaries": [{"text": "partial"}]},
        )

    monkeypatch.setattr(approvals, "_run_aurelia_cli", fail_tick)

    result = approvals.run_propose_tick()

    assert result["ok"] is False
    assert result["writes_executed"] is False
    assert result["approval_summaries"] == []
    assert result["propose_error"]["approval_summaries"] == [{"text": "partial"}]


def test_delivered_card_idempotency_uses_packet_id_and_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()

    assert not approvals.delivered_card_exists(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64)
    approvals.record_delivered_card(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64, "8437813605", "99")

    assert approvals.delivered_card_exists(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64)
    assert not approvals.delivered_card_exists(conn, "ap-t1-draft_reply-b55f55f0", "b" * 64)


def test_format_packet_details_is_quick_triage_view():
    text = approvals.format_packet_details(
        {
            "packet": {
                "packet_status": "proposal_only",
                "proposed_action_type": "save_thread_to_client_data",
                "risk_level": "high",
                "payload_preview": {
                    "subject": "Re: Vizualna posodobitev - Seventex",
                    "sender_email": "mitja@the7.si",
                },
                "sender": {"name": "Mitja Studencnik // The 7", "email": "mitja@the7.si"},
                "target_crm_object": {"type": "client_data", "slug": "seventex"},
            }
        },
        "ap-test",
        "a" * 64,
        thread_context={
            "message_count": 21,
            "messages": [
                {
                    "from": "Ivan <ivan@stancich.ai>",
                    "excerpt": "Older thread context that should not be shown.",
                },
                {
                    "from": "Mitja <mitja@the7.si>",
                    "subject": "Re: Vizualna posodobitev - Seventex",
                    "excerpt": "Pozdravljeni, hvala za urejene popravke. Zamenjati moramo samo še e-poštne naslove v nogi in v kontaktih, naj bo samo info@seventex.si. DNS nastavitve - se vam bo javil prijatelj.",
                },
            ],
        },
    )

    assert "From: Mitja Studencnik // The 7 <mitja@the7.si>" in text
    assert "Subject: Re: Vizualna posodobitev - Seventex" in text
    assert "About: Pozdravljeni, hvala za urejene popravke" in text
    assert "Urgency: Medium" in text
    assert "Suggested action: Save this email to seventex client data." in text
    assert "Older thread context" not in text
    assert "Packet:" not in text
    assert "Hash:" not in text
    assert "Path:" not in text
    assert "Gate:" not in text
    assert "Prijave:" not in text


def test_target_chat_resolves_human_friendly_telegram_topic(monkeypatch):
    monkeypatch.delenv("AURELIA_GMAIL_CRM_TELEGRAM_TARGET", raising=False)
    monkeypatch.setattr(approvals, "_target_chat_from_config", approvals._target_chat_from_config)

    def fake_resolve(platform, ref):
        assert platform == "telegram"
        assert ref == "STANCICH.AI HQ / topic 9"
        return "-1003755049725:9"

    monkeypatch.setattr("gateway.channel_directory.resolve_channel_name", fake_resolve)

    assert approvals._target_chat_from_config("telegram:STANCICH.AI HQ / topic 9") == ("-1003755049725", "9")


def test_target_chat_uses_aurelia_env_default(monkeypatch):
    monkeypatch.setenv("AURELIA_GMAIL_CRM_TELEGRAM_TARGET", "telegram:-1003755049725:9")

    assert approvals._target_chat_from_config(None) == ("-1003755049725", "9")



def test_fetch_gmail_thread_context_redacts_obvious_secrets(monkeypatch):
    calls = []

    class FakeProc:
        returncode = 0
        stdout = '{"message_count":1,"messages":[{"excerpt":"Pass: [redacted] token: [redacted]"}],"thread_id":"t1"}'
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        code = cmd[2]
        assert "redact_sensitive" in code
        assert "[redacted]" in code
        return FakeProc()

    monkeypatch.setattr(approvals.subprocess, "run", fake_run)

    result = approvals.fetch_gmail_thread_context("t1")

    assert result["messages"][0]["excerpt"] == "Pass: [redacted] token: [redacted]"
    assert calls[0][-3:] == ["t1", "1", "900"]



def test_record_decision_uses_exact_packet_hash_api(monkeypatch):
    calls = []

    class FakeProc:
        returncode = 0
        stdout = '{"decision":"approved","mode":"approval_decision","ok":true,"packet_hash":"' + "a" * 64 + '","packet_id":"ap-t1-draft_reply-b55f55f0","writes_executed":false}'
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return FakeProc()

    monkeypatch.setattr(approvals.subprocess, "run", fake_run)

    result = approvals.record_decision("ap-t1-draft_reply-b55f55f0", "a" * 64, "approve")

    assert result["decision"] == "approved"
    assert "tools/gmail_crm_orchestrator.py" not in calls[0]
    assert calls[0][-3:] == ["ap-t1-draft_reply-b55f55f0", "a" * 64, "approved"]


@pytest.mark.asyncio
async def test_send_approval_summaries_skips_delivered_before_token_creation(tmp_path, monkeypatch):
    from gateway.config import Platform

    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()
    approvals.record_delivered_card(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64, "8437813605", "99")
    conn.close()

    monkeypatch.setattr(
        approvals,
        "run_propose_tick",
        lambda: {
            "writes_executed": False,
            "approval_summaries": [
                {
                    "text": "Approval card",
                    "buttons": [{"text": "Approve", "callback_data": callback_payload()}],
                }
            ],
        },
    )
    monkeypatch.setattr(approvals, "_target_chat_from_config", lambda target=None: ("8437813605", None))
    monkeypatch.setattr(
        "gateway.config.load_gateway_config",
        lambda: SimpleNamespace(platforms={Platform.TELEGRAM: SimpleNamespace(enabled=True, token="123:ABC")}),
    )

    def fail_compact(*args, **kwargs):
        raise AssertionError("compact_buttons should not create tokens for already delivered cards")

    monkeypatch.setattr(approvals, "compact_buttons", fail_compact)

    result = await approvals.send_approval_summaries(target="telegram:8437813605")

    assert result["sent"] == []
    assert result["skipped"] == [
        {"packet_id": "ap-t1-draft_reply-b55f55f0", "packet_hash": "a" * 64, "reason": "already_delivered"}
    ]
    conn = approvals.connect()
    assert conn.execute("SELECT COUNT(*) FROM callback_tokens").fetchone()[0] == 0
    conn.close()


@pytest.mark.asyncio
async def test_decision_callback_replies_hide_packet_id(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()
    token = approvals.create_callback_token(conn, callback_payload(action="approve"))
    conn.close()

    query = SimpleNamespace(
        message=SimpleNamespace(chat_id="8437813605", message_id="42"),
        from_user=SimpleNamespace(first_name="Ivan"),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    monkeypatch.setattr(approvals, "verify_packet_hash", lambda packet_id, packet_hash: {"packet": {}})
    monkeypatch.setattr(
        approvals,
        "record_decision",
        lambda packet_id, packet_hash, action: {"decision": "approved", "writes_executed": False},
    )

    await approvals.handle_telegram_callback(query, token)

    answer_text = query.answer.call_args.kwargs["text"]
    edit_text = query.edit_message_text.call_args.kwargs["text"]
    assert "Packet" not in answer_text
    assert "ap-t1" not in answer_text
    assert "Packet" not in edit_text
    assert "ap-t1" not in edit_text
    assert "Recorded locally" in edit_text


@pytest.mark.asyncio
async def test_edit_callback_reply_hides_packet_id(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()
    token = approvals.create_callback_token(conn, callback_payload(action="edit"))
    conn.close()

    message = SimpleNamespace(chat_id="8437813605", message_id="42", reply_text=AsyncMock())
    query = SimpleNamespace(
        message=message,
        from_user=SimpleNamespace(first_name="Ivan"),
        answer=AsyncMock(),
    )
    monkeypatch.setattr(approvals, "verify_packet_hash", lambda packet_id, packet_hash: {"packet": {}})

    await approvals.handle_telegram_callback(query, token)

    reply_text = message.reply_text.call_args.args[0]
    assert "Packet" not in reply_text
    assert "ap-t1" not in reply_text
    assert "No approval recorded" in reply_text
