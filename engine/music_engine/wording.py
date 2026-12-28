"""措词（wording）度量：人称 / 高频字 / 具象度 / 生僻字 / hook 句 / 段落结构。

设计约束：
- 不 import `lyrics`（`lyrics.validate_text` 会在函数内部延迟 import 本模块，避免循环依赖），
  所以 PUNCT / CJK / FILLER_CHARS / parse_text / count_syllables 在这里各留一份等价副本。
- 纯标准库，无第三方依赖（生僻字判定用 gb2312 编码失败，不引 pypinyin）。
- 所有提示都是软建议，进 `tips`，不参与 `lyrics.validate_text` 的 warning 分类。

单位约定：`totalChars` / `chars` / `count_syllables` 都是「字」= 汉字 + 英文词 + 延音 `_`，
与 `lyrics.count_syllables` 同口径。
"""
import re
from collections import Counter

__all__ = [
    "pronoun_stats", "repetition_stats", "concreteness", "rare_chars",
    "hook_lines", "structure_check", "wording_report",
    "PUNCT", "CJK", "FILLER_CHARS",
]

# 与 lyrics.py 保持逐字一致（副本，勿改成 import）
PUNCT = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’（）()\[\]【】—…·~～\-]+")
CJK = re.compile(r"[\u4e00-\u9fff]")

# 衬词，同 lyrics.FILLER_CHARS
FILLER_CHARS = "啦啊呀哦喔耶诶嘿哈嗯呐哟嘞咯"

# 统计高频字时剔除的虚词（「的」不该成为 top，见 test_wording.py）
STOP_CHARS = "的了是在我你他它就都也还又不有个"

# ---------------------------------------------------------------- 人称
# 长词在前：`我们` 只算 1 次 wo，不会被拆成「我」+「们」重复计。
_PRONOUN_RE = re.compile(
    "我们|咱们|俺们|你们|您们|妳们|他们|她们|它们"
    "|自己|大家|别人|人们|谁"
    "|我|俺|咱|你|您|妳|他|她|它"
)
_PRONOUN_BUCKET = {
    "我": "wo", "俺": "wo", "咱": "wo", "我们": "wo", "咱们": "wo", "俺们": "wo",
    "你": "ni", "您": "ni", "妳": "ni", "你们": "ni", "您们": "ni", "妳们": "ni",
    "他": "ta", "她": "ta", "它": "ta", "他们": "ta", "她们": "ta", "它们": "ta",
    "谁": "other", "自己": "other", "大家": "other", "别人": "other", "人们": "other",
}
# 「其他 / 吉他」里的「他/它」不是人称代词，扫描前先抹掉
_PRONOUN_FALSE_FRIENDS = re.compile("其他|其她|其它|吉他")

# ---------------------------------------------------------------- 具象 / 抽象词表
ABSTRACT_WORDS = (
    "爱情", "感情", "心情", "感觉", "感受", "情绪", "思念", "想念", "回忆", "记忆",
    "梦想", "幻想", "童话", "故事", "时间", "时光", "岁月", "青春", "未来", "过去",
    "永远", "永恒", "命运", "缘分", "灵魂", "生命", "存在", "意义", "自由", "孤独",
    "孤单", "寂寞", "幸福", "快乐", "悲伤", "难过", "痛苦", "心疼", "心碎", "温柔",
    "勇气", "希望", "失望", "世界", "天堂", "地狱", "上帝", "神明", "相信", "信任",
    "自信", "爱", "情", "恨", "梦", "想", "念", "心", "愁", "痛",
)

CONCRETE_WORDS = (
    "月光", "星光", "灯光", "太阳", "星星", "眼睛", "眼泪", "手指", "头发", "耳朵",
    "门口", "窗户", "房间", "地铁", "火车", "飞机", "街道", "照片", "电话", "手机",
    "叶子", "镜子", "面包", "咖啡", "衣服", "外套", "被子", "枕头", "鞋", "伞",
    "雨", "雪", "风", "云", "月", "光", "灯", "门", "窗", "手", "眼", "泪", "杯",
    "水", "酒", "烟", "火", "海", "河", "山", "路", "街", "车", "床", "桌", "椅",
    "墙", "地板", "信", "书", "纸", "笔", "钟", "钟表", "桥", "画", "刀", "锁",
    "船", "树", "花", "草", "猫", "狗", "鸟", "鱼", "饭", "糖", "盐", "茶", "脸",
    "嘴", "唇", "脚", "肩", "背", "碗", "锅", "钥匙",
)

# 一张联合正则、长词优先：`时光` 只算抽象，不会又被 `光` 记一次具象。
_WORD_KIND = {}
for _w in ABSTRACT_WORDS:
    _WORD_KIND[_w] = "abstract"
for _w in CONCRETE_WORDS:
    _WORD_KIND.setdefault(_w, "concrete")
_WORD_RE = re.compile("|".join(re.escape(w) for w in sorted(_WORD_KIND, key=len, reverse=True)))

# 副歌别名，同 lyrics._is_chorus：pre-chorus / 预副歌 / 导歌 不算
_CHORUS_KEYS = ("chorus", "副歌", "hook", "refrain", "drop", "climax")


