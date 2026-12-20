# Discord Bot

Giveaway（抽選）・Ticket（問い合わせ管理）・Role（リアクションロール）・Discord OAuth2認証を統合したPython製Discord Botです。

**起動コマンドは従来どおり `python bot.py` です。** このコマンドでDiscord BotとFastAPI認証Webサーバーを同一プロセス内で起動します。

## 機能

### Giveaway
- `/giveaway create`：リアクション参加型の抽選を作成
- `/giveaway end`：抽選を手動終了
- `/giveaway reroll`：終了済み抽選を再抽選（過去の当選者は除外）
- 🎉リアクションで参加し、外すと辞退
- 締切時に参加者を取得してランダム抽選
- `data/giveaways.json` に保存し、再起動後に締切タイマーを復元

### Role（リアクションロール）
- `/role-panel-create`：ロール選択パネルを作成
- `/role-panel-add`：パネルに絵文字とロールの組み合わせを登録
- `/role-panel-remove`：登録済みの組み合わせを削除
- リアクション追加でロール付与、削除でロール解除
- Unicode絵文字・サーバー絵文字に対応
- `data/reaction_roles.json` に設定を保存し、再起動後も復元

### Ticket
- `/ticket-panel`：チケット作成パネルを設置
- ボタンで問い合わせチャンネルを作成
- 作成者とモデレーターロールのみ閲覧可能
- `/ticket-close` またはチケット内ボタンでクローズ
- 再起動後もパネルとボタンが動作
- チケットを閉じるとチャンネルは5秒後に削除

### Verification（Discord OAuth2認証）
- `/認証パネル`：認証リンク付きパネルを設置（サーバー管理権限が必要）
- Discord公式OAuth2で本人確認（`identify email guilds.join`）
- OAuth2のstateはSHA-256ハッシュで保存し、10分で期限切れ・一回限りで消費
- アクセストークンはAES-256-GCMで暗号化してSQLiteに保存
- Botがジョブキューをポーリングし、認証ユーザーをサーバーへ追加
- 認証済みロールを自動付与
- 最大5回の再試行、2分のジョブlease、失敗時のトークン消去
- 内部APIはBearer secretで保護し、レート制限を適用
- 認証ページ・完了ページは `web/public/` に配置

## 必要環境
- Python 3.10以上
- Discord Bot（discord.py 2.x）
- FastAPI / Uvicorn / aiohttp / httpx / cryptography

## セットアップ

```bash
git clone https://github.com/walnut1210/Discord-bot.git
cd Discord-bot
python -m venv .venv
```

Windows：
```powershell
.venv\Scripts\activate
```

macOS / Linux：
```bash
source .venv/bin/activate
```

依存関係をインストールします。

```bash
python -m pip install -r requirements.txt
```

`.env.example` を `.env` にコピーし、すべての必須値を設定してください。

## 認証機能の設定

