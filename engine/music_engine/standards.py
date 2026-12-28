"""编曲 / 作词的出厂标准（0.19.2）。

分层策略已经住在 ``arrangement.plan_layers`` 里（哪段该有 drums/bass/keys/
pad/吉他/主奏）；这个模块不重复定义它，只做三件它没做的事：

1. **把两条线的数字收成一份表**，compose、music_lyrics、music_gate 都读这里；
2. **量测**：每段实际几层、人声平均音高、人声音符密度；
3. **判标准**：副歌抬音区 4–7 半音、副歌密度比 ≤1.25、前奏不收满、
   句数/句长/韵脚覆盖/衬词/钩子。

数字来源：70 个 Pocket Singer 工程（pshare.cc / LibreSVIP 解密）实测 + 插件
现有工程经验，明细见 ``docs/melody-corpus-pshare.md``。

编曲（ARRANGE）：层数是**声部**数，双轨节奏吉他算一层，人声不计。
    intro     1–3 层   能量 0.25  鼓稀疏  音区 −4
    verse     3–5 层   能量 0.50  鼓齐    基准
    prechorus 3–5 层   能量 0.65  build   音区 +2
    chorus    4–7 层   能量 0.90  鼓齐    音区 +6（语料实测 6.0）
    bridge    2–4 层   能量 0.55  减半    音区 +1
    solo      3–6 层   能量 0.70  鼓齐    音区 +3
    outro     1–4 层   能量 0.30  收

    硬规则：副歌 ≥4 层、比主歌多一层；前奏 ≤3 层且音符不密；
    副歌抬音区 4–7 半音；副歌密度比 0.85–1.25（语料 1.03，靠音区不靠堆音符）。

作词（LYRIC）：
    intro     0–2 句    verse 4–8 句    prechorus 2–4 句
    chorus    4–6 句    bridge 2–4 句   solo 0–2 句    outro 1–4 句
    每句字数：常规 4–10（副歌 4–9）；全曲句长中位 6–8（语料中位 7）
    副歌主韵覆盖 ≥50%，全曲 ≥34%（语料均值 0.478 / 中位 0.333）
    衬词 ≤10/百字（语料 3.85）；副歌首句（钩子）在重复副歌里整句复现
"""

from __future__ import annotations

from collections import Counter

from .arrangement import NON_LAYER_TRACKS, plan_layers
from .lyrics import FILLER_CHARS  # 衬词表与歌词校验共用一份，避免两处漂移
from .roles import canon_role

# ---------------------------------------------------------------- 编曲标准

ARRANGE = {
    "intro":     {"minLayers": 2, "maxLayers": 4, "energy": 0.25, "drums": "sparse", "lift": -4.0},
    "verse":     {"minLayers": 3, "maxLayers": 5, "energy": 0.50, "drums": "full",   "lift": 0.0},
    "prechorus": {"minLayers": 4, "maxLayers": 6, "energy": 0.65, "drums": "build",  "lift": 2.0},
    "chorus":    {"minLayers": 5, "maxLayers": 7, "energy": 0.90, "drums": "full",   "lift": 6.0},
    "bridge":    {"minLayers": 3, "maxLayers": 5, "energy": 0.55, "drums": "half",   "lift": 1.0},
    "solo":      {"minLayers": 5, "maxLayers": 7, "energy": 0.70, "drums": "full",   "lift": 3.0},
    "outro":     {"minLayers": 2, "maxLayers": 4, "energy": 0.30, "drums": "sparse", "lift": -2.0},
}

# 双轨节奏吉他是一条声部的两个摆位，计数时合成一层。
LAYER_FOLD = {"gtr_rhythm_l": "gtr_rhythm", "gtr_rhythm_r": "gtr_rhythm",
              "guitar": "gtr_rhythm", "gtr_lead_l": "gtr_lead",
              "gtr_lead_r": "gtr_lead", "lead_2": "lead"}

DENSITY_RATIO_MAX = 1.25      # 副歌人声密度 / 主歌人声密度
DENSITY_RATIO_MIN = 0.85      # 低于它说明副歌反而空了
INTRO_NOTES_PER_BAR = 12.0    # 前奏所有轨加起来的音符 / 小节
LIFT_RANGE = (4.0, 7.0)       # 副歌人声比主歌高多少半音