def _is_chorus(name):
    s = str(name or "").strip().lower()
    if not s:
        return False
    if "pre" in s or "预副歌" in s or "导歌" in s:
        return False
    return any(k in s for k in _CHORUS_KEYS)


# ---------------------------------------------------------------- 文本小工具
def _count_syllables(line):
    """同 lyrics.count_syllables：汉字 + 英文词 + 延音 `_`。"""
    text = PUNCT.sub("", str(line or ""))
    cjk = len(CJK.findall(text))
    latin = len(re.findall(r"[A-Za-z]+", text))
    sustain = text.count("_")
    return cjk + latin + sustain


def _parse_text(text):
    """同 lyrics.parse_text：`[段名]` 分行，空行打断当前段。"""
    sections = []
    current = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            current = None
            continue
        m = re.match(r"^\[([^\]]+)\]$", line)
        if m:
            current = {"section": m.group(1).strip(), "lines": []}
            sections.append(current)
            continue
        if current is None:
            current = {"section": f"part{len(sections) + 1}", "lines": []}
            sections.append(current)
        current["lines"].append(line)
    return sections


def _line_text(line):
    """兼容两种入参：parse_text 的 str 行 / validate_text 的 {"text": ...} 行。"""
    if isinstance(line, dict):
        return str(line.get("text") or "")
    return str(line or "")


def _normalize_sections(sections):
    """-> [(段名, [行文本...])]，丢掉空行。"""
    out = []
    for sec in sections or []:
        if not isinstance(sec, dict):
            continue
        name = str(sec.get("section") or sec.get("name") or "")
        lines = [t.strip() for t in (_line_text(ln) for ln in sec.get("lines") or []) if t.strip()]
        out.append((name, lines))
    return out


def _all_lines(lines):
    return [_line_text(ln) for ln in lines or []]


def _fmt_num(x):
    """2.0 -> '2'；1.33 -> '1.33'。"""
    if x is None:
        return "?"
    if float(x).is_integer():
        return str(int(x))
    return f"{float(x):.2f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------- 1. 人称
def pronoun_stats(lines):
    """我/你/他 的人称分布。

    返回 {"wo","ni","ta","other","total","wo_ni_ratio"}。
    `我们/你们/他们` 计入对应人称（只算 1 次）；`谁/自己/大家/别人/人们` 记 other；
    ratio = wo/ni，ni=0 时为 None。只统计去标点后的文本。
    """
    text = "".join(_all_lines(lines))
    clean = _PRONOUN_FALSE_FRIENDS.sub("", PUNCT.sub("", text))
    counts = Counter(_PRONOUN_BUCKET[t] for t in _PRONOUN_RE.findall(clean))
    wo, ni, ta, other = (counts.get(k, 0) for k in ("wo", "ni", "ta", "other"))
    total = wo + ni + ta + other
    return {"wo": wo, "ni": ni, "ta": ta, "other": other, "total": total,
            "wo_ni_ratio": round(wo / ni, 2) if ni else None}


# ---------------------------------------------------------------- 2. 高频字
def repetition_stats(lines):
    """高频单字（已去衬词与虚词）。

    返回 {"top": [["字", 次数]...最多 5], "repeat_ratio": float, "total_chars": int}；
    repeat_ratio = 最高频单字次数 / 剩余总字数（<20 字时参考价值很低）。
    """
    text = PUNCT.sub("", "".join(_all_lines(lines)))
    chars = [c for c in text if CJK.match(c) and c not in FILLER_CHARS and c not in STOP_CHARS]
    total = len(chars)
    counter = Counter(chars)
    top = [[ch, n] for ch, n in counter.most_common(5)]
    ratio = round(top[0][1] / total, 3) if top and total else 0.0
    return {"top": top, "repeat_ratio": ratio, "total_chars": total}


# ---------------------------------------------------------------- 3. 具象度
def concreteness(lines):
    """具体物件/动作 vs 抽象概念（内置词表，子串匹配、长词优先、每次出现计 1）。

    返回 {"concrete": int, "abstract": int, "ratio": float|None}；
    ratio = concrete/(concrete+abstract)，两者皆 0 时 None。
    """
    text = PUNCT.sub("", "".join(_all_lines(lines)))
    counts = Counter(_WORD_KIND[m.group(0)] for m in _WORD_RE.finditer(text))
    concrete = counts.get("concrete", 0)
    abstract = counts.get("abstract", 0)
    total = concrete + abstract
    return {"concrete": concrete, "abstract": abstract,
            "ratio": round(concrete / total, 3) if total else None}


# ---------------------------------------------------------------- 4. 生僻字
def rare_chars(lines, limit=8):
    """gb2312 编不出来的字（去重保序）；chars 最多列 `limit` 个，count 是去重总数。"""
    seen = set()
    found = []
    for ch in PUNCT.sub("", "".join(_all_lines(lines))):
        if not CJK.match(ch) or ch in seen:
            continue
        seen.add(ch)
        try:
            ch.encode("gb2312")
        except UnicodeEncodeError:
            found.append(ch)
    return {"chars": found[:limit], "count": len(found)}