### 1. Discord Developer Portal
[Discord Developer Portal](https://discord.com/developers/applications) で、既存Botと同じApplicationのOAuth2情報を使用します。

- `DISCORD_CLIENT_ID`：Application ID
- `DISCORD_CLIENT_SECRET`：OAuth2 Client Secret
- OAuth2 Redirect URI：`https://YOUR-WEB-DOMAIN/auth/callback`

Redirect URIは `VERIFY_REDIRECT_URI` と完全一致させてください（末尾のスラッシュも含めて一致が必要です）。

OAuth2で要求するユーザー権限は `identify`、`email`、`guilds.join` です。Botは認証対象サーバーに参加させ、認証済みロールより上位のロールを持たせてください。

### 2. 環境変数

| 変数 | 説明 |
| --- | --- |
| `DISCORD_TOKEN` | Discord Bot Token |
| `MOD_ROLE_ID` | チケット対応ロールのID |
| `TICKET_CATEGORY_ID` | チケット作成先カテゴリID |
| `GIVEAWAY_EMOJI` | 参加リアクション（任意、初期値 🎉） |
| `GUILD_ID` | slash commandを先行登録するサーバーID（任意） |
| `VERIFY_GUILD_ID` | 認証対象サーバーID（未指定なら `GUILD_ID` を使用） |
| `VERIFIED_ROLE_ID` | 認証成功時に付与するロールID |
| `VERIFY_BASE_URL` | 認証サイトの公開HTTPS URL |
| `VERIFY_REDIRECT_URI` | `VERIFY_BASE_URL/auth/callback` |
| `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET` | Discord OAuth2資格情報 |
| `VERIFY_BOT_API_SECRET` | WebとBot間の内部API共有秘密鍵（32文字以上） |
| `VERIFY_JOB_ENCRYPTION_KEY` | AES-256-GCM鍵（32バイトを表す64桁の16進数） |
| `VERIFY_WEBHOOK_URL` | 成功通知Webhook（任意） |
| `VERIFY_WEB_PORT` | Webサーバーの待受ポート（未指定ならホスティング側の `PORT`、それもなければ3000） |
| `VERIFY_INTERNAL_API_URL` | BotからWeb APIへの内部接続先（未指定ならlocalhostとWeb待受ポートから自動決定） |
| `VERIFY_POLL_INTERVAL_MS` | ジョブ確認間隔（2,000〜60,000ms） |
| `TRUST_PROXY_HOPS` | 信頼するリバースプロキシの段数（直結なら0） |
| `VERIFY_TRUSTED_PROXY_IPS` | Uvicornが転送ヘッダーを信頼するプロキシIP |
| `VERIFY_DATABASE_PATH` | 認証SQLite DBの保存先 |

秘密鍵はそれぞれ別々に生成してください。

```bash
# 内部API共有秘密鍵
python -c "import secrets; print(secrets.token_urlsafe(48))"

# AES-256-GCM鍵（64桁のhex）
python -c "import secrets; print(secrets.token_hex(32))"
```

生成した値を `.env` に設定し、GitHubへコミットしないでください。

### 3. Web公開・HTTPS
OAuth2のRedirect URIはHTTPS必須です。アプリは `VERIFY_WEB_HOST` / `VERIFY_WEB_PORT` で待ち受け、TLS終端はCaddy・Nginx・ホスティングサービスなどのリバースプロキシで行ってください。

- 公開URL：`https://YOUR-WEB-DOMAIN`
- リバースプロキシからアプリ：例 `http://127.0.0.1:3000`
- Botの内部API：`VERIFY_INTERNAL_API_URL=http://127.0.0.1:3000`

リバースプロキシを使う場合だけ `TRUST_PROXY_HOPS` を実際の構成に合わせて設定します。信頼できないプロキシを指定しないでください。Uvicornの転送ヘッダー信頼先は `VERIFY_TRUSTED_PROXY_IPS` で指定します。

### 4. Discord Bot権限
必要な権限：
- View Channels / Send Messages / Embed Links
- Add Reactions / Read Message History
- Manage Channels（チケット用）
- Manage Roles（リアクションロール・認証ロール用）

認証済みロールはBotの最高位ロールより下に配置してください。BotのOAuth2招待URLには `bot` と `applications.commands` のScopeを指定します。

Privileged Gateway Intents（Server Members、Message Content、Presence）は不要です。

## 起動

```bash
python bot.py
```

Botと認証Webの両方が起動します。ホスティング環境では、`data/` が再起動後も保持される永続ストレージを使用してください。

## コマンド
- `/giveaway create`
- `/giveaway end`
- `/giveaway reroll`
- `/ticket-panel`
- `/ticket-close`
- `/role-panel-create`
- `/role-panel-add`
- `/role-panel-remove`
- `/認証パネル`

## データとプライバシー
- Giveaway：`data/giveaways.json`
- Reaction Role：`data/reaction_roles.json`
- Verification：`data/verification.sqlite`

認証DBにはDiscordユーザーID・ユーザー名・メールアドレス・認証日時・接続元IPアドレスと、処理中ジョブの暗号化アクセストークンが保存されます。完了・最終失敗時にはアクセストークンを消去しますが、ユーザー情報の保存期間は自動設定していません。運用者は利用目的・保存期間・削除方法を利用者へ事前に説明し、不要になった記録を削除してください。Webhook通知にもメールアドレスとIPアドレスが含まれます。必要がなければ `VERIFY_WEBHOOK_URL` を空欄にしてください。

## ライセンス・移植元
既存Discord-botのMITライセンスを維持しています。認証機能の移植元であるVerify-bot / Verify-webはApache License 2.0で公開されているため、そのライセンス文を `THIRD_PARTY_LICENSES/Apache-2.0.txt` に同梱しています。認証機能のPython実装はJavaScript版の動作をPythonへ移植したものです。

## License
[MIT License](LICENSE)
