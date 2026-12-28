"""人声调教基线 —— 给 .svp 写初版参数曲线（Sharp 打开即可编辑）。

做法：按工程的段落（project.sections 的 role）给张力 / 响度 / 气声 / 音准清晰度
一条平滑的段级曲线，再按音符时长给 vibratoEnv（长音展开、短音收着）。
没有「AI 自动决定艺术处理」——这是一版可编辑的基线，值全部来自段落角色与能量，
在 Sharp 里拖一下就改。

数据来源优先级：
  1. vocal/score.json 的 curves（虚拟歌手编辑器里手画的曲线，0..1）——有就用它；
  2. 段落基线（本模块的 ROLE_BASE）。
"""

from __future__ import annotations

import json
from pathlib import Path

# 段落角色 → 参数基线（SynthV 单位：tension/breathiness ±1，loudness dB，
# vibratoEnv 0–2，voicing 0–1）。数值来自《研究/星尘调教-对标未完成秋天.md》
# 里那版打底工程（不在 SynthV 里试听确认过，只作为起点）。
ROLE_BASE = {
    "verse":     dict(tension=0.10, loudness=-1.5, breathiness=-0.03, voicing=0.92, vibrato=0.85),
    "prechorus": dict(tension=0.28, loudness=0.0,  breathiness=-0.08, voicing=0.94, vibrato=0.95),
    "chorus":    dict(tension=0.58, loudness=1.6,  breathiness=-0.18, voicing=0.97, vibrato=1.12),
    "bridge":    dict(tension=0.10, loudness=-2.0, breathiness=-0.26, voicing=0.90, vibrato=0.70),
    "outro":     dict(tension=0.20, loudness=-0.8, breathiness=-0.14, voicing=0.94, vibrato=0.85),
    "intro":     dict(tension=0.05, loudness=-2.5, breathiness=-0.05, voicing=0.90, vibrato=0.60),
}
DEFAULT_ROLE = "verse"

LIMITS = {
    "pitchDelta": (-1200.0, 1200.0),
    "vibratoEnv": (0.0, 2.0),
    "loudness": (-48.0, 12.0),
    "tension": (-1.0, 1.0),
    "breathiness": (-1.0, 1.0),
    "voicing": (0.0, 1.0),
    "gender": (-1.0, 1.0),
    "toneShift": (-1.0, 1.0),
}
CURVE_MODES = {"pitchDelta": "linear"}  # 其余 cubic

# score.json 的 0..1 曲线 → SynthV 参数（线性映射，超出范围的由 LIMITS 截断）
SCORE_MAP = {
    "tension": lambda v: v * 2.0 - 1.0,
    "breathiness": lambda v: v * 2.0 - 1.0,
    "dynamics": lambda v: (v - 0.55) * 12.0,
    "voicing": lambda v: v,
    "gender": lambda v: v * 2.0 - 1.0,
    "vibratoDepth": lambda v: v * 2.0,
}


def _clamp(key, value):
    lo, hi = LIMITS.get(key, (-1e9, 1e9))
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return round(max(lo, min(hi, value)), 3)


def _clamp01(v, default=0.5):
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return default


def sections_of(project, bpm, meter="4/4"):
    """工程段落 → [(id, role, t0, t1, energy)]，时间用秒；没有 sections 返回 []。"""
    try:
        num = float(str(meter).split("/")[0])
        den = float(str(meter).split("/")[1])
    except (ValueError, IndexError):
        num, den = 4.0, 4.0
    bar_sec = num * 4.0 / den * 60.0 / float(bpm or 120.0)
    out = []
    for sec in (project.get("sections") or []):
        try:
            start_bar = float(sec.get("startBar") or 1)
            bars = float(sec.get("bars") or 0) or 1.0
        except (TypeError, ValueError):
            continue
        t0 = max(0.0, (start_bar - 1.0) * bar_sec)
        out.append({
            "id": str(sec.get("id") or ""),
            "role": str(sec.get("role") or "").lower() or DEFAULT_ROLE,
            "t0": round(t0, 4),
            "t1": round(t0 + bars * bar_sec, 4),
            "energy": _clamp01(sec.get("energy", 0.6), 0.6),
        })
    out.sort(key=lambda s: (s["t0"], s["t1"]))
    return out


def _role_base(role, energy):
    """段落角色基线，再按能量做一点上下浮动（不超过 ±0.06 / ±0.4dB）。"""
    base = dict(ROLE_BASE.get(role) or ROLE_BASE[DEFAULT_ROLE])
    tilt = (energy - 0.6) * 0.15
    base["tension"] = base["tension"] + tilt
    base["loudness"] = base["loudness"] + tilt * 6.0
    base["breathiness"] = base["breathiness"] - tilt * 0.2
    base["voicing"] = base["voicing"] + tilt * 0.05
    base["vibrato"] = base["vibrato"] + tilt * 0.2
    return base


