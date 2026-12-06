"""Muse（Meta AI のエージェント）との窓口のテスト。

主眼は3つ。
- トークンがなければ Muse 用の API は開かない。家の画面用の API とパスが分かれている
- 依頼は 未確認 → 処理中 → 完了 / キャンセル の順にしか進まず、終わったものは動かない
- 伝言は「依頼番号＋種類」「対象＋出来事」の組で二重に入らない。宛先は頼んだ人／全員

Run:
    pytest test_muse.py -v
"""
import os
from unittest.mock import patch

import pytest

os.environ.setdefault("OPENAI_API_KEY", "sk-test")
os.environ.setdefault("DB_PATH", "/tmp/test-bridge-muse.db")

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
import bridge.core.db as _db_mod  # noqa: E402

TOKEN = "muse-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_mod, "DB_PATH", str(tmp_path / "muse.db"))
    old_conn = _db_mod._db_conn
    _db_mod._init_db()
    with _db_mod._db_lock:
        for name in ("ひろゆき", "えり"):
            _db_mod._db_conn.execute(
                "INSERT INTO family_members (name, created_at, updated_at) VALUES (?, '2026-12-06T00:00:00+09:00', '2026-12-06T00:00:00+09:00')", (name,))
        _db_mod._db_conn.commit()
    with patch("main.MUSE_API_TOKEN", TOKEN):
        yield TestClient(main.app)
    _db_mod._db_conn.close()
    _db_mod._db_conn = old_conn


def _new_request(client, content="地元のイベントを調べて", by="えり"):
    r = client.post("/api/admin/muse/requests", json={"content": content, "requested_by": by})
    assert r.status_code == 201
    return r.json()


# ── 認証 ─────────────────────────────────────────────────────────────────────

