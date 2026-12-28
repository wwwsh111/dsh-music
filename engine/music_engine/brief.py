"""创作简报（Brief）契约：先计划，再生成。

把用户的一句自然语言需求收敛成可校验的结构化制作规格，再交给工程 / 总谱
（plan.yaml）/ ABC 乐谱 / 自动编曲。规则启发式只做「契约校验 + 字段提取」，
不假装语义理解：解析不出来的字段留空，由 ``brief_validate`` 从曲风包补默认
值并写进 warnings，让调用方能明确看到哪些是用户说的、哪些是系统猜的。

对外稳定接口（主线程接线 music_brief 工具 / ``/v1/brief`` / ``/v1/panel/brief``）：

* ``brief_schema() -> dict``
* ``brief_parse(text: str) -> dict``
* ``brief_validate(brief) -> dict``       # dict 或 str -> {ok, brief, errors, warnings}
* ``brief_create(brief=None, name=None, text=None, compose=False, seed=None) -> dict``
* ``brief_examples() -> list[dict]``
* ``brief_example(example_id: str) -> dict``
* ``brief_action(args=None) -> dict``
"""

from __future__ import annotations

import difflib
import re
import time
from pathlib import Path

from .genres import default_bars, get_genre, list_genres
from .project import METERS, create_project, load_project, save_project
from .util import jdump, jload, key_name, parse_key

CONTRACT_VERSION = "1.0"
EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "assets" / "examples"

# 段落 canonical 角色（与 roles.py / project.py 对齐）
CANON_ROLES = ("intro", "verse", "prechorus", "chorus", "bridge", "solo", "outro")
SECTION_ENERGY = {"intro": 0.25, "verse": 0.5, "prechorus": 0.65, "chorus": 0.9,
                  "bridge": 0.55, "outro": 0.3, "solo": 0.7}

BPM_MIN, BPM_MAX = 40, 260
BARS_MIN, BARS_MAX = 8, 256
LANGUAGES = ("zh", "en")
VOICES = ("feiyu",)
VOCAL_STYLES = ("cute", "gentle")

# 归一化后的 brief 字段（顺序即 schema / JSON 展示顺序）
CONTRACT_FIELDS = ("title", "genre", "bpm", "key", "meter", "bars", "modifiers",
                   "theme", "language", "voice", "vocalStyle", "lyrics",
                   "structure", "notes", "seed")
# brief_parse 附加的元信息：brief_validate 静默忽略，不当成未知字段告警
PARSE_META_KEYS = ("parseNotes", "warnings")

_FLAT_KEYS = ("Db", "Eb", "Gb", "Ab", "Bb")


# ============================================================ 曲风别名

# 每个曲风的关键词。英文/含空格的关键词按词边界匹配（避免 pop 命中 citypop、
# rap 命中 trap），中文按子串匹配。多曲风同时命中时：最长关键词优先，
# 并列时 pop 优先（「流行摇滚」按 pop 处理），再按 _GENRE_PRIORITY 次序。
GENRE_ALIASES = {
    "vocalrock": ["vocalrock", "vocal rock", "燃系", "燃系摇滚", "热血摇滚", "燃摇滚"],
    "trap": ["trap", "陷阱说唱"],
    "hiphop": ["hiphop", "hip-hop", "hip hop", "说唱", "嘻哈", "rap", "饶舌",
               "boombap", "boom bap"],
    "synthwave": ["synthwave", "synth wave", "合成器", "赛博", "复古未来",
                  "80年代", "80 年代", "八十年代", "80s"],
    "guofeng": ["guofeng", "国风", "古风", "民乐", "戏腔", "中国风"],
    "lofi": ["lo-fi", "lofi", "lo fi", "学习", "助眠", "白噪音", "自习"],
    "citypop": ["citypop", "city pop", "城市流行", "都市流行", "都市", "复古流行"],
    "rnb": ["r&b", "rnb", "r & b", "节奏布鲁斯", "rhythm and blues"],
    "house": ["house", "浩室", "舞曲", "电子舞曲"],
    "kids": ["kids", "儿歌", "童谣", "儿童"],
    "acg": ["acg", "动漫", "二次元", "宅", "anime", "动画"],
    "folk": ["folk", "民谣", "木吉他", "原声吉他", "acoustic"],
    "rock": ["rock", "摇滚", "乐队"],
    "cinematic": ["cinematic", "电影", "史诗", "配乐", "管弦", "原声带",
                  "soundtrack", "orchestral"],
    "pop": ["pop", "流行", "抒情", "华语", "ballad", "pop music"],
}
_GENRE_PRIORITY = {g: i for i, g in enumerate(GENRE_ALIASES)}


def _genre_ids():
    return [g["id"] for g in list_genres()]


def _kw_hit(text, kw):
    """关键词是否命中；英文/数字关键词走词边界，中文走子串。"""
    if not kw:
        return False
    if re.fullmatch(r"[A-Za-z0-9 &\-\+]+", kw):
        pat = r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])"
        return re.search(pat, text, re.IGNORECASE) is not None
    return kw.lower() in text.lower()


def _parse_genre(text):
    """返回 (genre_id 或 None, 命中的曲风候选列表)。"""
    valid = set(_genre_ids())
    hits = []
    for gid, kws in GENRE_ALIASES.items():
        if gid not in valid:
            continue
        best = None
        for kw in kws:
            if _kw_hit(text, kw):
                cand = (len(kw), 1 if gid == "pop" else 0, -_GENRE_PRIORITY[gid], gid, kw)
                if best is None or cand > best:
                    best = cand
        if best is not None:
            hits.append(best)
    if not hits:
        return None, []
    hits.sort(reverse=True)
    chosen = hits[0][3]
    candidates = []
    for h in hits:
        if h[3] not in candidates:
            candidates.append(h[3])
    return chosen, candidates


# ============================================================ 曲风 alias 的展示

def _default_title(theme):
    if theme:
        t = re.sub(r"\s+", "", str(theme)).strip("《》「」『』\"'“”")
        if t:
            return t[:16]
    return "未命名-" + time.strftime("%m%d-%H%M")


