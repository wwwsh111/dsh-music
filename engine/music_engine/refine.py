"""多版本择优编曲（refine）：同一个 brief 生成多份候选 take，按可解释的分数选最好的一版。

借鉴 ACE Music v1 Flash「先计划、再生成」之后的生成端思路：

* **先量后选**：不是随机留最后一版，而是把每一版真的写出来，读回 MIDI 音符与
  standards 审计报告，按「硬标准 + 音乐性软指标」打分，择优保留。
* **确定性**：每一版只由一个 seed 决定；compose 的随机流已按用途隔离
  （见 compose.rng_for），所以同一 seed 重放一定得到同一结果，refine 也就能在
  选出胜者后按 winner seed 原样重建那一版，不需要复制/回滚文件。
* **可解释**：每个 pass 的分数、扣分项与子分数写回 report/refine-v1.json 与
  project.refine，界面与后续 gate 都能看到「为什么选它」。

评分口径（100 分起）：
  硬扣分 = 25 × standards fail + 6 × standards warn + 8 × 段落分层审计 issue 数
  软加分 = 15 × (melody / harmony / groove / layers 四个 0–1 子分的 focus 加权平均)
* melody：级进比例、重复音比例、音域（p90-p10）、副歌相对主歌的抬音区（目标 4–7 半音）
* harmony：和声多样性（不同和弦数）、终止感（末段末和弦是否落在主+属/平行关系）
* groove：鼓组音色/击打变化、副歌相对主歌的密度抬升、段尾加花
* layers：layer_audit 的分层完整度（缺层/多出层越少越好）
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from . import compose as compose_mod
from .project import beats_per_bar, load_project, save_project
from .roles import canon_role
from .util import clamp, jdump, parse_chord


FOCUS_WEIGHTS = {
    "balanced": {"melody": 1.0, "harmony": 1.0, "groove": 1.0, "layers": 1.0},
    "vocal": {"melody": 1.6, "harmony": 0.8, "groove": 0.6, "layers": 1.0},
    "groove": {"melody": 0.8, "harmony": 0.8, "groove": 1.6, "layers": 1.0},
    "layers": {"melody": 0.9, "harmony": 0.9, "groove": 0.9, "layers": 1.6},
}
FOCUS_ALIASES = {"auto": "balanced", "mix": "balanced", "melody": "vocal",
                 "voice": "vocal", "rhythm": "groove", "drum": "groove",
                 "arrangement": "layers", "layer": "layers"}


def _rng_master(seed):
    return int(seed) if seed is not None else None


def _pass_seed(base_seed, i):
    """pass 0 用原始 seed，之后按固定大步长派生成员，避免相邻 seed 带来的相似性。"""
    if i <= 0:
        return int(base_seed)
    return int((int(base_seed) + 7919 * i) % 2147483647) or 1


def _read_notes(path):
    """读 MIDI 为 [(pitch, start_sec, dur_sec, vel)]；文件不存在返回 []。"""
    p = Path(path)
    if not p.exists():
        return []
    try:
        return compose_mod._read_midi_notes(p)
    except Exception:
        return []


def _role_of(sec):
    return canon_role(sec.get("role") or re.sub(r"\d+$", "", str(sec.get("id", ""))))


def _section_spans(project):
    spb = 60.0 / float(project["tempo"])
    bpb = beats_per_bar(project)
    spans = []
    for s in project.get("sections") or []:
        t0 = (float(s.get("startBar") or 1) - 1.0) * bpb * spb
        t1 = t0 + float(s.get("bars") or 0) * bpb * spb
        spans.append({"id": s.get("id"), "role": _role_of(s), "t0": t0, "t1": t1,
                      "bars": float(s.get("bars") or 0), "energy": s.get("energy")})
    return spans


def _notes_per_bar(notes, spans, key="id"):
    """把音符按段落范围分桶，返回 {段 id 或 role: 每小节音符数}。"""
    out = {}
    for sp in spans:
        n = sum(1 for x in notes if sp["t0"] - 1e-4 <= float(x[1]) < sp["t1"] - 1e-4)
        out.setdefault(sp[key], []).append(n / max(1.0, sp["bars"]))
    return {k: sum(v) / len(v) for k, v in out.items()}


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _quantile(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    pos = (len(xs) - 1) * q
    lo = int(pos)
    hi = min(len(xs) - 1, lo + 1)
    frac = pos - lo
    return xs[lo] * (1 - frac) + xs[hi] * frac


def _melody_metrics(project, base, spans):
    notes = _read_notes(base / "midi" / "vocal.mid")
    out = {"vocalNotes": len(notes), "stepwise": None, "repeated": None,
           "vocalRange": None, "chorusLift": None, "melodyScore": 0.5}
    if len(notes) < 4:
        return out
    notes = sorted(notes, key=lambda n: n[1])
    pitches = [int(n[0]) for n in notes]
    step = rep = tot = 0
    for a, b in zip(pitches, pitches[1:]):
        d = abs(b - a)
        if d > 12:  # 跨乐句大跳不计入级进/重复统计
            continue
        tot += 1
        if d <= 2:
            step += 1
        if d == 0:
            rep += 1
    stepwise = step / tot if tot else 0.6
    repeated = rep / tot if tot else 0.2
    rng = (_quantile(pitches, 0.9) or pitches[-1]) - (_quantile(pitches, 0.1) or pitches[0])
    # 副歌相对主歌抬音区
    by_role = {}
    for sp in spans:
        ps = [int(n[0]) for n in notes if sp["t0"] - 1e-4 <= float(n[1]) < sp["t1"] - 1e-4]
        if ps:
            by_role.setdefault(sp["role"], []).extend(ps)
    lift = None
    if by_role.get("verse") and by_role.get("chorus"):
        lift = _mean(by_role["chorus"]) - _mean(by_role["verse"])

    # 子分：级进越多越好（0.55 以上满分）；重复音适中（>0.35 扣分）；音域靠近 14 半音
    s_step = clamp(stepwise / 0.55, 0.0, 1.0)
    s_rep = clamp((0.35 - repeated) / 0.35, 0.0, 1.0) if repeated < 0.35 else 0.0
    s_range = clamp(1.0 - abs(rng - 14.0) / 10.0, 0.0, 1.0)
    score = 0.40 * s_step + 0.25 * s_rep + 0.35 * s_range
    if lift is not None:
        s_lift = clamp(1.0 - abs(lift - 5.5) / 6.0, 0.0, 1.0)
        score = 0.75 * score + 0.25 * s_lift
    out.update({"stepwise": round(stepwise, 3), "repeated": round(repeated, 3),
                "vocalRange": round(float(rng), 1),
                "chorusLift": round(float(lift), 2) if lift is not None else None,
                "melodyScore": round(score, 3)})
    return out


def _harmony_metrics(project):
    key = project.get("key") or {"pc": 0, "mode": "major"}
    syms = []
    last_sym = None
    for s in project.get("sections") or []:
        plan = s.get("chordPlan") or []
        if not plan:
            for c in (s.get("chords") or []):
                syms.append(c)
                last_sym = c
            continue
        for c in plan:
            sym = c.get("chord")
            if sym:
                syms.append(sym)
                last_sym = sym
    distinct = len({str(x).strip().lower() for x in syms})
    variety = clamp(distinct / 5.0, 0.0, 1.0)
    cadence = 0.5
    if last_sym:
        try:
            ch = parse_chord(str(last_sym), key)
            root = int(ch.get("root_pc", -1))
            if root == int(key.get("pc", 0)):
                cadence = 1.0
            elif root == (int(key.get("pc", 0)) + 7) % 12:
                cadence = 0.75
            elif key.get("mode") == "major" and root == (int(key.get("pc", 0)) + 9) % 12:
                cadence = 0.65
            else:
                cadence = 0.35
        except Exception:
            cadence = 0.5
    score = 0.5 * variety + 0.5 * cadence
    return {"distinctChords": distinct, "totalChords": len(syms),
            "cadenceScore": round(cadence, 2), "harmonyScore": round(score, 3)}


def _groove_metrics(project, base, spans):
    drums = _read_notes(base / "midi" / "drums.mid")
    if not drums:
        return {"drumNotes": 0, "grooveScore": 0.5}
    pitches = {int(n[0]) for n in drums}
    unique_score = clamp(len(pitches) / 5.0, 0.0, 1.0)
    # 副歌比主歌更密（每小节鼓点数），但不要密到两倍
    per_id = _notes_per_bar(drums, spans, key="id")
    role_map = {}
    for sp in spans:
        if sp["id"] in per_id:
            role_map.setdefault(sp["role"], []).append(per_id[sp["id"]])
    v = _mean(role_map.get("verse") or [])
    c = _mean(role_map.get("chorus") or [])
    if v and c:
        ratio = c / v
        dyn = clamp(1.0 - abs(ratio - 1.25) / 0.9, 0.0, 1.0)
    else:
        ratio = None
        dyn = 0.6
    # 段尾加花：每段最后一个 beats_per_bar 范围内击打数 >= 3
    bpb = beats_per_bar(project)
    spb = 60.0 / float(project["tempo"])
    fills = 0
    for sp in spans:
        tail0 = sp["t1"] - bpb * spb * 0.5
        if sum(1 for n in drums if tail0 <= n[1] < sp["t1"]) >= 3:
            fills += 1
    fill_score = clamp(fills / max(1, len(spans)) / 0.5, 0.0, 1.0)
    score = 0.4 * unique_score + 0.35 * dyn + 0.25 * fill_score
    return {"drumNotes": len(drums), "drumVoices": len(pitches),
            "chorusDrumRatio": round(ratio, 2) if ratio else None,
            "fills": fills, "grooveScore": round(score, 3)}


def _layer_metrics(project):
    audit = project.get("arrangementAudit") or {}
    issues = list(audit.get("issues") or [])
    per = audit.get("perSection") or []
    bad = 0
    for s in per:
        bad += len(s.get("missing") or []) + len(s.get("extra") or [])
    total = max(1, len(per) * 2)
    score = clamp(1.0 - bad / total, 0.0, 1.0)
    return {"issues": len(issues), "missingOrExtra": bad,
            "layerScore": round(score, 3), "auditIssues": issues}


def evaluate(project, base, focus="balanced"):
    """对当前工程（已经 compose 完成）打一个可解释的分。返回 dict。"""
    base = Path(base)
    spans = _section_spans(project)
    std = project.get("standard") or {}
    arr = std.get("arrangement") or {}
    lyr = std.get("lyrics") or {}
    arr_sum = arr.get("summary") or {}
    lyr_sum = lyr.get("summary") or {}
    fails = int(arr_sum.get("fail") or 0) + int(lyr_sum.get("fail") or 0)
    warns = int(arr_sum.get("warn") or 0) + int(lyr_sum.get("warn") or 0)

    mel = _melody_metrics(project, base, spans)
    har = _harmony_metrics(project)
    gro = _groove_metrics(project, base, spans)
    lay = _layer_metrics(project)

    subs = {"melody": mel["melodyScore"], "harmony": har["harmonyScore"],
            "groove": gro["grooveScore"], "layers": lay["layerScore"]}
    w = FOCUS_WEIGHTS.get(_norm_focus(focus), FOCUS_WEIGHTS["balanced"])
    wsum = sum(w[k] for k in subs) or 1.0
    soft = sum(subs[k] * w[k] for k in subs) / wsum
    score = 100.0 - 25.0 * fails - 6.0 * warns - 8.0 * lay["issues"] + 15.0 * soft
    score = round(max(0.0, min(115.0, score)), 2)
    return {"score": score, "fails": fails, "warns": warns,
            "auditIssues": lay["issues"], "subscores": subs, "soft": round(soft, 3),
            "metrics": {**{k: v for k, v in mel.items() if k != "melodyScore"},
                        **{k: v for k, v in har.items() if k != "harmonyScore"},
                        **{k: v for k, v in gro.items() if k != "grooveScore"},
                        **{k: v for k, v in lay.items() if k != "layerScore"}}}


def _norm_focus(focus):
    f = str(focus or "balanced").strip().lower()
    f = FOCUS_ALIASES.get(f, f)
    if f not in FOCUS_WEIGHTS:
        raise ValueError(f"不认识的 refine focus: {focus!r}；可用：{', '.join(FOCUS_WEIGHTS)}"
                         f"（或别名 {', '.join(sorted(FOCUS_ALIASES))}）")
    return f


def refine(project_path, passes=4, seed=None, focus="balanced", keep=None, progress=None):
    """多 pass 择优编曲。

    参数
      passes : 1–8，生成几个候选 take（pass 1 用原始 seed，其余按派生 seed）。
      seed   : 基础种子；省略用 project.seed。
      focus  : balanced | vocal | groove | layers（或别名，见 FOCUS_ALIASES）。
      keep   : 段级保留（同 compose keep；有 ABC 乐谱时会被 compose 拒绝）。
      progress : 可选回调 progress(record_dict)，每完成一个 pass 调一次（界面/日志用）。
    返回 {ok, project, refine:{passes, winner, passesCount, focus, elapsedSec, baseSeed},
          standard, score, next}；并写 report/refine-v1.json 与 project.refine。
    """
    p = Path(project_path)
    base = p.parent if p.is_file() else p
    try:
        n = int(passes)
    except (TypeError, ValueError):
        raise ValueError("passes 要是 1–8 的整数")
    if n < 1 or n > 8:
        raise ValueError(f"passes 要在 1–8 之间（收到 {passes!r}）")
    f = _norm_focus(focus)
    project0 = load_project(base)
    base_seed = int(seed if seed is not None else (project0.get("seed") or 1))
    t_start = time.time()
    records = []
    best = None
    for i in range(n):
        s = _pass_seed(base_seed, i)
        rec = {"pass": i + 1, "seed": s}
        try:
            compose_mod.compose(base, seed=s, keep=keep)
            project = load_project(base)
            ev = evaluate(project, base, focus=f)
            rec.update({"ok": True, "score": ev["score"], "fails": ev["fails"],
                        "warns": ev["warns"], "auditIssues": ev["auditIssues"],
                        "subscores": ev["subscores"], "metrics": ev["metrics"]})
        except Exception as exc:  # 单个 pass 失败不拖垮其它 pass
            rec.update({"ok": False, "score": -1.0,
                        "error": f"{type(exc).__name__}: {exc}"})
        records.append(rec)
        if callable(progress):
            try:
                progress(dict(rec))
            except Exception:
                pass
        if rec.get("ok") and (best is None or (
                rec["score"], -rec["fails"], -rec["warns"]) > (
                best["score"], -best["fails"], -best["warns"])):
            best = rec
    if best is None:
        errs = "；".join(f"pass {r['pass']}: {r.get('error')}" for r in records)
        raise RuntimeError(f"refine 所有 {n} 个 pass 都失败了：{errs}")
    # 胜者若不是最后一次 pass（或最后一次失败），用 winner seed 原样重放该 take
    if (not records[-1].get("ok")) or records[-1].get("seed") != best["seed"]:
        compose_mod.compose(base, seed=int(best["seed"]), keep=keep)
    project = load_project(base)
    project["seed"] = int(best["seed"])
    info = {"passes": records,
            "winner": {"pass": best["pass"], "seed": best["seed"],
                       "score": best["score"], "fails": best["fails"],
                       "warns": best["warns"]},
            "passesCount": n, "focus": f, "baseSeed": base_seed,
            "keep": list(keep) if isinstance(keep, (list, tuple)) else (keep or None),
            "elapsedSec": round(time.time() - t_start, 2),
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S")}
    project["refine"] = info
    save_project(base, project)
    jdump(base / "report" / "refine-v1.json", info)
    return {"ok": True, "project": str(base), "refine": info,
            "standard": project.get("standard"), "score": best["score"],
            "note": (f"从 {n} 个候选里选中 pass {best['pass']}（seed {best['seed']}，"
                     f"{best['score']} 分）：硬扣分 {best['fails']} fail / {best['warns']} warn"),
            "next": ["music_render", "music_mix", "music_master", "music_qc"]}
