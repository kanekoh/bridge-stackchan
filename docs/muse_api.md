# Muse 連携 API

Muse（家族が使う Meta AI のエージェント）が、Bridge Stack-chan と依頼・知らせをやり取りするための窓口。
Muse は Webhook を受けられないので、**Muse から取りに来る（ポーリング）**形にしている。

- 家族 → Muse: 依頼は Bridge の画面（`/ui/muse`）で登録する。Muse は `GET /api/muse/requests` で取りに来る
- Muse → 家族: `POST /api/muse/messages` で伝言を置く。スタックちゃんが会話のあとに「そういえば、Muse から…」と伝える
- 見張る対象: 名前と条件は Muse が書く。家族は画面で「みる／みない」を切り替える

## 接続

| 項目 | 値 |
|--|--|
| ベース URL | `https://stackchan-muse.kaneko-ke.uk` |
| 通るパス | `/api/muse/` で始まるものだけ（それ以外は届かない） |
| ヘッダー（3つとも必須） | `CF-Access-Client-Id: <サービストークンの ID>`<br>`CF-Access-Client-Secret: <サービストークンの Secret>`<br>`Authorization: Bearer <MUSE_API_TOKEN>` |
| 形式 | JSON（`Content-Type: application/json`）。時刻は ISO 8601（日本時間） |

家のネットワークには入らない（Tailscale は使わない）。Cloudflare のヘッダーがなければ 403、Bearer が違えば 401。

## 状態確認

### `GET /api/muse/status`

生存確認を兼ねる。

```json
{
  "online": true,
  "now": "2026-12-06T10:15:00+09:00",
  "requests": {"unconfirmed": 2, "in_progress": 1},
  "messages_pending": 3,
  "targets_watching": 4,
  "last_muse_access": "2026-12-06T10:15:00+09:00"
}
```

- `requests.unconfirmed` — 未確認の依頼の数（まだ Muse が手を付けていない）
- `requests.in_progress` — 処理中の依頼の数
- `messages_pending` — Muse の伝言のうち、スタックちゃんがまだ家族に伝えていないもの
- `targets_watching` — 「みる」になっている対象の数
- `last_muse_access` — Muse が最後に来た時刻（この呼び出しを含む）

## 依頼

状態は4つ。

| 値 | 意味 | 誰が変える |
|--|--|--|
| `unconfirmed` | 未確認 | 画面で登録した直後 |
| `in_progress` | 処理中 | Muse |
| `done` | 完了 | Muse |
| `cancelled` | キャンセル | 画面または Muse |

進められる向き: `unconfirmed` → `in_progress` / `done` / `cancelled`、`in_progress` → `done` / `cancelled`。
**`done` と `cancelled` は終わりで、そこからは動かない。**

### `GET /api/muse/requests?status=unconfirmed,in_progress`

`status` はカンマ区切り。省略すると `unconfirmed,in_progress`（まだ終わっていないもの）。`all` で全部。新しい順。

```json
[
  {
    "no": 12,
    "content": "来月の地元のイベントを調べて",
    "requested_by": "えり",
    "status": "unconfirmed",
    "result": null,
    "created_at": "2026-12-06T09:00:00+09:00",
    "updated_at": "2026-12-06T09:00:00+09:00",
    "updated_by": "ui"
  }
]
```

`no` が依頼番号。`requested_by` は頼んだ人（`null` なら指定なし）。

### `GET /api/muse/requests/{no}`

1件だけ。なければ 404。

### `PATCH /api/muse/requests/{no}`

```json
{"status": "in_progress"}
{"status": "done", "result": "3件見つけた。詳しくは伝言で"}
```

- `result` は任意（1000字まで）。画面に表示される。家族に伝えたいことは別に伝言で送る
- **409**: 進めてはいけない状態のとき（例: 画面でキャンセルされた依頼を `in_progress` にしようとした）。
  `detail.status` に今の状態が入るので、Muse はそれに合わせる
  ```json
  {"detail": {"message": "依頼 12 は cancelled なので in_progress にできません", "status": "cancelled"}}
  ```

## 伝言（Muse → 家族）

### `POST /api/muse/messages`

2種類。**同じ組を2回送っても、2つ目は登録されない**（送り直しても安全）。

**依頼への返事** — 組は「依頼番号＋種類」。宛先の既定は頼んだ人（頼んだ人の指定がなければ全員）。

```json
{"request_no": 12, "kind": "完了", "content": "来月のイベントを3つ見つけたよ"}
```

**ウォッチの知らせ** — 組は「対象＋出来事の識別子」。宛先の既定は家族全員。