def _pack_default_bars(pack):
    structure = list(pack.get("structure") or ["intro", "verse", "chorus", "outro"])
    return sum(default_bars(s) for s in structure)


def _pack_mid_bpm(pack):
    bpm = pack.get("bpm") or [90, 120]
    try:
        return int(round((float(bpm[0]) + float(bpm[1])) / 2.0))
    except (TypeError, ValueError, IndexError):
        return 100


def _pack_default_key(pack):
    return pack.get("defaultKey") or "C"


# ============================================================ 调性

def _canonical_key(raw):
    """用 util.parse_key 校验并归一化。降号调保留 Bb/Eb/Ab/Db/Gb 的降号拼写。"""
    txt = str(raw).strip()
    info = parse_key(txt)
    m = re.match(r"^([A-Ga-g])b", txt)
    if m:
        flat = m.group(1).upper() + "b"
        if flat in _FLAT_KEYS and parse_key(flat)["pc"] == info["pc"]:
            return flat + ("m" if info["mode"] == "minor" else "")
    return key_name(info)


def _key_from_match(candidate):
    try:
        return _canonical_key(candidate)
    except Exception:
        return None


# ============================================================ 自然语言解析

_LYRICS_RE = re.compile(
    r"(?:歌词\s*[:：]|(?<![作填写])词\s*[:：]|(?<![A-Za-z])lyrics\s*[:：])",
    re.IGNORECASE)


def _extract_lyrics(text):
    """拆出「歌词：」后的整段文本；返回 (lyrics 或 None, 其余 prompt 文本)。"""
    m = _LYRICS_RE.search(text)
    if not m:
        return None, text
    lyrics = text[m.end():].strip()
    if not lyrics:
        return None, text[:m.start()].strip()
    return lyrics, text[:m.start()].strip()


def _parse_language(text):
    if re.search(r"(英文歌词|英文歌|英文|英语|(?<![A-Za-z])english(?![A-Za-z]))",
                 text, re.IGNORECASE):
        return "en"
    if not re.search(r"[\u4e00-\u9fff]", text) and re.search(r"[A-Za-z]", text):
        return "en"
    return "zh"


def _cut_specs(s):
    """把标题尾巴上可能粘上的速度/小节等规格词切掉。"""
    parts = re.split(r"\s*(?=\d+\s*(?:bpm|BPM)|速度|BPM|bpm|每分钟|\d+\s*小节|小节)",
                     s, maxsplit=1)
    return parts[0].strip() if parts else s.strip()


def _parse_title(text):
    m = re.search(r"《([^》\n]{1,40})》", text)
    if m:
        return m.group(1).strip()
    m = re.search(
        r"(?:歌名|名字|曲名|标题)\s*(?:(?:叫做|叫|是|为)\s*|[:：]\s*)[《「『\"“]?"
        r"([^，,。！？!?\n；;」』\"”》]{1,40})", text)
    if m:
        title = _cut_specs(m.group(1).strip().strip("《》「」『』\"'“”"))
        if title:
            return title
    m = re.search(
        r"(?:名叫|叫做|名为)\s*[《「『\"“]?"
        r"([^，,。！？!?\n；;」』\"”》]{1,40})", text)
    if m:
        title = _cut_specs(m.group(1).strip().strip("《》「」『』\"'“”"))
        if title:
            return title
    m = re.search(r"(?<![A-Za-z])title\s*[:=]\s*[\"']?([^,.\n;]{1,40})",
                  text, re.IGNORECASE)
    if m:
        title = _cut_specs(m.group(1).strip().strip("\"'“”"))
        if title:
            return title
    return ""


def _clean_theme(fragment):
    s = str(fragment or "").strip().strip("：:，,。.！!？?；;\"'“”「」『』《》")
    s = re.sub(
        r"^(?:请|麻烦)?(?:帮我|给我)?(?:写|做|来|创作|生成|编)"
        r"(?:一首|一个|一段|一支|首|个)?\s*", "", s)
    s = s.strip()
    s = re.sub(
        r"的(?:一首)?(?:歌|歌曲|曲子|音乐|故事|民谣|摇滚|说唱|乐曲|作品|儿歌|小调)$",
        "", s).strip()
    if len(s) > 60:
        s = s[:60]
    return s


def _parse_theme(work):
    if not work:
        return ""
    patterns = [
        r"主题(?!曲)\s*(?:是|为|叫|[:：])?\s*([^，,。！？!?\n；;]+)",
        r"关于\s*([^，,。！？!?\n；;]+)",
        r"(?:讲述|讲的是|描写|描绘|表达)\s*[:：]?\s*([^，,。！？!?\n；;]+)",
    ]
    for pat in patterns:
        m = re.search(pat, work)
        if m:
            theme = _clean_theme(m.group(1))
            if theme:
                return theme
    # 没有显式主题词：取整句（首句），限 60 字
    first = re.split(r"[。！？!?\n]", work.strip())[0]
    first = re.sub(r"\s+", " ", first).strip()
    return _clean_theme(first)


