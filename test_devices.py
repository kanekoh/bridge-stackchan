"""台が2台3台あっても、話しかけられた台が返事をすることのテスト。

主眼は「別の台が返事をしない」こと。返事・続けて話す伝言・会話の流れ・会話ログ・
タイマー・撮影が、すべて話しかけられた台にそろっているかを見る。
台を名乗らない古いファームは、1台だった頃と同じく既定の台に向かうことも確かめる。

Run:
    pytest test_devices.py -v
"""
import io
import os
import sqlite3
from unittest.mock import patch

import pytest

os.environ.setdefault("OPENAI_API_KEY", "sk-test")
os.environ.setdefault("DB_PATH", "/tmp/test-bridge-devices.db")

from fastapi.testclient import TestClient  # noqa: E402

import bridge.core.db as _db_mod  # noqa: E402
import bridge.devices.mqtt as _mqtt  # noqa: E402
import bridge.devices.registry as registry  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_mod, "DB_PATH", str(tmp_path / "devices.db"))
    old_conn = _db_mod._db_conn
    _db_mod._init_db()
    registry._last_touch.clear()
    yield _db_mod._db_conn
    _db_mod._db_conn.close()
    _db_mod._db_conn = old_conn
    registry._last_touch.clear()


# ── 登録簿 ───────────────────────────────────────────────────────────────────

def test_unknown_device_is_registered_on_first_contact(db):
    registry.touch("kitchen")
    d = registry.get_device("kitchen")
    assert d is not None
    assert d["enabled"] is True
    assert d["home"] == "home"
    assert d["last_seen_at"]


def test_device_state_from_any_device_registers_it(db):
    """+ で購読しているので、2台目の device/state も受け取って登録される。"""
    client = _mqtt._MqttConnection()
    with patch.object(_mqtt, "mqtt") as fake_mqtt:
        fake_client = fake_mqtt.Client.return_value
        fake_client.connect.side_effect = lambda *a, **k: fake_client.on_connect(fake_client, None, None, 0, None)
        client._connect()
    fake_client.on_message(fake_client, None, type("M", (), {
        "topic": "stackchan/kids-room/device/state", "payload": b'{"volume": 40}',
    })())
    assert registry.get_device("kids-room") is not None
    assert _mqtt.get_device_state("kids-room")["volume"] == 40
    subscribed = [c.args[0] for c in fake_client.subscribe.call_args_list]
    assert "stackchan/+/device/state" in subscribed


def test_empty_device_id_falls_back_to_default(db, monkeypatch):
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    assert registry.resolve_device_id("") == "living"
    assert registry.resolve_device_id(None) == "living"
    assert registry.resolve_device_id(" kitchen ") == "kitchen"


def test_default_device_can_be_changed_by_setting(db, monkeypatch):
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    _db_mod._set_setting("default_device_id", "kitchen")
    assert registry.resolve_device_id("") == "kitchen"


def test_update_device_registers_and_edits(db):
    d = registry.update_device("kitchen", name="キッチンの子", room="キッチン", persona="ちょっとおっとり")
    assert (d["name"], d["room"], d["persona"]) == ("キッチンの子", "キッチン", "ちょっとおっとり")
    d = registry.update_device("kitchen", room=None, enabled=False)
    assert d["room"] == "キッチン"  # None は「変えない」
    assert d["enabled"] is False
    with pytest.raises(ValueError):
        registry.update_device("kitchen", id="other")


def test_speak_targets_only_this_home(db, monkeypatch):
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    registry.update_device("living", room="リビング")
    registry.update_device("kitchen", room="キッチン")
    registry.update_device("off", enabled=False)
    registry.update_device("jikka", home="実家")
    assert sorted(registry.speak_targets(home="home")) == ["kitchen", "living"]
    assert registry.speak_targets(home="実家") == ["jikka"]


def test_unregistered_default_still_gets_broadcast(db, monkeypatch):
    """再起動直後で既定の台の device/state がまだでも、地震はいつもの台で鳴る。"""
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    registry.touch("kitchen")
    assert registry.speak_targets(home="home") == ["living", "kitchen"]
    registry.update_device("living", enabled=False)
    assert registry.speak_targets(home="home") == ["kitchen"]  # 明示的に止めたら含めない


def test_speak_targets_without_registry_is_default_only(db, monkeypatch):
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    assert registry.speak_targets(home="home") == ["living"]


# ── LLM に伝える「きみの体」 ─────────────────────────────────────────────────

def test_single_unconfigured_device_adds_nothing_to_prompt(db):
    """1台で何も設定していなければ、プロンプトは今までと同じ。"""
    registry.touch("living")
    assert registry.device_context_prompt("living") == ""


def test_prompt_names_room_and_other_devices(db):
    registry.update_device("living", name="リビングの子", room="リビング")
    registry.update_device("kitchen", name="キッチンの子", room="キッチン", persona="のんびり話す")
    registry.update_device("jikka", name="おばあちゃんちの子", home="実家")
    p = registry.device_context_prompt("kitchen")
    assert "キッチンの子" in p and "キッチンに置かれている" in p
    assert "リビングの子" in p
    assert "聞こえていない" in p  # 知っているふりをさせない
    assert "のんびり話す" in p
    assert "おばあちゃんちの子" not in p  # 別の家の台は「この家のほかの子」ではない


# ── 音声の受け口 ─────────────────────────────────────────────────────────────

def _wav() -> bytes:
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


