# TronClass 作業截止日小工具

在自己電腦上執行：登入元培 TronClass，列出還沒截止的作業、測驗，依截止時間排序。只用 Python 標準函式庫，不需要另外安裝套件。

## 設定

1. 把 `.env.example` 複製成 `.env`（這個檔案不會被 git 提交）。
2. 填入 `TRONCLASS_USERNAME`（學號）和 `TRONCLASS_PASSWORD`。
3. 選填：要送到 Discord 頻道，就填 `DISCORD_WEBHOOK_URL`（頻道設定 → 整合 → Webhook）。

## 執行

Windows 直接雙擊 `run-deadlines.cmd`，或在這個資料夾執行：

```
python tronclass_deadlines.py              # 列出所有未截止待辦
python tronclass_deadlines.py --days 7     # 只列 7 天內截止的
python tronclass_deadlines.py --discord    # 另外送到 Discord
python tronclass_deadlines.py --all-courses  # 待辦清單抓不到時，改為逐課程讀作業
```

輸出範例：

```
12/05（六）16:00｜剩 4 小時 0 分｜微積分｜[測驗] 小考
12/10（四）23:59｜剩 5 天 11 小時｜程式設計｜[作業] 期末專題
```

想每天自動提醒，可以用 Windows「工作排程器」每天執行一次 `run-deadlines.cmd --discord`。
