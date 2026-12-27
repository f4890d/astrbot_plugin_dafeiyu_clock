"""提醒列表的离线自测：不连 AstrBot，只测 store 与渲染这两段纯逻辑。

跑法：F:\\dafeiyu\\uv\\tools\\astrbot\\Scripts\\python.exe -X utf8 test_reminders.py
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("dafeiyu_clock_main", HERE / "main.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["dafeiyu_clock_main"] = mod
spec.loader.exec_module(mod)

TZ = dt.timezone(dt.timedelta(hours=8))
NOW = dt.datetime(2026, 11, 22, 22, 40, tzinfo=TZ)
fail = 0


def check(name, ok, extra=""):
    global fail
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  {extra}"))
    if not ok:
        fail += 1


tmp = Path(tempfile.mkdtemp()) / "reminders.json"
tmp.write_text(
    json.dumps(
        [
            {"at": "2026-11-22T23:00:00+08:00", "text": "该睡觉了", "umo": "bluewhale:FriendMessage:owner"},
            {"at": "2026-11-23T08:00:00+08:00", "text": "早上叫你起床", "umo": "bluewhale:FriendMessage:owner"},
            {"at": "2026-11-22T21:00:00+08:00", "text": "已经过点了", "umo": "bluewhale:FriendMessage:owner"},
            {"at": "2026-11-23T09:00:00+08:00", "text": "微信那条", "umo": "大肥鱼微信:FriendMessage:x"},
            {"at": "坏时间", "text": "坏数据", "umo": "bluewhale:FriendMessage:owner"},
            {"at": "2026-11-23T10:00:00+08:00", "text": "很长" * 40, "umo": "bluewhale:FriendMessage:owner"},
        ],
        ensure_ascii=False,
    ),
    encoding="utf-8",
)

store = mod._ReminderStore(tmp)
rows = store.upcoming(NOW, umo="bluewhale:FriendMessage:owner")
check("只挑本会话 + 未来 + 跳过坏数据", [r[1]["text"] for r in rows] == ["该睡觉了", "早上叫你起床", "很长" * 40], rows)
check("按时间排序", [r[0].hour for r in rows] == [23, 8, 10], [r[0] for r in rows])

all_rows = store.upcoming(NOW, umo="", limit=2)
check("全部会话 + limit 生效", len(all_rows) == 2, len(all_rows))

text = mod._render_reminders(rows, NOW)
check("表头带条数", text.startswith("还有 3 个提醒："), text[:30])
check("带倒计时", "还有 20 分" in text, text)
check("正文截到 40 字", "很长" * 40 not in text and "很长" * 20 in text, text)
check("编号连续", "\n1. " in text and "\n3. " in text, text)

empty = mod._ReminderStore(Path(tempfile.mkdtemp()) / "none.json")
check("空队列", empty.upcoming(NOW) == [], empty.items)

parse_ok = mod.parse_when("半小时后", NOW) == NOW + dt.timedelta(minutes=30)
check("parse_when 没被改坏", parse_ok, mod.parse_when("半小时后", NOW))


class _FakeClock:
    def _now(self):
        return NOW

    def _tz(self):
        return TZ


fake = _FakeClock()
parsed_month_day = mod.DafeiyuClock._parse(fake, "12-25 08:00")
check("月日时间不丢月份", parsed_month_day == dt.datetime(2026, 12, 25, 8, 0, tzinfo=TZ), parsed_month_day)
parsed_time_only = mod.DafeiyuClock._parse(fake, "20:30")
check("纯时刻补今天", parsed_time_only == dt.datetime(2026, 11, 22, 20, 30, tzinfo=TZ), parsed_time_only)

print("\n结果：", "ALL OK" if fail == 0 else f"{fail} 条失败")
sys.exit(1 if fail else 0)