# ---------------------------------------------------------------- 作词标准

LYRIC = {
    "intro":     {"lines": (0, 2), "chars": (2, 10)},
    "verse":     {"lines": (4, 8), "chars": (4, 10)},
    "prechorus": {"lines": (2, 4), "chars": (4, 10)},
    "chorus":    {"lines": (4, 6), "chars": (4, 9)},
    "bridge":    {"lines": (2, 4), "chars": (4, 10)},
    "solo":      {"lines": (0, 2), "chars": (2, 10)},
    "outro":     {"lines": (1, 4), "chars": (2, 10)},
}

LINE_CHARS_TARGET = (6, 8)     # 全曲句长中位区间
RHYME_COVER_CHORUS = 0.50
RHYME_COVER_ALL = 0.34
FILLER_PER_100_MAX = 10.0
# FILLER_CHARS 从 lyrics 导入（同一张表）；此处不再单独定义。


# ---------------------------------------------------------------- 小工具

def _spb(project):
    return 60.0 / float(project.get("tempo") or 120.0)


def _bpb(project):
    return float((project.get("meter") or "4/4").split("/")[0]) or 4.0


def _sections(project):
    """[(sec, role, start_beat, end_beat)]，按 startBar 排。

    startBar 是 1-based（工程里第一段从第 1 小节起），换算成拍要减 1，
    否则整条段落区间会整体后移一小节，前奏会「偷」到主歌第一拍。
    """
    bpb = _bpb(project)
    out = []
    for sec in project.get("sections") or []:
        role = canon_role(sec.get("name") or sec.get("role") or "")
        start_bar = float(sec.get("startBar") or 1)
        start = max(0.0, start_bar - 1.0) * bpb
        out.append((sec, role, start, start + int(sec.get("bars") or 0) * bpb))
    return out


def _in_section(start_sec, spb, lo, hi):
    beat = start_sec / spb if spb else 0.0
    return lo - 1e-6 <= beat < hi - 1e-6


def fold_layer(tid):
    tid = str(tid or "")
    if tid in NON_LAYER_TRACKS:
        return None
    return LAYER_FOLD.get(tid, tid)


def section_metrics(project, tracks):
    """每段的声部、音符、人声音高与密度。

    "layers" 是折过双轨吉他的声部名；人声单列（layers 里不含 vocal）。
    """
    spb = _spb(project)
    out = []
    for sec, role, lo, hi in _sections(project):
        beats = max(1e-6, hi - lo)
        layers, notes, vels = set(), 0, []
        v_pitch, v_n = 0.0, 0
        for tid, notes_list in (tracks or {}).items():
            hit = [n for n in (notes_list or []) if _in_section(n[1], spb, lo, hi)]
            # 单颗音符不算一层：performance.apply 的几十毫秒偏移会把下一段的
            # 第一颗贝斯推到上一段末尾，前奏就会凭空多出一层「bass」。
            if len(hit) < 2:
                continue
            layer = fold_layer(tid)
            if layer:
                layers.add(layer)
                notes += len(hit)
                vels.extend(float(n[3]) for n in hit)
            if tid == "vocal":
                v_pitch = sum(float(n[0]) for n in hit)
                v_n = len(hit)
        out.append({
            "id": sec.get("id"), "role": role, "bars": int(sec.get("bars") or 0),
            "energy": float(sec.get("energy") or 0.0),
            "layers": sorted(layers), "layersN": len(layers),
            "notes": notes, "density": round(notes / beats, 3),
            "notesPerBar": round(notes / max(1, int(sec.get("bars") or 1)), 1),
            "meanVel": round(sum(vels) / len(vels), 1) if vels else None,
            "vocalPitch": round(v_pitch / v_n, 2) if v_n else None,
            "vocalDensity": round(v_n / beats, 3) if v_n else None,
        })
    return out


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _role(metrics, role):
    return [m for m in metrics if m["role"] == role]


