"""人声旋律：主题 + 发展。

为什么重写（0.3 → 0.5）：

* 0.3 里每一句都是「按段落密度挑一个节奏 cell + 在强拍吸附和弦音」，
  句子之间只有 cell 编号不同，音高之间没有任何关系——听感就是同一条句子
  换个节奏再念一遍。这是「编曲旋律太过重复」的直接原因。
* 这里换成作曲上的两步：先造一个 **主题**（motif，全曲的记忆点），
  再对它做 **发展**：模进（sequence）、倒影（invert）、逆行（retrograde）、
  装饰（ornament）、片段（fragment）、扩展（stretch，长音化）。
  重复出现的段落（verse2 / chorus2 / 最后一遍副歌）用不同的发展手法，
  而不是原样重印。
* 每首歌的节奏词库、主题轮廓、发展顺序都由 `rng`（种子）派生，
  不同标题的工程写出来是两首不同旋律，而不是同一个模板换词。

约束：永远「一个字一个音」（SVS 按音符顺序对齐歌词）；严格单音（`_mono` 兜底）。
"""

import math
import re

from .project import beats_per_bar
from .roles import canon_role
from .util import clamp, midi_to_note, note_to_midi, parse_chord, scale_pcs

CJK = re.compile(r"[\u4e00-\u9fff]")


def syllables(line):
    """歌词 -> 音节序列。`_` 表示前一个字延长一个音，因此同一个字会再计一次。"""
    out = []
    for ch in line or "":
        if ch == "_":
            if out:
                out.append(out[-1])
            continue
        if CJK.match(ch):
            out.append(ch)
    return out


def sustain_marks(line):
    """与 syllables() 对齐：True = 这个位置是前一个字的延音（应唱同音高）。"""
    marks = []
    for ch in line or "":
        if ch == "_":
            if marks:
                marks.append(True)
            continue
        if CJK.match(ch):
            marks.append(False)
    return marks


def _scale_pitches(key, lo, hi):
    pcs = scale_pcs(key)
    return [p for p in range(lo, hi + 1) if p % 12 in pcs]


# ---------------------------------------------------------------- 轮廓

CONTOURS = {
    "arch": lambda t: math.sin(math.pi * t) * 1.0,
    "rise": lambda t: 0.15 + 0.85 * t,
    "fall": lambda t: 1.0 - 0.85 * t,
    "wave": lambda t: 0.5 + 0.45 * math.sin(2 * math.pi * t - 0.5),
    "climb": lambda t: 0.25 * t + 0.75 * (t ** 1.8),
    "settle": lambda t: 0.9 - 0.55 * (t ** 0.6),
    "plateau": lambda t: 1.0 if 0.25 < t < 0.75 else 0.45,
}

CONTOUR_SETS = {
    "verse": ["settle", "wave", "fall"],
    "prechorus": ["climb", "rise", "wave"],
    "chorus": ["arch", "plateau", "rise"],
    "bridge": ["wave", "fall", "settle"],
    "outro": ["fall", "settle"],
}


# ---------------------------------------------------------------- 语料实测统计
# 出处：pshare.cc 70 个 Pocket Singer 工程、29 561 个相邻音符对（tmp/pshare/FINDINGS.md）。
# 级进 71%、同音 32%、跳进≥纯五 7.9%；下行普遍多于上行（-2 比 +2 多 12%）。
# 注意：steps 是「音级」（scale degree），不是半音。语料的半音程按度数归并后是：
# 同音 31.9%、±1 级 39.1%（其中大二度略多于小二度）、±2 级 14.6%（三度）、
# ±3 级 6.6%、±4 级 5.2%（五度）、±5 级 1.6%、±7 级 0.9%（八度）。
# 下行普遍略多于上行（语料 -2 半音比 +2 多 12%）。
INTERVAL_TABLE = [
    (0, 0.3189), (-1, 0.2050), (1, 0.1857), (-2, 0.0780), (2, 0.0680),
    (-3, 0.0340), (3, 0.0320), (-4, 0.0270), (4, 0.0250), (-5, 0.0085),
    (5, 0.0075), (-7, 0.0050), (7, 0.0042), (-6, 0.0006), (6, 0.0004),
]

# 起音间隔分布：八分 40%、十六分 27%、四分 15%、附点八分 10%、附点四分 5%、二分 3%
CELL_GAPS = [(0.5, 0.44), (0.25, 0.30), (1.0, 0.13), (0.75, 0.09), (1.5, 0.03), (2.0, 0.01)]

