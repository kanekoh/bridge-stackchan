import logging
import sqlite3
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bridge.config import (
    DB_PATH, _JST, SESSION_SUMMARY_THRESHOLD, SESSION_SUMMARY_MAX_TOKENS,
    OPENAI_RESPONSES_BASE_URL, OPENAI_API_KEY, OPENAI_RESPONSES_MODEL,
)

logger = logging.getLogger(__name__)

_db_lock = threading.Lock()
_db_conn: sqlite3.Connection | None = None  # initialized in _init_db()


def _init_db() -> None:
    global _db_conn
    import os
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    _db_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS llm_sessions (
            session_key    TEXT PRIMARY KEY,
            backend        TEXT NOT NULL,
            response_id    TEXT,
            metadata       TEXT DEFAULT '{}',
            updated_at     TEXT NOT NULL,
            char_count_in  INTEGER DEFAULT 0,
            char_count_out INTEGER DEFAULT 0,
            summary        TEXT
        )
    """)
    # 既存 DB へのカラム追加（エラーは無視）
    for col_def in [
        "ALTER TABLE llm_sessions ADD COLUMN char_count_in  INTEGER DEFAULT 0",
        "ALTER TABLE llm_sessions ADD COLUMN char_count_out INTEGER DEFAULT 0",
        "ALTER TABLE llm_sessions ADD COLUMN summary        TEXT",
    ]:
        try:
            _db_conn.execute(col_def)
        except sqlite3.OperationalError:
            pass  # already exists
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS items (
            id          TEXT PRIMARY KEY,
            type        TEXT NOT NULL,
            source_id   TEXT NOT NULL,
            person_name TEXT NOT NULL,
            notify      BOOLEAN NOT NULL,
            title       TEXT NOT NULL,
            start_at    DATETIME,
            end_at      DATETIME,
            due_at      DATETIME,
            notify_at   DATETIME,
            all_day     BOOLEAN NOT NULL DEFAULT 0,
            status      TEXT NOT NULL DEFAULT 'active',
            synced_at   DATETIME NOT NULL
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS notification_log (
            event_id    TEXT PRIMARY KEY,
            notified_at DATETIME NOT NULL,
            acked       BOOLEAN NOT NULL DEFAULT 0,
            acked_at    DATETIME
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            sender          TEXT NOT NULL,
            sender_slack_id TEXT,
            recipient       TEXT,
            content         TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            delivered_at    TEXT
        )
    """)
    try:
        _db_conn.execute("ALTER TABLE messages ADD COLUMN sender_slack_id TEXT")
    except sqlite3.OperationalError:
        pass  # already exists
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS calendar_sources (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type  TEXT NOT NULL CHECK(source_type IN ('calendar', 'tasklist')),
            source_id    TEXT NOT NULL,
            person_name  TEXT NOT NULL,
            notify       BOOLEAN NOT NULL DEFAULT 1,
            token_key    TEXT NOT NULL DEFAULT 'default',
            enabled      BOOLEAN NOT NULL DEFAULT 1,
            created_at   DATETIME NOT NULL,
            updated_at   DATETIME NOT NULL,
            UNIQUE(source_type, source_id)
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS slack_seen_users (
            slack_user_id  TEXT PRIMARY KEY,
            slack_name     TEXT,
            last_seen_at   TEXT NOT NULL
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS family_members (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            name           TEXT NOT NULL UNIQUE,
            slack_user_id  TEXT,
            mac_address    TEXT,
            gender         TEXT,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        )
    """)
    # 性別。関係図のラベルと、LLM に渡す家族構成の「父/母」「祖父/祖母」を出し分けるのに使う。
    # 未設定なら「親」「祖父母」と表示する。
    try:
        _db_conn.execute("ALTER TABLE family_members ADD COLUMN gender TEXT")
    except sqlite3.OperationalError:
        pass  # already exists
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS earthquake_log (
            earthquake_id TEXT PRIMARY KEY,
            place         TEXT,
            scale         INTEGER,
            magnitude     REAL,
            notified_at   TEXT NOT NULL
        )
    """)
    for col_def in [
        "ALTER TABLE earthquake_log ADD COLUMN lat   REAL",
        "ALTER TABLE earthquake_log ADD COLUMN lon   REAL",
        "ALTER TABLE earthquake_log ADD COLUMN depth REAL",
    ]:
        try:
            _db_conn.execute(col_def)
        except sqlite3.OperationalError:
            pass  # already exists
    # 以前は SQLite の datetime('now') で保存しており、UTC なのにオフセットを
    # 持たないため読み出す側がどの時間か判断できなかった。値は変えずに
    # 「UTC である」ことを明示する形（+00:00 付き）に正規化する。
    # 表示側はここから設置場所のタイムゾーンへ変換する。
    for table, col in (("earthquake_log", "notified_at"), ("tsunami_state", "updated_at")):
        try:
            _db_conn.execute(
                f"UPDATE {table} SET {col} ="
                f" replace({col}, ' ', 'T') || '+00:00'"
                f" WHERE {col} IS NOT NULL AND {col} NOT LIKE '%+__:__'"
                f"   AND {col} NOT LIKE '%Z'"
            )
        except sqlite3.OperationalError:
            pass  # テーブル未作成（初回起動）
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS tsunami_state (
            area       TEXT PRIMARY KEY,
            grade      TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS device_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id   TEXT NOT NULL,
            level       TEXT,
            ts_ms       INTEGER,
            msg         TEXT,
            raw_json    TEXT NOT NULL,
            received_at TEXT NOT NULL
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS web_checks (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            name               TEXT NOT NULL UNIQUE,
            url                TEXT NOT NULL DEFAULT '',
            check_prompt       TEXT NOT NULL DEFAULT '',
            enabled            BOOLEAN NOT NULL DEFAULT 0,
            notify_time        TEXT NOT NULL DEFAULT '07:55',
            notify_expression  TEXT NOT NULL DEFAULT 'happy',
            mode               TEXT NOT NULL DEFAULT 'check',
            last_checked_at    TEXT,
            last_status        TEXT,
            last_notified_date TEXT,
            created_at         TEXT NOT NULL,
            updated_at         TEXT NOT NULL
        )
    """)
    try:
        _db_conn.execute("ALTER TABLE web_checks ADD COLUMN mode TEXT NOT NULL DEFAULT 'check'")
    except sqlite3.OperationalError:
        pass  # already exists
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS device_metrics (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id       TEXT NOT NULL,
            ts_ms           INTEGER NOT NULL,
            heap_free       INTEGER,
            heap_min        INTEGER,
            psram_free      INTEGER,
            stack_speech    INTEGER,
            stack_playback  INTEGER,
            stack_netmon    INTEGER,
            stack_mqtttask  INTEGER,
            received_at     TEXT NOT NULL
        )
    """)
    _db_conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_device_metrics_device_ts"
        " ON device_metrics(device_id, ts_ms)"
    )
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS ingest_audio_metrics (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id        TEXT,
            ts_ms             INTEGER NOT NULL,
            mode              TEXT,
            transcript_chars  INTEGER,
            reply_chars       INTEGER,
            stt_ms            INTEGER,
            llm_ms            INTEGER,
            voicevox_ms       INTEGER,
            mqtt_ms           INTEGER,
            total_ms          INTEGER,
            created_at        TEXT NOT NULL
        )
    """)
    _db_conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingest_audio_metrics_ts ON ingest_audio_metrics(ts_ms)"
    )
    # stt_ms は STT と話者認証の並列区間 max(STT, 話者認証) を記録しているため、
    # どちらが律速かを切り分けられるよう内訳を別カラムで持つ。
    for col_def in [
        "ALTER TABLE ingest_audio_metrics ADD COLUMN stt_only_ms    INTEGER",
        "ALTER TABLE ingest_audio_metrics ADD COLUMN speaker_id_ms  INTEGER",
        "ALTER TABLE ingest_audio_metrics ADD COLUMN upload_ms      INTEGER",
        "ALTER TABLE ingest_audio_metrics ADD COLUMN audio_bytes    INTEGER",
        "ALTER TABLE ingest_audio_metrics ADD COLUMN transport      TEXT",
    ]:
        try:
            _db_conn.execute(col_def)
        except sqlite3.OperationalError:
            pass  # already exists
    # Muse（家族が使う Meta AI のエージェント）との窓口（bridge/features/muse.py）。
    # Muse は Webhook を受けられないので、Cloudflare 経由で /api/muse/* を取りに来る。
    #   muse_requests: Muse への依頼。登録は Web UI。状態は unconfirmed → in_progress → done、
    #                  途中で cancelled（UI からも Muse からも）。番号（id）が依頼番号
    #   muse_targets : Muse に見張ってもらう対象。名前と条件は Muse が書き、UI は「みる/みない」だけ
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS muse_requests (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            content      TEXT NOT NULL,
            requested_by TEXT,
            status       TEXT NOT NULL DEFAULT 'unconfirmed',
            result       TEXT,
            created_at   TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            updated_by   TEXT
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS muse_targets (
            key        TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            conditions TEXT,
            watch      INTEGER NOT NULL DEFAULT 1,
            source     TEXT NOT NULL DEFAULT 'muse',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    # 伝言の二重登録を防ぐ鍵。Muse の依頼への返事は「依頼番号＋種類」、
    # ウォッチの知らせは「対象＋出来事の識別子」。同じ鍵は2回入らない（NULL は何件でも可）
    try:
        _db_conn.execute("ALTER TABLE messages ADD COLUMN dedupe_key TEXT")
    except sqlite3.OperationalError:
        pass  # already exists
    _db_conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_dedupe ON messages(dedupe_key)"
        " WHERE dedupe_key IS NOT NULL"
    )
    # 会話の流れ（自前で持つ履歴）。会話を Cerebras など OpenAI 以外に送るときは
    # previous_response_id が使えないので、発言と返事をここに残して毎回送り直す。
    # OpenAI に回した回もここに書くので、どちらで返しても流れは1本につながる。
    # 日付が変わった分は読まない（llm_sessions の日付リセットと同じ）。古い行は書き込み時に消す。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS llm_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_key TEXT NOT NULL,
            role        TEXT NOT NULL,
            content     TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )
    """)
    _db_conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_history_session ON llm_history(session_key, id)"
    )
    # 会話の生ログ。llm_sessions.summary は要約の要約で細部が失われるため、
    # 後から記憶を組み立て直せるよう発話そのものを残す。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_key TEXT,
            speaker     TEXT,
            user_text   TEXT NOT NULL,
            reply_text  TEXT,
            source      TEXT,
            created_at  TEXT NOT NULL
        )
    """)
    _db_conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversations_created ON conversations(created_at)"
    )
    _db_conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversations_speaker ON conversations(speaker, created_at)"
    )
    # どの台が聞いた会話か。台ごとに体験を分ける（夜の記憶の同期で「聞いた話」にする）ための下地。
    # 列を足す前の行は NULL のまま（＝既定の台が聞いたものとして扱う）。
    try:
        _db_conn.execute("ALTER TABLE conversations ADD COLUMN device_id TEXT")
    except sqlite3.OperationalError:
        pass  # already exists
    # スタックちゃんの台の登録簿。id はファームの stackchanId（MQTT トピックの {deviceId}）。
    # 知らない id から device/state や音声が届いたら自動で行を作る（差せば一覧に出る）。
    #   name    : 呼び名（「リビングの子」など）。会話でこの台が自分をどう名乗るか
    #   room    : 置いてある部屋。LLM に「きみは〇〇にいる」と伝える
    #   home    : どの家に置いてあるか（実家に置く日のための列。いまは全台 'home'）
    #   persona : この台にだけ足す性格・口調（システムプロンプトの末尾に足す）
    #   http_url: デバイス本体の HTTP アドレス（ウェイクワードの距離メーター・試し撮り用）
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS devices (
            id            TEXT PRIMARY KEY,
            name          TEXT NOT NULL DEFAULT '',
            room          TEXT NOT NULL DEFAULT '',
            home          TEXT NOT NULL DEFAULT 'home',
            persona       TEXT NOT NULL DEFAULT '',
            http_url      TEXT NOT NULL DEFAULT '',
            enabled       INTEGER NOT NULL DEFAULT 1,
            first_seen_at TEXT NOT NULL,
            last_seen_at  TEXT
        )
    """)
    # 会話ログから夜間バッチが抽出した長期記憶。
    # about   : 誰についての記憶か（その人が話しかけたときに引く）
    # source  : 誰から聞いたか
    # hide_from: この人には話してはいけない（カンマ区切り。空なら誰にでも話してよい）
    #            例: しおりの誕生日プレゼントの記憶 → hide_from="しおり"
    #            「誰に見せてよいか」より「誰に隠すか」の方が LLM が取り違えにくい
    # embedding: 検索用ベクトル（float32 の生バイト列。次元は embed_dim に持つ）
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            content     TEXT NOT NULL,
            about       TEXT,
            source      TEXT,
            hide_from   TEXT NOT NULL DEFAULT '',
            kind        TEXT NOT NULL DEFAULT 'episode',
            happened_on TEXT,
            embedding   BLOB,
            embed_dim   INTEGER,
            created_at  TEXT NOT NULL
        )
    """)
    _db_conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_about ON memories(about, created_at)"
    )
    _db_conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_content ON memories(content)"
    )
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS location_history (
            id                     INTEGER PRIMARY KEY AUTOINCREMENT,
            lat                    REAL NOT NULL,
            lon                    REAL NOT NULL,
            title                  TEXT,
            pref                   TEXT,
            source                 TEXT,
            distance_from_home_km  REAL,
            is_away                INTEGER,
            created_at             TEXT NOT NULL
        )
    """)
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS trips (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            title           TEXT,
            started_at      TEXT NOT NULL,
            ended_at        TEXT,
            max_distance_km REAL,
            updated_at      TEXT NOT NULL
        )
    """)
    # 発火の抑制（gatekeeper）。1回きり判定・クールダウン・深夜抑制の記録をまとめて持つ。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS gate_log (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            kind     TEXT NOT NULL,
            key      TEXT NOT NULL DEFAULT '',
            fired_at TEXT NOT NULL
        )
    """)
    _db_conn.execute("CREATE INDEX IF NOT EXISTS idx_gate_log_kind_key ON gate_log (kind, key)")
    # スタックちゃんが作った歌。config/songs/*.yaml（手書き）と同じ楽譜を JSON で持つ。
    # 作った歌をここに残しておくことで、次からは合成せずすぐ歌える。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS songs (
            id         TEXT PRIMARY KEY,
            title      TEXT NOT NULL,
            score_json TEXT NOT NULL,
            mood       TEXT NOT NULL DEFAULT '',
            theme      TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    # 歌った履歴。「この前歌ったばかりの曲を避ける」ためと、UI で見えるようにするため。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS song_play_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            song_id     TEXT NOT NULL,
            source      TEXT NOT NULL DEFAULT '',
            trigger_key TEXT NOT NULL DEFAULT '',
            played_at   TEXT NOT NULL
        )
    """)
    # 予定ごとの移動時間・準備バッファの上書き（未登録の予定は app_settings の既定値を使う）
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS song_trigger_overrides (
            item_id        TEXT PRIMARY KEY,
            travel_minutes INTEGER,
            prep_minutes   INTEGER,
            song_id        TEXT,
            enabled        BOOLEAN NOT NULL DEFAULT 1,
            updated_at     TEXT NOT NULL
        )
    """)
    # 家族の関係（親子・夫婦・きょうだい）。関係図の表示と、LLM に家族構成を伝えるのに使う。
    # 家族に閉じる。友達やよその家の子は入れない（本人の同意が取れないため）。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS family_relations (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            from_id     INTEGER NOT NULL,
            to_id       INTEGER NOT NULL,
            relation    TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            UNIQUE(from_id, to_id, relation)
        )
    """)
    # 話者識別の記録。しきい値を決め直すための材料で、判定自体には使わない。
    # スコアはこれまでログに出すだけで捨てていたため、「0.75 が妥当か」を
    # 後から検討できなかった。2位との差（margin）も残す。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS speaker_id_log (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id       TEXT NOT NULL DEFAULT '',
            created_at       TEXT NOT NULL,
            candidate        TEXT,
            score            REAL,
            second_name      TEXT,
            second_score     REAL,
            margin           REAL,
            accepted         BOOLEAN NOT NULL DEFAULT 0,
            threshold_bridge REAL,
            threshold_service REAL,
            speech_sec       REAL,
            elapsed_ms       INTEGER,
            reason           TEXT,
            scores_json      TEXT,
            actual_speaker   TEXT
        )
    """)
    _db_conn.execute("CREATE INDEX IF NOT EXISTS idx_speaker_id_log_created ON speaker_id_log (created_at)")
    # スタックちゃんが撮った写真・録った音。
    # keep_until が NULL なら「記憶」としてずっと残す。日付が入っていれば一時保存で、
    # 掃除ループがその日を過ぎたら実体ごと消す。
    _db_conn.execute("""
        CREATE TABLE IF NOT EXISTS captures (
            id          TEXT PRIMARY KEY,
            kind        TEXT NOT NULL DEFAULT 'photo',
            device_id   TEXT NOT NULL DEFAULT '',
            path        TEXT NOT NULL,
            content_type TEXT NOT NULL DEFAULT 'image/jpeg',
            bytes       INTEGER NOT NULL DEFAULT 0,
            captured_at TEXT NOT NULL,
            source      TEXT NOT NULL DEFAULT '',
            request_id  TEXT NOT NULL DEFAULT '',
            trigger     TEXT NOT NULL DEFAULT '',
            caption     TEXT NOT NULL DEFAULT '',
            keep_until  TEXT,
            memory_id   INTEGER,
            deleted_at  TEXT
        )
    """)
    _db_conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_keep_until ON captures (keep_until)")
    _db_conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_captured_at ON captures (captured_at)")
    _now_iso = datetime.now(_JST).isoformat()
    for _seed in [
        ("リニア体験乗車",
         "https://travel.jr-central.co.jp/plan/linear/",
         "超電導リニア体験乗車の申し込みが現在受付中かどうかを判定してください。"),
        ("関東ITS健保 健保大会",
         "",
         "健保大会の参加申し込みが現在受付中かどうかを判定してください。"),
    ]:
        _db_conn.execute(
            "INSERT OR IGNORE INTO web_checks "
            "(name, url, check_prompt, enabled, notify_time, notify_expression, created_at, updated_at) "
            "VALUES (?, ?, ?, 0, '07:55', 'happy', ?, ?)",
            (_seed[0], _seed[1], _seed[2], _now_iso, _now_iso),
        )
    _db_conn.commit()
    logger.info("DB initialized: path=%s", DB_PATH)