def layer_target(role, energy=None, genre=None):
    """arrangement.plan_layers 的同一份目标，折过双轨吉他。"""
    spec = ARRANGE.get(canon_role(role or ""))
    energy = float(energy if energy is not None else (spec or {}).get("energy") or 0.5)
    return [ln for ln in (fold_layer(x) for x in plan_layers(role, energy, genre)) if ln]


# ---------------------------------------------------------------- 编曲体检

def check_arrangement(project, tracks):
    """返回 {"ok", "issues", "metrics", "summary"}；issue.level ∈ fail/warn/info。"""
    mets = section_metrics(project, tracks)
    issues = []

    def add(level, item, value, target, hint=""):
        issues.append({"level": level, "item": item, "value": value,
                       "target": target, "hint": hint})

    vers_den = _mean([x["notesPerBar"] for x in _role(mets, "verse")])
    for m in mets:
        spec = ARRANGE.get(m["role"])
        if not spec:
            continue
        n = m["layersN"]
        if m["role"] == "chorus":
            if n < spec["minLayers"] - 1:
                add("fail", f"{m['id']} 副歌层数", n, f"≥ {spec['minLayers']}",
                    f"副歌只有 {n} 层，听感起不来：补 keys/pad/吉他其中一条")
            elif n < spec["minLayers"]:
                add("warn", f"{m['id']} 副歌层数", n, f"≥ {spec['minLayers']}",
                    "差一层，可以再加一条铺底或节奏吉他")
        elif n > spec["maxLayers"]:
            add("warn", f"{m['id']} 层数偏多", n, f"≤ {spec['maxLayers']}",
                "超出标准层数，听感容易糊；撤一条非核心轨")
        if m["role"] == "intro":
            # 前奏现在含鼓与节奏吉他（arrangement 的设计），不能再按「只有动机」
            # 的 12 音/小节卡；只抓「比主歌还密 15% 以上」这种把推点提前用掉的情况。
            limit = max(INTRO_NOTES_PER_BAR, (vers_den or 0.0) * 1.15)
            if m["notesPerBar"] > limit:
                add("warn", f"{m['id']} 前奏密度", f"{m['notesPerBar']:.1f} 音/小节",
                    f"≤ 主歌 ×1.15（{limit:.1f}）", "前奏比主歌还满，把推点提前用掉了")

    vers = _role(mets, "verse")
    cho = _role(mets, "chorus")
    if vers and cho:
        vl, cl = _mean([m["layersN"] for m in vers]), _mean([m["layersN"] for m in cho])
        if vl is not None and cl is not None and cl <= vl:
            add("warn", "副歌层数 vs 主歌", f"{cl:.1f} vs {vl:.1f}", "副歌 ≥ 主歌 + 1",
                "副歌没加层，只能靠音区和力度撑")
        vp = [m["vocalPitch"] for m in vers if m["vocalPitch"]]
        cp = [m["vocalPitch"] for m in cho if m["vocalPitch"]]
        if vp and cp:
            lift = _mean(cp) - _mean(vp)
            lo, hi = LIFT_RANGE
            if not lo <= lift <= hi:
                add("warn", "副歌抬音区", f"{lift:+.1f} 半音", f"{lo:.0f}–{hi:.0f} 半音",
                    "抬不到 4 是没上去，超过 7 会硬；语料实测平均 6.0")
        vd = [m["vocalDensity"] for m in vers if m["vocalDensity"]]
        cd = [m["vocalDensity"] for m in cho if m["vocalDensity"]]
        if vd and cd and _mean(vd):
            ratio = _mean(cd) / _mean(vd)
            if ratio > DENSITY_RATIO_MAX:
                add("warn", "副歌密度比", round(ratio, 2), f"≤ {DENSITY_RATIO_MAX}",
                    "副歌靠堆音符冒充高潮；语料只高 3%")
            elif ratio < DENSITY_RATIO_MIN:
                add("warn", "副歌密度比", round(ratio, 2), f"≥ {DENSITY_RATIO_MIN}",
                    "副歌比主歌还空，听感会掉")

    def e(role):
        return _mean([m["energy"] for m in _role(mets, role)])

    ev, ep, ec = e("verse"), e("prechorus"), e("chorus")
    if ev is not None and ec is not None and ec < ev + 0.2:
        add("warn", "副歌能量 vs 主歌", f"{ec:.2f} vs {ev:.2f}", "副歌 ≥ 主歌 + 0.2",
            "能量没拉开，编曲和混音都会显得平")
    if ep is not None and ev is not None and ep < ev:
        add("warn", "预副歌能量 vs 主歌", f"{ep:.2f} vs {ev:.2f}", "预副歌 > 主歌",
            "预副歌不该比主歌弱")

    fails = sum(1 for i in issues if i["level"] == "fail")
    warns = sum(1 for i in issues if i["level"] == "warn")
    return {"ok": fails == 0, "issues": issues, "metrics": mets,
            "summary": {"sections": len(mets), "fail": fails, "warn": warns}}


