# 環境變數

正式環境的變數放在 Railway。本機開發時放在 `.env`，範本見 `.env.example`。Token、密碼和 API 金鑰都不要提交到 Git。

## 必填

| 變數 | 說明 |
| --- | --- |
| `DISCORD_TOKEN` | Discord Bot Token |
| `MYSQLHOST` `MYSQLPORT` `MYSQLUSER` `MYSQLPASSWORD` `MYSQLDATABASE` | MySQL 連線資料；也可以改用 `MYSQL_URL` 或 `DATABASE_URL` |

## 小咪的 AI 聊天

沒有設定 `ANTHROPIC_API_KEY` 時不會啟用。

| 變數 | 預設 | 說明 |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | | Claude API 金鑰 |
| `AI_CHAT_ENABLED` | `true` | 總開關 |
| `AI_CHAT_CHANNEL_IDS` | | 允許聊天的頻道 |
| `AI_CHAT_OWNER_IDS` | 內建預設主人 ID | 小咪的主人（逗號分隔使用者 ID，未設時使用 `chat.py` 內建預設值） |
| `AI_CHAT_PERSONA` | `data/ai_persona.md` | 小咪的角色設定；也可以用 `AI_CHAT_PERSONA_FILE` 指定檔案 |
| `AI_CHAT_SERVER_INFO` | `data/ai_server_info.md` | 伺服器介紹；也可以用 `AI_CHAT_SERVER_INFO_FILE` 指定檔案 |
| `AI_CHAT_MODEL` `AI_CHAT_EFFORT` | | 使用的模型與思考程度 |
| `AI_CHAT_DAILY_LIMIT` | `300` | 全伺服器每日回覆次數上限 |
| `AI_CHAT_USER_COOLDOWN_SECONDS` | | 每人冷卻秒數 |
| `AI_CHAT_MAX_REPLY_CHARS` | `300` | 回覆字數上限 |
| `AI_CHAT_MAX_IMAGES` | `4` | 每次最多讀幾張圖 |
| `AI_CHAT_HISTORY_MESSAGES` | | 讀取最近幾則聊天紀錄 |
| `AI_CHAT_MAX_TOKENS` `AI_CHAT_PRICE_IN` `AI_CHAT_PRICE_OUT` | | 輸出上限，以及 `/admin_audit ai` 估算花費用的單價 |

AI 每日已用次數與今日小咪紅包得主會持久化在資料庫 `bot_settings`，重新部署後接著計算（換日自動歸零）；個人發言冷卻與詢問紅包的 60 秒冷卻則存在記憶體裡。

## 其他選填

| 類別 | 變數 |
| --- | --- |
| 日誌 | `LOG_LEVEL` `LOG_FILE` `BOT_LOG_FILE` `LOG_DISCORD_CHANNEL_ID` `LOG_DISCORD_LEVEL` `LOG_RETENTION_DAYS` `LOG_PURGE_INTERVAL_SECONDS` `DELETE_LOG_CHANNEL_ID` |
| 資料庫連線 | `MYSQL_CONNECT_TIMEOUT` `MYSQL_READ_TIMEOUT` `MYSQL_WRITE_TIMEOUT` `MYSQL_HEALTHCHECK_IDLE_SECONDS` `MYSQL_POOL_*` |
| 私訊轉接 | `DM_RELAY_CHANNEL_ID` `DM_RELAY_NOTIFY_USER_ID` `DEV_RELAY_GUILD_ID` |
| 對帳 | `RECONCILE_CHECK_SECONDS` `RECONCILE_FIRST_DELAY_SECONDS` |
| 賭場分潤 | `CASINO_RECOVERY_SHARE_ENABLED` `CASINO_RECOVERY_SHARE_RATE` `CASINO_RECOVERY_SHARE_TARGET_ID` |
| 其他 | `DISCORD_MEMBERS_INTENT` `XIAOMI_SPONSOR_ID` `BICYCLE_TARGET_ID` |

每個變數的確切用法，可以在 `bot_modules/` 裡搜尋變數名稱。