def _get_setting(key: str, default: str = "") -> str:
    """DB の app_settings から設定値を取得する。なければ default を返す。"""
    if not _db_conn:
        return default
    with _db_lock:
        row = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
    return row[0] if row else default


def _set_setting(key: str, value: str) -> None:
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now),
        )
        _db_conn.commit()


def _get_display_tz() -> timezone | ZoneInfo:
    """設置場所から保存されたタイムゾーンを返す。未設定なら JST。"""
    tz_name = _get_setting("location_timezone", "Asia/Tokyo")
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, Exception):
        return _JST


def _get_all_family_members() -> list[dict]:
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT id, name, slack_user_id, mac_address, gender, created_at, updated_at"
            " FROM family_members ORDER BY name",
        ).fetchall()
    return [{"id": r[0], "name": r[1], "slack_user_id": r[2], "mac_address": r[3],
             "gender": r[4], "created_at": r[5], "updated_at": r[6]} for r in rows]


_CONVERSATION_MAX_ROWS = 50000


def _save_conversation(
    *,
    session_key: str,
    speaker: str | None,
    user_text: str,
    reply_text: str,
    source: str,
    device_id: str | None = None,
) -> None:
    """会話 1 往復を生のまま保存する（要約前の記録を残すのが目的）。

    device_id は「どの台が聞いたか」。Slack など台を通らない会話は None。
    保存に失敗しても会話自体は成立させたいので、例外は握りつぶして warning に留める。
    """
    if not user_text:
        return
    try:
        with _db_lock:
            _db_conn.execute(  # type: ignore[union-attr]
                "INSERT INTO conversations"
                " (session_key, speaker, user_text, reply_text, source, created_at, device_id)"
                " VALUES (?,?,?,?,?,?,?)",
                (session_key, speaker, user_text, reply_text, source,
                 datetime.now(_JST).isoformat(), device_id),
            )
            _db_conn.execute(  # type: ignore[union-attr]
                "DELETE FROM conversations WHERE id NOT IN"
                " (SELECT id FROM conversations ORDER BY id DESC LIMIT ?)",
                (_CONVERSATION_MAX_ROWS,),
            )
            _db_conn.commit()  # type: ignore[union-attr]
    except Exception as e:
        logger.warning("conversation save failed (non-fatal): %s", e)


