# 東雲 Discord Bot

東雲伺服器的 Discord 機器人，提供虛擬貨幣「東雲幣」的經濟系統、多種賭場小遊戲，以及會聊天、會參賽、會發紅包的吉祥物「小咪」。

- Python 3.11，discord.py 2.3.2，MySQL 8
- 部署在 Railway（單一實例），`main` 分支推送後自動部署
- AI 聊天使用 Anthropic Claude API

## 功能

| 類別 | 指令 | 說明 |
| --- | --- | --- |
| 經濟 | `/daily` `/hourly` `/beg` `/rescue` | 每日／每小時簽到、乞討、破產救濟 |
| | `/balance` `/level` `/record` `/transfer` | 餘額與戰績、等級、最近紀錄、轉帳 |
| | `/redpacket` | 發紅包讓大家搶 |
| | `/leaderboard` `/lvleaderboard` `/rank` `/profile` `/compare` | 排行榜、名次、玩家名片 |
| 賭場 | `/bj` | 21 點 |
| | `/coinflip` | 拋硬幣 |
| | `/duel` | E 卡對決 |
| | `/russian_roulette duel` | 俄羅斯輪盤 1v1：空膛可繼續射或換人，每局可加注跳過一次 |
| | `/russian_roulette royale` | 俄羅斯輪盤淘汰賽，3～6 人 |
| | `/russian_roulette stats me/wins/rate` | 輪盤戰績、勝場榜、勝率榜 |
| | `/lottery buy` `/lottery status` | 日彩池 |
| 陣營 | `/role_choose` `/rob` `/wanted_status` `/wanted_list` | 警察／搶匪／平民、搶劫、通緝 |
| | `/good_citizen` `/break_citizen` | 良民證防搶與破壞 |
| 娛樂 | `/8ball` `/choose` `/kill` `/bicycle` | 八號球、隨機選擇、Minecraft 風格死法等 |
| 小咪 | @小咪 | AI 聊天，可以看圖 |
| | `/xiaomi` | 小咪的錢包與紅包紀錄 |
| 說明 | `/help` `/cooldowns` | 指令總覽、冷卻狀態 |

管理員指令用 `/adminhelp` 查看，包括發放與扣款、黑名單、賭場開關、功能開關、`/say` 代發，以及 `/admin_audit` 查帳。

### 小咪

- **聊天**：在指定頻道 @ 小咪，她會讀最近的聊天紀錄和圖片後回覆。回覆壓在約 300 字內，有每日次數上限和個人冷卻。
- **玩遊戲**：可以邀請小咪打俄羅斯輪盤 1v1 或淘汰賽。她自己按按鈕，自己決定要不要加注跳過。
- **紅包**：跟小咪要紅包時依機率發放。每人每天最多抽中一次，沒抽中不算次數，詢問有 60 秒冷卻。
- **錢包**：小咪有自己的帳戶，錢不夠時由主人補給，餘額可以用 `/xiaomi` 查看。

## 專案結構

```
bot.py                      啟動入口，負責組裝各模組
bot_modules/
  config.py                 常數與設定
  db.py, migrations.py      資料庫連線池、建表與結構升級
  *_repo.py                 各功能的資料存取（經濟、輪盤、搶劫、彩池…）
  economy_service.py        金流服務
  tx_ops.py                 交易內的加鎖與記帳
  commands/                 一般玩家 Slash 指令
  admin_commands.py         管理員指令
  games/                    純遊戲規則（不碰 Discord、不碰資料庫）
  ui/                       遊戲畫面與 Embed
  runtime/                  執行權鎖、背景任務、事件、私訊轉接
  xiaomi/                   小咪：AI 聊天、台詞、錢包、紅包
data/                       Minecraft 死法／物品文字、小咪角色範本與伺服器資訊
docs/                       開發、本機運行、查帳等文件
scripts/                    測試、Smoke 檢查、備份與本機啟動工具
```

遊戲大多分成三層：`games/` 是規則與狀態，`ui/` 是畫面，`commands/` 處理互動、鎖、存檔與付款。新增規則時請先在 `games/` 寫好並測試。

