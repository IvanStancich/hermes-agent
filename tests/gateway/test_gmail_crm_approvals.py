from __future__ import annotations

import json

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


def test_delivered_card_idempotency_uses_packet_id_and_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "callback_db_path", lambda: tmp_path / "callbacks.sqlite3")
    conn = approvals.connect()

    assert not approvals.delivered_card_exists(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64)
    approvals.record_delivered_card(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64, "8437813605", "99")

    assert approvals.delivered_card_exists(conn, "ap-t1-draft_reply-b55f55f0", "a" * 64)
    assert not approvals.delivered_card_exists(conn, "ap-t1-draft_reply-b55f55f0", "b" * 64)


def test_format_packet_details_is_human_readable():
    text = approvals.format_packet_details(
        {
            "packet": {
                "packet_status": "proposal_only",
                "proposed_action_type": "create_lead_candidate",
                "risk_level": "high",
                "reason": "unknown commercial-looking sender; proposal only",
                "target_path": "SecondBrain/client-data/leads/cal/emails/",
                "payload_preview": {
                    "subject": "Phone Call between Ivan Stancich and Caller",
                    "sender_name": "Cal.com",
                    "sender_email": "hello@cal.com",
                    "sender_domain": "cal.com",
                },
                "target_crm_object": {"type": "lead_candidate", "suggested_slug": "cal"},
            }
        },
        "ap-19e0355f4a56f648-create_lead_candidate-1091b7e1",
        "d08d31c5af85f328933af194144025829bb4ac8d7e8992a6cc7aeefc89de205b",
    )

    assert "Details: create lead candidate" in text
    assert "Subject: Phone Call between Ivan Stancich and Caller" in text
    assert "From: Cal.com <hello@cal.com>" in text
    assert "Target: lead candidate / cal" in text
    assert "Why Hermes suggested it: unknown commercial-looking sender; proposal only" in text
    assert "Gate: high risk, proposal only" in text
    assert "Hash: d08d31c5af85…89de205b" in text


def test_format_packet_details_includes_latest_email_only():
    text = approvals.format_packet_details(
        {
            "packet": {
                "packet_status": "proposal_only",
                "proposed_action_type": "save_thread_to_client_data",
                "payload_preview": {"subject": "Re: Vizualna posodobitev - Seventex"},
            }
        },
        "ap-test",
        "a" * 64,
        thread_context={
            "message_count": 21,
            "messages": [
                {
                    "from": "Ivan <ivan@stancich.ai>",
                    "date": "Tue, 5 May 2026 09:19:56 +0200",
                    "excerpt": "Older thread context that should not be shown.",
                },
                {
                    "from": "Mitja <mitja@the7.si>",
                    "date": "Thu, 16 Apr 2026 10:05:40 +0200",
                    "excerpt": "Spletno stran bi želeli umakniti iz Shopifya. Pri preoblikovanju strani smo odprti za predloge.",
                },
            ],
        },
    )

    assert "Latest email (21 messages in thread):" in text
    assert "Mitja <mitja@the7.si>" in text
    assert "Spletno stran bi želeli umakniti iz Shopifya" in text
    assert "Older thread context" not in text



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
