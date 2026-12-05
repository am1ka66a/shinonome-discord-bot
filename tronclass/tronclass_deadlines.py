"""抓取元培 TronClass 的作業截止日。

在自己電腦上執行：登入學校 CAS → 讀取待辦（未完成的作業、測驗）→ 依截止時間排序印出。
有設定 DISCORD_WEBHOOK_URL 的話，也會把清單送到該 Discord 頻道。

只用 Python 標準函式庫，不需要另外安裝套件。

用法：
    python tronclass/tronclass_deadlines.py            # 列出待辦
    python tronclass/tronclass_deadlines.py --days 7   # 只列 7 天內截止的
    python tronclass/tronclass_deadlines.py --all-courses  # 改為逐課程讀作業（待辦是空的時候用）
    python tronclass/tronclass_deadlines.py --discord  # 另外送到 Discord webhook
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

BASE_URL = "https://tronclass.ypu.edu.tw"
CAS_HOST = "cas.ypu.edu.tw"
TAIPEI = timezone(timedelta(hours=8))
USER_AGENT = "Mozilla/5.0 (tronclass-deadlines local script)"
TIMEOUT = 30
WEEKDAYS = "一二三四五六日"

TYPE_NAMES = {
    "homework": "作業",
    "exam": "測驗",
    "questionnaire": "問卷",
    "forum": "討論",
    "material": "教材",
    "online_video": "影片",
}


class LoginError(RuntimeError):
    pass


@dataclass
class Deadline:
    course: str
    title: str
    kind: str
    end_time: datetime | None

    def remaining(self, now: datetime) -> str:
        if self.end_time is None:
            return "無截止時間"
        delta = self.end_time - now
        if delta.total_seconds() < 0:
            return "已截止"
        days, rem = divmod(int(delta.total_seconds()), 86400)
        hours = rem // 3600
        if days:
            return f"剩 {days} 天 {hours} 小時"
        minutes = (rem % 3600) // 60
        return f"剩 {hours} 小時 {minutes} 分"


# ---------- 設定 ----------

def load_env_file(path: Path) -> None:
    """讀 KEY=VALUE 格式的 .env；已存在的環境變數不覆蓋。"""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


# ---------- 登入 ----------

class _LoginFormParser(HTMLParser):
    """找出 CAS 登入表單的 action 與所有 input 欄位。"""

    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.fields: dict[str, str] = {}
        self._in_form = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and self.action is None and a.get("method", "").lower() == "post":
            self.action = a.get("action", "")
            self._in_form = True
        elif tag == "input" and self._in_form and a.get("name"):
            self.fields[a["name"]] = a.get("value") or ""

    def handle_endtag(self, tag):
        if tag == "form":
            self._in_form = False


class TronClass:
    def __init__(self) -> None:
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )
        self.opener.addheaders = [("User-Agent", USER_AGENT)]

    def _open(self, url: str, data: dict | None = None, headers: dict | None = None):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers=headers or {})
        return self.opener.open(req, timeout=TIMEOUT)

    def login(self, username: str, password: str) -> None:
        # 由 TronClass 本身導向 CAS，確保 service 參數與網站要求的一致
        with self._open(f"{BASE_URL}/user/index") as resp:
            login_url = resp.geturl()
            html = resp.read().decode("utf-8", "replace")

        if urllib.parse.urlparse(login_url).hostname != CAS_HOST:
            return  # 已經是登入狀態

        form = _LoginFormParser()
        form.feed(html)
        if form.action is None or "username" not in form.fields:
            raise LoginError("找不到學校登入表單，登入頁面可能改版了。")

        fields = dict(form.fields)
        fields["username"] = username
        fields["password"] = password
        action = urllib.parse.urljoin(login_url, form.action)

        with self._open(action, data=fields) as resp:
            final_url = resp.geturl()
            resp.read()

        if urllib.parse.urlparse(final_url).hostname == CAS_HOST:
            raise LoginError("登入失敗：請檢查學號與密碼。")

    def get_json(self, path: str):
        url = f"{BASE_URL}{path}"
        with self._open(url, headers={"Accept": "application/json"}) as resp:
            if urllib.parse.urlparse(resp.geturl()).hostname == CAS_HOST:
                raise LoginError("登入狀態失效，被導回登入頁。")
            raw = resp.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{path} 回傳的不是 JSON：{raw[:200]!r}") from exc

    # ---------- 資料 ----------

    def todos(self) -> list[Deadline]:
        data = self.get_json("/api/todos?no-intercept=true")
        items = data.get("todo_list", []) if isinstance(data, dict) else data
        return [
            Deadline(
                course=str(item.get("course_name") or item.get("course_code") or "?"),
                title=str(item.get("title") or "?"),
                kind=TYPE_NAMES.get(item.get("type"), str(item.get("type") or "")),
                end_time=parse_time(item.get("end_time")),
            )
            for item in items or []
        ]

    def homework_all_courses(self) -> list[Deadline]:
        data = self.get_json("/api/my-courses")
        courses = data.get("courses", []) if isinstance(data, dict) else data
        result: list[Deadline] = []
        for course in courses or []:
            cid = course.get("id")
            if cid is None:
                continue
            name = str(course.get("name") or course.get("display_name") or cid)
            try:
                hw = self.get_json(f"/api/courses/{cid}/homework-activities")
            except urllib.error.HTTPError:
                continue
            acts = hw.get("homework_activities", []) if isinstance(hw, dict) else hw
            for act in acts or []:
                if act.get("submitted") or act.get("is_submitted"):
                    continue
                result.append(
                    Deadline(
                        course=name,
                        title=str(act.get("title") or "?"),
                        kind="作業",
                        end_time=parse_time(act.get("end_time") or act.get("deadline")),
                    )
                )
        return result


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TAIPEI)
    return dt.astimezone(TAIPEI)


# ---------- 輸出 ----------

def filter_and_sort(items: list[Deadline], now: datetime, days: int | None) -> list[Deadline]:
    kept = []
    for d in items:
        if d.end_time is not None and d.end_time < now:
            continue  # 已截止的不列
        if days is not None and (d.end_time is None or d.end_time > now + timedelta(days=days)):
            continue
        kept.append(d)
    far_future = datetime.max.replace(tzinfo=TAIPEI)
    return sorted(kept, key=lambda d: d.end_time or far_future)


def format_lines(items: list[Deadline], now: datetime) -> list[str]:
    lines = []
    for d in items:
        when = (
            f"{d.end_time:%m/%d}（{WEEKDAYS[d.end_time.weekday()]}）{d.end_time:%H:%M}"
            if d.end_time
            else "--"
        )
        kind = f"[{d.kind}] " if d.kind else ""
        lines.append(f"{when}｜{d.remaining(now)}｜{d.course}｜{kind}{d.title}")
    return lines


def send_discord(webhook: str, lines: list[str]) -> None:
    header = "📚 **TronClass 待辦截止日**"
    body = "\n".join(f"• {line}" for line in lines) if lines else "目前沒有未截止的待辦 🎉"
    # Discord 單則訊息上限 2000 字
    chunks, current = [], header
    for line in body.splitlines():
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = ""
        current += ("\n" if current else "") + line
    chunks.append(current)
    for chunk in chunks:
        req = urllib.request.Request(
            webhook,
            data=json.dumps({"content": chunk}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            resp.read()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取 TronClass 作業截止日")
    parser.add_argument("--days", type=int, help="只列出 N 天內截止的項目")
    parser.add_argument("--all-courses", action="store_true", help="逐課程讀取作業（不用待辦清單）")
    parser.add_argument("--discord", action="store_true", help="另外送到 DISCORD_WEBHOOK_URL")
    args = parser.parse_args(argv)

    load_env_file(Path(__file__).with_name(".env"))
    username = os.environ.get("TRONCLASS_USERNAME", "")
    password = os.environ.get("TRONCLASS_PASSWORD", "")
    if not username or not password:
        print("請先在 tronclass/.env 設定 TRONCLASS_USERNAME 和 TRONCLASS_PASSWORD。", file=sys.stderr)
        return 2

    tc = TronClass()
    try:
        tc.login(username, password)
        items = tc.homework_all_courses() if args.all_courses else tc.todos()
    except LoginError as exc:
        print(exc, file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"連線失敗：{exc}", file=sys.stderr)
        return 1

    now = datetime.now(TAIPEI)
    lines = format_lines(filter_and_sort(items, now, args.days), now)
    print("\n".join(lines) if lines else "目前沒有未截止的待辦 🎉")

    if args.discord:
        webhook = os.environ.get("DISCORD_WEBHOOK_URL", "")
        if not webhook:
            print("沒有設定 DISCORD_WEBHOOK_URL，略過 Discord。", file=sys.stderr)
            return 2
        send_discord(webhook, lines)
        print("已送到 Discord。")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