# 语料最常见的四音形状（辅助音来回摆）：同音、[0,-2,0,-2]、[0,2,0,2]、[0,0,-2,-2]…
NEIGHBOR_CELLS = [(0, -2, 0, -2), (0, 2, 0, 2), (0, 0, -2, -2), (0, 0, 2, 2), (0, -2, 0, 0)]


def _pick_weighted(rng, pairs):
    total = sum(w for _, w in pairs)
    r = rng.random() * total
    for item, w in pairs:
        r -= w
        if r <= 0:
            return item
    return pairs[-1][0]


def _interval(rng, want):
    """按语料音程分布抽一个半音程。

    方向约束是软的：want>0 时上行权重 ×1、下行 ×0.12、同音 ×0.5，
    want<0 反过来。不硬过滤——硬过滤会让「想上行」的段落里上行音程
    被过度使用，反而丢掉语料的下行偏置（下行比上行多约 12%）。
    """
    pairs = []
    for iv, w in INTERVAL_TABLE:
        if iv < 0:
            fac = 1.55 if want != 1 else 0.26
        elif iv > 0:
            fac = 0.72 if want != -1 else 0.26
        else:
            fac = 0.55 if want else 1.0
        if want is None and iv < 0:
            fac = 1.55
        elif want is None and iv > 0:
            fac = 0.72
        pairs.append((iv, w * fac))
    return _pick_weighted(rng, pairs)


def _gap_pairs(density):
    """按密度缩放间隔分布：密段多十六分，疏段多长音。"""
    if density >= 0.7:
        k = 1.15
    elif density >= 0.45:
        k = 1.0
    else:
        k = 0.55
    pairs = []
    for gap, w in CELL_GAPS:
        if gap <= 0.5:
            pairs.append((gap, w * k))
        else:
            pairs.append((gap, w * (2.0 - k)))
    return pairs


def _gen_cell(rng, density):
    """生成一个 4/4 小节的起音位置（拍）：按语料的「间隔分布」走，不是从位置池里均匀抽。"""
    pairs = _gap_pairs(density)
    onsets = [0.0]
    pos = 0.0
    guard = 0
    while guard < 32:
        guard += 1
        gap = _pick_weighted(rng, pairs)
        pos = round(pos + gap, 3)
        if pos >= 4.0 - 1e-9:
            break
        if pos not in onsets and min(abs(pos - o) for o in onsets) >= 0.24:
            onsets.append(pos)
    onsets.sort()
    # 偶尔切分：把第 2 拍往后挪半拍（中文摇滚人声常见的「抢」）
    if len(onsets) > 2 and rng.random() < 0.35 and 2.0 in onsets:
        onsets.remove(2.0)
        onsets = sorted(set(onsets + [rng.choice([1.5, 2.5])]))
    return [round(x, 3) for x in onsets]


def make_cells(rng, count=6):
    """一首歌的节奏词库：sparse / mid / dense 各 count 个，外加收句用的 tail。"""
    out = {}
    for tier, dens in (("sparse", 0.3), ("mid", 0.55), ("dense", 0.8)):
        cells, guard = [], 0
        while len(cells) < count and guard < count * 12:
            guard += 1
            c = _gen_cell(rng, dens)
            if c not in cells:
                cells.append(c)
        out[tier] = cells
    tails = []
    for _ in range(3):
        t = [0.0, round(rng.choice([1.0, 1.5, 2.0]), 3)]
        if rng.random() < 0.4:
            t.append(round(rng.choice([2.5, 3.0]), 3))
        if t not in tails:
            tails.append(sorted(set(t)))
    out["tail"] = tails or [[0.0, 2.0]]
    return out


def _tier(density):
    return "dense" if density >= 0.7 else ("sparse" if density <= 0.42 else "mid")


