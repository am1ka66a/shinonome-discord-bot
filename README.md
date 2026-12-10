<div align="center">

# 🌅 東雲 Discord Bot

**東雲幣經濟 × 賭場小遊戲 × 會聊天的吉祥物小咪**

[![Bot tests](https://github.com/am1ka66a/shinonome-discord-bot/actions/workflows/tests.yml/badge.svg)](https://github.com/am1ka66a/shinonome-discord-bot/actions/workflows/tests.yml)
![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![discord.py 2.7](https://img.shields.io/badge/discord.py-2.7-5865F2?logo=discord&logoColor=white)

[快速開始](#-快速開始) · [賺錢](#-賺東雲幣) · [賭場](#-賭場) · [陣營與搶劫](#-陣營與搶劫) · [小咪](#-小咪) · [維護者](#-給維護者)

</div>

---

## 🚀 快速開始

1. 第一次使用任何指令，就會拿到 **50,000** 東雲幣起始資金。
2. 每天打 `/daily` 領 **100,000**，有空就打 `/hourly`。
3. 用 `/bj`、`/coinflip`、`/russian_roulette duel` 試試手氣。
4. 輸入 `/help` 可以看到所有指令。

> 💡 所有遊戲都使用虛擬的東雲幣，不涉及真錢。

---

## 💰 賺東雲幣

| 指令 | 說明 |
| --- | --- |
| `/daily` | 每日簽到，領 100,000 |
| `/hourly` | 每小時簽到。沒領的時段會累積，最多累積「等級數」小時 |
| `/beg` | 街頭乞討，看路人心情 |
| `/rescue` | 餘額歸零（且無託管中遊戲／紅包）時可領取 500～5,000（依全服通膨倍率計算），冷卻 1 小時，每人限 10 次 |
| 聊天、語音 | 活躍會得到經驗值和獎勵，等級越高，`/hourly` 能累積越多 |

**查詢與轉帳**

| 指令 | 說明 |
| --- | --- |
| `/balance` `/level` | 餘額、戰績、等級 |
| `/profile` `/rank` `/compare` | 玩家名片、全站名次、兩人比較 |
| `/leaderboard` `/lvleaderboard` | 財富榜、等級榜 |
| `/record` | 最近 50 筆收支紀錄 |
| `/transfer` | 轉帳給其他玩家 |
| `/redpacket` | 發紅包，可以設定總金額、1～100 份、有效秒數 |
| `/cooldowns` | 查看各指令的冷卻時間 |

---

## 🎰 賭場

> 賭場可能因為維護暫時關閉，關閉時會顯示「賭場目前休息中」。

### 🔫 俄羅斯輪盤

**1v1 對決** `/russian_roulette duel 對手 金額`

- 雙方下同樣的注，6 個彈膛裡有 1 發子彈，輪流扣扳機。
- 開出空膛後可以選 **繼續射**，或 **停手換人**。
- 每人每局可以 **加注跳過** 一次：多付一份注金，這輪不用開槍。
- 中彈的人輸，贏家拿走全部彩池。
- 180 秒內沒行動算輸。

**淘汰賽** `/russian_roulette royale 金額`

- 3～6 人參加，子彈數是人數減 1。
- 依序淘汰，最後活下來的人拿走全部彩池。
- 開打前可以退賽，退賽會退款。

**戰績**：`/russian_roulette stats me`、`wins`（勝場榜）、`rate`（勝率榜）；勝場榜與勝率榜皆須至少完成 3 局才上榜

### 🃏 21 點 `/bj`

- 可以要牌、停牌、投降、雙倍、分牌。拿到 Blackjack 賠 1.5 倍。
- 另有兩種旁注：**對子**，同花對子賠 30 倍、普通對子賠 5 倍；以及 **21+3**。
- 局結束後可以一鍵「再來一局」、「雙倍再局」或 All In。

### ⚔️ E 卡決鬥 `/duel`

- 出牌勝負：皇帝贏市民、市民贏奴隸、奴隸贏皇帝。
- 共兩大局，第二大局雙方交換陣營。
- 奴隸贏皇帝得 3 分，其他勝利得 1 分，依積分分配彩池。

### 🪙 其他

| 指令 | 說明 |
| --- | --- |
| `/coinflip` | 猜正反面，50% 勝率，贏了拿回 2 倍 |
| `/lottery buy` `/lottery status` | 日彩池，每張 10,000。每天 00:00 開獎，抽出一人拿走整個彩池 |

---

## 🚔 陣營與搶劫

用 `/role_choose` 選擇 **警察**、**搶匪** 或 **平民**，每 24 小時可以換一次。

| 陣營 | 能做什麼 |
| --- | --- |
| 🔪 搶匪 | `/rob` 搶劫別人，成功率約 60%，失敗要賠錢。搶劫會累積通緝星數 |
| 🚔 警察 | `/cop_hunt` 追捕通緝犯，每次要付手續費。成功可以拿到贓款，對方入獄 |
| 🧑 平民 | 被搶時有機會自動反制 |

| 指令 | 說明 |
| --- | --- |
| `/wanted_status` `/wanted_list` | 自己的狀態、目前的通緝名單 |
| `/bail` | 繳假釋金出獄 |
| `/wanted_buyout` | 搶匪花錢消除通緝，24 小時限一次 |
| `/good_citizen` `/good_citizen_list` | 花 5,000 萬啟用良民證防搶（再花 5,000 萬解除）；查看良民證持有名單 |
| `/break_citizen` | 花 5 億摧毀別人的良民證，對方 10 天內不能再申請 |

---

## 🐱 小咪

小咪是伺服器的吉祥物，也是機器人本人。

- **💬 聊天**：在開放的頻道 **@小咪** 就能跟她聊。她會看最近的聊天內容和你傳的圖片，回覆簡短，偶爾嘴你一句「雜魚」。
- **🔫 一起玩**：可以用 `/russian_roulette duel` 或 `/duel` 邀請她對決，或在輪盤淘汰賽大廳按「🤖 邀請小咪」。
- **🧧 討紅包**：跟她說「給我紅包」，她會依機率決定要不要發。每人每天最多拿到一次，沒拿到不算次數，問完要等 60 秒才能再問。
- **👛 錢包與記憶**：可以用 `/xiaomi` 查看她的錢包，用 `/xiaomi_memory list` / `forget` 管理她記得你的事。

> 每人有冷卻時間，全伺服器每天也有聊天次數上限，請不要洗頻。

---

## 🎲 其他娛樂

`/8ball` 魔法八號球 · `/choose` 幫你做選擇 · `/kill` Minecraft 風格的隨機死法 · `/bicycle` 試著偷走奈音的腳踏車

---

## 🛠 給維護者

<details>
<summary><b>技術概要</b></summary>

- Python 3.13、discord.py 2.7.1、MySQL 8
- 部署在 Railway，只跑一個實例；推送到 `main` 後自動部署
- 小咪的聊天使用 Anthropic Claude API
- 管理員指令用 `/adminhelp` 查看

</details>

<details>
<summary><b>本機執行與測試</b></summary>

```powershell
py -3.13 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
run-local.cmd --check
```

在 `.env` 填入 Token 和資料庫設定，**不要提交到 Git**。同一個資料庫只能有一個 Bot 在跑。

```powershell
python -m unittest discover -s scripts -p "test_*.py"
```

</details>

<details>
<summary><b>專案結構</b></summary>

```
bot.py              啟動入口
bot_modules/
  commands/         玩家指令（俄羅斯輪盤在 russian_roulette/）
  games/            純遊戲規則
  ui/               遊戲畫面
  xiaomi/           小咪：聊天、台詞、錢包、紅包
  runtime/          執行權鎖、背景任務、事件
  *_repo.py         資料存取
scripts/            測試與維運工具
docs/               詳細文件
```

</details>

**詳細文件**

| 文件 | 內容 |
| --- | --- |
| [docs/local-run.md](docs/local-run.md) | Windows 本機運行，以及和 Railway 切換 |
| [docs/development.md](docs/development.md) | 開發、測試、部署與可靠性設計 |
| [docs/configuration.md](docs/configuration.md) | 環境變數 |
| [docs/admin-audit.md](docs/admin-audit.md) | 管理員查帳 |
| [docs/admin-say.md](docs/admin-say.md) | 管理員代發訊息 |
| [docs/levels.md](docs/levels.md) | 等級與經驗值系統說明 |
| [MAINTENANCE.md](MAINTENANCE.md) | 歷次修正紀錄 |