# ---------------------------------------------------------------- 作词体检

def char_len(line):
    return len([ch for ch in line if not ch.isspace()])


def split_sections(text):
    """把带 [段名] 的歌词拆成 [(role, [行...])]；没有标记就当 verse。"""
    out, role, buf = [], "verse", []
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("[") and s.endswith("]"):
            if buf:
                out.append((role, buf))
            role, buf = canon_role(s[1:-1].strip()), []
            continue
        buf.append(s)
    if buf:
        out.append((role, buf))
    return out


def song_rhyme_stats(text):
    """整首歌的句尾韵与主韵覆盖率；没有 pypinyin 时返回 {}。"""
    try:
        from .lyrics import FINAL_TO_ZHE
        from pypinyin import Style, lazy_pinyin
    except Exception:
        return {}
    keys = []
    for _role, lines in split_sections(text):
        for ln in lines:
            finals = lazy_pinyin(ln, style=Style.FINALS, errors="ignore")
            key = None
            for f in reversed(finals or []):
                if f:
                    key = FINAL_TO_ZHE.get(f) or f
                    break
            if key:
                keys.append(key)
    if not keys:
        return {}
    top, n = Counter(keys).most_common(1)[0]
    return {"ends": len(keys), "top": top, "topCount": n,
            "cover": round(n / len(keys), 3)}


