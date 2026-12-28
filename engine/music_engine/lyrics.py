import re
from pathlib import Path

from collections import Counter

from .util import jdump, jload

try:  # pypinyin 可选：缺失时韵脚静默降级，字数校验与旧版完全一致
    from pypinyin import lazy_pinyin as _lazy_pinyin
    from pypinyin import Style as _PyStyle
except Exception:  # pragma: no cover
    _lazy_pinyin = None
    _PyStyle = None


PUNCT = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’（）()\[\]【】—…·~～\-]+")
CJK = re.compile(r"[\u4e00-\u9fff]")


def count_syllables(line):
    """CJK 字 + 英文词 + 延音标记：`微光悠_悠` 的 `_` 表示「悠」延长一个音，算 5 个音节。"""
    text = PUNCT.sub("", line)
    cjk = len(CJK.findall(text))
    latin = len(re.findall(r"[A-Za-z]+", text))
    sustain = text.count("_")
    return cjk + latin + sustain


def parse_text(text):
    sections = []
    current = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        m = re.match(r"^\[([^\]]+)\]$", line)
        if m:
            current = {"section": m.group(1).strip(), "lines": []}
            sections.append(current)
            continue
        if not line:
            current = None
            continue
        if current is None:
            current = {"section": f"part{len(sections) + 1}", "lines": []}
            sections.append(current)
        current["lines"].append(line)
    return sections


# ---------------------------------------------------------------- 十三辙
# 韵母 -> 十三辙（中华新韵）。pypinyin 的 FINALS 会把 ui/iu/un/ün 还原成
# uei/iou/uen/vn，ü 写作 v，所以下面把两套写法都收进表里。
FINAL_TO_ZHE = {
    "a": "发花", "ia": "发花", "ua": "发花",
    "o": "梭波", "e": "梭波", "uo": "梭波", "io": "梭波", "\u00ea": "梭波",
    "ie": "乜斜", "ve": "乜斜", "ue": "乜斜", "\u00fce": "乜斜",
    "i": "一七", "v": "一七", "\u00fc": "一七", "er": "一七",
    "u": "姑苏",
    "ai": "怀来", "uai": "怀来",
    "ei": "灰堆", "uei": "灰堆", "ui": "灰堆",
    "ao": "遥条", "iao": "遥条",
    "ou": "油求", "iou": "油求", "iu": "油求",
    "an": "言前", "ian": "言前", "uan": "言前", "van": "言前", "\u00fcan": "言前",
    "en": "人辰", "in": "人辰", "uen": "人辰", "vn": "人辰", "un": "人辰", "\u00fcn": "人辰",
    "ang": "江阳", "iang": "江阳", "uang": "江阳",
    "eng": "中东", "ing": "中东", "ong": "中东", "iong": "中东",
}

# 副歌别名：只在这些段名上把「韵脚不齐」升级成 warning
_CHORUS_KEYS = ("chorus", "\u526f\u6b4c", "hook", "refrain", "drop", "climax")


def _is_chorus(name):
    """段名是否算副歌；pre-chorus / 预副歌 不算（它本来就是过渡段）。"""
    s = str(name or "").strip().lower()
    if not s:
        return False
    if "pre" in s or "\u9884\u526f\u6b4c" in s or "\u5bfc\u6b4c" in s:
        return False
    return any(k in s for k in _CHORUS_KEYS)


def last_cjk(line):
    """一句里最后一个汉字（先去标点）；没有汉字返回 None。"""
    chars = CJK.findall(PUNCT.sub("", line or ""))
    return chars[-1] if chars else None


def rhyme_key(char):
    """单字（或整句）-> 十三辙名；非汉字 / 拿不到韵母 / 未知韵母返回 None。

    传整句时取最后一个汉字，方便调用方直接丢一行进来。
    """
    if not char or _lazy_pinyin is None:
        return None
    ch = last_cjk(str(char))
    if not ch:
        return None
    try:
        finals = _lazy_pinyin(ch, style=_PyStyle.FINALS)
    except Exception:
        return None
    if not finals:
        return None
    final = (finals[0] or "").strip().lower()
    if not final:
        return None
    return FINAL_TO_ZHE.get(final)