def section_curves(sections, notes):
    """段级曲线：每段开头/中段/结尾各一个点，段与段之间自然过渡。

    没有 sections 时退回「整轨一条」——不猜段落。
    """
    if not sections:
        return {}
    curves = {k: [] for k in ("tension", "loudness", "breathiness", "voicing")}
    span = max((s["t1"] for s in sections), default=0.0)
    for sec in sections:
        base = _role_base(sec["role"], sec["energy"])
        t0, t1 = sec["t0"], sec["t1"]
        mid = t0 + (t1 - t0) * 0.5
        for t in (t0, mid, t1):
            if t > span + 1.0:
                continue
            for key in curves:
                value = _clamp(key, base[key])
                if value is not None:
                    curves[key].append((round(t, 3), value))
    return curves


def vibrato_curve(notes, sections):
    """按音符时长给 vibratoEnv：长音铺开（进入 → 展开 → 峰值 → 收），短音只给一点。"""
    if not notes:
        return []
    roles = {}
    for sec in sections or []:
        roles.setdefault(sec["id"], sec["role"])

    def role_at(t, section_id=""):
        if section_id and section_id in roles:
            return roles[section_id], 0.6
        for sec in sections or []:
            if sec["t0"] <= t <= sec["t1"]:
                return sec["role"], sec["energy"]
        return DEFAULT_ROLE, 0.6

    pts = []
    for n in notes:
        start = float(n.get("start") or 0.0)
        dur = max(float(n.get("dur") or 0.0), 0.0)
        if dur <= 0.02:
            continue
        role, energy = role_at(start, n.get("section") or "")
        v = _role_base(role, energy)["vibrato"]
        end = start + dur
        if dur >= 0.8:
            pts += [(start, v * 0.45), (start + dur * 0.3, v * 0.95),
                    (start + dur * 0.75, v * 1.12), (end - 0.02, v * 0.92)]
        elif dur >= 0.35:
            pts += [(start, v * 0.6), (end - 0.02, v * 0.95)]
        else:
            pts += [(start, v * 0.5), (end - 0.02, v * 0.7)]
    pts = [(_round_t(t), _clamp("vibratoEnv", v)) for t, v in pts if v is not None]
    pts.sort()
    return pts


def _round_t(t):
    return round(max(0.0, float(t)), 3)


def score_curves(project_path):
    """读 vocal/score.json 的 curves，按 SCORE_MAP 换成 SynthV 参数。

    返回 {svp 参数名: [(秒, 值)]}；没有谱面或曲线为空就返回 {}。
    """
    base = Path(project_path)
    path = base / "vocal" / "score.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    curves = data.get("curves") or {}
    out = {}
    for lane, mapper in SCORE_MAP.items():
        pts = curves.get(lane) or []
        clean = []
        for p in pts:
            try:
                t = float(p.get("t"))
                v = mapper(_clamp01(p.get("v")))
            except (TypeError, ValueError, KeyError):
                continue
            clean.append((_round_t(t), v))
        if clean:
            clean.sort()
            out[lane if lane != "vibratoDepth" else "vibratoEnv"] = clean
    return out


def build(project, notes, bpm, meter="4/4", project_path=None):
    """生成 .svp 参数曲线（秒, 值）。

    返回 {"curves": {...}, "stats": {...}, "source": "..."}；curves 里键是
    SynthV 的参数名（tension/loudness/breathiness/voicing/vibratoEnv）。
    """
    sections = sections_of(project, bpm, meter)
    curves = section_curves(sections, notes)
    vib = vibrato_curve(notes, sections)
    if vib:
        curves["vibratoEnv"] = vib
    source = "sections" if sections else "none"
    if project_path:
        over = score_curves(project_path)
        for lane, pts in over.items():
            curves[lane] = pts
        if over:
            source = "score" + ("+sections" if sections else "")
    for key, pts in list(curves.items()):
        clean = [(t, _clamp(key, v)) for t, v in pts if _clamp(key, v) is not None]
        clean.sort()
        curves[key] = clean
    long_notes = sum(1 for n in notes if float(n.get("dur") or 0) >= 0.8)
    stats = {
        "notes": len(notes),
        "sections": len(sections),
        "longNotes": long_notes,
        "roles": sorted({s["role"] for s in sections}) if sections else [],
        "points": {k: len(v) for k, v in curves.items()},
    }
    return {"curves": curves, "stats": stats, "source": source}


def to_blick(curves, bpm, blick_per_beat):
    """(秒, 值) → .svp 的 [[blick, value], ...]；保证严格递增。"""
    rate = blick_per_beat * float(bpm or 120.0) / 60.0
    out = {}
    for key, pts in curves.items():
        rows = []
        last = -1
        for t, v in pts:
            b = max(0, int(round(float(t) * rate)))
            if b <= last:
                b = last + 1
            last = b
            rows.append([b, round(float(v), 3)])
        out[key] = rows
    return out
