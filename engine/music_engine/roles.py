"""段落角色归一化。

工程 / 歌词 / 曲风包里的段名写法很杂：``a``/``b``/``c``、``loop_a``、
``climax``、``drop``、``build``、``pre-chorus`` 都指同一批功能位。
编曲、旋律、能量表必须用同一套名字，否则「b 段」会掉进 verse 的默认值里，
副歌的鼓、音区、力度全都不到位。

这个模块只做一件事：把段名收敛到下面 7 个 canonical 角色。
未知名字原样返回（小写），不猜、不吞——
宁可让调用方看到 ``"foo"``，也不要静默当成主歌。

单字母只在 **完全就是一个字母** 时才当段落代号（``a``→verse、``b``→chorus、
``c``→bridge）；``ab``、``a1`` 这类工程 id 不在兜底范围内。
"""

import re

# 名字 -> canonical 角色。键统一小写、用下划线。
ROLE_MAP = {
    # 原样角色
    "intro": "intro",
    "outro": "outro",
    "verse": "verse",
    "chorus": "chorus",
    "bridge": "bridge",
    "prechorus": "prechorus",
    "solo": "solo",
    # 别名
    "hook": "chorus",
    "refrain": "chorus",
    "drop": "chorus",
    "climax": "chorus",
    "build": "prechorus",
    "release": "bridge",
    "break": "bridge",
    "loop_a": "verse",
    "loop_b": "verse",
    "interlude": "solo",
    "pre_chorus": "prechorus",
    # 中文段名（旧 melody._canon_role 支持过，不能退化）
    "主歌": "verse",
    "副歌": "chorus",
    "预副歌": "prechorus",
    "导歌": "prechorus",
    "桥段": "bridge",
    "桥": "bridge",
    "间奏": "solo",
    "前奏": "intro",
    "尾奏": "outro",
    "结尾": "outro",
    "高潮": "chorus",
}

# 单字母段名兜底：只在名字真的只有一个字母时生效。
LETTER_ROLE = {"a": "verse", "b": "chorus", "c": "bridge"}


def canon_role(name):
    """把任意段名收敛成 canonical 角色名（小写）。

    >>> canon_role("B")
    'chorus'
    >>> canon_role("pre-chorus")
    'prechorus'
    >>> canon_role("loop_a")
    'verse'
    >>> canon_role("foo")
    'foo'
    """
    raw = str(name or "").strip().lower()
    if not raw:
        return raw
    # 连字符 / 空格和工程里常见的尾部编号（chorus2、chorus_3）先归一
    key = raw.replace("-", "_").replace(" ", "_")
    key = re.sub(r"_?\d+$", "", key)
    if key in ROLE_MAP:
        return ROLE_MAP[key]
    # 单字母兜底只看原名的整体形状：a1 / ab 是工程 id，不当作段落代号
    if re.fullmatch(r"[a-z]", raw):
        return LETTER_ROLE.get(raw, raw)
    return raw
