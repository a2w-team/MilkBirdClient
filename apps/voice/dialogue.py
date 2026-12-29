"""A small, deterministic Mandarin dialogue for the meeting-room demo."""

import datetime as dt
import re
from dataclasses import dataclass, replace

ZONE = dt.timezone(dt.timedelta(hours=8))
DIGITS = "零一二三四五六七八九"


def number(m):
    s = m[0].replace("两", "二").replace("俩", "二").replace("〇", "零")
    if "十" in s:
        a, b = s.split("十", 1)
        if len(a) <= 1 and len(b) <= 1 and "十" not in b:
            return str((DIGITS.index(a) if a else 1) * 10 + DIGITS.index(b))
        return s
    return "".join(str(DIGITS.index(c)) for c in s)


def normalize(text):
    s = re.sub(r"[\s，,。！!？?、～]+", "", text.strip())
    s = s.replace("：", ":").replace("礼拜", "周").replace("星期", "周")
    s = s.replace("明早", "明天早上").replace("明晚", "明天晚上")
    s = s.replace("个半小时", "小时半").replace("半个小时", "半小时")
    s = s.replace("点钟", "点")
    return re.sub("[零一二三四五六七八九十两俩〇]+", number, s)


def clock(t):
    return f"{t // 60:02}:{t % 60:02}"


@dataclass
class Draft:
    date: dt.date | None = None
    start: int | None = None
    minutes: int | None = None
    people: int | None = None
    subject: str = ""
    index: int = 0
    period: str = ""

    def question(self):
        if not self.date and self.start is None:
            return "哪天几点？" if self.people else "哪天几点，几个人呀？"
        if not self.date:
            return "想订哪一天？"
        if self.start is None:
            return "几点开始？"
        if not self.people:
            return "有几个人参加？"
        if not self.minutes and not self.subject:
            return "开多久？会议叫什么？"
        if not self.minutes:
            return "要用多久？"
        if not self.subject:
            return "会议主题是什么？"
        return ""

    def update(self, raw, now, decision=None):
        s = normalize(raw)
        old = replace(self)
        for offset, day in enumerate(("今天", "明天", "后天")):
            if day in s:
                self.date = now.date() + dt.timedelta(days=offset)
        if m := re.search(r"(下)?周([1-7日天])", s):
            day = 7 if m[2] in "日天" else int(m[2])
            delta = day - now.isoweekday()
            self.date = now.date() + dt.timedelta(days=delta + (7 if m[1] or delta < 0 else 0))
        if m := re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", s):
            try:
                self.date = dt.date(*map(int, m.groups()))
            except ValueError:
                self.date = None
                return "这个日期不对，再说一次？"
        elif m := re.search(r"(?:(\d{1,2})月)?(\d{1,2})[号日]", s):
            try:
                self.date = now.date().replace(month=int(m[1] or now.month), day=int(m[2]))
            except ValueError:
                self.date = None
                return "这个日期不对，再说一次？"
        if m := re.search(r"上午|早上|中午|下午|晚上|傍晚", s):
            self.period = m[0]
        times = list(
            re.finditer(
                r"(\d{1,2})(?:点|:|时)(半|1刻|3刻|\d{1,2}分(?!钟)|(?<=:)\d{2}|(?<=点)\d{2}(?!个|人|位|分钟|小时))?",
                s,
            )
        )
        values = []
        for m in times:
            h = int(m[1])
            part = m[2] or "0"
            mm = {"半": 30, "1刻": 15, "3刻": 45}.get(part)
            if mm is None:
                mm = int(part.rstrip("分"))
            if h < 12 and (
                self.period in ("中午", "下午", "晚上", "傍晚")
                or not self.period
                and (1 <= h <= 7 or old.start is not None and old.start >= 720)
            ):
                h += 12
            if h >= 24 or mm >= 60:
                self.start = None
                return "时间不对，请再说一次。"
            values.append(60 * h + mm)
        if values:
            if len(values) == 2 and re.fullmatch(
                r"(?:到|至|-)(?:上午|中午|下午|晚上)?", s[times[0].end() : times[1].start()]
            ):
                self.minutes = values[1] - values[0]
                self.start = values[0]
            else:
                self.start = values[-1]
        if m := re.search(r"(?<!\d)(\d{1,3})(?:个?人|位|名)", re.sub(r"\d{1,2}:\d{2}", " ", s)):
            self.people = int(m[1])
        elif self.start is not None and not self.people and re.fullmatch(r"\d+", s):
            self.people = int(s)
        if m := re.search(r"(\d+)个?(?:小时|钟头)(半)?", s):
            self.minutes = int(m[1]) * 60 + (30 if m[2] else 0)
        elif "半小时" in s:
            self.minutes = 30
        elif m := re.search(r"(\d+)分钟", s):
            self.minutes = int(m[1])
        title = re.search(
            r"(?:会议主题|会议名(?:字)?|标题|主题|名字|就叫|叫做|叫)(?:改成|改为|换成|改叫|是|为)?[：: ]*([^，。！？,]+)",
            raw,
        )
        if title:
            self.subject = title[1].strip()
        elif decision and decision.subject:
            self.subject = decision.subject
        elif (
            old.question() == "会议主题是什么？"
            and old == self
            and len(raw) <= 40
            and s not in ("确认", "好的", "可以", "好", "提交", "继续")
        ):
            self.subject = raw.strip("，。 ")
        if decision:
            if self.people is None and re.search("人|位|名|仨|俩|我们|咱们", raw):
                self.people = decision.people
            if self.minutes is None and re.search("小时|分钟|钟头|刻钟", raw):
                self.minutes = decision.minutes
        if old != self:
            self.index = 0
        if re.search("换(一|1|衣)?(个|间|房)|下1间|其他房", s):
            self.index += 1
        if self.date and self.date < now.date():
            self.date = None
            return "日期已过，换一天吧。"
        if self.date and (
            self.date == now.date()
            and self.start is not None
            and self.start <= now.hour * 60 + now.minute
        ):
            self.start = None
            return "时间已过，换个时间吧。"
        if self.minutes is not None and not 0 < self.minutes < 1440:
            self.minutes = None
            return "要用多久？"
        if self.start is not None and self.minutes and self.start + self.minutes >= 1440:
            self.minutes = None
            return "不能跨天，要用多久？"
        if self.people is not None and not 1 <= self.people <= 500:
            self.people = None
            return "请再说一次人数。"
        if len(self.subject) > 40:
            self.subject = ""
            return "标题太长了，再短一点？"
        return self.question()