def check_rhyme(lines):
    """一段歌词的句尾韵脚统计。没有可判的汉字句返回 None。

    只判每句最后一个汉字（多音字一律取默认读音）；英文 / 无 CJK 的句子直接跳过。
    group 取出现次数最多的辙（并列时取先出现的），consistent = 全部同辙。
    """
    keys = []
    for line in lines or []:
        ch = last_cjk(line)
        zhe = rhyme_key(ch) if ch else None
        if zhe:
            keys.append((ch, zhe))
    if not keys:
        return None
    counter = Counter(z for _, z in keys)
    group = counter.most_common(1)[0][0]
    hit = sum(1 for _, z in keys if z == group)
    return {"group": group, "consistent": hit == len(keys),
            "lines": [z for _, z in keys], "chars": [c for c, _ in keys],
            "hit": hit, "total": len(keys)}


def _rhyme_warning(entry, limit=3):
    """以「韵」开头；只点名不属于主辙的句子。"""
    bad = [(i + 1, c, z) for i, (c, z) in enumerate(zip(entry["chars"], entry["lines"]))
           if z != entry["group"]]
    detail = "、".join(f"第{i}句「{c}」属{z}" for i, c, z in bad[:limit])
    more = "" if len(bad) <= limit else f" 等 {len(bad)} 句"
    return (f"韵脚太散（{entry['section']}）：{entry['total']} 句里只有 {entry['hit']} 句押「{entry['group']}」；"
            f"{detail}{more}")


# 副歌主辙覆盖率下限：语料实测单曲主韵覆盖中位 0.33、均值 0.48——
# 真实歌词不要求句句同辙，要求「同一段里反复回到主韵」，所以取 0.5 才报。
RHYME_MIN_COVER = 0.5


FILLER_CHARS = "啦啊呀哦喔耶诶嘿哈嗯呐哟嘞咯"


def filler_stats(lines):
    """衬词密度：语料实测每百字 3.85 个（啦/哈/啊/呀为主），超过 10 就腻了。"""
    text = PUNCT.sub("", "".join(lines or []))
    total = len(text)
    hits = sum(1 for ch in text if ch in FILLER_CHARS)
    return {"count": hits, "chars": total,
            "per100": round(hits / total * 100, 2) if total else 0.0}


def _parse_meter(meter):
    """'4/4' -> (4, 4)；'6/8' -> (6, 8)；不认识返回 None（按旧行为 4 字/小节）。"""
    if not meter:
        return None
    m = re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*$", str(meter))
    if not m:
        return None
    num, den = int(m.group(1)), int(m.group(2))
    if num <= 0 or den <= 0:
        return None
    return num, den