def _rhythm(n, beats, rng, cells, density=0.55, final=False, stretch=1.0, bpb=4.0):
    """把 n 个字铺进 beats 拍：每小节从词库里抽一个**没用过**的 cell。

    stretch > 1 时把起音减到更少、留更长的音（扩展手法，用在最后一遍副歌）。
    bpb 不是 4 时按小节截断 cell，3/4 里不会铺到第 4 拍去。
    """
    bars = max(1, int(math.ceil(beats / bpb)))
    tier = _tier(density)
    lib = cells[tier]
    onsets = []
    used = []
    for b in range(bars):
        if b == bars - 1 and final and rng.random() < 0.75:
            cell = rng.choice(cells["tail"])
        else:
            pool = [c for c in lib if c not in used] or lib
            cell = rng.choice(pool)
            used.append(cell)
        for x in cell:
            if x >= bpb - 1e-9:
                continue
            v = b * bpb + x
            if v < beats - 1e-6:
                onsets.append(round(v, 3))
    onsets = sorted(set(onsets))

    if stretch > 1.0:
        # 扩展：按比例抽稀起音（保留整拍与句首），让音符变长
        keep = [o for o in onsets if abs(o % 1.0) < 1e-6]
        if len(keep) >= 2:
            onsets = keep

    guard = 0
    while len(onsets) > n and guard < 64:
        guard += 1
        # 削音符时不要专挑十六分删（那会把语料 27% 的十六分砍到 12%）：
        # 离拍点 1.6 倍权重，正拍也留机会。
        inner = onsets[1:] or onsets
        pairs = [(o, 1.6 if abs(o % 0.5) > 1e-6 else 1.0) for o in inner]
        total = sum(w for _, w in pairs)
        r = rng.random() * total
        pick = pairs[-1][0]
        for o, w in pairs:
            r -= w
            if r <= 0:
                pick = o
                break
        onsets.remove(pick)
    while len(onsets) < n and guard < 192:
        guard += 1
        gaps = [(onsets[i + 1] - onsets[i], i) for i in range(len(onsets) - 1)]
        gaps = [g for g in gaps if g[0] > 0.3]   # 0.5 也要能劈成两个十六分
        if not gaps:
            doubled = sorted({round(o * 2, 3) for o in onsets})
            doubled = [o for o in doubled if o < beats]
            if len(doubled) >= n:
                onsets = doubled
                break
            if doubled == onsets:
                break
            onsets = doubled
            continue
        _, i = max(gaps)
        onsets.insert(i + 1, round((onsets[i] + onsets[i + 1]) / 2.0, 3))
    onsets = onsets[:n]
    while len(onsets) < n:
        onsets.append(round(onsets[-1] + 0.25, 3))

    out = []
    for k, onset in enumerate(onsets):
        nxt = onsets[k + 1] if k + 1 < len(onsets) else beats
        gap = max(0.125, nxt - onset)
        dur = gap * (0.94 if stretch <= 1.0 else 0.98)
        if k == len(onsets) - 1:
            dur = max(dur, min(2.5 * stretch, beats - onset))
        out.append((round(onset, 3), round(max(0.24, min(dur, beats - onset)), 3)))
    return out


# ---------------------------------------------------------------- 主题

def make_theme(rng, n, contour=None, span=6, leap=0.16):
    """主题：n 个音级偏移（相对起点），按轮廓走，音程按语料分布抽。

    语料实测（29 561 个相邻音）：同音 32%、级进 71%、跳进≥纯五 7.9%，
    且下行比上行略多。因此音程不再是「clamp 到 ±3 + 16% 概率跳 ±3/4」，
    而是直接从 INTERVAL_TABLE 抽——方向由轮廓想要的方向约束。
    leap 参数保留兼容旧调用（现在只用来放宽方向约束）。
    """
    name = contour or rng.choice(list(CONTOURS))
    f = CONTOURS[name]
    steps = [0]
    # 辅助音细胞：语料里最常见的四音形状就是来回摆，直接起手用它
    cell = rng.choice(NEIGHBOR_CELLS) if n >= 4 and rng.random() < 0.35 else None
    if cell:
        for d in cell[1:]:
            if len(steps) >= n:
                break
            steps.append(steps[-1] + d)
    for i in range(len(steps), n):
        target = f(i / max(1, n - 1)) * span
        gap = target - steps[-1]
        if gap > 0.5:
            want = 1
        elif gap < -0.5:
            want = -1
        else:
            want = None
        iv = _interval(rng, want)
        if abs(steps[-1] + iv) > span + 3:      # 别飘出轮廓
            iv = -iv if iv else int(clamp(round(gap), -2, 2) or 1)
        steps.append(steps[-1] + iv)
    return {"steps": steps, "contour": name}


