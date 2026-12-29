"""Conservative Mandarin shortcuts. Partial speech has read-only access."""

import re

from dialogue import Draft, normalize


def booking_intent(text):
    return bool(re.search(
        r"会议室|开会的地方|开会的房|找.{0,6}(?:屋|开会|房间|场地|碰头)|"
        r"(?:[订定]|约|预约).{0,5}(?:会议|房间|场地|开会)|(?:开会|碰头).{0,8}(?:地方|屋|房|场地)",
        text,
    ))


def cancel(text):
    return re.fullmatch(
        r"(?:奶鸟|小奶鸟)?(?:请|帮我)?(?:算了)?(?:取消(?:这次|这个|当前)?(?:预约|预订|任务|操作)?|"
        r"算了|别[订定]了?|不[订定]了?|不用了|重新开始|重来)(?:吧|了)?", text
    )


def pause(text):
    return re.fullmatch(r"(?:请)?(?:等等|等1下|停下|停|暂停|打住|先停1下)", text)


def preview_day(text, now):
    probe = Draft()
    probe.update(text, now)
    return probe.date


# Match the whole utterance. A bystander mentioning an hour must not edit a card.
_DAY = r"(?:今天|明天|后天|下?周[1-7日天]|(?:\d{1,2}月)?\d{1,2}[号日]|\d{4}-\d{1,2}-\d{1,2})"
_TIME = r"(?:(?:上午|下午|中午|早上|晚上|傍晚)?\d{1,2}(?:点(?:半|\d{1,2}分?)?|:\d{2}|时))"
_DURATION = r"(?:半小时|\d+个?(?:小时半?|分钟|钟头))"
_COUNT = r"(?:\d+个?(?:人|位|名))"
_FIELDS = re.compile(
    rf"(?:(?:是|从|到|开|用|共|有|要|就|大概|开始|时间|改成|改为|改到)*"
    rf"(?:{_DAY}|{_TIME}|{_DURATION}|{_COUNT}))+(?:开始|结束|吧|就好|就行)?"
)
_CHANGE = re.compile(
    r"^(?:小?奶鸟)?(?:等1下|不对|等等)?(?:请|帮我|麻烦)?"
    r"(?:把)?(?:会议)?(?:时间|日期|人数|时长|开始时间)?(?:改成|改到|改为|改在|换到|换成|推迟到|提前到)"
)
_OTHER = re.compile(r"(?:小?奶鸟)?(?:请|帮我|再)?(?:换(?:1|衣)?(?:间|个|个房间)|下1间)(?:会议室|房间)?(?:吧)?")
_TITLE = re.compile(r"^(?:小?奶鸟)?(?:请|帮我)?(?:把)?(?:会议)?(?:主题|标题|名字)(?:改成|改为|换成|改叫)(.+)")


def title_change(raw):
    match = _TITLE.fullmatch(raw.strip("，。 "))
    return match[1].strip() if match else None


def edit(raw, reviewing=False):
    """Return a safe, complete local update, or None for all other speech."""
    if re.search(r"[?？]|吗|是不是|不要|不用|不能|能不能|别改|好不好|可不可以", raw):
        return None
    s = normalize(raw)
    if _OTHER.fullmatch(s):
        return "换一间"
    if title_change(raw) or (not reviewing and re.match(r"^(?:会议)?(?:主题|标题|名字)(?:是|叫|为|：).+", raw)):
        return raw
    # “不是三点，是四点” is explicit. “不是三点” alone must not set three.
    if m := re.fullmatch(rf"(?:不对)?不是{_TIME}(?:是|改成)({_TIME})", s):
        return m[1]
    change = _CHANGE.match(s)
    if change:
        s = s[change.end():]
    elif reviewing:
        return None
    if _FIELDS.fullmatch(s):
        return s
    return None