def _parse_bpm(work):
    """返回 (bpm 或 None, warnings 列表)。"""
    warnings = []
    explicit = None
    patterns = [
        r"(\d+(?:\.\d+)?)\s*(?:bpm|拍\s*/\s*分钟|拍每分钟)",
        r"(?<![A-Za-z])bpm\s*[:=：]?\s*(\d+(?:\.\d+)?)",
        r"速度\s*(?:为|是|约|差不多|调到|定在|[:：=])?\s*(\d+(?:\.\d+)?)",
        r"每分钟\s*(\d+(?:\.\d+)?)\s*拍",
        r"(\d+(?:\.\d+)?)\s*(?:拍/分|拍\/分钟)",
    ]
    for pat in patterns:
        m = re.search(pat, work, re.IGNORECASE)
        if m:
            explicit = float(m.group(1))
            break
    if explicit is not None:
        val = int(round(explicit))
        if val < BPM_MIN:
            warnings.append(f"BPM {val} 低于 {BPM_MIN}，已夹取为 {BPM_MIN}")
            val = BPM_MIN
        elif val > BPM_MAX:
            warnings.append(f"BPM {val} 高于 {BPM_MAX}，已夹取为 {BPM_MAX}")
            val = BPM_MAX
        return val, warnings

    # 相对速度词（按先长后短的顺序匹配）
    rel_rules = [
        (r"很慢", 65, "很慢"),
        (r"偏慢", 80, "偏慢"),
        (r"中速|中板", 100, "中速"),
        (r"偏快", 120, "偏快"),
        (r"较快", 120, "较快"),
        (r"(?<![轻欢愉痛爽凉明勤])快(?!乐|活)", 130, "快"),
        (r"(?<![傲怠浪很])慢", 75, "慢"),
    ]
    for pat, val, label in rel_rules:
        if re.search(pat, work):
            warnings.append(f"未指定具体 BPM，已按「{label}」推断为 {val}")
            return val, warnings
    return None, warnings


