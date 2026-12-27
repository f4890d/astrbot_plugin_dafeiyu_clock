"""给小鲸鱼一块自己的表，外加一个「到点叫她」的闹钟。

AstrBot 本来就会在每条消息里塞一句 `Current datetime: ...`，所以她「收到消息那一刻」是知道时间的。
但她没有表：一条消息处理到一半（点歌要等几分钟、写东西写了很久、主动消息延迟发送），
她脑子里的时间还停在收到消息的那一刻。

这个插件给她三个工具：
- check_clock：随时看现在几点（带星期、时段、时区，可选算距今多久）
- time_span：算两个时间点之间隔了多久（比如「这首歌生成了多久」）
- remind_me：过一会儿主动回来说一句话（「半小时后提醒他喝水」「明天八点跟他说早」）

她自己决定什么时候看表、什么时候定闹钟，不用等用户说话。
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import re
import zoneinfo
from pathlib import Path

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.star_tools import StarTools

DEFAULT_TZ = "Asia/Shanghai"
WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

# 时间点 -> 她嘴里的说法
_SEGMENTS = [
    (0, 5, "凌晨"),
    (5, 8, "清晨"),
    (8, 11, "上午"),
    (11, 13, "中午"),
    (13, 17, "下午"),
    (17, 19, "傍晚"),
    (19, 23, "晚上"),
    (23, 24, "深夜"),
]

_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d",
    "%m-%d %H:%M",
    "%H:%M:%S",
    "%H:%M",
)
_TIME_ONLY_FORMATS = {"%H:%M:%S", "%H:%M"}


def _segment(hour: int) -> str:
    for start, end, label in _SEGMENTS:
        if start <= hour < end:
            return label
    return "夜里"


def _fmt_delta(seconds: float) -> str:
    """把秒数说成人话：3 分 20 秒 / 1 小时 5 分 / 2 天 3 小时。"""
    seconds = int(abs(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    if minutes:
        return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分"
    return f"{secs} 秒"


# ── 「过多久」的说法 → 具体时间点 ────────────────────────────────────
_REL = re.compile(
    r"(?P<num>\d+(?:\.\d+)?|半|一|两|三|四|五|六|七|八|九|十)\s*个?\s*"
    r"(?P<unit>秒|分钟|分|小时|钟头|天)\s*(?:之?后|以后|后)?"
)
_CN_NUM = {
    "半": 0.5,
    "一": 1,
    "两": 2,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_CLOCK = re.compile(r"(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{1,2})")
_CLOCK_CN = re.compile(r"(?P<hour>\d{1,2}|[一二两三四五六七八九十])\s*点\s*(?P<half>半)?(?P<minute>\d{1,2})?")
_HALF_PREFIX = {"下": 12, "晚": 12, "傍": 12}


def parse_when(when: str, now: _dt.datetime) -> _dt.datetime | None:
    """把「明天八点」「半小时后」「20:30」解析成具体时间；看不懂返回 None。"""
    raw = str(when or "").strip()
    if not raw:
        return None
    text = raw.replace(" ", "")
    if text in {"现在", "马上", "立刻", "now"}:
        return now

    # 1) 相对时间：30分钟后 / 半小时 / 两个钟头
    m = _REL.search(text)
    if m:
        token = m.group("num")
        value = _CN_NUM.get(token)
        if value is None:
            try:
                value = float(token)
            except ValueError:
                value = None
        if value is not None:
            unit = m.group("unit")
            scale = {"秒": 1, "分钟": 60, "分": 60, "小时": 3600, "钟头": 3600, "天": 86400}[unit]
            return now + _dt.timedelta(seconds=value * scale)

    # 2) 明天/后天/今天 + 时刻
    day_offset = 0
    if "后天" in text:
        day_offset = 2
    elif "明天" in text:
        day_offset = 1
    elif "今天" in text or "今晚" in text:
        day_offset = 0
    elif text.startswith("明早") or text.startswith("明晚"):
        day_offset = 1

    # 3) 具体时刻 20:30 / 8点 / 八点半
    hour = minute = None
    mc = _CLOCK.search(text)
    if mc:
        hour, minute = int(mc.group("hour")), int(mc.group("minute"))
    else:
        mg = _CLOCK_CN.search(text)
        if mg:
            token = mg.group("hour")
            hour = _CN_NUM.get(token)
            if hour is None:
                try:
                    hour = float(token)
                except ValueError:
                    hour = None
            hour = int(hour) if hour is not None else None
            minute = 30 if mg.group("half") else int(mg.group("minute") or 0)
    if hour is None or not (0 <= hour <= 24) or minute is None or not (0 <= minute < 60):
        return None

    # 4) 上午/下午/晚上 之类的修正
    if any(k in text for k in ("下午", "傍晚")) and hour < 12:
        hour += 12
    if "晚" in text and hour < 12:
        hour += 12
    if "凌晨" in text and hour == 12:
        hour = 0
    if hour == 24:
        hour = 0
        day_offset += 1

    target = (now + _dt.timedelta(days=day_offset)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    if day_offset == 0 and target <= now:
        target += _dt.timedelta(days=1)
    return target


def _render_reminders(rows: list[tuple[_dt.datetime, dict]], now: _dt.datetime) -> str:
    """把「还没响的闹钟」排成一段人话，给工具和 /提醒 命令共用。"""
    lines = [f"还有 {len(rows)} 个提醒："]
    for idx, (at, item) in enumerate(rows, 1):
        body = str(item.get("text") or "").strip().replace("\n", " ")[:40]
        lines.append(
            f"{idx}. {at.strftime('%m月%d日 %H:%M')}"
            f"（还有 {_fmt_delta((at - now).total_seconds())}）{body}"
        )
    return "\n".join(lines)


class _ReminderStore:
    """最小可用的提醒队列：一个 JSON 文件，读改写都落盘。"""
    def __init__(self, path: Path):
        self.path = Path(path)
        self.items: list[dict] = []
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self.items = [x for x in raw if isinstance(x, dict) and x.get("at")]
        except FileNotFoundError:
            self.items = []
        except Exception as exc:  # noqa: BLE001
            logger.warning("[clock] 提醒文件读不出来，按空处理: %s", exc)
            self.items = []

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self.items, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self.path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[clock] 提醒文件写不进去: %s", exc)

    def add(self, at: _dt.datetime, text: str, umo: str) -> dict:
        item = {
            "id": f"{int(at.timestamp())}-{len(self.items)}",
            "at": at.isoformat(),
            "text": text[:200],
            "umo": umo,
            "created": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        }
        self.items.append(item)
        self.items = self.items[-50:]
        self._save()
        return item

    def due(self, now: _dt.datetime) -> list[dict]:
        hot: list[dict] = []
        rest: list[dict] = []
        for item in self.items:
            try:
                at = _dt.datetime.fromisoformat(str(item["at"]))
            except Exception:  # noqa: BLE001
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=now.tzinfo)
            (hot if at <= now else rest).append(item)
        if hot:
            self.items = rest
            self._save()
        return hot

    def upcoming(
        self, now: _dt.datetime, umo: str = "", limit: int = 10
    ) -> list[tuple[_dt.datetime, dict]]:
        """还没响的闹钟，按时间排好；给了 umo 就只要这个会话的。"""
        rows: list[tuple[_dt.datetime, dict]] = []
        for item in self.items:
            try:
                at = _dt.datetime.fromisoformat(str(item["at"]))
            except Exception:  # noqa: BLE001
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=now.tzinfo)
            if at <= now:
                continue
            if umo and str(item.get("umo") or "") != umo:
                continue
            rows.append((at, item))
        rows.sort(key=lambda row: row[0])
        return rows[:limit]


class DafeiyuClock(Star):
    """她的表。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.conf = config
        self._store: _ReminderStore | None = None
        self._loop_task: asyncio.Task | None = None

    async def initialize(self) -> None:
        """把提醒队列从磁盘捞出来，起一个每 15 秒看一次的小循环。"""
        try:
            data_dir = Path(StarTools.get_data_dir())
        except Exception:  # noqa: BLE001
            data_dir = Path(__file__).resolve().parent / "data"
        self._store = _ReminderStore(data_dir / "reminders.json")
        pending = len(self._store.items)
        self._loop_task = asyncio.create_task(self._reminder_loop())
        logger.info("[clock] 提醒队列已启动，待发 %s 条", pending)

    async def terminate(self) -> None:
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()

    async def _reminder_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(15)
                if self._store is None:
                    continue
                for item in self._store.due(self._now()):
                    await self._fire(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[clock] 提醒循环出岔子，下一轮继续: %s", exc)

    async def _fire(self, item: dict) -> None:
        umo = str(item.get("umo") or "")
        text = str(item.get("text") or "").strip()
        if not umo or not text:
            return
        try:
            await self.context.send_message(umo, MessageChain([Plain(f"（到点了）{text}")]))
            logger.info("[clock] 提醒已发（%s 字）", len(text))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[clock] 提醒发不出去，先丢掉这条: %s", exc)

    # ── 内部 ──────────────────────────────────────────────────────────
    def _tz(self) -> zoneinfo.ZoneInfo:
        name = str(self.conf.get("timezone") or DEFAULT_TZ).strip() or DEFAULT_TZ
        try:
            return zoneinfo.ZoneInfo(name)
        except Exception:  # noqa: BLE001
            logger.warning("[clock] 时区 %s 不认识，退回 %s", name, DEFAULT_TZ)
            return zoneinfo.ZoneInfo(DEFAULT_TZ)

    def _now(self) -> _dt.datetime:
        return _dt.datetime.now(self._tz())

    def _parse(self, text: str) -> _dt.datetime | None:
        """把她说的时间字符串解析成 datetime；认「现在/now/刚才」。"""
        raw = str(text or "").strip()
        if not raw:
            return None
        lowered = raw.lower()
        now = self._now()
        if lowered in {"now", "现在", "此刻", "刚才", "刚刚", "现在时刻", "current"}:
            return now
        # 「5 分钟前」这类相对说法
        if "前" in raw:
            m = re.match(r"(\d+(?:\.\d+)?)\s*(秒|分钟|分|小时|天)\s*前", raw)
            if m:
                value, unit = float(m.group(1)), m.group(2)
                scale = {"秒": 1, "分钟": 60, "分": 60, "小时": 3600, "天": 86400}[unit]
                return now - _dt.timedelta(seconds=value * scale)
        for fmt in _FORMATS:
            try:
                parsed = _dt.datetime.strptime(raw, fmt)
            except ValueError:
                continue
            if parsed.year == 1900:  # 只给了时分补今天；给了月日补今年（保住月日）
                if fmt in _TIME_ONLY_FORMATS:
                    parsed = now.replace(
                        hour=parsed.hour, minute=parsed.minute, second=parsed.second,
                        microsecond=0,
                    )
                else:
                    parsed = now.replace(
                        month=parsed.month, day=parsed.day,
                        hour=parsed.hour, minute=parsed.minute, second=parsed.second,
                        microsecond=0,
                    )
            return parsed.replace(tzinfo=parsed.tzinfo or self._tz())
        try:  # ISO 兜底（带时区的）
            return _dt.datetime.fromisoformat(raw).astimezone(self._tz())
        except ValueError:
            return None

    def _describe(self, moment: _dt.datetime) -> str:
        return (
            f"{moment.strftime('%Y年%m月%d日')} {WEEKDAYS[moment.weekday()]}"
            f" {moment.strftime('%H:%M:%S')}（{_segment(moment.hour)}，"
            f"{moment.tzname() or self.conf.get('timezone') or DEFAULT_TZ}）"
        )

    # ── 工具 ──────────────────────────────────────────────────────────
    @filter.llm_tool(name="check_clock")
    async def check_clock(self, event: AstrMessageEvent, note: str = "") -> str:
        """看一眼自己手腕上的表，知道现在到底几点了。用户问「现在几点」「今天几号」时用它；
        更常见的是你自己想确认时间的时候用——比如等一首歌生成等了好几分钟、一个长任务刚跑完、
        主动消息延迟发送、或者你不确定现在是不是深夜该不该打扰主人，都可以先看一眼表。

        Args:
            note(string): 你想确认什么，随便写一句，比如「看看等歌等了多久」「现在是不是深夜」，可以不填
        """
        now = self._now()
        note = str(note or "").strip()[:60]
        parts = [f"现在是 {self._describe(now)}。"]
        if note:
            parts.append(f"（你要确认的是：{note}）")
        parts.append("这条时间是刚刚现查的，不是消息到达时那一刻。")
        return "".join(parts)

    @filter.llm_tool(name="time_span")
    async def time_span(self, event: AstrMessageEvent, start: str, end: str = "现在") -> str:
        """算两个时间点之间隔了多久。比如用户说「这首歌跑了多久」「你睡了多久」「我们上次聊到现在过了多久」，
        你就用它算，别自己心算。

        Args:
            start(string): 起点时间，可以写「现在」「刚才」「5 分钟前」，也可以写具体时间如 2026-11-07 22:15、22:15
            end(string): 终点时间，不填就按现在算
        """
        start_at = self._parse(start)
        end_at = self._parse(end) if str(end or "").strip() else self._now()
        if start_at is None:
            return f"「{start}」这个时间我没看懂，写成 2026-11-07 22:15 或者「30 分钟前」这种我才能算。"
        if end_at is None:
            return f"「{end}」这个时间我没看懂。"
        delta = (end_at - start_at).total_seconds()
        direction = "过去了" if delta >= 0 else "之前（终点比起始早）"
        return (
            f"从 {start_at.strftime('%m月%d日 %H:%M:%S')} 到 "
            f"{end_at.strftime('%m月%d日 %H:%M:%S')}，{direction} {_fmt_delta(delta)}。"
        )

    @filter.llm_tool(name="remind_me")
    async def remind_me(self, event: AstrMessageEvent, text: str, when: str = "30分钟后") -> str:
        """给自己定个闹钟：过一会儿主动回来说一句话。用户说「半小时后提醒我喝水」「二十分钟后叫我」
        「明天八点跟我说早安」，或者你想过一阵子再回来说点什么，都用它。

        Args:
            text(string): 到点要说的话，写成你要说的原话，比如「该喝水了，别又忘了」
            when(string): 什么时候说，可以写「30分钟后」「两小时」「明天八点」「20:30」，默认 30 分钟后
        """
        now = self._now()
        at = parse_when(when, now)
        if at is None:
            return (
                f"「{when}」这个时间我没看懂。写成「30分钟后」「两个小时后」「明天八点」「20:30」这种才行。"
            )
        delay = (at - now).total_seconds()
        if delay < 5:
            return "这个时间已经过了或者太近（不到 5 秒），换个说法吧。"
        if delay > 7 * 86400:
            return "太远了，我只记七天以内的闹钟。"
        body = str(text or "").strip()
        if not body:
            return "要说什么没写，我记不了空闹钟。"
        if self._store is None:
            return "提醒队列没启动（插件初始化失败），这条先记不了。"
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        self._store.add(at, body, umo)
        return (
            f"记下了：{at.strftime('%m月%d日 %H:%M')}（还有 {_fmt_delta(delay)}），"
            f"到点我回来说「{body}」。"
        )

    def _render_reminders(self, rows: list[tuple[_dt.datetime, dict]], now: _dt.datetime) -> str:
        return _render_reminders(rows, now)

    @filter.llm_tool(name="list_reminders")
    async def list_reminders(self, event: AstrMessageEvent, scope: str = "当前会话") -> str:
        """看看自己还欠着哪些闹钟没响。用户问「我还有什么提醒」「你答应什么时候叫我」「你还有几个闹钟」
        时用它，别凭印象瞎答。

        Args:
            scope(string): 想看哪儿的闹钟，「当前会话」只看这一处的（默认），「全部」连别的渠道一起看
        """
        if self._store is None:
            return "提醒队列没启动（插件初始化失败），现在查不了。"
        now = self._now()
        everywhere = "全部" in str(scope or "")
        umo = "" if everywhere else str(getattr(event, "unified_msg_origin", "") or "")
        rows = self._store.upcoming(now, umo=umo, limit=10)
        if not rows:
            return "现在一个提醒都没有，都清干净了。" if everywhere else "这个会话里没有待响的提醒。"
        return self._render_reminders(rows, now)

    @filter.command("提醒")
    async def cmd_reminders(self, event: AstrMessageEvent):
        """（主人专用）列一下还有哪些提醒。"""
        if self._store is None:
            yield event.plain_result("提醒队列没启动，查不了。")
            return
        now = self._now()
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        rows = self._store.upcoming(now, umo=umo, limit=10)
        if not rows:
            yield event.plain_result("这会儿没有待响的提醒。")
            return
        yield event.plain_result(self._render_reminders(rows, now))