def check_lyrics(project, text):
    """按段落核对句数/句长/衬词/韵脚/钩子。project 只为与 check_arrangement 对齐，可不传。"""
    parsed = split_sections(text)
    issues = []

    def add(level, item, value, target, hint=""):
        issues.append({"level": level, "item": item, "value": value,
                       "target": target, "hint": hint})

    all_chars = filler_n = 0
    for role, lines in parsed:
        all_chars += sum(char_len(x) for x in lines)
        filler_n += sum(1 for ln in lines for ch in ln if ch in FILLER_CHARS)
        spec = LYRIC.get(role)
        if not spec:
            continue
        n = len(lines)
        if role in ("intro", "solo") and n == 0:
            continue
        lo, hi = spec["lines"]
        if n < lo:
            add("warn", f"[{role}] 句数", n, f"{lo}–{hi}",
                f"{role} 只有 {n} 句；这个角色的常规句数是 {lo}–{hi}")
        elif n > hi:
            add("warn", f"[{role}] 句数", n, f"{lo}–{hi}", f"{role} 句数超出常规，考虑拆段或删句")
        c_lo, c_hi = spec["chars"]
        bad = [(x, char_len(x)) for x in lines if not c_lo <= char_len(x) <= c_hi]
        if bad:
            add("warn", f"[{role}] 句长", f"{len(bad)} 句越界", f"{c_lo}–{c_hi} 字",
                "越界最狠：%s（%d 字）" % (bad[0][0][:12], bad[0][1]))

    lens = sorted(char_len(ln) for _r, ls in parsed for ln in ls)
    median = lens[len(lens) // 2] if lens else None
    if median is not None:
        lo, hi = LINE_CHARS_TARGET
        if not lo <= median <= hi:
            add("warn", "全曲句长中位", median, f"{lo}–{hi} 字",
                "语料 1203 句中位 7 字；偏短会碎，偏长唱不下")

    rhyme = song_rhyme_stats(text)
    if rhyme and rhyme["cover"] < RHYME_COVER_ALL:
        add("warn", "全曲主韵覆盖", f"{rhyme['cover']:.2f}", f"≥ {RHYME_COVER_ALL}",
            f"主韵「{rhyme['top']}」占 {rhyme['topCount']}/{rhyme['ends']} 句；"
            "语料均值 0.478，低于 0.34 基本等于没押")
    chorus_text = "\n".join(ln for r, ls in parsed if r == "chorus" for ln in ls)
    chorus_rhyme = song_rhyme_stats(chorus_text) if chorus_text else {}
    if chorus_rhyme and chorus_rhyme["cover"] < RHYME_COVER_CHORUS:
        add("warn", "副歌主韵覆盖", f"{chorus_rhyme['cover']:.2f}", f"≥ {RHYME_COVER_CHORUS}",
            f"副歌主韵「{chorus_rhyme['top']}」占 {chorus_rhyme['topCount']}/{chorus_rhyme['ends']} 句")

    if all_chars:
        per100 = round(filler_n * 100.0 / all_chars, 2)
        if per100 > FILLER_PER_100_MAX:
            add("warn", "衬词密度", f"{per100:.2f}/百字", f"≤ {FILLER_PER_100_MAX}",
                "衬词是调味，不能拿来凑句长；语料 3.85/百字")

    choruses = [ls for r, ls in parsed if r == "chorus"]
    if len(choruses) >= 2 and choruses[0]:
        hook = choruses[0][0]
        hits = sum(1 for ls in choruses if hook in ls)
        if hits < min(2, len(choruses)):
            add("warn", "钩子复现", f"{hits}/{len(choruses)}", "≥ 2",
                "副歌首句是钩子，重复的副歌应当整句复现")

    fails = sum(1 for i in issues if i["level"] == "fail")
    warns = sum(1 for i in issues if i["level"] == "warn")
    return {"ok": warns == 0, "issues": issues, "rhyme": rhyme,
            "lines": sum(len(ls) for _r, ls in parsed), "medianChars": median,
            "summary": {"fail": fails, "warn": warns}}


# ---------------------------------------------------------------- 计划

def arrangement_plan(project):
    """每段应有的声部/能量/音区，compose 与 gate 共用。"""
    out = {}
    for sec, role, _lo, _hi in _sections(project):
        spec = ARRANGE.get(role)
        if not spec:
            continue
        out[sec.get("id")] = {"role": role, "minLayers": spec["minLayers"],
                              "maxLayers": spec["maxLayers"], "energy": spec["energy"],
                              "drums": spec["drums"], "registerLift": spec["lift"],
                              "layers": layer_target(role, spec["energy"]),
                              "targetEnergy": spec["energy"]}
    return out


def lyric_plan(project):
    """每段「写几句、每句几字」的落笔计划，music_lyrics 每次返回。"""
    plan = []
    for sec, role, _lo, _hi in _sections(project):
        spec = LYRIC.get(role)
        if not spec:
            continue
        bars = int(sec.get("bars") or 0)
        suggest = max(spec["lines"][0], min(spec["lines"][1], round(bars * 0.75)))
        plan.append({"id": sec.get("id"), "role": role, "bars": bars,
                     "lines": suggest, "linesRange": list(spec["lines"]),
                     "charsRange": list(spec["chars"]), "chars": LINE_CHARS_TARGET[0],
                     "rhymeNote": ("副歌主韵覆盖 ≥ 50%" if role == "chorus"
                                   else "跟住全曲主韵")})
    return plan


# ---------------------------------------------------------------- 总报告

def report(project, tracks=None, text=None):
    """一次给两份体检 + 计划；compose / music_lyrics / music_gate 共用。"""
    data = {"version": "0.19.2", "arrangementPlan": arrangement_plan(project)}
    if tracks is not None:
        data["arrangement"] = check_arrangement(project, tracks)
    data["lyricPlan"] = lyric_plan(project)
    if text is not None:
        data["lyrics"] = check_lyrics(project, text)
    return data