@pytest.fixture
def ingest(db):
    import main
    with (
        patch("main.OPENAI_API_KEY", "sk-test"),
        patch("main.transcribe_audio", return_value="タイマーかけて"),
        patch("main.identify_speaker", return_value="えり"),
        patch("main.chat_with_llm", return_value="happy\nいいよ！") as chat,
        patch("main.resolve_audio_url", return_value=("http://x/a.mp3", None)),
        patch("main.publish_speak") as pub,
        patch("main._deliver_pending_messages_after") as pending,
    ):
        yield TestClient(main.app), chat, pub, pending


def test_async_reply_goes_to_the_device_that_heard(ingest):
    client, chat, pub, _ = ingest
    res = client.post("/ingest-audio", files={"file": ("a.wav", _wav(), "audio/wav")},
                      data={"device_id": "kitchen", "mode": "async"})
    assert res.status_code == 200
    assert pub.call_args.kwargs["device_id"] == "kitchen"
    # 会話の流れは台ごと、道具の実行先も同じ台
    assert chat.call_args.args[3] == "kitchen"
    assert chat.call_args.kwargs["notify_context"]["device_id"] == "kitchen"


def test_sync_reply_and_followups_stay_on_the_device(ingest, db):
    client, chat, pub, pending = ingest
    res = client.post("/ingest-audio", files={"file": ("a.wav", _wav(), "audio/wav")},
                      data={"device_id": "kitchen", "mode": "sync"})
    assert res.status_code == 200
    assert res.json()["deviceId"] == "kitchen"
    pub.assert_not_called()
    # 「そういえば」の伝言も、話しかけられた台が続けて話す
    assert pending.call_args.kwargs["device_id"] == "kitchen"
    row = db.execute("SELECT device_id, session_key FROM conversations ORDER BY id DESC LIMIT 1").fetchone()
    assert row == ("kitchen", "kitchen")
    assert registry.get_device("kitchen") is not None


def test_stream_ingest_also_takes_device_id(ingest):
    client, chat, pub, _ = ingest
    res = client.post("/ingest-audio-stream?device_id=kids&mode=async", content=b"\x00\x00" * 1600)
    assert res.status_code == 200
    assert pub.call_args.kwargs["device_id"] == "kids"


def test_old_firmware_without_device_id_uses_default(ingest, monkeypatch):
    client, chat, pub, _ = ingest
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    client.post("/ingest-audio", files={"file": ("a.wav", _wav(), "audio/wav")}, data={"mode": "async"})
    assert pub.call_args.kwargs["device_id"] == "living"
    assert chat.call_args.args[3] == "living"


def test_explicit_session_key_still_wins(ingest):
    client, chat, pub, _ = ingest
    client.post("/ingest-audio", files={"file": ("a.wav", _wav(), "audio/wav")},
                data={"device_id": "kitchen", "session_key": "shared", "mode": "async"})
    assert chat.call_args.args[3] == "shared"
    assert pub.call_args.kwargs["device_id"] == "kitchen"


def test_device_prompt_is_appended_for_configured_device(ingest):
    client, chat, pub, _ = ingest
    registry.update_device("kitchen", name="キッチンの子", room="キッチン")
    client.post("/ingest-audio", files={"file": ("a.wav", _wav(), "audio/wav")},
                data={"device_id": "kitchen", "mode": "async", "system_prompt_append": "元の指示"})
    appended = chat.call_args.args[2]
    assert appended.startswith("元の指示")
    assert "キッチンに置かれている" in appended


# ── MQTT の送り先 ─────────────────────────────────────────────────────────────

def test_publish_speak_topic_follows_device(db, monkeypatch):
    sent = []
    monkeypatch.setattr(_mqtt._mqtt_conn, "publish", lambda topic, payload: sent.append(topic))
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    _mqtt.publish_speak("http://x/a.mp3", None, "やあ", "test", "normal", "r1", device_id="kitchen")
    _mqtt.publish_speak("http://x/a.mp3", None, "やあ", "test", "normal", "r2")
    assert sent == ["stackchan/kitchen/speak", "stackchan/living/speak"]


def test_timer_rings_on_the_device_it_was_set_on(db):
    import asyncio
    from datetime import datetime
    from bridge.config import _JST
    from bridge.features import timers

    info = timers._TimerInfo(timer_id="t", label="パスタ", fire_at=datetime.now(_JST),
                             session_key="kitchen", slack_channel=None, snooze_seconds=None,
                             device_id="kitchen")
    with (
        patch("main.chat_with_llm", return_value="happy\nパスタできたよ！"),
        patch("main.resolve_audio_url", return_value=("http://x/a.mp3", None)),
        patch("main.publish_speak") as pub,
    ):
        asyncio.run(timers._fire_timer(info))
    assert pub.call_args.kwargs["device_id"] == "kitchen"


# ── 台の一覧 API ─────────────────────────────────────────────────────────────

def test_devices_api_lists_and_edits(db, monkeypatch):
    import main
    monkeypatch.setattr(registry, "MQTT_DEVICE_ID", "living")
    client = TestClient(main.app)
    body = client.get("/api/devices").json()
    assert body["default_device_id"] == "living"
    assert [d["id"] for d in body["devices"]] == ["living"]  # 未受信でも既定の台は出す
    res = client.patch("/api/devices/kitchen", json={"name": "キッチンの子", "room": "キッチン"})
    assert res.status_code == 200
    assert res.json()["room"] == "キッチン"
    ids = [d["id"] for d in client.get("/api/devices").json()["devices"]]
    assert set(ids) == {"living", "kitchen"}


def test_devices_api_rejects_mqtt_wildcards(db):
    import main
    client = TestClient(main.app)
    assert client.patch("/api/devices/a+b", json={"name": "x"}).status_code == 422