def _fetch_conversations(
    *, since: str | None = None, speaker: str | None = None, limit: int = 500,
    after_id: int | None = None, oldest_first: bool = False,
) -> list[dict]:
    """会話ログを新しい順に取得する。夜間バッチや UI からの参照用。

    after_id を渡すとその id より新しいものだけを返す。抽出済みの会話を
    再度処理して似た記憶が二重に増えるのを防ぐために使う。
    """
    sql = ("SELECT id, session_key, speaker, user_text, reply_text, source, created_at"
           " FROM conversations WHERE 1=1")
    params: list = []
    if after_id is not None:
        sql += " AND id > ?"
        params.append(after_id)
    if since:
        sql += " AND created_at >= ?"
        params.append(since)
    if speaker:
        sql += " AND speaker = ?"
        params.append(speaker)
    # 記憶抽出は古い順に処理する。新しい順で切ると、あふれた古い会話が
    # after_id の前進によって二度と処理されなくなる。
    sql += " ORDER BY id ASC LIMIT ?" if oldest_first else " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with _db_lock:
        rows = _db_conn.execute(sql, params).fetchall()  # type: ignore[union-attr]
    return [
        {"id": r[0], "session_key": r[1], "speaker": r[2], "user_text": r[3],
         "reply_text": r[4], "source": r[5], "created_at": r[6]}
        for r in rows
    ]