def validate_text(text, bpm=None, meter=None):
    """字数 / 小节 / 韵脚校验。

    meter: '4/4'、'3/4'、'6/8'、'2/4' …；每小节字数 perBar = 分子；不传按 4/4。
    bpm 收下不参与判定（留给 gate 做密度换算）。
    返回 sections / warnings / rhyme / rhymeSummary / lengthProfile / filler / wording。
    warning 只有五类：空句、过长（>14 字）、太短（<2 字）、副歌韵脚太散（覆盖率<0.5）、衬词偏多；
    不再报「不是 4 的倍数」——语料实测句长中位 7 字，模数检查会刷屏。
    wording 是措词度量（人称 / 高频字 / 具象度 / 生僻字 / hook 候选 / 段结构），
    建议只进 wording["tips"]，不混进 warnings 的五类。
    """
    parsed = _parse_meter(meter)
    per_bar = parsed[0] if parsed else 4
    beats_per_bar = (4.0 * parsed[0] / parsed[1]) if parsed else 4.0

    sections = parse_text(text)
    warnings = []
    out = []
    rhyme = []
    for sec in sections:
        lines = []
        for line in sec["lines"]:
            n = count_syllables(line)
            bars = max(1, int((n + per_bar - 1) // per_bar))
            if n == 0:
                warnings.append(f"空句：{line}")
            elif n > 14:
                warnings.append(
                    f"句子过长（{n} 字）：{line[:16]}…；语料里 4–8 字/句最顺，"
                    f"建议拆成 {bars} 小节")
            elif n < 2:
                warnings.append(
                    f"「{line[:12]}」只有 {n} 字，撑不起一句（语料最短 2 字，多是衬词）")
            lines.append({"text": line, "syllables": n, "suggestedBars": bars,
                          "beatsNeeded": round(n * beats_per_bar / per_bar, 3),
                          "comfortable": 2 <= n <= 12})
        out.append({"section": sec["section"], "lines": lines,
                    "syllables": sum(l["syllables"] for l in lines)})
        found = check_rhyme(sec["lines"])
        if found:
            entry = {"section": sec["section"], "group": found["group"],
                     "consistent": found["consistent"], "lines": found["lines"],
                     "chars": found["chars"], "hit": found["hit"], "total": found["total"]}
            rhyme.append(entry)
            if _is_chorus(sec["section"]) and found["total"] >= 2 \
                    and found["hit"] / found["total"] < RHYME_MIN_COVER:
                warnings.append(_rhyme_warning(entry))

    judged = [e for e in rhyme if e["total"]]
    chorus_judged = [e for e in judged if _is_chorus(e["section"])]
    if judged:
        weights = Counter()
        for e in judged:
            weights[e["group"]] += e["total"]
        summary_group = weights.most_common(1)[0][0]
    else:
        summary_group = None
    rhyme_summary = {
        "group": summary_group,
        "consistent": all(e["consistent"] for e in judged) if judged else True,
        "chorusConsistent": all(e["consistent"] for e in chorus_judged) if chorus_judged else True,
        "sections": len(rhyme),
        "hit": sum(e["hit"] for e in judged),
        "total": sum(e["total"] for e in judged),
    }

    # 句长画像：语料 4–8 字为主体、7 字最多（2 小节 4+3），长句是连唱段
    lengths = [l["syllables"] for sec in out for l in sec["lines"] if l["syllables"]]
    length_profile = {
        "median": sorted(lengths)[len(lengths) // 2] if lengths else None,
        "comfortable": sum(1 for n in lengths if 2 <= n <= 12),
        "total": len(lengths),
        "long": [n for n in lengths if n > 14],
    }

    # 衬词密度：语料每百字 3.85；超过 10 就腻了
    filler = filler_stats([l["text"] for sec in out for l in sec["lines"]])
    if filler["per100"] > 10:
        warnings.append(
            f"衬词偏多（每百字 {filler['per100']} 个，语料中位 3.85）："
            f"「啦啊呀哈」只在 hook 位置留几个就够")

    # 措词度量：延迟 import，wording.py 不 import lyrics（避免循环依赖）
    from .wording import wording_report
    wording = wording_report(text, meter=meter)

    return {"sections": out, "warnings": warnings,
            "totalSyllables": sum(s["syllables"] for s in out),
            "rhyme": rhyme, "rhymeSummary": rhyme_summary,
            "lengthProfile": length_profile, "filler": filler,
            "meter": meter, "perBar": per_bar, "wording": wording}


def _existing_sections(project_dir):
    """读现有 lyrics.json -> (原始记录, [{section, lines:[str]}])。"""
    record = jload(Path(project_dir) / "lyrics" / "lyrics.json", None) or {}
    sections = []
    for sec in record.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        lines = []
        for ln in sec.get("lines") or []:
            text = ln.get("text") if isinstance(ln, dict) else ln
            if text:
                lines.append(str(text))
        sections.append({"section": str(sec.get("section") or ""), "lines": lines})
    return record, sections


def _render_text(sections):
    """[{section, lines}] -> 带 [段名] 的歌词文本。"""
    blocks = []
    for sec in sections:
        body = "\n".join(sec["lines"])
        blocks.append(f"[{sec['section']}]\n{body}" if body else f"[{sec['section']}]")
    return "\n\n".join(blocks) + "\n"


def set_lyrics(project_path, text, section=None, bpm=None, meter=None):
    """写 lyrics/lyrics.json + lyrics.txt。

    section=None：全量覆盖（旧语义，text 原样落盘）。
    给 section：只替换同名段，其它段保留，lyrics.txt 按合并后的段重建。
    bpm/meter 只影响校验（beatsNeeded / 每小节字数），不影响落盘文本。
    """
    p = Path(project_path)
    if p.is_file():
        p = p.parent

    if section is None:
        data = validate_text(text, bpm=bpm, meter=meter)
        record = {"language": "zh", "text": text, "sections": data["sections"],
                  "warnings": data["warnings"], "totalSyllables": data["totalSyllables"],
                  "rhyme": data["rhyme"], "rhymeSummary": data["rhymeSummary"],
                  "lengthProfile": data["lengthProfile"], "filler": data["filler"],
                  "wording": data["wording"]}
        jdump(p / "lyrics" / "lyrics.json", record)
        (p / "lyrics" / "lyrics.txt").write_text(text, encoding="utf-8")
        return {"ok": True, "project": str(p), **data}

    # --- 按段合并 ---
    old_record, sections = _existing_sections(p)
    parsed = parse_text(text)
    picked = None
    for sec in parsed:
        if sec["section"] == section:
            picked = list(sec["lines"])
            break
    if picked is None:  # 文本没带 [段名]：整段当作这一段的新内容
        picked = [ln for sec in parsed for ln in sec["lines"]]

    merged = [{"section": sec["section"], "lines": list(sec["lines"])} for sec in sections]
    replaced = False
    for sec in merged:
        if sec["section"] == section:
            sec["lines"] = picked
            replaced = True
            break
    if not replaced:
        merged.append({"section": section, "lines": picked})

    merged_text = _render_text(merged)
    data = validate_text(merged_text, bpm=bpm, meter=meter)
    record = {"language": old_record.get("language") or "zh", "text": merged_text,
              "sections": data["sections"], "warnings": data["warnings"],
              "totalSyllables": data["totalSyllables"],
              "rhyme": data["rhyme"], "rhymeSummary": data["rhymeSummary"],
              "lengthProfile": data["lengthProfile"], "filler": data["filler"],
              "wording": data["wording"]}
    jdump(p / "lyrics" / "lyrics.json", record)
    (p / "lyrics" / "lyrics.txt").write_text(merged_text, encoding="utf-8")
    return {"ok": True, "project": str(p), "merged": True, "section": section, **data}


def load_lyrics(project_path):
    p = Path(project_path)
    if p.is_file():
        p = p.parent
    data = jload(p / "lyrics" / "lyrics.json", None)
    if data:
        if "wording" not in data:
            # 旧工程的 lyrics.json 没有 wording：加载时补算一次，字段只增不减。
            # 连 text 都缺的手写工程，就从 sections 重建歌词文本再算。
            raw = data.get("text")
            if not raw:
                _, secs = _existing_sections(p)
                raw = _render_text(secs) if secs else ""
            if raw:
                from .wording import wording_report
                data["wording"] = wording_report(raw)
        return data
    # 兜底：用户直接丢一个带 [段名] 的 lyrics.txt 也能用
    txt = p / "lyrics" / "lyrics.txt"
    if txt.exists():
        text = txt.read_text(encoding="utf-8")
        parsed = validate_text(text)
        return {"language": "zh", "text": text, "sections": parsed["sections"],
                "warnings": parsed["warnings"],
                "totalSyllables": parsed["totalSyllables"],
                "rhyme": parsed["rhyme"], "rhymeSummary": parsed["rhymeSummary"],
                "wording": parsed["wording"]}
    return {"sections": []}