# ---------------------------------------------------------------- 5. hook 候选
def hook_lines(sections):
    """每段挑 hook 候选：段内重复最多的一句（>=2 次）；否则最短一句（>=3 字）。

    返回 [{"section", "line", "chars"}]；不合格的段不出条目。
    """
    out = []
    for name, lines in _normalize_sections(sections):
        if not lines:
            continue
        counts = Counter(lines)
        best = None
        repeated = [ln for ln in lines if counts[ln] >= 2]
        if repeated:
            best = max(repeated, key=lambda ln: (counts[ln], -lines.index(ln)))
        else:
            cands = [ln for ln in lines if _count_syllables(ln) >= 3]
            if cands:
                best = min(cands, key=lambda ln: (_count_syllables(ln), lines.index(ln)))
        if best:
            out.append({"section": name, "line": best, "chars": _count_syllables(best)})
    return out


# ---------------------------------------------------------------- 6. 段落结构
def structure_check(sections, meter=None):
    """段落结构软检查（全是可执行的中文提示，带数字）。

    meter 仅为与 validate_text 同签名而保留，当前不影响判定。
    返回 {"issues": [str], "sections": [{"name", "lines"}]}。
    """
    secs = _normalize_sections(sections)
    issues = []
    total_lines = sum(len(lines) for _, lines in secs)
    if total_lines < 12:
        issues.append(f"全曲只有 {total_lines} 行，流行歌通常 24–60 行")
    if not any(_is_chorus(name) for name, _ in secs):
        issues.append("没有副歌段，hook 段名建议用 [chorus]")
    for name, lines in secs:
        n = len(lines)
        if n > 8:
            issues.append(f"「{name or '未命名'}」段 {n} 句偏长，建议拆成 2 段")
        elif n == 1:
            issues.append(f"「{name or '未命名'}」段只有 1 句，chorus/verse 一般 2–8 句")
    return {"issues": issues, "sections": [{"name": name, "lines": len(lines)} for name, lines in secs]}


# ---------------------------------------------------------------- 7. 汇总
def _build_tips(pron, rep, conc, rare, hooks, struct):
    """按规格表逐条生成可执行建议；顺序固定，便于测试与阅读。"""
    tips = []
    total = pron.get("total") or 0
    if total and pron.get("ta", 0) >= 3 and pron["ta"] / total > 0.2:
        pct = round(pron["ta"] / total * 100)
        tips.append(f"第三人称占 {pct}%，语料里近乎为零：把「他/她」换成「你」，"
                    f"或直接写动作（「他把伞收了」→「伞收在门口」）")

    ratio = pron.get("wo_ni_ratio")
    if ratio is not None and ratio < 1.2:
        tips.append(f"我:你 = {_fmt_num(ratio)}:1，语料约 2:1：多给「你」一点位置，别让歌变成自述")
    elif ratio is not None and ratio > 3.5:
        tips.append(f"我:你 = {_fmt_num(ratio)}:1，语料约 2:1：把部分「我」改成「你」或省略主语")

    if rep.get("top") and rep.get("total_chars", 0) >= 20 and rep.get("repeat_ratio", 0) > 0.18:
        ch, n = rep["top"][0]
        tips.append(f"高频字「{ch}」出现 {n} 次，占 {round(rep['repeat_ratio'] * 100)}%："
                    f"换同义词或把重复句拆给不同段")

    if rare.get("count"):
        names = "、".join(rare.get("chars") or [])
        if rare["count"] > len(rare.get("chars") or []):
            names += "…"
        tips.append(f"生僻字：{names}；演唱咬字和输入都容易错，能换就换")

    cre = conc.get("ratio")
    if cre is not None and cre < 0.25 and conc.get("abstract", 0) >= 3:
        tips.append(f"抽象词 {conc['abstract']} 个、具象词 {conc['concrete']} 个："
                    f"至少补一半具体动作/物件（手、门、雨、灯），别停在「爱/梦/永远」")

    tips.extend(struct.get("issues") or [])

    for hook in hooks or []:
        if hook.get("chars", 0) > 6:
            tips.append(f"「{hook['line']}」是 hook 候选但 {hook['chars']} 字偏长："
                        f"hook 语料 3–6 字，压到 6 字内")
    return tips


def wording_report(text, meter=None):
    """措词总报告（随 lyrics.validate_text 默认产出）。

    返回 {"pronoun","repetition","concreteness","rare","hooks","structure",
          "tips":[...],"totalChars":int}。
    """
    sections = _parse_text(text)
    lines = [ln for sec in sections for ln in sec["lines"]]
    total_chars = sum(_count_syllables(ln) for ln in lines)

    pron = pronoun_stats(lines)
    rep = repetition_stats(lines)
    conc = concreteness(lines)
    rare = rare_chars(lines)
    hooks = hook_lines(sections)
    struct = structure_check(sections, meter=meter)
    return {
        "pronoun": pron,
        "repetition": rep,
        "concreteness": conc,
        "rare": rare,
        "hooks": hooks,
        "structure": struct,
        "tips": _build_tips(pron, rep, conc, rare, hooks, struct),
        "totalChars": total_chars,
    }