```json
{"target": "linear-ride", "event_id": "2027-01-lottery", "content": "リニア体験乗車の抽選が始まったよ"}
```

| 項目 | 説明 |
|--|--|
| `content` | 伝えること（500字まで）。スタックちゃんが自分の口調に直して話す |
| `request_no` + `kind` | 依頼への返事のとき。`kind` は「途中経過」「完了」など（40字まで）。種類が違えば別の伝言になる |
| `target` + `event_id` | ウォッチの知らせのとき。`target` は対象の key |
| `to` | 宛先を変えたいときだけ。家族の名前（いない名前は 400） |

応答: 新しく登録したら **201**、同じ組がすでにあれば **200** で `duplicate: true`（同じ `message_id` が返る）。

```json
{"message_id": 57, "duplicate": false, "dedupe_key": "req:12:完了", "recipient": "えり"}
```

宛先付きの伝言は、話者識別でその人だとわかったときだけ伝える（ほかの家族には言わない）。

## 見張る対象

### `GET /api/muse/targets?watch=true`

`watch=true` で「みる」だけ。省略すると全部（`watch` の値付き）。**`watch: false` の対象は見張らない。**

```json
[
  {
    "key": "linear-ride",
    "name": "リニア体験乗車",
    "conditions": "抽選の受付開始を知らせる",
    "watch": true,
    "source": "muse",
    "created_at": "2026-12-06T09:00:00+09:00",
    "updated_at": "2026-12-06T09:00:00+09:00"
  }
]
```

`source: "ui"` は家族が画面で名前だけ足したもの（`conditions` が `null`）。条件は家族と話して決め、Muse が同じ key に書く。

### `PUT /api/muse/targets/{key}`

対象を書く（なければ作る）。key は英数字と `.` `_` `-` で64文字まで。新しく作ったら 201、書き直したら 200。

```json
{"name": "リニア体験乗車", "conditions": "抽選の受付開始を知らせる"}
```

**「みる／みない」はここでは変わらない**（家族が画面で決める）。新しく作った対象は「みる」から始まる。

### `DELETE /api/muse/targets/{key}`

対象を消す（終わったイベントなど）。204、なければ 404。

## エラーのまとめ

| コード | 意味 |
|--|--|
| 400 | 中身が足りない・おかしい（組がない、知らない宛先、key の形式など） |
| 401 | Bearer トークンが違う |
| 403 | Cloudflare のヘッダーがない・違う（Bridge まで届いていない） |
| 404 | 依頼・対象がない |
| 409 | 依頼をその状態に進められない（`detail.status` が今の状態） |
| 422 | 項目の型や値が違う（`status` に知らない値など） |
| 503 | Bridge 側でトークンが未設定 |

---

## Bridge 側の設定（家族がやること）

1. **Bridge のトークン**: ラズパイの `.env` に `MUSE_API_TOKEN=<長いランダム文字列>`（例: `openssl rand -hex 32`）を足し、`./start.sh` で作り直す
2. **Cloudflare のサービストークン**: Zero Trust → Access → Service Auth → Service Tokens → Create。名前は `muse`。
   Client ID と Secret は**作った直後にしか表示されない**ので控える
3. **Access のアプリケーション**（ホスト名を公開する前に作る）: Access → Applications → Add → Self-hosted
   - ドメイン: `stackchan-muse.kaneko-ke.uk`
   - ポリシー: Action を **Service Auth**、Include に Service Token = `muse`。ほかのポリシーは足さない（ブラウザでログインできる道を作らない）
4. **Tunnel のホスト名**: Networks → Tunnels → `stackchan` → Public Hostname → Add
   - サブドメイン `stackchan-muse`、ドメイン `kaneko-ke.uk`
   - Path: `^/api/muse/`（**正規表現**。`api/muse/*` のように書くと意図しない範囲まで通る）
   - Service: `http://localhost:8000`
5. **DNS**: ホスト名を足したあと、DNS → Records に `stackchan-muse` の CNAME（`<tunnel>.cfargotunnel.com`、プロキシ ON）があるか確かめる
6. **確かめる**（家の外から）
   - ヘッダーなし → 403
   - Cloudflare の2つだけ → 401
   - 3つとも → `GET /api/muse/status` が 200
   - `https://stackchan-muse.kaneko-ke.uk/api/admin/muse/overview` → 届かない（家の画面用の API は Muse のホスト名から見えない）
7. Muse に、ベース URL・サービストークンの ID と Secret・`MUSE_API_TOKEN` を渡す

止めたいときは、Cloudflare でサービストークンを消すか、`.env` の `MUSE_API_TOKEN` を変えて再起動する。