def _save_memory(
    *,
    content: str,
    about: str | None = None,
    source: str | None = None,
    hide_from: str = "",
    kind: str = "episode",
    happened_on: str | None = None,
    embedding: bytes | None = None,
    embed_dim: int | None = None,
) -> bool:
    """記憶を1件保存する。同じ本文が既にあれば無視する（True を返したら新規保存）。"""
    content = (content or "").strip()
    if not content:
        return False
    try:
        with _db_lock:
            cur = _db_conn.execute(  # type: ignore[union-attr]
                "INSERT OR IGNORE INTO memories"
                " (content, about, source, hide_from, kind, happened_on, embedding, embed_dim, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (content, about, source, hide_from, kind, happened_on,
                 embedding, embed_dim, datetime.now(_JST).isoformat()),
            )
            _db_conn.commit()  # type: ignore[union-attr]
        return cur.rowcount > 0
    except Exception as e:
        logger.warning("memory save failed (non-fatal): %s", e)
        return False


def _fetch_memories_for_speaker(speaker: str | None, limit: int = 8) -> list[dict]:
    """話者に見せてよい記憶を新しい順に返す（プロンプト常時注入用・埋め込み不要）。

    speaker が特定できない場合は visible='all' のものだけに絞る。
    伝言の _filter_messages_for_speaker と同じ考え方で、誰に見せてよいかを守る。
    """
    sql = ("SELECT id, content, about, source, hide_from, kind, happened_on, created_at"
           " FROM memories WHERE ")
    params: list = []
    if speaker:
        # hide_from に名前が含まれていなければ見せる。本人についての記憶を上に。
        sql += "(hide_from = '' OR (',' || hide_from || ',') NOT LIKE ('%,' || ? || ',%')) "
        params.append(speaker)
        sql += "ORDER BY (about = ?) DESC, id DESC LIMIT ?"
        params.extend([speaker, limit])
    else:
        # 話者が分からないときは、隠すべき相手が指定された記憶は一切出さない
        sql += "hide_from = '' ORDER BY id DESC LIMIT ?"
        params.append(limit)
    try:
        with _db_lock:
            rows = _db_conn.execute(sql, params).fetchall()  # type: ignore[union-attr]
    except Exception as e:
        logger.warning("memory fetch failed (non-fatal): %s", e)
        return []
    return [
        {"id": r[0], "content": r[1], "about": r[2], "source": r[3],
         "hide_from": r[4], "kind": r[5], "happened_on": r[6], "created_at": r[7]}
        for r in rows
    ]