## 本機開發

```powershell
py -3.11 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

在 `.env` 填入 Discord Token 和 MySQL 連線資料，**不要提交到 Git**。之後：

```powershell
run-local.cmd --check
run-local.cmd
```

`--check` 不登入 Discord、不連資料庫，只檢查組裝。完整說明，包括如何避免本機和 Railway 同時運行，請見 [docs/local-run.md](docs/local-run.md)。

> ⚠️ 同一個資料庫只能有一個 Bot 在跑。Bot 啟動時會取得資料庫專屬鎖，拿不到就會等待。測試請另外準備測試 Bot 和測試資料庫。

## 測試

```powershell
python -m unittest discover -s scripts -p "test_*.py" -v
python scripts/smoke_check.py
python scripts/audit_db_scopes.py
```

測試使用假的 Discord 互動和 SQLite，不會登入 Discord，也不會連正式資料庫。MySQL 整合測試只在 CI 的一次性資料庫上執行。GitHub Actions 每次推送和 PR 都會跑完整測試、語法編譯、`pip check` 與 `pip-audit` 漏洞掃描。

單獨跑某個測試檔時，Windows 需加上 UTF-8 輸出：

```powershell
$env:PYTHONIOENCODING="utf-8"; python scripts/test_ai_chat.py
```

## 環境變數

必填：

| 變數 | 說明 |
| --- | --- |
| `DISCORD_TOKEN` | Discord Bot Token |
| `MYSQLHOST` `MYSQLPORT` `MYSQLUSER` `MYSQLPASSWORD` `MYSQLDATABASE` | MySQL 連線資料（也接受 `MYSQL_URL`／`DATABASE_URL`） |

AI 聊天（選填，不設定就不啟用）：

| 變數 | 說明 |
| --- | --- |
| `ANTHROPIC_API_KEY` | Claude API 金鑰 |
| `AI_CHAT_ENABLED` | 開關 |
| `AI_CHAT_CHANNEL_IDS` | 允許聊天的頻道 |
| `AI_CHAT_OWNER_IDS` | 小咪的主人 |
| `AI_CHAT_PERSONA` | 小咪的角色設定（範本見 `data/ai_persona.md`） |
| `AI_CHAT_MODEL` `AI_CHAT_EFFORT` | 模型與思考程度 |
| `AI_CHAT_DAILY_LIMIT` `AI_CHAT_USER_COOLDOWN_SECONDS` | 每日上限與個人冷卻 |
| `AI_CHAT_MAX_REPLY_CHARS` `AI_CHAT_MAX_IMAGES` `AI_CHAT_HISTORY_MESSAGES` | 回覆長度、圖片數量、讀取的聊天紀錄數 |

其他還有日誌、連線池逾時、私訊轉接等選填設定，請在 `bot_modules/` 中搜尋 `getenv` 查看。

## 部署

- Railway 設定在 `.railway/railway.ts`，啟動指令為 `python -u bot.py`，失敗時自動重啟。
- 請維持 **1 replica**。中斷遊戲的恢復與退款都以單一實例為前提。
- 啟動時會自動建立缺少的資料表並套用結構升級，不會刪除舊表。
- 重新部署會清空記憶體內的狀態，例如 AI 聊天的每日次數和小咪的紅包紀錄。

## 可靠性設計

金流相關操作都以「不重複付款、不遺失款項」為原則：

- 扣款與遊戲存檔在同一筆交易提交。結算先保存付款意圖，再以唯一事件編號入帳，重試不會重複發獎。
- 部署重啟後，俄羅斯輪盤會恢復原本的按鈕繼續玩。21 點、E 卡與紅包則按紀錄結算或退款。
- 資料庫暫時斷線時，待結算款項每 20 秒自動重試。
- `/admin_audit reconcile` 可以比對每個帳戶的餘額與總帳流水。

詳細紀錄見 [MAINTENANCE.md](MAINTENANCE.md) 與 [docs/development.md](docs/development.md)。