def _parse_key(work):
    # 1) 中文升降号 + 字母（升C / 降B / 降E大调 / 升F小调）
    for m in re.finditer(r"(降|升|♭|♯)\s*([A-Ga-g])\s*(大调|小调|调)?", work):
        acc = "b" if m.group(1) in ("降", "♭") else "#"
        cand = m.group(2).upper() + acc + ("m" if m.group(3) == "小调" else "")
        key = _key_from_match(cand)
        if key:
            return key
    # 2) 字母 + 大调/小调/调（C大调、A小调、F#m调、Bb调）
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Ga-g])([#b]?)(m?)\s*(大调|小调|调)",
                         work):
        mode_m = "m" if (m.group(3) == "m" or m.group(4) == "小调") else ""
        cand = m.group(1).upper() + m.group(2) + mode_m
        key = _key_from_match(cand)
        if key:
            return key
    # 3) 英文 C major / A minor
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Ga-g])([#b]?)\s*(major|minor)\b",
                         work, re.IGNORECASE):
        mode_m = "m" if m.group(3).lower() == "minor" else ""
        cand = m.group(1).upper() + m.group(2) + mode_m
        key = _key_from_match(cand)
        if key:
            return key
    # 4) key: Am / 调性：F#m
    for m in re.finditer(
            r"(?:(?<![A-Za-z])key|调性|调号)\s*[:=：]?\s*([A-Ga-g][#b]?m?)(?![A-Za-z0-9])",
            work, re.IGNORECASE):
        key = _key_from_match(m.group(1))
        if key:
            return key
    # 5) 独立的带小调/色彩后缀写法：Am、F#m、Bbmaj7、C#m7、G7
    for m in re.finditer(
            r"(?<![A-Za-z0-9#])([A-G][#b]?(?:maj9|maj7|maj|m9|m7|m6|m|dim7|dim|"
            r"sus4|sus2|add9|9|7|6))(?![A-Za-z0-9])", work):
        key = _key_from_match(m.group(1))
        if key:
            return key
    return None


_METER_WORDS = [
    ("十二拍子", "12/8"), ("六拍子", "6/8"), ("三拍子", "3/4"),
    ("四拍子", "4/4"), ("二拍子", "2/4"),
    ("华尔兹", "3/4"), ("waltz", "3/4"),
]


def _parse_meter(work):
    """返回 (meter 或 None, warnings 列表)。"""
    warnings = []
    for word, meter in _METER_WORDS:
        if word in work.lower():
            return meter, warnings
    m = re.search(r"(?<!\d)(\d{1,2})\s*/\s*(\d)(?!\d)\s*拍?", work)
    if m:
        meter = f"{int(m.group(1))}/{int(m.group(2))}"
        if meter in METERS:
            return meter, warnings
        warnings.append(f"不支持的拍号 {meter}（可用：{', '.join(METERS)}），已忽略")
    return None, warnings


def _parse_bars(work):
    """返回 (bars 或 None, warnings 列表)。"""
    warnings = []
    m = re.search(r"(\d+)\s*(?:个)?\s*(?:小节|bars?\b)", work, re.IGNORECASE)
    if not m:
        m = re.search(r"(?:小节数?|bars?)\s*[:=：]\s*(\d+)", work, re.IGNORECASE)
    if not m:
        return None, warnings
    val = int(m.group(1))
    if val < BARS_MIN:
        warnings.append(f"小节数 {val} 少于 {BARS_MIN}，已夹取为 {BARS_MIN}")
        val = BARS_MIN
    elif val > BARS_MAX:
        warnings.append(f"小节数 {val} 超过 {BARS_MAX}，已夹取为 {BARS_MAX}")
        val = BARS_MAX
    return val, warnings


# 情绪/氛围词表：token 用统一写法，正则命中任一触发词即写入 modifiers。
MOOD_RULES = [
    ("温暖", r"温暖|温馨|暖意|暖心|warm"),
    ("治愈", r"治愈|疗愈|healing"),
    ("复古", r"复古|retro"),
    ("怀旧", r"怀旧|回忆|怀念|nostalg"),
    ("浪漫", r"浪漫|romantic"),
    ("甜蜜", r"甜蜜|sweet"),
    ("清新", r"清新|清爽|清澈|fresh"),
    ("轻快", r"轻快|欢快|upbeat"),
    ("安静", r"安静|宁静|静谧|quiet|calm"),
    ("慵懒", r"慵懒|懒散|松弛|慵懒|laid[- ]?back|lazy"),
    ("自由", r"自由|自在"),
    ("青春", r"青春|少年|校园|操场|学生时代|年轻"),
    ("励志", r"励志|加油|打气|梦想|追梦|奋斗|拼搏|inspiring"),
    ("热血", r"热血"),
    ("燃", r"燃"),
    ("热情", r"热情|热烈"),
    ("悲伤", r"悲伤|伤感|难过|忧伤|伤心|sad"),
    ("失恋", r"失恋|分手"),
    ("孤独", r"孤独|孤单|寂寞|lonely"),
    ("思念", r"思念|想念|牵挂|想家"),
    ("毕业", r"毕业"),
    ("冬日", r"冬日|冬天|冬季|寒冬|初雪|下雪|雪夜"),
    ("圣诞", r"圣诞|christmas"),
    ("夏", r"夏天|夏日|夏季|盛夏|初夏|夏夜|夏"),
    ("雨", r"雨"),
    ("海", r"海边|大海|海浪|海风|海岸|海滩|看海|海面|海水|海"),
    ("夜晚", r"夜晚|深夜|午夜|夜景|夜色|夜空|雨夜|月夜|月色|月光|月亮|"
             r"夜行|夏夜|冬夜|夜里|今晚|昨夜|星夜|彻夜|熬夜|夜(?!店|市|宵)"),
    ("城市", r"城市|都市|街道|街头"),
    ("霓虹", r"霓虹|neon"),
    ("夜店", r"夜店|酒吧|派对|nightclub|club"),
    ("舞池", r"舞池|跳舞|蹦迪|disco|舞蹈"),
    ("赛博", r"赛博|cyber"),
    ("迷幻", r"迷幻|梦幻|朦胧|psychedelic|dreamy"),
    ("星空", r"星空|繁星|银河|星辰"),
    ("黄昏", r"黄昏|傍晚|夕阳|日落|晚霞"),
    ("清晨", r"清晨|早晨|黎明|日出"),
]


def _parse_modifiers(work):
    out = []
    for token, pat in MOOD_RULES:
        if re.search(pat, work, re.IGNORECASE):
            if token not in out:
                out.append(token)
    return out


def _parse_vocal_style(work):
    if re.search(r"温柔|抒情|治愈|轻|gentle|soft|tender", work, re.IGNORECASE):
        return "gentle"
    return "cute"


def brief_parse(text: str) -> dict:
    """中文/英文自然语言 -> 候选 brief（只填能解析出的字段 + warnings/parseNotes）。"""
    if not isinstance(text, str):
        raise ValueError("text 必须是字符串")
    raw = text.strip()
    if not raw:
        raise ValueError("text 不能为空")

    warnings = []
    notes = {}

    lyrics_text, work = _extract_lyrics(raw)
    if not work:
        # 整段都是歌词：其余字段没有可解析的 prompt 文本
        work = ""

    language = _parse_language(raw)
    title = _parse_title(work)
    genre, genre_candidates = _parse_genre(work)
    if genre is None:
        genre = "citypop"
        warnings.append("未识别出曲风，已默认使用 citypop（可用：" + ", ".join(_genre_ids()) + "）")
    if len(genre_candidates) > 1:
        notes["genreCandidates"] = genre_candidates

    bpm, bpm_warnings = _parse_bpm(work)
    warnings.extend(bpm_warnings)
    key = _parse_key(work)
    meter, meter_warnings = _parse_meter(work)
    warnings.extend(meter_warnings)
    bars, bars_warnings = _parse_bars(work)
    warnings.extend(bars_warnings)
    modifiers = _parse_modifiers(work)
    theme = _parse_theme(work)
    vocal_style = _parse_vocal_style(work)

    out = {}
    if title:
        out["title"] = title
    out["genre"] = genre
    if bpm is not None:
        out["bpm"] = bpm
    if key:
        out["key"] = key
    if meter:
        out["meter"] = meter
    if bars is not None:
        out["bars"] = bars
    if modifiers:
        out["modifiers"] = modifiers
    if theme:
        out["theme"] = theme
    out["language"] = language
    out["voice"] = "feiyu"
    out["vocalStyle"] = vocal_style
    if lyrics_text:
        out["lyrics"] = lyrics_text
    if genre_candidates:
        notes["genreHits"] = genre_candidates
    if bpm is not None:
        notes["bpmSource"] = "explicit" if not bpm_warnings or "夹取" in "".join(bpm_warnings) \
            else "relative"
    out["warnings"] = warnings
    out["parseNotes"] = notes
    return out


# ============================================================ 校验归一化

def _coerce_int(value):
    """数字/整数值字符串 -> int；失败返回 None。bool 不算整数。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        s = value.strip()
        if re.fullmatch(r"[+-]?\d+", s):
            try:
                return int(s)
            except ValueError:
                return None
        if re.fullmatch(r"[+-]?\d+\.0+", s):
            return int(float(s))
    return None


def _empty_normalized():
    return {
        "title": "", "genre": "", "bpm": None, "key": "", "meter": "4/4",
        "bars": None, "modifiers": [], "theme": "", "language": "zh",
        "voice": "feiyu", "vocalStyle": "cute", "lyrics": "", "structure": None,
        "notes": "", "seed": None,
    }


def _validate_structure(raw, errors):
    """校验 structure 列表；合法返回归一化列表，否则 None。"""
    if raw is None or raw == []:
        return None
    if not isinstance(raw, (list, tuple)):
        errors.append("structure 必须是列表：[{name, role, bars}]")
        return None
    out = []
    ok = True
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(f"structure[{idx}] 必须是对象 {{name, role, bars}}")
            ok = False
            continue
        role_raw = item.get("role")
        role = str(role_raw).strip().lower() if role_raw is not None else ""
        if role not in CANON_ROLES:
            errors.append(
                f"structure[{idx}].role 不合法：{role_raw!r}"
                f"（可用：{', '.join(CANON_ROLES)}）")
            ok = False
        bars_i = _coerce_int(item.get("bars"))
        if bars_i is None or bars_i <= 0:
            errors.append(f"structure[{idx}].bars 必须是正整数：{item.get('bars')!r}")
            ok = False
        name_raw = item.get("name")
        name = str(name_raw).strip() if name_raw is not None else ""
        if not name:
            name = role
        if role in CANON_ROLES and bars_i is not None and bars_i > 0:
            out.append({"name": name, "role": role, "bars": bars_i})
    if not ok:
        return None
    if not out:
        return None
    total = sum(s["bars"] for s in out)
    if total < BARS_MIN or total > BARS_MAX:
        errors.append(
            f"structure 总小节数 {total} 超出允许范围 {BARS_MIN}–{BARS_MAX}")
        return None
    return out


def brief_validate(brief) -> dict:
    """校验 Brief（dict，或自然语言 str），补全默认值并返回归一化结果。"""
    errors = []
    warnings = []
    if isinstance(brief, str):
        try:
            parsed = brief_parse(brief)
        except ValueError as exc:
            return {"ok": False, "brief": _empty_normalized(),
                    "errors": [str(exc)], "warnings": []}
        warnings.extend(parsed.get("warnings") or [])
        data = {k: v for k, v in parsed.items() if k not in PARSE_META_KEYS}
    elif isinstance(brief, dict):
        data = dict(brief)
    elif brief is None:
        return {"ok": False, "brief": _empty_normalized(),
                "errors": ["brief 必须是 dict 或自然语言字符串"], "warnings": []}
    else:
        return {"ok": False, "brief": _empty_normalized(),
                "errors": ["brief 必须是 dict 或自然语言字符串"], "warnings": []}

    # ---- 未知键（parseNotes / warnings 是 parse 元信息，静默剔除）
    allowed = set(CONTRACT_FIELDS) | {"mood"} | set(PARSE_META_KEYS)
    for k in data:
        if k not in allowed:
            warnings.append(f"忽略未知字段：{k}")

    normalized = _empty_normalized()

    # ---- 曲风
    genre_ids = _genre_ids()
    raw_genre = data.get("genre")
    if raw_genre is None or (isinstance(raw_genre, str) and not raw_genre.strip()):
        genre = "citypop"
        warnings.append("未指定曲风，已默认使用 citypop（可用：" + ", ".join(genre_ids) + "）")
    else:
        genre = str(raw_genre).strip().lower()
        if genre not in genre_ids:
            close = difflib.get_close_matches(genre, genre_ids, n=3, cutoff=0.3)
            if close:
                sug = "是否想用：" + ", ".join(close)
            else:
                sug = "可用：" + ", ".join(genre_ids)
            errors.append(f"未知曲风：{raw_genre}（{sug}）")
    normalized["genre"] = genre

    valid_genre = genre if genre in genre_ids else "citypop"
    try:
        pack = get_genre(valid_genre)
    except Exception:
        pack = {"bpm": [90, 120], "structure": ["intro", "verse", "chorus", "outro"],
                "defaultKey": "C", "progressions": [["I", "V", "vi", "IV"]]}

    # ---- BPM
    mid_bpm = _pack_mid_bpm(pack)
    raw_bpm = data.get("bpm")
    if raw_bpm is None or (isinstance(raw_bpm, str) and not raw_bpm.strip()):
        normalized["bpm"] = mid_bpm
        warnings.append(f"未指定 bpm，已按 {valid_genre} 曲风包中点使用 {mid_bpm}")
    else:
        bpm_i = _coerce_int(raw_bpm)
        if bpm_i is None:
            errors.append(f"bpm 必须是 {BPM_MIN}–{BPM_MAX} 的整数：{raw_bpm!r}")
            normalized["bpm"] = mid_bpm
        elif bpm_i < BPM_MIN or bpm_i > BPM_MAX:
            errors.append(f"bpm 超出范围 {BPM_MIN}–{BPM_MAX}：{bpm_i}")
            normalized["bpm"] = mid_bpm
        else:
            normalized["bpm"] = bpm_i

    # ---- 调性
    default_key = _pack_default_key(pack)
    raw_key = data.get("key")
    if raw_key is None or (isinstance(raw_key, str) and not raw_key.strip()):
        normalized["key"] = default_key
        warnings.append(f"未指定 key，已按曲风包默认使用 {default_key}")
    else:
        try:
            normalized["key"] = _canonical_key(raw_key)
        except Exception:
            errors.append(f"无法识别的调性：{raw_key!r}（示例：C、Am、F#m、Bb）")
            normalized["key"] = default_key

    # ---- 拍号
    raw_meter = data.get("meter")
    if raw_meter is None or (isinstance(raw_meter, str) and not raw_meter.strip()):
        normalized["meter"] = "4/4"
    else:
        meter = str(raw_meter).strip().replace(" ", "")
        if meter in METERS:
            normalized["meter"] = meter
        else:
            errors.append(f"不支持的拍号：{raw_meter}（可用：{', '.join(METERS)}）")
            normalized["meter"] = "4/4"

    # ---- 段落结构
    structure = _validate_structure(data.get("structure"), errors)
    normalized["structure"] = structure

    # ---- 小节数
    raw_bars = data.get("bars")
    explicit_bars = not (raw_bars is None or (isinstance(raw_bars, str) and not raw_bars.strip()))
    bars_i = None
    if explicit_bars:
        bars_i = _coerce_int(raw_bars)
        if bars_i is None:
            errors.append(f"bars 必须是 {BARS_MIN}–{BARS_MAX} 的整数：{raw_bars!r}")
        elif bars_i < BARS_MIN or bars_i > BARS_MAX:
            errors.append(f"bars 超出范围 {BARS_MIN}–{BARS_MAX}：{bars_i}")
            bars_i = None
    if structure is not None:
        struct_total = sum(s["bars"] for s in structure)
        if explicit_bars and bars_i is not None and bars_i != struct_total:
            errors.append(f"structure 总小节数 {struct_total} 与 bars={bars_i} 不一致")
        normalized["bars"] = bars_i if (explicit_bars and bars_i is not None) else struct_total
    elif explicit_bars and bars_i is not None:
        normalized["bars"] = bars_i
    else:
        default_total = _pack_default_bars(pack)
        normalized["bars"] = default_total
        warnings.append(f"未指定 bars，已按曲风默认结构总小节使用 {default_total}")

    # ---- modifiers / mood
    mods = []

    def _add_mods(value, field):
        if value is None:
            return
        if isinstance(value, str):
            parts = [p for p in re.split(r"[,，、;；\s]+", value) if p.strip()]
        elif isinstance(value, (list, tuple)):
            parts = []
            for x in value:
                if isinstance(x, str):
                    parts.append(x.strip())
                elif isinstance(x, (int, float)) and not isinstance(x, bool):
                    parts.append(str(x))
                else:
                    errors.append(f"{field} 的元素必须是字符串")
        else:
            errors.append(f"{field} 必须是字符串数组")
            return
        for p in parts:
            p = p.strip()
            if p and p not in mods:
                mods.append(p)

    _add_mods(data.get("modifiers"), "modifiers")
    _add_mods(data.get("mood"), "mood")
    normalized["modifiers"] = mods

    # ---- 文本字段
    for field in ("title", "theme", "lyrics", "notes"):
        raw_val = data.get(field)
        if raw_val is None:
            normalized[field] = ""
        elif isinstance(raw_val, str):
            normalized[field] = raw_val.strip()
        else:
            errors.append(f"{field} 必须是字符串")
            normalized[field] = ""
    if not normalized["title"]:
        normalized["title"] = _default_title(normalized["theme"])

    # ---- 语言 / 音色 / 演唱风格
    raw_lang = data.get("language")
    if raw_lang is None or (isinstance(raw_lang, str) and not raw_lang.strip()):
        normalized["language"] = "zh"
    else:
        lang = str(raw_lang).strip().lower()
        lang_alias = {"cn": "zh", "中文": "zh", "chinese": "zh", "mandarin": "zh",
                      "english": "en", "英文": "en", "英语": "en"}
        lang = lang_alias.get(lang, lang)
        if lang in LANGUAGES:
            normalized["language"] = lang
        else:
            errors.append(f"language 只支持 zh / en：{raw_lang!r}")
            normalized["language"] = "zh"

    raw_voice = data.get("voice")
    if raw_voice is None or (isinstance(raw_voice, str) and not raw_voice.strip()):
        normalized["voice"] = "feiyu"
    else:
        voice = str(raw_voice).strip().lower()
        if voice in VOICES:
            normalized["voice"] = voice
        else:
            errors.append(f"voice 只支持 {', '.join(VOICES)}：{raw_voice!r}")
            normalized["voice"] = "feiyu"

    raw_style = data.get("vocalStyle")
    if raw_style is None or (isinstance(raw_style, str) and not raw_style.strip()):
        normalized["vocalStyle"] = "cute"
    else:
        style = str(raw_style).strip().lower()
        style_alias = {"温柔": "gentle", "抒情": "gentle", "治愈": "gentle", "轻": "gentle"}
        style = style_alias.get(style, style)
        if style in VOCAL_STYLES:
            normalized["vocalStyle"] = style
        else:
            errors.append(f"vocalStyle 只支持 cute / gentle：{raw_style!r}")
            normalized["vocalStyle"] = "cute"

    # ---- seed
    raw_seed = data.get("seed")
    if raw_seed is None or (isinstance(raw_seed, str) and not raw_seed.strip()):
        normalized["seed"] = None
    else:
        seed_i = _coerce_int(raw_seed)
        if seed_i is None:
            errors.append(f"seed 必须是整数：{raw_seed!r}")
        else:
            normalized["seed"] = seed_i

    # 只保留契约字段（固定顺序）
    normalized = {k: normalized[k] for k in CONTRACT_FIELDS}
    return {"ok": len(errors) == 0, "brief": normalized,
            "errors": errors, "warnings": warnings}


# ============================================================ 建工程

def _sections_from_structure(structure, pack):
    """按 brief.structure 重建 project['sections']（与 project.py 同款规则）。"""
    progressions = pack.get("progressions") or [["I", "V", "vi", "IV"]]
    sections = []
    bar = 1
    for i, item in enumerate(structure):
        role = item["role"]
        nbars = int(item["bars"])
        prog = progressions[i % len(progressions)]
        chords = [prog[j % len(prog)] for j in range(nbars)]
        sections.append({
            "id": f"{role}{i + 1}", "role": role, "startBar": bar, "bars": nbars,
            "energy": SECTION_ENERGY.get(role, 0.6), "chords": chords,
        })
        bar += nbars
    return sections


def _rebalance_sections(sections, target, pack):
    """确保 sum(section.bars) == target；必要时增减末尾段并重算 startBar/chords。"""
    if not sections:
        return sections
    progressions = pack.get("progressions") or [["I", "V", "vi", "IV"]]
    total = sum(int(s["bars"]) for s in sections)
    diff = int(target) - total
    changed = set()
    if diff > 0:
        sections[-1]["bars"] = int(sections[-1]["bars"]) + diff
        changed.add(len(sections) - 1)
    elif diff < 0:
        need = -diff
        for j in range(len(sections) - 1, -1, -1):
            if need <= 0:
                break
            can_take = max(0, int(sections[j]["bars"]) - 1)
            take = min(need, can_take)
            if take:
                sections[j]["bars"] = int(sections[j]["bars"]) - take
                changed.add(j)
                need -= take
        if need > 0:
            # 极端情况：段落太多每段至少 1 小节仍放不下 —— 从尾部合并/裁剪
            while len(sections) > 1 and need > 0:
                removed = sections.pop()
                need -= max(0, int(removed["bars"]) - 1)
            if need > 0:
                sections = sections[:1]
                sections[0]["bars"] = max(1, int(target))
        # 标记重算
        for i in range(len(sections)):
            changed.add(i)
    bar = 1
    for i, sec in enumerate(sections):
        if i in changed:
            prog = progressions[i % len(progressions)]
            sec["chords"] = [prog[j % len(prog)] for j in range(int(sec["bars"]))]
        sec["startBar"] = bar
        bar += int(sec["bars"])
    return sections


def _compact_compose_result(res):
    """compose 返回值 -> 可 JSON 序列化的小摘要（不整份塞 MIDI 明细）。"""
    written = {}
    for tid, info in (res.get("written") or {}).items():
        if isinstance(info, dict):
            written[tid] = int(info.get("notes") or 0)
        else:
            written[tid] = info
    out = {
        "ok": bool(res.get("ok", True)),
        "written": written,
        "vocalNotes": int(res.get("vocalNotes") or 0),
        "harmonyNotes": int(res.get("harmonyNotes") or 0),
        "durationSec": res.get("durationSec"),
    }
    if res.get("standard") is not None:
        out["standard"] = res.get("standard")
    if res.get("score") is not None:
        out["score"] = res.get("score")
    return out


def brief_create(brief=None, name=None, text=None, compose=False, seed=None) -> dict:
    """按 Brief 创建工程；compose=True 时立即跑一次真实编曲。"""
    parse_warnings = []

    def _strip_meta(parsed):
        parse_warnings.extend(parsed.get("warnings") or [])
        return {k: v for k, v in parsed.items() if k not in PARSE_META_KEYS}

    if isinstance(brief, str):
        merged = _strip_meta(brief_parse(brief))
        if text:
            # 两个都给时 brief 字符串优先
            merged = {**_strip_meta(brief_parse(text)), **merged}
    elif isinstance(brief, dict):
        merged = dict(brief)
        if text:
            merged = {**_strip_meta(brief_parse(text)), **merged}
    elif brief is None:
        merged = _strip_meta(brief_parse(text)) if text else None
    else:
        merged = brief

    valid = brief_validate(merged)
    if not valid["ok"]:
        raise ValueError("Brief 校验失败：" + "；".join(valid["errors"]))
    b = valid["brief"]
    warnings = []
    for w in parse_warnings + valid["warnings"]:
        if w not in warnings:
            warnings.append(w)

    genre = b["genre"]
    pack = get_genre(genre)
    made = create_project(name=name or b["title"], genre=genre, bpm=b["bpm"],
                          key=b["key"], bars=b["bars"], meter=b["meter"])
    base = Path(made["project"])
    project = load_project(base)

    # 段落：brief 带 structure 时严格按它重建；否则确保 sum(bars) == brief.bars
    if b.get("structure"):
        project["sections"] = _sections_from_structure(b["structure"], pack)
    else:
        project["sections"] = _rebalance_sections(project.get("sections") or [],
                                                  b["bars"], pack)

    # 写入 brief 派生字段
    project["modifiers"] = list(b["modifiers"])
    vocal = project.setdefault("vocal", {})
    vocal["voice"] = b["voice"]
    vocal["style"] = b["vocalStyle"]
    vocal["language"] = b["language"]
    effective_seed = seed if seed is not None else b.get("seed")
    if effective_seed is not None:
        try:
            effective_seed = int(effective_seed)
        except (TypeError, ValueError):
            raise ValueError(f"seed 必须是整数：{seed!r}")
        project["seed"] = effective_seed
    project["brief"] = {"version": CONTRACT_VERSION, **b, "sourceText": text or ""}
    save_project(base, project)

    # 歌词：交给 lyrics.set_lyrics 写 lyrics/lyrics.json + lyrics.txt；失败只 warning
    if b.get("lyrics"):
        try:
            from . import lyrics as lyrics_mod
            lyrics_res = lyrics_mod.set_lyrics(base, b["lyrics"], bpm=b["bpm"],
                                               meter=b["meter"])
            if lyrics_res.get("warnings"):
                warnings.extend(f"歌词校验：{w}" for w in lyrics_res["warnings"])
            try:
                rec_path = base / "lyrics" / "lyrics.json"
                rec = jload(rec_path, {}) or {}
                if rec.get("language") != b["language"]:
                    rec["language"] = b["language"]
                    jdump(rec_path, rec)
            except Exception as exc:  # pragma: no cover - 写语言标签失败不影响主流程
                warnings.append(f"歌词语言标记写回失败：{exc}")
        except Exception as exc:
            warnings.append(f"歌词写入失败：{exc}")

    composed = False
    compose_summary = None
    if compose:
        from . import compose as compose_mod
        try:
            res = compose_mod.compose(base, seed=effective_seed)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(
                f"工程已创建（{base}），但自动编曲失败：{exc}") from exc
        composed = True
        compose_summary = _compact_compose_result(res or {})

    title = project.get("title") or b["title"] or base.name
    note = f"已创建：{title}（{genre} · {b['bpm']} BPM · {b['key']}）"
    next_steps = []
    if not b.get("lyrics"):
        next_steps.append("用 music_lyrics / music_plan 写歌词，或用 music_plan action=get 查看总谱")
    else:
        next_steps.append("用 music_plan action=get 查看/微调总谱与歌词")
    if not composed:
        next_steps.append("用 music_compose 编曲（或 brief_create compose=true）")
    next_steps.append("用 music_score 写/改 ABC 乐谱，用 music_render 渲染试听")

    return {
        "ok": True,
        "project": str(base),
        "brief": b,
        "composed": composed,
        "compose": compose_summary,
        "note": note,
        "next": next_steps,
        "warnings": warnings,
    }


# ============================================================ Schema

def brief_schema() -> dict:
    ids = _genre_ids()
    fields = {
        "title": {"type": "string", "required": False, "default": None,
                  "description": "歌名；缺省由主题前 16 字生成，没有主题则生成「未命名-MMDD-HHMM」"},
        "genre": {"type": "string", "required": True, "default": "citypop",
                  "enum": ids,
                  "description": "曲风 id（15 个真实曲风包之一）；解析/缺省时用 citypop 并在 warnings 说明"},
        "bpm": {"type": "integer", "required": False, "default": None,
                "minimum": BPM_MIN, "maximum": BPM_MAX,
                "description": "速度 BPM（40–260）；缺省取曲风包 bpm 区间中点"},
        "key": {"type": "string", "required": False, "default": None,
                "description": "调性，如 C / Am / F#m / Bb；缺省取曲风包 defaultKey（或 C）"},
        "meter": {"type": "string", "required": False, "default": "4/4",
                  "enum": list(METERS),
                  "description": "拍号；默认 4/4"},
        "bars": {"type": "integer", "required": False, "default": None,
                 "minimum": BARS_MIN, "maximum": BARS_MAX,
                 "description": "总小节数（8–256）；缺省按曲风默认段落 structure 的总小节；给了 structure 时等于其小节和"},
        "modifiers": {"type": "array", "items": {"type": "string"},
                      "required": False, "default": [],
                      "description": "情绪/风格修饰词数组（如 [\"温暖\",\"复古\",\"夜晚\"]），写入 project.modifiers，影响编曲演奏原型"},
        "mood": {"type": "array", "items": {"type": "string"},
                 "required": False, "default": [],
                 "description": "modifiers 的别名；与 modifiers 合并，归一化结果只保留 modifiers"},
        "theme": {"type": "string", "required": False, "default": "",
                  "description": "主题/情绪/故事一句话（解析时取「主题/关于/讲述」片段或整句，≤60 字）"},
        "language": {"type": "string", "required": False, "default": "zh",
                     "enum": list(LANGUAGES),
                     "description": "歌词语言：zh（中文）或 en（英文）"},
        "voice": {"type": "string", "required": False, "default": "feiyu",
                  "enum": list(VOICES),
                  "description": "人声音色 ID；默认 feiyu"},
        "vocalStyle": {"type": "string", "required": False, "default": "cute",
                       "enum": list(VOCAL_STYLES),
                       "description": "演唱风格：cute 或 gentle（温柔/抒情/治愈/轻 → gentle）"},
        "lyrics": {"type": "string", "required": False, "default": "",
                   "description": "整首歌词（按段落空行或 [段名] 标记）；写入 lyrics/lyrics.json"},
        "structure": {"type": "array", "required": False, "default": None,
                      "items": {
                          "type": "object",
                          "properties": {
                              "name": {"type": "string",
                                       "description": "可选显示名，缺省同 role"},
                              "role": {"type": "string", "enum": list(CANON_ROLES)},
                              "bars": {"type": "integer", "minimum": 1},
                          },
                          "required": ["role", "bars"],
                      },
                      "description": "自定义段落表 [{name, role, bars}]；role 取 intro/verse/prechorus/chorus/bridge/solo/outro；给定时按它重建工程 sections 并忽略曲风默认结构"},
        "notes": {"type": "string", "required": False, "default": "",
                  "description": "编曲/制作备注（自由文本，不参与规则解析）"},
        "seed": {"type": "integer", "required": False, "default": None,
                 "description": "编曲随机种子；brief_create(seed=...) 参数优先于这里的值"},
    }
    return {
        "version": CONTRACT_VERSION,
        "title": "dsh-music Brief 契约",
        "description": ("用自然语言描述想做的歌：brief_parse 做启发式解析，"
                        "brief_validate 校验并补全默认值，brief_create 建工程（可选立即编曲）。"
                        "结构化字段优先于文本解析；归一化只保留契约字段（modifiers 为 mood 的合并结果）。"),
        "fields": fields,
        "examples": [e["id"] for e in brief_examples()],
    }


# ============================================================ 例库

def brief_examples() -> list[dict]:
    """内置例库摘要列表：[{id,title,description,genre,bpm,key,tags,text}]。"""
    out = []
    if not EXAMPLES_DIR.exists():
        return out
    for p in sorted(EXAMPLES_DIR.glob("*.json")):
        data = jload(p, None)
        if not isinstance(data, dict) or not data.get("id"):
            continue
        b = data.get("brief") or {}
        out.append({
            "id": data.get("id"),
            "title": data.get("title", ""),
            "description": data.get("description", ""),
            "genre": b.get("genre"),
            "bpm": b.get("bpm"),
            "key": b.get("key"),
            "tags": list(data.get("tags") or []),
            "text": data.get("text", ""),
        })
    return out


def brief_example(example_id: str) -> dict:
    """按 id 取完整示例（{id,title,description,tags,text,brief,...}）；找不到 raise ValueError。"""
    eid = str(example_id or "").strip()
    if EXAMPLES_DIR.exists():
        for p in sorted(EXAMPLES_DIR.glob("*.json")):
            data = jload(p, None)
            if isinstance(data, dict) and (data.get("id") == eid or p.stem == eid):
                return data
    available = ", ".join(e["id"] for e in brief_examples()) or "（例库为空）"
    raise ValueError(f"没有示例 {example_id!r}；可用：{available}")


# ============================================================ 分派器

def brief_action(args=None) -> dict:
    """Brief 分派器：op/action 取 schema|parse|validate|create|examples|getExample|example。"""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("brief_action 需要 dict 参数")
    op = str(args.get("op") or args.get("action") or "schema").strip().lower()
    op_norm = op.replace("_", "").replace("-", "")

    if op_norm == "schema":
        return {"ok": True, **brief_schema()}

    if op_norm == "parse":
        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("parse 需要非空的 text")
        parsed = brief_parse(text)
        return {"ok": True, "brief": parsed,
                "warnings": list(parsed.get("warnings") or []), "text": text}

    if op_norm == "validate":
        if args.get("brief") is not None:
            target = args.get("brief")
        elif args.get("text") is not None:
            target = args.get("text")
        else:
            raise ValueError("validate 需要 brief 或 text")
        valid = brief_validate(target)
        return {"ok": valid["ok"], "brief": valid["brief"],
                "errors": valid["errors"], "warnings": valid["warnings"]}

    if op_norm == "create":
        return brief_create(brief=args.get("brief"), name=args.get("name"),
                            text=args.get("text"),
                            compose=bool(args.get("compose", False)),
                            seed=args.get("seed"))

    if op_norm == "examples":
        return {"ok": True, "examples": brief_examples()}

    if op_norm in ("getexample", "example"):
        eid = args.get("id") or args.get("example")
        if not eid:
            raise ValueError("getExample 需要 id")
        return {"ok": True, "example": brief_example(str(eid))}

    raise ValueError(f"不认识的 brief op：{op}（可用：schema/parse/validate/create/examples/getExample）")