def _fetch_memories_with_embeddings(speaker: str | None) -> list[dict]:
    """検索対象の記憶を埋め込み付きで返す（recall ツール用）。"""
    sql = ("SELECT id, content, about, source, happened_on, created_at, embedding, embed_dim"
           " FROM memories WHERE embedding IS NOT NULL AND ")
    params: list = []
    if speaker:
        sql += "(hide_from = '' OR (',' || hide_from || ',') NOT LIKE ('%,' || ? || ',%'))"
        params.append(speaker)
    else:
        sql += "hide_from = ''"
    try:
        with _db_lock:
            rows = _db_conn.execute(sql, params).fetchall()  # type: ignore[union-attr]
    except Exception as e:
        logger.warning("memory embedding fetch failed (non-fatal): %s", e)
        return []
    return [
        {"id": r[0], "content": r[1], "about": r[2], "source": r[3],
         "happened_on": r[4], "created_at": r[5], "embedding": r[6], "embed_dim": r[7]}
        for r in rows
    ]


def _count_memories() -> dict:
    try:
        with _db_lock:
            total = _db_conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]  # type: ignore[union-attr]
            embedded = _db_conn.execute(  # type: ignore[union-attr]
                "SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL").fetchone()[0]
    except Exception:
        return {"total": 0, "embedded": 0}
    return {"total": total, "embedded": embedded}


def _delete_memory(memory_id: int) -> bool:
    with _db_lock:
        cur = _db_conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))  # type: ignore[union-attr]
        _db_conn.commit()  # type: ignore[union-attr]
    return cur.rowcount > 0


def _resolve_display_name(slack_user_id: str | None, fallback: str) -> str:
    """Slack user_id から family_members の呼び名を引く。未登録なら fallback を返す。"""
    if not slack_user_id or not _db_conn:
        return fallback
    with _db_lock:
        row = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT name FROM family_members WHERE slack_user_id = ?", (slack_user_id,)
        ).fetchone()
    return row[0] if row else fallback


def _record_slack_user(user_id: str, slack_name: str | None = None) -> None:
    """Slack ユーザーを slack_seen_users に upsert する。名前は判明した時点で更新。"""
    if not user_id or not _db_conn:
        return
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            """INSERT INTO slack_seen_users (slack_user_id, slack_name, last_seen_at)
               VALUES (?, ?, ?)
               ON CONFLICT(slack_user_id) DO UPDATE SET
                 slack_name   = COALESCE(excluded.slack_name, slack_name),
                 last_seen_at = excluded.last_seen_at""",
            (user_id, slack_name, now),
        )
        _db_conn.commit()


def _save_message(sender: str, recipient: str | None, content: str, sender_slack_id: str | None = None) -> int:
    with _db_lock:
        cur = _db_conn.execute(  # type: ignore[union-attr]
            "INSERT INTO messages (sender, sender_slack_id, recipient, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (sender, sender_slack_id, recipient, content, datetime.now(_JST).isoformat()),
        )
        _db_conn.commit()
        return cur.lastrowid  # type: ignore[return-value]


def _fetch_pending_messages() -> list[dict]:
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT id, sender, sender_slack_id, recipient, content FROM messages WHERE delivered_at IS NULL ORDER BY created_at",
        ).fetchall()
    return [{"id": r[0], "sender": r[1], "sender_slack_id": r[2], "recipient": r[3], "content": r[4]} for r in rows]


def _filter_messages_for_speaker(messages: list[dict], speaker: str | None) -> list[dict]:
    """宛先未設定（全員向け）の伝言と、話者名が recipient と一致する伝言だけを残す。

    話者が特定できていない場合（speaker=None）は、宛先付きの伝言を誤って
    無関係な人に届けないよう除外する。
    """
    def _matches(msg: dict) -> bool:
        recipient = (msg.get("recipient") or "").strip()
        if not recipient:
            return True
        return bool(speaker) and recipient == speaker.strip()
    return [m for m in messages if _matches(m)]


def _mark_message_delivered(message_id: int) -> None:
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE messages SET delivered_at = ? WHERE id = ?",
            (datetime.now(_JST).isoformat(), message_id),
        )
        _db_conn.commit()


def _get_previous_response_id(session_key: str) -> str | None:
    with _db_lock:
        row = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT response_id FROM llm_sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        return row[0] if row else None


def _save_response_id(session_key: str, response_id: str) -> None:
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            """
            INSERT INTO llm_sessions (session_key, backend, response_id, updated_at)
            VALUES (?, 'openai', ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET
                response_id = excluded.response_id,
                backend     = excluded.backend,
                updated_at  = excluded.updated_at
            """,
            (session_key, response_id, now),
        )
        _db_conn.commit()  # type: ignore[union-attr]


@dataclass
class _SessionData:
    response_id: str | None
    char_count_in: int
    char_count_out: int
    summary: str | None
    updated_at: str | None = None


def _get_session_data(session_key: str) -> "_SessionData":
    with _db_lock:
        row = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT response_id, char_count_in, char_count_out, summary, updated_at"
            " FROM llm_sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if row:
            return _SessionData(
                response_id=row[0],
                char_count_in=row[1] or 0,
                char_count_out=row[2] or 0,
                summary=row[3],
                updated_at=row[4],
            )
        return _SessionData(response_id=None, char_count_in=0, char_count_out=0, summary=None)


def _save_session(
    session_key: str,
    response_id: str | None,
    char_count_in: int,
    char_count_out: int,
    summary: str | None,
) -> None:
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            """
            INSERT INTO llm_sessions
                (session_key, backend, response_id, char_count_in, char_count_out, summary, updated_at)
            VALUES (?, 'openai', ?, ?, ?, ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET
                response_id    = excluded.response_id,
                backend        = excluded.backend,
                char_count_in  = excluded.char_count_in,
                char_count_out = excluded.char_count_out,
                summary        = excluded.summary,
                updated_at     = excluded.updated_at
            """,
            (session_key, response_id, char_count_in, char_count_out, summary, now),
        )
        _db_conn.commit()  # type: ignore[union-attr]


