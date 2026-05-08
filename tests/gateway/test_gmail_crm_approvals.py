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