def test_no_token_is_rejected(client):
    assert client.get("/api/muse/status").status_code == 401
    assert client.get("/api/muse/status", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_unset_token_keeps_the_api_closed(client):
    with patch("main.MUSE_API_TOKEN", ""):
        assert client.get("/api/muse/status", headers=AUTH).status_code == 503


def test_admin_api_is_not_under_the_muse_path():
    """Cloudflare の Path ^/api/muse/ で、家の画面用の API が Muse のホスト名から届かないこと。"""
    import re
    rule = re.compile(r"^/api/muse/")
    paths = [r.path for r in main.app.routes if "muse" in getattr(r, "path", "")]
    assert any(rule.match(p) for p in paths)
    for p in paths:
        if p.startswith("/api/admin/muse"):
            assert not rule.match(p)


# ── 状態 ─────────────────────────────────────────────────────────────────────

def test_status_counts_and_records_access(client):
    _new_request(client)
    no = _new_request(client)["no"]
    client.patch(f"/api/muse/requests/{no}", headers=AUTH, json={"status": "in_progress"})
    s = client.get("/api/muse/status", headers=AUTH).json()
    assert s["online"] is True
    assert s["requests"] == {"unconfirmed": 1, "in_progress": 1}
    assert s["messages_pending"] == 0
    assert s["last_muse_access"]


# ── 依頼 ─────────────────────────────────────────────────────────────────────

def test_muse_sees_open_requests_by_default(client):
    a = _new_request(client, "A")
    b = _new_request(client, "B")
    client.post(f"/api/admin/muse/requests/{a['no']}/cancel")
    got = client.get("/api/muse/requests", headers=AUTH).json()
    assert [r["no"] for r in got] == [b["no"]]
    assert got[0]["status"] == "unconfirmed" and got[0]["requested_by"] == "えり"
    assert len(client.get("/api/muse/requests?status=all", headers=AUTH).json()) == 2


def test_request_moves_forward_with_result(client):
    no = _new_request(client)["no"]
    r = client.patch(f"/api/muse/requests/{no}", headers=AUTH, json={"status": "in_progress"})
    assert r.json()["status"] == "in_progress"
    r = client.patch(f"/api/muse/requests/{no}", headers=AUTH, json={"status": "done", "result": "3件見つけた"})
    assert r.json()["status"] == "done" and r.json()["result"] == "3件見つけた"
    assert r.json()["updated_by"] == "muse"


def test_cancelled_request_cannot_be_resumed_by_muse(client):
    """画面でキャンセルしたのを知らずに Muse が進めようとしたら、今の状態を返して止める。"""
    no = _new_request(client)["no"]
    client.post(f"/api/admin/muse/requests/{no}/cancel")
    r = client.patch(f"/api/muse/requests/{no}", headers=AUTH, json={"status": "in_progress"})
    assert r.status_code == 409
    assert r.json()["detail"]["status"] == "cancelled"


def test_done_request_cannot_be_cancelled_from_ui(client):
    no = _new_request(client)["no"]
    client.patch(f"/api/muse/requests/{no}", headers=AUTH, json={"status": "done"})
    assert client.post(f"/api/admin/muse/requests/{no}/cancel").status_code == 409


def test_unknown_status_and_request_are_rejected(client):
    assert client.patch("/api/muse/requests/999", headers=AUTH, json={"status": "done"}).status_code == 404
    no = _new_request(client)["no"]
    assert client.patch(f"/api/muse/requests/{no}", headers=AUTH, json={"status": "later"}).status_code == 422
    assert client.get("/api/muse/requests?status=later", headers=AUTH).status_code == 400


def test_requester_must_be_family(client):
    r = client.post("/api/admin/muse/requests", json={"content": "x", "requested_by": "だれか"})
    assert r.status_code == 400


# ── 伝言 ─────────────────────────────────────────────────────────────────────

def _pending():
    return _db_mod._fetch_pending_messages()


def test_reply_to_request_goes_to_the_requester_once(client):
    no = _new_request(client, by="えり")["no"]
    body = {"request_no": no, "kind": "完了", "content": "イベントを3つ見つけたよ"}
    r1 = client.post("/api/muse/messages", headers=AUTH, json=body)
    r2 = client.post("/api/muse/messages", headers=AUTH, json=body)
    assert r1.status_code == 201 and r1.json()["duplicate"] is False
    assert r2.status_code == 200 and r2.json()["duplicate"] is True
    assert r1.json()["message_id"] == r2.json()["message_id"]
    msgs = _pending()
    assert len(msgs) == 1
    assert msgs[0]["sender"] == "Muse" and msgs[0]["recipient"] == "えり"


def test_progress_and_done_are_separate_messages(client):
    no = _new_request(client)["no"]
    client.post("/api/muse/messages", headers=AUTH, json={"request_no": no, "kind": "途中経過", "content": "調べ中"})
    client.post("/api/muse/messages", headers=AUTH, json={"request_no": no, "kind": "完了", "content": "できた"})
    assert len(_pending()) == 2


def test_request_without_requester_replies_to_everyone(client):
    no = _new_request(client, by=None)["no"]
    r = client.post("/api/muse/messages", headers=AUTH, json={"request_no": no, "kind": "完了", "content": "x"})
    assert r.json()["recipient"] is None


def test_watch_notice_goes_to_everyone_and_dedupes_by_target_and_event(client):
    body = {"target": "linear-ride", "event_id": "2027-01-lottery", "content": "リニア体験乗車の抽選が始まったよ"}
    assert client.post("/api/muse/messages", headers=AUTH, json=body).status_code == 201
    assert client.post("/api/muse/messages", headers=AUTH, json=body).json()["duplicate"] is True
    other = {**body, "event_id": "2027-02-lottery"}
    assert client.post("/api/muse/messages", headers=AUTH, json=other).status_code == 201
    msgs = _pending()
    assert len(msgs) == 2 and all(m["recipient"] is None for m in msgs)


def test_message_needs_a_dedupe_pair(client):
    assert client.post("/api/muse/messages", headers=AUTH, json={"content": "x"}).status_code == 400
    no = _new_request(client)["no"]
    assert client.post("/api/muse/messages", headers=AUTH, json={"request_no": no, "content": "x"}).status_code == 400
    assert client.post("/api/muse/messages", headers=AUTH,
                       json={"request_no": 999, "kind": "完了", "content": "x"}).status_code == 404


def test_unknown_recipient_is_rejected(client):
    r = client.post("/api/muse/messages", headers=AUTH,
                    json={"target": "t", "event_id": "e", "content": "x", "to": "だれか"})
    assert r.status_code == 400


def test_status_counts_undelivered_muse_messages(client):
    client.post("/api/muse/messages", headers=AUTH, json={"target": "t", "event_id": "e", "content": "x"})
    _db_mod._save_message("ひろゆき", None, "Slack からの伝言")
    assert client.get("/api/muse/status", headers=AUTH).json()["messages_pending"] == 1


# ── 対象 ─────────────────────────────────────────────────────────────────────

def test_muse_writes_targets_and_family_toggles_watch(client):
    r = client.put("/api/muse/targets/linear-ride", headers=AUTH,
                   json={"name": "リニア体験乗車", "conditions": "抽選の受付開始を知らせる"})
    assert r.status_code == 201 and r.json()["watch"] is True
    assert client.patch("/api/admin/muse/targets/linear-ride", json={"watch": False}).json()["watch"] is False
    # Muse が条件を書き直しても、家族が決めた「みない」はそのまま
    r = client.put("/api/muse/targets/linear-ride", headers=AUTH, json={"name": "リニア体験乗車", "conditions": "変更"})
    assert r.status_code == 200 and r.json()["watch"] is False and r.json()["conditions"] == "変更"
    assert client.get("/api/muse/targets?watch=true", headers=AUTH).json() == []
    assert len(client.get("/api/muse/targets", headers=AUTH).json()) == 1


def test_ui_can_add_a_target_with_name_only(client):
    r = client.post("/api/admin/muse/targets", json={"name": "関東ITS健歩大会"})
    assert r.status_code == 201
    t = r.json()
    assert t["key"].startswith("ui-") and t["conditions"] is None and t["source"] == "ui"
    # 条件はあとから Muse が同じ key に書く
    r = client.put(f"/api/muse/targets/{t['key']}", headers=AUTH, json={"name": t["name"], "conditions": "日程が出たら"})
    assert r.json()["conditions"] == "日程が出たら"


def test_bad_target_key_and_delete(client):
    assert client.put("/api/muse/targets/日本語", headers=AUTH, json={"name": "x"}).status_code == 400
    client.put("/api/muse/targets/local-event", headers=AUTH, json={"name": "地元イベント"})
    assert client.delete("/api/muse/targets/local-event", headers=AUTH).status_code == 204
    assert client.delete("/api/muse/targets/local-event", headers=AUTH).status_code == 404


def test_ui_page_renders(client):
    assert client.get("/ui/muse").status_code == 200