# 自前の履歴を何日分残すか（読むのは今日の分だけ。消すのは書き込みのついで）
_LLM_HISTORY_KEEP_DAYS = 3


def _append_llm_history(session_key: str, role: str, content: str) -> None:
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=_LLM_HISTORY_KEEP_DAYS)).isoformat()
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "INSERT INTO llm_history (session_key, role, content, created_at) VALUES (?, ?, ?, ?)",
            (session_key, role, content, now.isoformat()),
        )
        _db_conn.execute("DELETE FROM llm_history WHERE created_at < ?", (cutoff,))  # type: ignore[union-attr]
        _db_conn.commit()  # type: ignore[union-attr]


def _fetch_llm_history(session_key: str, since_utc_iso: str, limit: int) -> list[dict]:
    """since 以降の履歴を古い順に。limit を超える分は古い方から落とす。"""
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT id, role, content FROM llm_history"
            " WHERE session_key = ? AND created_at >= ? ORDER BY id DESC LIMIT ?",
            (session_key, since_utc_iso, limit),
        ).fetchall()
    return [{"id": r[0], "role": r[1], "content": r[2]} for r in reversed(rows)]


def _delete_llm_history(session_key: str, upto_id: int) -> None:
    """要約し終えた分を消す（要約の最中に増えた行は残す）。"""
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "DELETE FROM llm_history WHERE session_key = ? AND id <= ?", (session_key, upto_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]


async def _summarize_and_reset_session(session_key: str, previous_response_id: str) -> None:
    """Responses API で会話を要約し、セッションをリセットする。
    次回リクエスト時にサマリをコンテキストとして注入するため DB に保存する。
    """
    # Lazy lookup of _http_client from main to avoid circular import
    main_mod = sys.modules.get("main")
    _http_client = getattr(main_mod, "_http_client", None) if main_mod else None
    if _http_client is None:
        logger.warning("_summarize_and_reset_session: _http_client not available")
        return

    url = OPENAI_RESPONSES_BASE_URL.rstrip("/") + "/responses"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENAI_API_KEY}",
    }
    # 要約はツールも使わない単純な生成なので、通知用の安いモデルがあればそれを使う
    summary_model = (
        _get_setting("openai_responses_model_notify", "")
        or _get_setting("openai_responses_model", "")
        or OPENAI_RESPONSES_MODEL
    )
    payload = {
        "model": summary_model,
        "previous_response_id": previous_response_id,
        "input": (
            "これまでの会話を日本語で要約してください。"
            "重要な情報（タスク、約束、ユーザーの好み、進行中のトピック、決定事項）を含め、"
            "次回の会話で文脈として使えるように簡潔にまとめてください。"
        ),
        "max_output_tokens": SESSION_SUMMARY_MAX_TOKENS,
    }
    try:
        resp = await _http_client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        summary = data.get("output_text") or ""
        if not summary:
            for item in data.get("output", []):
                for content in item.get("content", []):
                    if content.get("type") == "output_text":
                        summary = content["text"]
                        break
                if summary:
                    break
    except Exception as e:
        logger.error("Session summarization failed: session_key=%s error=%s", session_key, e)
        return

    # リセット: response_id をクリア、文字数カウンタをサマリの長さで初期化
    summary_len = len(summary)
    _save_session(
        session_key=session_key,
        response_id=None,
        char_count_in=summary_len,
        char_count_out=0,
        summary=summary,
    )
    logger.info(
        "Session summarized and reset: session_key=%s summary_len=%d",
        session_key, summary_len,
    )


def _save_ingest_metrics(
    *,
    request_id: str,
    mode: str,
    transcript_chars: int,
    reply_chars: int,
    stt_ms: int,
    llm_ms: int,
    voicevox_ms: int,
    mqtt_ms: int | None,
    total_ms: int,
    stt_only_ms: int | None = None,
    speaker_id_ms: int | None = None,
    upload_ms: int | None = None,
    audio_bytes: int | None = None,
    transport: str | None = None,
) -> None:
    """/ingest-audio の各ステージ所要時間を記録する（直近 5000 件を保持）。"""
    now = datetime.now(_JST)
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "INSERT INTO ingest_audio_metrics"
            " (request_id, ts_ms, mode, transcript_chars, reply_chars,"
            "  stt_ms, llm_ms, voicevox_ms, mqtt_ms, total_ms, created_at,"
            "  stt_only_ms, speaker_id_ms, upload_ms, audio_bytes, transport)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                request_id, int(now.timestamp() * 1000), mode,
                transcript_chars, reply_chars,
                stt_ms, llm_ms, voicevox_ms, mqtt_ms, total_ms,
                now.isoformat(),
                stt_only_ms, speaker_id_ms, upload_ms, audio_bytes, transport,
            ),
        )
        _db_conn.execute(
            "DELETE FROM ingest_audio_metrics WHERE id NOT IN"
            " (SELECT id FROM ingest_audio_metrics ORDER BY id DESC LIMIT 5000)"
        )
        _db_conn.commit()  # type: ignore[union-attr]


def _fetch_ingest_metrics(hours: int) -> list[dict]:
    cutoff_ms = int((datetime.now(_JST) - timedelta(hours=hours)).timestamp() * 1000)
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT ts_ms, mode, transcript_chars, reply_chars,"
            "       stt_ms, llm_ms, voicevox_ms, mqtt_ms, total_ms,"
            "       stt_only_ms, speaker_id_ms, upload_ms, audio_bytes, transport"
            " FROM ingest_audio_metrics WHERE ts_ms >= ? ORDER BY ts_ms ASC",
            (cutoff_ms,),
        ).fetchall()
    return [
        {
            "ts_ms": r[0], "mode": r[1],
            "transcript_chars": r[2], "reply_chars": r[3],
            "stt_ms": r[4], "llm_ms": r[5], "voicevox_ms": r[6],
            "mqtt_ms": r[7], "total_ms": r[8],
            "stt_only_ms": r[9], "speaker_id_ms": r[10],
            "upload_ms": r[11], "audio_bytes": r[12], "transport": r[13],
        }
        for r in rows
    ]