def develop(theme, op, rng, k=0):
    """把主题变换出一个新句子（这是「不重复」的核心）。"""
    s = list(theme["steps"])
    if not s:
        return {"steps": [], "contour": theme.get("contour")}
    if op == "literal":
        out = s
    elif op == "transpose":
        kk = k or rng.choice([-3, -2, 2, 3])
        out = [x + kk for x in s]
    elif op == "sequence":
        # 模进：后半句整体移位，像楼梯一样推上去/落下来
        kk = k or rng.choice([-2, -1, 1, 2])
        half = max(1, len(s) // 2)
        out = [x + (kk if i >= half else 0) for i, x in enumerate(s)]
    elif op == "invert":
        out = [s[0] - (x - s[0]) for x in s]
    elif op == "retrograde":
        d = [s[i] - s[i - 1] for i in range(1, len(s))]
        out = [s[0]]
        for x in reversed(d):
            out.append(out[-1] + x)
    elif op == "ornament":
        out = []
        for i, x in enumerate(s):
            if 0 < i < len(s) - 1 and rng.random() < 0.45:
                out.append(x + rng.choice([-1, 1]))
            else:
                out.append(x)
    elif op == "stretch":
        # 扩张：音级值原样保留，隔一个取一个（时值随之拉长），尾巴一定留住。
        # 只「抽稀」，不做移调/倒影，否则副歌的高点会被换掉。
        out = [s[i] for i in range(0, len(s), 2)]
        if out[-1] != s[-1]:
            out.append(s[-1])
    elif op == "fragment":
        out = s[:max(2, len(s) // 2)]
    else:
        out = s
    contour = theme.get("contour")
    if op in ("invert", "retrograde"):
        contour = {"arch": "fall", "fall": "arch", "rise": "fall",
                   "climb": "settle", "settle": "climb"}.get(contour, contour)
    return {"steps": out, "contour": contour, "op": op}


def fit(steps, n, rng):
    """把主题伸缩到 n 个字：长了截头，短了沿着它的音程继续（不是复制尾巴）。"""
    if not steps:
        return [0] * n
    if len(steps) == n:
        return list(steps)
    if len(steps) > n:
        return list(steps[:n])
    out = list(steps)
    d = [steps[i] - steps[i - 1] for i in range(1, len(steps))] or [1]
    j = 0
    while len(out) < n:
        out.append(out[-1] + d[j % len(d)] + rng.choice([0, 0, 0, 1, -1]))
        j += 1
    return out


# ---------------------------------------------------------------- 落谱

def _chord_at(chord_events, beat, bpb=4.0):
    cur = chord_events[0][2] if chord_events else "I"
    for bar, b, sym in chord_events:
        if bar * bpb + b <= beat + 1e-6:
            cur = sym
        else:
            break
    return cur


def _chord_pcs(sym, key):
    try:
        ch = parse_chord(sym, key)
    except Exception:
        return set()
    return {(int(ch["root_pc"]) + int(i)) % 12 for i in ch.get("intervals") or [0, 4, 7]}


def _snap_index(idx, chord_events, onset, key, scale, span=2):
    """强拍/长音吸附到最近的「音阶内的和弦音」。"""
    pcs = _chord_pcs(_chord_at(chord_events, onset), key)
    if not pcs:
        return idx
    best = None
    for j in range(max(0, idx - span), min(len(scale), idx + span + 1)):
        if scale[j] % 12 in pcs:
            if best is None or abs(j - idx) < abs(best - idx):
                best = j
    return idx if best is None else best


def realize(steps, scale, base_pitch, chord_events, key, rhythm, rng,
            lo, hi, snap=True, cadence_pitch=None):
    """把音级偏移落成 MIDI 音高：级进为主、强拍吸附和弦音、音域夹紧。"""
    bi = min(range(len(scale)), key=lambda i: abs(scale[i] - base_pitch))
    steps = fit(steps, len(rhythm), rng) if len(steps) != len(rhythm) else steps
    pitches, prev = [], None
    for i, (onset, dur) in enumerate(rhythm):
        idx = int(clamp(bi + steps[i], 0, len(scale) - 1))
        # 语料里四度 5.9%、五度 4.2%、八度 0.8% 都是正常跳进，所以只压 >4 级的大跳
        if prev is not None and abs(idx - prev) > 5 and rng.random() < 0.5:
            idx = prev + int(math.copysign(5, idx - prev))
        idx = int(clamp(idx, 0, len(scale) - 1))
        if snap and (abs(onset % 1.0) < 1e-6 or dur >= 0.9):
            idx = _snap_index(idx, chord_events, onset + 0.01, key, scale)
        p = scale[idx]
        # 同音反复：语料 31.9% 是原地保持，所以只在短音符上偶尔用邻音化开（偏全音，避免半音密）
        if prev is not None and p == scale[prev] and dur < 0.55 and rng.random() < 0.72:
            idx = int(clamp(idx + rng.choice([-2, 2, -2, 2, -1, 1]), 0, len(scale) - 1))
            p = scale[idx]
        pitches.append(p)
        prev = idx
    if cadence_pitch is not None and pitches:
        target = min(scale, key=lambda x: abs(x - cadence_pitch))
        if abs(target - pitches[-1]) <= 7:
            pitches[-1] = target
    return pitches


def cadence_target(sym, key, lo, hi):
    """终止音：优先主和弦根音/三音，落在舒适音区。"""
    pcs = _chord_pcs(sym, key) or set()
    scale = scale_pcs(key)
    tonic = key.split("m")[0] if isinstance(key, str) else "C"
    try:
        root = note_to_midi(tonic + "4") % 12
    except Exception:
        root = 0
    for cand in (root, (root + 7) % 12, (root + 4) % 12):
        p = lo + ((cand - lo) % 12)
        if lo <= p <= hi and p % 12 in scale:
            return p
    return lo + ((root - lo) % 12)


# ---------------------------------------------------------------- 段落对齐

def _canon_role(name):
    """把「chorus3」「副歌」「B 段」都归到同一个角色名（实现见 roles.py）。"""
    return canon_role(name)


def _sections_for_lyrics(lyrics, project_sections):
    """把歌词段落对齐到工程段落。

    按名字优先，其次按角色；同角色的重复段落（第二个副歌、第二个主歌）
    会**复用**同一段歌词——歌里副歌唱两遍，词也就唱两遍；旋律由
    发展手法（转位/加花/扩张）做出差别，而不是留空。
    """
    lsecs = lyrics.get("sections", []) or []
    if not lsecs:
        return []
    roles = [(_canon_role(ls.get("section")), ls) for ls in lsecs]
    used = set()
    out = []
    for sec in project_sections:
        sid = str(sec["id"]).lower()
        role = _canon_role(sec.get("role") or sid)
        exact = next((ls for _c, ls in roles if str(ls.get("section", "")).lower() == sid), None)
        if exact is not None:
            out.append({"section": sec["id"], "lines": exact.get("lines", [])})
            used.add(id(exact))
            continue
        fresh = [(c, ls) for c, ls in roles if c == role and id(ls) not in used]
        if fresh:
            out.append({"section": sec["id"], "lines": fresh[0][1].get("lines", [])})
            used.add(id(fresh[0][1]))
            continue
        same = [(c, ls) for c, ls in roles if c == role]
        if same and role in ("verse", "prechorus", "chorus", "bridge"):
            out.append({"section": sec["id"], "lines": same[0][1].get("lines", [])})
    return out


# 段落 → 发展手法序列（同一段落第 2 次出现换手法，这是消除复读的关键）
ROLE_OPS = {
    "verse": [["literal", "sequence", "ornament"],
              ["invert", "sequence", "fragment"],
              ["ornament", "retrograde", "sequence"]],
    "prechorus": [["sequence", "ornament", "climb"],
                  ["transpose", "sequence", "ornament"]],
    "chorus": [["literal", "sequence", "ornament"],
               ["transpose", "ornament", "sequence"],
               ["sequence", "transpose", "ornament"],
               ["stretch", "ornament", "transpose"]],
    "bridge": [["retrograde", "fragment", "ornament"],
               ["invert", "sequence", "fragment"]],
    "outro": [["fragment", "retrograde"], ["literal", "fragment"]],
    "solo": [["literal"]],
}

# 音区：语料实测「高音段落 − 低音段落 = 6 半音」，chorus +3 / verse −3 正好 6，保留。
REGISTER = {"chorus": 2.5, "prechorus": 1.0, "verse": -3.0,
            "bridge": -4.0, "solo": 0.0, "outro": -1.0}

# 密度：语料实测高/低段落音符密度比 1.03——副歌靠抬音区，不靠塞更多音。
# 原来 0.78 vs 0.46（差 1.7 倍）与实测矛盾，这里收到 0.70 vs 0.50。
DENSITY = {"chorus": 0.70, "prechorus": 0.62, "verse": 0.50,
           "bridge": 0.44, "outro": 0.34, "solo": 0.5}


def _rows_mean(rows):
    ps = [p for row in rows for p in row["pitches"]]
    return sum(ps) / len(ps) if ps else None


def _rows_shift(rows, steps, scale):
    if not steps:
        return
    top = len(scale) - 1
    for row in rows:
        row["pitches"] = [
            scale[int(clamp(_scale_index(p, scale) + steps, 0, top))]
            for p in row["pitches"]]


def _place_registers(pending, scale, lo, hi, target=6.0):
    """整首歌的段落音区落位：副歌均值 = 主歌均值 + target（语料 6.0 半音）。

    逐段当场 shift 会在 hi 处被 clamp 掉——副歌顶不上去、听感回到「差不多高」。
    所以先算出真实均值，副歌不够高就整体平移；平移被音域顶住时反向压低主歌，
    给副歌腾位置。只动音高，节奏与歌词不动。
    """
    verse = next((e for e in pending if e[1] == "verse" and _rows_mean(e[2])), None)
    chorus = [e for e in pending if e[1] == "chorus" and _rows_mean(e[2])]
    if not verse or not chorus:
        return
    if len(scale) < 2:
        return
    step = (scale[-1] - scale[0]) / max(1, len(scale) - 1)
    v_mean = _rows_mean(verse[2])
    for entry in chorus:
        for _ in range(4):
            gap = (v_mean + target) - _rows_mean(entry[2])
            if abs(gap) <= 1.0:
                break
            steps = int(clamp(round(gap / max(0.5, step)), -6, 6))
            if steps == 0:
                break
            _rows_shift(entry[2], steps, scale)
            got = _rows_mean(entry[2])
            if abs((v_mean + target) - got) <= 1.0:
                break
            # 副歌被音域顶住了：把主歌往下让一格，直到副歌真的比它高 target
            _rows_shift(verse[2], -1 if got < v_mean + target else 1, scale)
            v_mean = _rows_mean(verse[2])


def _scale_index(pitch, scale):
    """音高在音阶表里的下标（取最接近的那个）。"""
    return min(range(len(scale)), key=lambda i: abs(scale[i] - pitch))


def _chord_candidates(center, chord_events, onset, key, scale, span=2):
    """center±span 个音级以内、且属于当前和弦的音阶下标。"""
    pcs = _chord_pcs(_chord_at(chord_events, onset), key)
    out = []
    for j in range(max(0, center - span), min(len(scale), center + span + 1)):
        if not pcs or scale[j] % 12 in pcs:
            out.append(j)
    return out


def _apply_hook(rows, role, state, key, scale, lo, hi):
    """每次副歌（含第一遍）的第一句：首音接上一句、最高音勾住 chorus_top。

    只改已经 realize 出来的音高，改完仍然落在当前和弦音上——所以听感是
    「同一个旋律被顶了一下」，而不是换了一条旋律。
    """
    if role != "chorus" or not rows:
        return
    row = rows[0]
    pitches = row["pitches"]
    if not pitches:
        return
    events = row["local_events"]

    # 1) 首音：接住「第一次副歌的首音」，不接上一段的第一音。
    #    原来这里对齐 state["prev_first"]（上一段的首音，通常在主歌的低音区），
    #    副歌一开口就被拽回主歌的高度，实测抬音区变成 −3 半音。
    prev = state.get("chorus_first")
    if prev is not None:
        target = _scale_index(int(prev), scale)
        cur = _scale_index(int(pitches[0]), scale)
        if abs(target - cur) <= 2:  # 差太远说明是真换了音区，不要硬拉
            cands = _chord_candidates(target, events, row["rhythm"][0][0], key, scale)
            if cands:
                best = min(cands, key=lambda j: (abs(j - target), abs(scale[j] - int(prev))))
                pitches[0] = scale[best]

    # 2) 最高音：抬到 min(hi, 第一次副歌的最高音)；本来就够高就不动。
    top = state.get("chorus_top")
    if top is not None:
        target_pitch = int(min(hi, top))
        if max(pitches) < target_pitch:
            hi_i = max(range(len(pitches)), key=lambda i: pitches[i])
            if hi_i == 0 and len(pitches) > 1:
                # 别用首音去顶：首音刚对齐上一句，顶了关系就断。改抬次高音。
                alt = max(range(1, len(pitches)), key=lambda i: pitches[i])
                hi_i = alt if pitches[alt] >= pitches[0] else 1
            onset = row["rhythm"][hi_i][0]
            target_i = _scale_index(target_pitch, scale)
            cands = _chord_candidates(target_i, events, onset, key, scale)
            if cands:
                new_i = min(cands, key=lambda j: (abs(scale[j] - target_pitch), -scale[j]))
                pitches[hi_i] = scale[new_i]
    row["hook"] = True


def write_vocal(project, lyrics, arrangement, rng, base=None):
    """给整首歌写人声（主旋律 + 和声），返回 (lead_notes, lead_meta, harm_notes, harm_meta)。"""
    key = project["key"]
    spb = 60.0 / float(project["tempo"])
    pack_vocal = (project.get("genrePack") or {}).get("vocal") or {}
    rng_range = pack_vocal.get("range") or ["A3", "D5"]
    lo, hi = note_to_midi(rng_range[0]) + 1, note_to_midi(rng_range[1]) - 1
    scale = _scale_pitches(key, lo, hi)
    if not scale:
        scale = list(range(lo, hi + 1))

    plan = _sections_for_lyrics(lyrics, project["sections"])
    if not plan:
        return [], [], [], []

    cells = make_cells(rng, count=6)          # 每首歌自己的节奏词库
    # 主题：先用第一段有歌词的段落的第一句定调，再按段落角色派生
    first = plan[0]
    first_sec = next((s for s in project["sections"] if s["id"] == first["section"]), None)
    first_lines = [ln.get("text", "") for ln in first["lines"] if syllables(ln.get("text", ""))]
    n_theme = max([len(syllables(x)) for x in first_lines] or [4])
    theme_name = rng.choice(CONTOUR_SETS.get(str(first_sec.get("role") or "verse").lower(),
                                             CONTOUR_SETS["verse"]))
    theme_a = make_theme(rng, n_theme, contour=theme_name, span=6)
    # 副歌主题：从主歌主题派生（音区更高、跨度更大）——同一首歌的材料，不同的形态
    theme_b = make_theme(rng, n_theme, contour=rng.choice(CONTOUR_SETS["chorus"]), span=8)

    lead_notes, lead_meta = [], []
    harm_notes, harm_meta = [], []
    seen_role = {}
    melody_plan = []
    bpb = beats_per_bar(project)

    state = {"prev_first": None, "chorus_top": None, "chorus_first": None}
    pending = []          # [(sec, role, rows)]：先攒起来，落完音区再落音符

    def _emit_section(sec, role, rows):
        for row in rows:
            base_beat = row["base_beat"]
            chars = syllables(row["line"])
            marks = sustain_marks(row["line"])
            prev_sung = None
            for i, ((pitch, onset, dur), ch) in enumerate(zip(
                    zip(row["pitches"], [r[0] for r in row["rhythm"]],
                        [r[1] for r in row["rhythm"]]), chars)):
                if i < len(marks) and marks[i] and prev_sung is not None:
                    pitch = prev_sung  # 延音：与前一个字同音高
                t = (base_beat + onset) * spb
                lead_notes.append((int(pitch), t, dur * spb * 0.95, 104))
                lead_meta.append({"char": ch, "pitch": midi_to_note(int(pitch)),
                                  "start": round(t, 3), "duration": round(dur * spb * 0.95, 3),
                                  "beat": round(base_beat + onset, 3),
                                  "section": sec["id"], "op": row["op"],
                                  "line": row["li"], "contour": row["developed"].get("contour")})
                prev_sung = int(pitch)
            plan_row = {"section": sec["id"], "line": row["li"], "op": row["op"],
                        "contour": row["developed"].get("contour"),
                        "notes": len(row["rhythm"])}
            if row.get("hook"):
                plan_row["hook"] = True
            melody_plan.append(plan_row)
            state["prev_first"] = int(row["pitches"][0])

    for entry in plan:
        sec = next((s for s in project["sections"] if s["id"] == entry["section"]), None)
        if sec is None:
            continue
        arr = arrangement.get(sec["id"]) or {}
        chord_events = arr.get("chords") or [(0, 0.0, "I")]
        sec_start = (sec["startBar"] - 1) * bpb
        role = canon_role(sec.get("role") or re.sub(r"\d+$", "", sec["id"]))
        bars = int(sec["bars"])
        lines = [ln.get("text", "") for ln in entry["lines"]]
        lines = [ln for ln in lines if syllables(ln)]
        if not lines:
            continue
        idx = seen_role.get(role, 0)
        seen_role[role] = idx + 1
        ops = ROLE_OPS.get(role) or ROLE_OPS["verse"]
        op_set = ops[min(idx, len(ops) - 1)]
        theme = theme_b if role == "chorus" else theme_a
        energy = float(sec.get("energy") or 0.6)
        # 情绪曲线：同一角色在不同能量的段落里，音区和密度跟着段落走
        # 抬音区幅度：(energy-0.6)*3 而不是 *6。原来是 *6，副歌再多吃 +1.8、
        # 主歌再让 -0.6，实际落差被放大到 9 个音级 = 9 半音，超语料实测 6.0。
        register = int(round(REGISTER.get(role, 0.0) + (energy - 0.6) * 3))
        density = clamp(DENSITY.get(role, 0.55) * (0.85 + 0.3 * energy), 0.25, 0.95)
        # 每句占几小节：不再强制 ≥2 小节。原来 max(2,…) 会让 7 字句拉成 2 小节
        # （7 个字唱 8 拍，拖得不像人唱），而且 4 小节段只塞得下 2 句，后两句被
        # 静默丢掉（一个段 28 字只出 14 个音）。现在 1 小节 1 句，装不下就在下面裁句。
        per_line = max(1, int(round(bars / max(1, len(lines)))))

        rows = []
        for li, line in enumerate(lines):
            line_bar = li * per_line
            if line_bar >= bars:
                break
            span_bars = min(per_line, bars - line_bar)
            beats = span_bars * bpb
            op = op_set[min(li, len(op_set) - 1)]
            last_line = li == len(lines) - 1
            stretch = 1.35 if op == "stretch" else 1.0
            # 一字一音：每句的字数决定这一句的平均密度（7 字 / 4 拍 = 1.75），
            # 角色密度只当保底。不这样做，7 字句在 4 拍里先铺 2 个音再靠
            # 「劈半」硬凑 7 个，切分就乱了。
            n_syl = len(syllables(line))
            line_density = clamp(max(0.32 if op == "stretch" else density,
                                     n_syl / max(1.0, beats)), 0.3, 2.6)
            rhythm = _rhythm(n_syl, beats, rng, cells,
                             density=line_density,
                             final=last_line, stretch=stretch, bpb=bpb)
            developed = develop(theme, op, rng) if op != "climb" else develop(theme, "sequence", rng, k=2)
            local_events = [(b - line_bar, beat, sym) for b, beat, sym in chord_events
                            if line_bar <= b < line_bar + span_bars]
            if not local_events:
                local_events = [(0, 0.0, _chord_at(chord_events, line_bar * bpb, bpb))]

            center = (lo + hi) / 2.0 + register
            base_pitch = int(clamp(round(center), lo, hi))
            steps = fit(developed["steps"], len(rhythm), rng)
            cad = cadence_target(_chord_at(chord_events, line_bar * bpb + beats - 0.5, bpb), key, lo, hi) \
                if last_line else None
            pitches = realize(steps, scale, base_pitch, local_events, key, rhythm, rng,
                              lo, hi, cadence_pitch=cad)
            if op == "stretch" and len(pitches) >= 2:
                # 扩展手法：句尾再顶一下（副歌最后一句的高潮）
                top = min(hi, max(pitches) + 2)
                pitches[-1] = min(scale, key=lambda x: abs(x - top))
            rows.append({"line": line, "li": li, "op": op, "rhythm": rhythm,
                         "pitches": pitches, "local_events": local_events,
                         "developed": developed, "base_beat": sec_start + line_bar * bpb})
        if not rows:
            continue

        # 第一次副歌的整段最高音先记下来，作为后面每次副歌首句的「钩子」。
        if role == "chorus" and idx == 0:
            state["chorus_top"] = max(p for row in rows for p in row["pitches"])
            state["chorus_first"] = int(rows[0]["pitches"][0])
        _apply_hook(rows, role, state, key, scale, lo, hi)

        # 音区落位放到全部段落写完之后再算（见循环后的 _place_registers）：
        # 逐段落当场 shift 会在 hi 处被 clamp 掉，副歌顶不上去还看不出来。
        pending.append((sec, role, rows))

    _place_registers(pending, scale, lo, hi)
    for sec, role, rows in pending:
        _emit_section(sec, role, rows)

            # 和声不在旋律里「顺手」生成：写死低三度会跟和弦打架，也剪不掉糊成一团的音。
            # 统一由 harmonize.plan 在整首歌写完之后按段落、按和弦编排（见 compose）。

    if base is not None:
        try:
            from pathlib import Path as _P

            from .util import ensure_dir, jdump
            jdump(ensure_dir(_P(base) / "analysis") / "melody-plan.json",
                  {"cells": {k: v for k, v in cells.items()},
                   "theme": theme_a, "themeChorus": theme_b,
                   "lines": melody_plan,
                   "ops": {k: v for k, v in ROLE_OPS.items()}})
        except Exception:
            pass

    return _mono(lead_notes, lead_meta), lead_meta, _mono(harm_notes, harm_meta), harm_meta


def _mono(notes, meta):
    """SVS 要求单音旋律：把重叠/过短的音削成严格单调，否则服务直接拒绝。"""
    if not notes:
        return notes
    out = []
    rows = sorted(zip(notes, range(len(notes))), key=lambda r: (r[0][1], r[1]))
    for i, (note, idx) in enumerate(rows):
        pitch, start, dur, vel = note
        nxt = rows[i + 1][0][1] if i + 1 < len(rows) else None
        if nxt is not None:
            gap = nxt - start
            if gap <= 0.02:
                continue
            dur = min(dur, gap * 0.94)
        dur = max(dur, 0.05)
        out.append((pitch, start, dur, vel))
    if meta:
        keep = {round(n[1], 3) for n in out}
        meta = [m for m in meta if round(m.get("start", -1), 3) in keep]
    return out
