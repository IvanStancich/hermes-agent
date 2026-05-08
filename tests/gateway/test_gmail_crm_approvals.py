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