def _save_location_history(
    *,
    lat: float,
    lon: float,
    title: str,
    pref: str,
    source: str,
    distance_from_home_km: float | None,
    is_away: bool | None,
) -> int:
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        cur = _db_conn.execute(  # type: ignore[union-attr]
            "INSERT INTO location_history"
            " (lat, lon, title, pref, source, distance_from_home_km, is_away, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                lat, lon, title, pref, source,
                distance_from_home_km,
                None if is_away is None else int(is_away),
                now,
            ),
        )
        _db_conn.commit()  # type: ignore[union-attr]
        return cur.lastrowid  # type: ignore[return-value]


def _fetch_location_history(limit: int = 200) -> list[dict]:
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT id, lat, lon, title, pref, source, distance_from_home_km, is_away, created_at"
            " FROM location_history ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "id": r[0], "lat": r[1], "lon": r[2], "title": r[3], "pref": r[4],
            "source": r[5], "distance_from_home_km": r[6],
            "is_away": None if r[7] is None else bool(r[7]),
            "created_at": r[8],
        }
        for r in rows
    ]


def _get_active_trip() -> dict | None:
    """終了していない（ended_at IS NULL）旅行があれば返す。"""
    with _db_lock:
        row = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT id, title, started_at, ended_at, max_distance_km, updated_at"
            " FROM trips WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1",
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "title": row[1], "started_at": row[2],
        "ended_at": row[3], "max_distance_km": row[4], "updated_at": row[5],
    }


def _start_trip(title: str, max_distance_km: float) -> int:
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        cur = _db_conn.execute(  # type: ignore[union-attr]
            "INSERT INTO trips (title, started_at, ended_at, max_distance_km, updated_at)"
            " VALUES (?, ?, NULL, ?, ?)",
            (title, now, max_distance_km, now),
        )
        _db_conn.commit()  # type: ignore[union-attr]
        return cur.lastrowid  # type: ignore[return-value]


def _update_trip_progress(trip_id: int, max_distance_km: float) -> None:
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE trips SET max_distance_km = MAX(max_distance_km, ?), updated_at = ? WHERE id = ?",
            (max_distance_km, now, trip_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]


def _end_trip(trip_id: int) -> None:
    now = datetime.now(_JST).isoformat()
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE trips SET ended_at = ?, updated_at = ? WHERE id = ?",
            (now, now, trip_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]


def _fetch_trips(limit: int = 50) -> list[dict]:
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT id, title, started_at, ended_at, max_distance_km, updated_at"
            " FROM trips ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "id": r[0], "title": r[1], "started_at": r[2],
            "ended_at": r[3], "max_distance_km": r[4], "updated_at": r[5],
        }
        for r in rows
    ]


# ─── キャプチャ（写真・音声） ──────────────────────────────────────────────

_CAPTURE_COLS = (
    "id, kind, device_id, path, content_type, bytes, captured_at, source,"
    " request_id, trigger, caption, keep_until, memory_id, deleted_at"
)


def _capture_row(r) -> dict:
    return {
        "id": r[0], "kind": r[1], "device_id": r[2], "path": r[3],
        "content_type": r[4], "bytes": r[5], "captured_at": r[6], "source": r[7],
        "request_id": r[8], "trigger": r[9], "caption": r[10],
        "keep_until": r[11], "memory_id": r[12], "deleted_at": r[13],
    }


def _save_capture(
    *,
    capture_id: str,
    kind: str,
    path: str,
    content_type: str,
    size_bytes: int,
    captured_at: str,
    device_id: str = "",
    source: str = "",
    request_id: str = "",
    trigger: str = "",
    keep_until: str | None = None,
) -> None:
    """撮ったものを1件記録する。keep_until が None なら記憶（ずっと残す）。"""
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            f"INSERT INTO captures ({_CAPTURE_COLS})"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (capture_id, kind, device_id, path, content_type, size_bytes, captured_at,
             source, request_id, trigger, "", keep_until, None, None),
        )
        _db_conn.commit()  # type: ignore[union-attr]


def _fetch_captures(
    *, limit: int = 60, kind: str = "", keep: str = "", include_deleted: bool = False,
) -> list[dict]:
    """新しい順に返す。keep は "permanent"（記憶）か "temp"（一時保存）で絞る。"""
    sql = f"SELECT {_CAPTURE_COLS} FROM captures WHERE 1=1"
    params: list = []
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    if keep == "permanent":
        sql += " AND keep_until IS NULL"
    elif keep == "temp":
        sql += " AND keep_until IS NOT NULL"
    sql += " ORDER BY captured_at DESC LIMIT ?"
    params.append(limit)
    with _db_lock:
        rows = _db_conn.execute(sql, params).fetchall()  # type: ignore[union-attr]
    return [_capture_row(r) for r in rows]


def _get_capture(capture_id: str) -> dict | None:
    with _db_lock:
        row = _db_conn.execute(  # type: ignore[union-attr]
            f"SELECT {_CAPTURE_COLS} FROM captures WHERE id = ?", (capture_id,),
        ).fetchone()
    return _capture_row(row) if row else None


def _set_capture_keep_until(capture_id: str, keep_until: str | None) -> bool:
    """保持期限を変える。None を渡すと記憶（ずっと残す）になる。"""
    with _db_lock:
        cur = _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE captures SET keep_until = ? WHERE id = ? AND deleted_at IS NULL",
            (keep_until, capture_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]
    return cur.rowcount > 0


def _set_capture_caption(capture_id: str, caption: str) -> None:
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE captures SET caption = ? WHERE id = ?", (caption, capture_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]


def _link_capture_memory(capture_id: str, memory_id: int) -> None:
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE captures SET memory_id = ? WHERE id = ?", (memory_id, capture_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]


def _mark_capture_deleted(capture_id: str) -> None:
    """実体を消したあとに呼ぶ。行は残して「いつ消えたか」を辿れるようにする。"""
    with _db_lock:
        _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE captures SET deleted_at = ? WHERE id = ?",
            (datetime.now(_JST).isoformat(), capture_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]


def _fetch_expired_captures(now_iso: str) -> list[dict]:
    """保持期限を過ぎた一時保存。記憶（keep_until IS NULL）は必ず除く。"""
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            f"SELECT {_CAPTURE_COLS} FROM captures"
            " WHERE deleted_at IS NULL AND keep_until IS NOT NULL AND keep_until <= ?",
            (now_iso,),
        ).fetchall()
    return [_capture_row(r) for r in rows]


def _count_captures() -> dict:
    with _db_lock:
        row = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT"
            " SUM(deleted_at IS NULL),"
            " SUM(deleted_at IS NULL AND keep_until IS NULL),"
            " SUM(deleted_at IS NULL AND keep_until IS NOT NULL),"
            " SUM(CASE WHEN deleted_at IS NULL THEN bytes ELSE 0 END)"
            " FROM captures"
        ).fetchone()
    return {
        "total": row[0] or 0, "permanent": row[1] or 0,
        "temp": row[2] or 0, "bytes": row[3] or 0,
    }


# ─── 話者識別の記録 ──────────────────────────────────────────────────────────

_SPEAKER_LOG_COLS = (
    "id, request_id, created_at, candidate, score, second_name, second_score, margin,"
    " accepted, threshold_bridge, threshold_service, speech_sec, elapsed_ms, reason,"
    " scores_json, actual_speaker"
)


def _save_speaker_id_log(
    *,
    request_id: str = "",
    candidate: str | None,
    score: float | None,
    second_name: str | None = None,
    second_score: float | None = None,
    accepted: bool,
    threshold_bridge: float | None = None,
    threshold_service: float | None = None,
    speech_sec: float | None = None,
    elapsed_ms: int | None = None,
    reason: str | None = None,
    scores_json: str | None = None,
) -> None:
    """識別の結果を1件記録する。失敗しても呼び出し元を巻き込まない。"""
    margin = None
    if score is not None and second_score is not None:
        margin = round(score - second_score, 4)
    try:
        with _db_lock:
            _db_conn.execute(  # type: ignore[union-attr]
                f"INSERT INTO speaker_id_log ({_SPEAKER_LOG_COLS.replace('id, ', '', 1)})"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, datetime.now(_JST).isoformat(), candidate, score,
                 second_name, second_score, margin, accepted, threshold_bridge,
                 threshold_service, speech_sec, elapsed_ms, reason, scores_json, None),
            )
            _db_conn.execute(
                "DELETE FROM speaker_id_log WHERE id NOT IN"
                " (SELECT id FROM speaker_id_log ORDER BY id DESC LIMIT 5000)"
            )
            _db_conn.commit()  # type: ignore[union-attr]
    except Exception as e:
        logger.warning("話者識別の記録に失敗（判定には影響しません）: %s", e)


def _fetch_speaker_id_log(days: int = 30, limit: int = 1000) -> list[dict]:
    since = (datetime.now(_JST) - timedelta(days=days)).isoformat()
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            f"SELECT {_SPEAKER_LOG_COLS} FROM speaker_id_log"
            " WHERE created_at >= ? ORDER BY id DESC LIMIT ?",
            (since, limit),
        ).fetchall()
    keys = [k.strip() for k in _SPEAKER_LOG_COLS.split(",")]
    return [dict(zip(keys, r)) for r in rows]


def _set_speaker_id_actual(log_id: int, actual_speaker: str | None) -> bool:
    """「実際は誰だったか」を後から付ける（しきい値を評価するための正解ラベル）。"""
    with _db_lock:
        cur = _db_conn.execute(  # type: ignore[union-attr]
            "UPDATE speaker_id_log SET actual_speaker = ? WHERE id = ?",
            (actual_speaker, log_id),
        )
        _db_conn.commit()  # type: ignore[union-attr]
    return cur.rowcount > 0


# ─── 家族の関係 ──────────────────────────────────────────────────────────────

# relation の向き:
#   向きあり … parent（from が親、to が子）、grandparent（from が祖父母、to が孫）
#   向きなし … spouse / sibling / relative（同じ組を二重に持たないよう、
#              保存時に id の小さい方を from にそろえる）
# 祖父母は親を2回たどれば出せるが、間の人が登録されていないこともあるので別に持つ。
_RELATIONS = ("parent", "grandparent", "spouse", "sibling", "relative")
_UNDIRECTED = ("spouse", "sibling", "relative")


def _fetch_family_relations() -> list[dict]:
    with _db_lock:
        rows = _db_conn.execute(  # type: ignore[union-attr]
            "SELECT r.id, r.from_id, r.to_id, r.relation, a.name, b.name"
            " FROM family_relations r"
            " JOIN family_members a ON a.id = r.from_id"
            " JOIN family_members b ON b.id = r.to_id"
            " ORDER BY r.id"
        ).fetchall()
    return [
        {"id": r[0], "from_id": r[1], "to_id": r[2], "relation": r[3],
         "from_name": r[4], "to_name": r[5]}
        for r in rows
    ]


def _save_family_relation(from_id: int, to_id: int, relation: str) -> int | None:
    """関係を1件足す。すでに同じものがあれば None を返す。"""
    if relation not in _RELATIONS:
        raise ValueError(f"relation は {_RELATIONS} のいずれかです: {relation!r}")
    if from_id == to_id:
        raise ValueError("同じ人どうしの関係は作れません")
    if relation in _UNDIRECTED and from_id > to_id:
        from_id, to_id = to_id, from_id      # 向きなしの関係は順序をそろえる
    with _db_lock:
        cur = _db_conn.execute(  # type: ignore[union-attr]
            "INSERT OR IGNORE INTO family_relations (from_id, to_id, relation, created_at)"
            " VALUES (?,?,?,?)",
            (from_id, to_id, relation, datetime.now(_JST).isoformat()),
        )
        _db_conn.commit()  # type: ignore[union-attr]
    return cur.lastrowid if cur.rowcount else None


def _delete_family_relation(relation_id: int) -> bool:
    with _db_lock:
        cur = _db_conn.execute(  # type: ignore[union-attr]
            "DELETE FROM family_relations WHERE id = ?", (relation_id,))
        _db_conn.commit()  # type: ignore[union-attr]
    return cur.rowcount > 0
