"""虚拟歌手编辑器渲染引擎（W2）。

把 ``vocal/score.json`` 里的音符、音素、参数与曲线真正合成成音频：

    WORLD 分析源干声 → 帧级时间重映射（音素分段）→ 共振峰/音色/气声/张力
    → WORLD 合成 → 力度包络 / 虚声噪声 / 气口 → 写盘 + 真算指标的 report。

复用 ``tune`` 的 WORLD 分析、`_apply_pitch`、`_breathiness`、`_breath_segment`、
`_phrases`、`_hz` 与 ``dsp`` 的读写/重采样/响度，以及 ``vocalscore`` 的谱面、
参数与曲线解析（不存在时走 ``_fallback_score`` 独立渲染）。
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

import numpy as np
import soundfile as sf

_PKG = __package__ or ""
if _PKG:
    from . import dsp, tune
    from .config import SAMPLE_RATE
    from .util import jdump, jload
    try:  # W1 并行开发，可能还没落地
        from . import vocalscore
    except Exception:  # pragma: no cover - 只在 W1 缺失时走到
        vocalscore = None
else:  # 直接当脚本 import 时
    import dsp  # type: ignore
    import tune  # type: ignore
    from config import SAMPLE_RATE  # type: ignore
    from util import jdump, jload  # type: ignore
    try:
        import vocalscore  # type: ignore
    except Exception:  # pragma: no cover
        vocalscore = None


__all__ = ["render", "plan", "FRAME_MS", "SR", "DEFAULTS", "PARAM_KEYS"]

SR = 48000               # 内部处理采样率（CONTRACT：全程 48 kHz 单声道）
FRAME_MS = float(getattr(tune, "FRAME_MS", 10.0))
FRAME_S = FRAME_MS / 1000.0
SUBTYPES = {16: "PCM_16", 24: "PCM_24", 32: "PCM_32"}
FLAC_SUBTYPES = {16: "PCM_16", 24: "PCM_24", 32: "PCM_24"}
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

# CONTRACT §1.2 默认值
DEFAULTS = {
    "breathiness": 0.55,
    "tension": 0.50,
    "dynamics": 0.55,
    "voicing": 0.75,
    "gender": 0.50,
    "formant": 0.50,
    "vibratoDepth": 0.50,
    "vibratoRate": 0.50,
    "vibratoDelay": 0.40,
    "scoop": 0.42,
    "portamento": 0.50,
    "legato": 0.50,
    "consonant": 0.50,
    "vowelOpen": 0.50,
    "vowelFront": 0.50,
    "attack": 0.50,
    "release": 0.50,
    "humanize": 0.50,
}
PARAM_KEYS = tuple(DEFAULTS)

# 与 tune.STYLES 对齐的四套风格 → 参数（vocalscore 缺席时的本地兜底）
_STYLE_FALLBACK = {
    "natural": {"vibratoDepth": .52, "vibratoRate": .47, "scoop": .42,
                "humanize": .50, "legato": .50, "dynamics": .55,
                "breathiness": .55, "tension": .40, "voicing": .55,
                "formant": .50},
    "ballad": {"vibratoDepth": .88, "vibratoRate": .38, "scoop": .70,
               "humanize": .45, "legato": .82, "dynamics": .85,
               "breathiness": .75, "tension": .24, "voicing": .70,
               "formant": .48},
    "power": {"vibratoDepth": .36, "vibratoRate": .53, "scoop": .28,
              "humanize": .35, "legato": .45, "dynamics": .72,
              "breathiness": .36, "tension": .80, "voicing": .45,
              "formant": .52},
    "cute": {"vibratoDepth": .48, "vibratoRate": .59, "scoop": .62,
             "humanize": .55, "legato": .55, "dynamics": .48,
             "breathiness": .63, "tension": .32, "voicing": .35,
             "formant": .54},
}


# ---------------------------------------------------------------- 小工具

def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _clamp01(v):
    return _clamp(float(v), 0.0, 1.0)


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _midi_name(m):
    m = int(round(float(m)))
    return f"{NOTE_NAMES[m % 12]}{m // 12 - 1}"


def _project_dir(project_path):
    p = Path(str(project_path)).expanduser()
    try:
        p = p.resolve()
    except OSError:
        p = p.absolute()
    if not p.is_dir():
        raise RuntimeError(f"工程不存在: {p}")
    return p


def _read_project(base):
    pj = base / "project.json"
    if not pj.is_file():
        raise RuntimeError(f"工程缺少 project.json: {pj}")
    data = jload(pj, None)
    if not isinstance(data, dict):
        raise RuntimeError(f"project.json 读不出来: {pj}")
    return data


def _vocal_path(base, score, project):
    """优先 score.source.vocal，其次 tune 的挑选规则。返回绝对路径。"""
    cand = (score.get("source") or {}).get("vocal")
    if cand:
        p = Path(cand)
        p = p if p.is_absolute() else (base / p)
        if p.is_file():
            return p
    try:
        p = Path(tune._vocal_file(base))
        if p.is_file():
            return p
    except Exception:
        pass
    d = base / "audio" / "vocal"
    if d.is_dir():
        cands = [q for q in d.glob("*.wav")
                 if not any(k in q.name.lower()
                            for k in ("raw", "harmony", "tuned", "ab", "guide", "backup"))]
        if cands:
            return max(cands, key=lambda q: q.stat().st_mtime)
    raise RuntimeError(f"找不到源干声: {base / 'audio' / 'vocal'}（score 指向 {cand}）")


# ---------------------------------------------------------------- 谱面

def _fallback_score(base):
    """vocalscore 缺席时的最小谱面：alignment / midi + 默认参数。"""
    try:
        notes, src = tune.load_notes(base)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"找不到谱面: {base}（analysis/vocal-align.json 或 midi/vocal.mid）") from exc
    out = []
    for i, n in enumerate(notes):
        dur = float(n.get("dur") or 0.0)
        if dur <= 0.02:
            continue
        lyric = str(n.get("char") or n.get("lyric") or "")
        out.append({
            "id": f"n{i + 1:04d}",
            "start": float(n.get("start") or 0.0),
            "dur": dur,
            "midi": float(n.get("midi") or 60.0),
            "lyric": lyric,
            "phonemes": [{"sym": "a", "type": "final", "dur": 1.0,
                          "lock": False, "gain": 1.0}],
            "params": {},
            "seed": 0,
            "section": n.get("section"),
            "line": n.get("line"),
        })
    if not out:
        raise RuntimeError(f"谱面为空: {base}（先跑一次人声对齐）")
    return {
        "version": 1,
        "revision": 0,
        "source": {"alignment": src if isinstance(src, str) else None},
        "tempo": 120.0,
        "meter": "4/4",
        "key": None,
        "voice": "feiyu",
        "language": "zh",
        "style": {"id": "natural", "amount": 0.7, "blend": []},
        "params": dict(DEFAULTS),
        "paramsPerNote": True,
        "notes": out,
        "curves": {},
        "presets": {},
    }


def _ensure_notes(score):
    """补齐字段、丢掉过短音符、保证音素比例归一。"""
    default_ph = [{"sym": "a", "type": "final", "dur": 1.0, "lock": False, "gain": 1.0}]
    notes = []
    for i, n in enumerate(score.get("notes") or []):
        if not isinstance(n, dict):
            continue
        dur = float(n.get("dur") or 0.0)
        if dur <= 0.02:
            continue
        n["id"] = str(n.get("id") or f"n{i + 1:04d}")
        n["start"] = float(n.get("start") or 0.0)
        n["dur"] = dur
        n["midi"] = float(n.get("midi") or 60.0)
        n["lyric"] = str(n.get("lyric") or n.get("char") or "")
        ph = n.get("phonemes")
        if not ph:
            ph = [dict(p) for p in default_ph]
            n["phonemes"] = ph
        clean = []
        for p in ph:
            try:
                d = float(p.get("dur") or 0.0)
            except (TypeError, ValueError):
                d = 0.0
            if d <= 0:
                d = 1.0 / max(len(ph), 1)
            clean.append({"sym": str(p.get("sym") or "a"),
                          "type": str(p.get("type") or "final"),
                          "dur": d,
                          "lock": bool(p.get("lock")),
                          "gain": float(p.get("gain", 1.0) or 1.0)})
        tot = sum(p["dur"] for p in clean) or 1.0
        for p in clean:
            p["dur"] = p["dur"] / tot
        n["phonemes"] = clean
        notes.append(n)
    notes.sort(key=lambda x: (x["start"], x["midi"]))
    score["notes"] = notes
    score.setdefault("curves", {})
    score.setdefault("params", {})
    score.setdefault("style", {"id": "natural", "amount": 0.7, "blend": []})
    return score


def _load_score(base):
    """读谱面：vocal/score.json → vocalscore.build → 本地兜底。

    返回 ``(score, source)``；source ∈ {"file", "vocalscore.build", "fallback"}。
    """
    sp = base / "vocal" / "score.json"
    if sp.is_file():
        data = None
        if vocalscore is not None:
            try:
                data = vocalscore.load(str(base))
            except Exception:
                data = None
        if not isinstance(data, dict):
            try:
                data = jload(sp, None)
            except Exception:
                data = None
        if isinstance(data, dict):
            got = _ensure_notes(data)
            if not got.get("notes"):
                raise RuntimeError(
                    f"谱面为空: {sp}（notes 里没有可用音符；渲染至少需要 1 个 dur>0.02 s 的音）")
            return got, "file"
    if vocalscore is not None:
        try:
            data = vocalscore.build(str(base))
            if isinstance(data, dict) and (data.get("notes") or []):
                return _ensure_notes(data), "vocalscore.build"
        except Exception:
            pass
    return _ensure_notes(_fallback_score(base)), "fallback"


def _resolve_params(score, note=None):
    if vocalscore is not None:
        try:
            got = vocalscore.resolve_params(score, note)
            if isinstance(got, dict) and got:
                out = dict(DEFAULTS)
                for k in PARAM_KEYS:
                    if got.get(k) is not None:
                        out[k] = _clamp01(got[k])
                return out
        except Exception:
            pass
    out = dict(DEFAULTS)
    for k, v in (score.get("params") or {}).items():
        if k in out and v is not None:
            out[k] = _clamp01(v)
    style = score.get("style") or {}
    vals = (score.get("presets") or {}).get(style.get("id")) or \
        _STYLE_FALLBACK.get(style.get("id"))
    if vals:
        amt = _clamp01(style.get("amount", 1.0))
        for k, v in vals.items():
            if k in out and v is not None:
                out[k] = _clamp01(out[k] * (1 - amt) + float(v) * amt)
    for k, v in ((note or {}).get("params") or {}).items():
        if k in out and v is not None:
            out[k] = _clamp01(v)
    return out


class _Curves:
    """CONTRACT §1.3：升序线性插值、step / smooth、空档保持最近点。

    与 ``vocalscore.curve_value`` 同一套语义，这里做成向量化版本（逐帧调用不能
    每帧排序一次）。``eval`` 返回 ndarray；``scalar`` 返回 float 或 None。
    """

    def __init__(self, score):
        self.lanes = {}
        for lane, pts in (score.get("curves") or {}).items():
            clean = []
            for p in pts or []:
                try:
                    clean.append((float(p["t"]), float(p["v"]),
                                  str(p.get("shape") or "")))
                except (KeyError, TypeError, ValueError):
                    continue
            clean.sort(key=lambda x: x[0])
            if clean:
                self.lanes[lane] = clean

    def has(self, lane):
        return lane in self.lanes

    def eval(self, lane, t):
        pts = self.lanes.get(lane)
        if not pts:
            return None
        if len(pts) == 1:
            tt = np.atleast_1d(np.asarray(t, dtype=np.float64))
            return np.full(tt.shape, pts[0][1])
        tt = np.atleast_1d(np.asarray(t, dtype=np.float64))
        ts = np.array([p[0] for p in pts], dtype=np.float64)
        vs = np.array([p[1] for p in pts], dtype=np.float64)
        shapes = np.array([(pts[i + 1][2] or pts[i][2] or "linear")
                           for i in range(len(pts) - 1)], dtype=object)
        idx = np.clip(np.searchsorted(ts, tt, side="right") - 1, 0, len(ts) - 2)
        span = np.maximum(ts[idx + 1] - ts[idx], 1e-12)
        u = (tt - ts[idx]) / span
        v0, v1 = vs[idx], vs[idx + 1]
        out = v0 + (v1 - v0) * u
        shape_arr = shapes[idx]
        step = shape_arr == "step"
        if np.any(step):
            out[step] = v0[step]
        smooth = shape_arr == "smooth"
        if np.any(smooth):
            us = 0.5 - 0.5 * np.cos(np.pi * u)
            out[smooth] = (v0 + (v1 - v0) * us)[smooth]
        out[tt <= ts[0]] = vs[0]
        out[tt >= ts[-1]] = vs[-1]
        return out

    def scalar(self, lane, t):
        v = self.eval(lane, t)
        return None if v is None else float(np.ravel(v)[0])


def _phrases(notes):
    if not notes:
        return []
    return tune._phrases(sorted(notes, key=lambda n: n["start"]), gap=0.34)


# ---------------------------------------------------------------- 帧工具

def _frame_db(x, sr=SR):
    hop = int(round(sr * FRAME_S))
    n = len(x) // hop
    if n < 1:
        return np.array([-120.0])
    y = np.asarray(x[: n * hop]).reshape(n, hop)
    rms = np.sqrt(np.mean(y * y, axis=1))
    return 20.0 * np.log10(np.maximum(rms, 1e-6))


def _detect_onset(db, guess, back=2, fwd=32, thr_db=10.0, run=3, span=None):
    """帧能量起音：峰值 −10 dB 以上连续 3 帧的第一帧。

    ``span``（帧数）把搜索窗限制在本音之内，避免短弱音抢到下一个音的起音。
    """
    w0 = max(0, guess - back)
    if span is not None:
        fwd = max(6, min(fwd, int(round(float(span))) + 2))
    w1 = min(len(db), guess + fwd)
    if w1 - w0 < run + 1:
        return guess
    seg = db[w0:w1]
    peak = float(seg.max())
    if peak < -60.0:
        return guess
    above = (seg > peak - thr_db).astype(np.int32)
    conv = np.convolve(above, np.ones(run, dtype=np.int32), mode="valid")
    hit = np.where(conv >= run)[0]
    if not len(hit):
        return guess
    return w0 + int(hit[0])


def _band_w(freqs, lo, hi, soft=0.28):
    span = max(hi - lo, 1.0)
    edge = max(soft * span, 1.0)
    return np.clip(np.minimum((freqs - lo) / edge, (hi - freqs) / edge), 0.0, 1.0)


def _band_slice(freqs, lo, hi):
    b0 = int(np.searchsorted(freqs, lo, side="left"))
    b1 = int(np.searchsorted(freqs, hi, side="right"))
    b0 = max(0, min(b0, len(freqs) - 2))
    b1 = max(b0 + 2, min(b1, len(freqs)))
    return b0, b1


def _take1(arr, idx):
    idx = np.clip(np.asarray(idx, dtype=np.float64), 0, len(arr) - 1)
    i0 = np.floor(idx).astype(np.int64)
    i1 = np.minimum(i0 + 1, len(arr) - 1)
    fr = idx - i0
    return arr[i0] * (1.0 - fr) + arr[i1] * fr


def _take2(arr, idx):
    idx = np.clip(np.asarray(idx, dtype=np.float64), 0, arr.shape[0] - 1)
    i0 = np.floor(idx).astype(np.int64)
    i1 = np.minimum(i0 + 1, arr.shape[0] - 1)
    fr = (idx - i0)[:, None]
    return arr[i0] * (1.0 - fr) + arr[i1] * fr


# ---------------------------------------------------------------- 时间重映射

def _fmt_ratios(note, consonant, use_phonemes):
    """音符内音素比例；consonant 对声母段做 ±25% 时长微调。"""
    if not use_phonemes:
        return np.array([1.0])
    ph = note.get("phonemes") or []
    if not ph:
        return np.array([1.0])
    ratios = np.array([max(float(p.get("dur") or 0.0), 1e-4) for p in ph], dtype=np.float64)
    ratios /= ratios.sum()
    if abs(consonant - 0.5) > 1e-3:
        scale = 1.0 + (consonant - 0.5) * 0.5   # 0→0.75×, 1→1.25×
        for i, p in enumerate(ph):
            if str(p.get("type")) == "initial":
                ratios[i] *= scale
        ratios /= ratios.sum()
    return ratios


def _remap(f0, sp, ap, db, notes, r_start, params, use_phonemes):
    """按音素比例把每个音的源帧重采样到目标时长。

    源帧由帧能量测出的实际起音决定；总时长变化 <2% 的音符跳过（避免音质劣化）。
    返回 (f0, sp, ap, info)，info = {"remapped", "shiftMs", "skipped"}。
    """
    nf = sp.shape[0]
    f0o, spo, apo = f0.copy(), sp.copy(), ap.copy()
    info = {"remapped": 0, "shiftMs": [], "skipped": 0}
    claimed = np.zeros(nf, dtype=bool)

    guesses = [int(round((n["start"] - r_start) / FRAME_S)) for n in notes]
    onsets = [_detect_onset(db, g) for g in guesses]

    for i, note in enumerate(notes):
        i0t = guesses[i]
        n_tgt = max(3, int(round(note["dur"] / FRAME_S)))
        if i0t < 0 or i0t >= nf:
            continue
        i0 = onsets[i]
        nxt = guesses[i + 1] if i + 1 < len(notes) else None
        if nxt is not None and (notes[i + 1]["start"] - (note["start"] + note["dur"])) < 1.0:
            i1 = onsets[i + 1]
        else:
            i1 = i0 + n_tgt
        i1 = min(i1, i0 + int(n_tgt * 1.8) + 2, nf)
        src_n = i1 - i0
        end = min(i0t + n_tgt, nf)
        tgt_n = end - i0t
        if src_n < 4 or tgt_n < 4:
            info["skipped"] += 1
            continue
        # 迟滞：2% 是契约阈值，但 2 帧以内的抖动属于起音检测噪声，不重采样
        if abs(tgt_n - src_n) <= 2 or abs(tgt_n - src_n) / float(tgt_n) < 0.02:
            info["skipped"] += 1
            continue
        if claimed[max(0, i0t - 1):min(nf, end + 1)].any():
            info["skipped"] += 1
            continue
        claimed[max(0, i0t - 1):min(nf, end + 1)] = True

        ratios = _fmt_ratios(note, float(params[i]["consonant"]), use_phonemes)
        cum = np.concatenate([[0.0], np.cumsum(ratios)])
        for k in range(len(ratios)):
            ts0 = i0t + cum[k] * tgt_n
            ts1 = i0t + cum[k + 1] * tgt_n
            t0, t1 = int(round(ts0)), int(round(ts1))
            if t1 <= t0:
                continue
            s0 = i0 + cum[k] * src_n
            s1 = i0 + cum[k + 1] * src_n
            u = (np.arange(t0, t1) + 0.5 - ts0) / max(ts1 - ts0, 1e-9)
            sidx = s0 + u * (s1 - s0)
            f0o[t0:t1] = _take1(f0, sidx)
            spo[t0:t1] = _take2(sp, sidx)
            apo[t0:t1] = _take2(ap, sidx)
            if k < len(ratios) - 1:   # 内部音素边界挪了多少毫秒
                info["shiftMs"].append((ts1 - (i0 + cum[k + 1] * src_n)) * FRAME_MS)
        info["remapped"] += 1
    return f0o, spo, apo, info


# ---------------------------------------------------------------- 参数 → 频谱

def _note_frames(note, r_start, nf):
    i0 = int(round((note["start"] - r_start) / FRAME_S))
    n = max(1, int(round(note["dur"] / FRAME_S)))
    i0 = max(0, min(i0, nf - 1))
    return i0, min(i0 + n, nf), n


def _frame_params(score, note, curves, t_abs):
    base = _resolve_params(score, note)
    out = {}
    for k in PARAM_KEYS:
        v = curves.eval(k, t_abs) if curves.has(k) else None
        out[k] = np.full(t_abs.shape, base[k]) if v is None else np.clip(v, 0.0, 1.0)
    return out


def _target_pitch(note, prev, frames_t, params, curves, rng, intensity):
    """逐帧目标频率（Hz）。复用 tune 的滑音/颤音数学，但由逐音参数驱动。"""
    dt = np.maximum(frames_t - note["start"], 0.0)
    dur = max(note["dur"], 0.05)
    hz = tune._hz(note["midi"])
    cents = np.zeros_like(dt)

    # 起音滑入（scoop）：从偏低处快速贴上来
    scoop_amt = 52.0 * float(np.mean(params["scoop"])) * intensity
    cents -= scoop_amt * np.exp(-dt / 0.045)

    # 连音滑行：从上一个音滑过来
    if prev is not None:
        step = note["midi"] - prev["midi"]
        slide = _clamp(0.020 + 0.012 * abs(step), 0.02, 0.09) * \
            (0.6 + 0.8 * float(np.mean(params["legato"])))
        cents -= step * 100.0 * np.clip(1.0 - dt / max(slide, 1e-3), 0.0, 1.0) ** 2

    # 颤音：速率可变 → 相位积分，避免 mid-note 改速率时相位跳变
    depth = (14.0 + 42.0 * params["vibratoDepth"]) * intensity
    rate = 3.5 + 4.5 * params["vibratoRate"]
    delay = 0.45 * params["vibratoDelay"]
    phase = 2.0 * math.pi * np.cumsum(rate) * FRAME_S
    ramp = np.clip((dt - delay) / 0.14, 0.0, 1.0)
    cents += depth * ramp * np.sin(phase - 2.0 * math.pi * rate * delay)
    wob = rng.uniform(0.0, 2.0 * math.pi)
    cents += 0.12 * depth * ramp * np.sin(2.0 * math.pi * 0.55 * frames_t + wob)

    # 人性化：慢漂移 + 逐帧微抖动（全部走 default_rng，可复现）
    hum = float(np.mean(params["humanize"]))
    cents += 6.0 * hum * np.sin(2.0 * math.pi * 0.07 * frames_t +
                                rng.uniform(0.0, 2.0 * math.pi))
    if hum > 1e-3:
        cents += rng.normal(0.0, 0.55 * hum, size=dt.shape)

    # pitch 曲线（音分，相对本音）
    if curves.has("pitch"):
        pc = curves.eval("pitch", frames_t)
        if pc is not None:
            cents += np.clip(pc, -400.0, 400.0)

    # 句尾自然下落（短音按比例减弱，避免吃掉整个音的音准）
    fall = (45.0 + 30.0 * float(np.mean(params["scoop"]))) * intensity
    fall *= min(1.0, dur / 0.30)
    tail_len = max(min(0.10, 0.35 * dur), 0.02)
    tail = np.clip((dt - (dur - tail_len)) / tail_len, 0.0, 1.0)
    cents -= fall * tail * tail
    return hz * np.power(2.0, cents / 1200.0)


def _warp_var(sp, factor, nb):
    """逐帧全带频带重采样（factor 每帧一个）。"""
    nf = sp.shape[0]
    out = np.empty_like(sp)
    bins = np.arange(nb, dtype=np.float64)
    for s in range(0, nf, 512):
        e = min(s + 512, nf)
        f = factor[s:e][:, None]
        src = np.clip(bins[None, :] / f, 0.0, nb - 1)
        i0 = np.floor(src).astype(np.int64)
        i1 = np.minimum(i0 + 1, nb - 1)
        fr = src - i0
        rows = np.arange(e - s)[:, None]
        sub = sp[s:e]
        out[s:e] = sub[rows, i0] * (1.0 - fr) + sub[rows, i1] * fr
    return out


def _band_warp(sp, b0, b1, factor, gain):
    """频段内局部伸缩 + 增益（逐帧连续，不开关）。"""
    nf = sp.shape[0]
    out = sp.copy()
    idx = np.arange(b0, b1, dtype=np.float64)
    center = (b0 + b1 - 1) / 2.0
    for s in range(0, nf, 512):
        e = min(s + 512, nf)
        f = factor[s:e][:, None]
        g = gain[s:e][:, None]
        src = np.clip(center + (idx[None, :] - center) / f, b0, b1 - 1)
        i0 = np.floor(src).astype(np.int64)
        i1 = np.minimum(i0 + 1, b1 - 1)
        fr = src - i0
        rows = np.arange(e - s)[:, None]
        sub = sp[s:e]
        out[s:e, b0:b1] = (sub[rows, i0] * (1.0 - fr) + sub[rows, i1] * fr) * g
    return out


def _shape_spectrum(sp, ap, freqs, frame_p, consonant_gain):
    """共振峰 / 元音开口度 / 前位度 / 张力 / 虚声 / 气声 / 声母清晰度。"""
    nb = sp.shape[1]
    gender, formant = frame_p["gender"], frame_p["formant"]
    voicing, tension = frame_p["voicing"], frame_p["tension"]
    breath = frame_p["breathiness"]
    open_v, front_v = frame_p["vowelOpen"], frame_p["vowelFront"]

    # 1) 整体共振峰偏移：gender + formant，0.5 为 0，满量程 ±4 半音
    semis = np.clip((gender + formant - 1.0) * 4.0, -4.0, 4.0)
    sp = _warp_var(sp, np.power(2.0, semis / 12.0), nb)

    # 2) 元音开口度：300–1100 Hz 段内局部伸缩 + 增益（F1 上下移/带宽变化）
    b0, b1 = _band_slice(freqs, 300.0, 1100.0)
    sp = _band_warp(sp, b0, b1, 1.0 + (open_v - 0.5) * 0.24,
                    np.power(10.0, ((open_v - 0.5) * 5.0) / 20.0))

    # 3) 元音前位度：1100–3000 Hz 段（F2 方向）
    b0, b1 = _band_slice(freqs, 1100.0, 3000.0)
    sp = _band_warp(sp, b0, b1, 1.0 + (front_v - 0.5) * 0.20,
                    np.power(10.0, ((front_v - 0.5) * 4.0) / 20.0))

    # 4) 张力：2–5 kHz 提升 + 高频倾斜
    g_t = 1.0 + ((tension - 0.5) * 2.0 * 0.30)[:, None] * \
        _band_w(freqs, 2000.0, 5000.0)[None, :]
    g_t = g_t + np.power(freqs / (SR / 2.0), 1.5)[None, :] * \
        ((tension - 0.5) * 0.35)[:, None]
    sp = sp * np.clip(g_t, 0.1, 4.0)

    # 5) 虚声：谐波变暗（高频衰减）
    g_d = 1.0 - ((1.0 - voicing) * 0.45)[:, None] * \
        _band_w(freqs, 2000.0, 12000.0)[None, :]
    sp = sp * np.clip(g_d, 0.05, 1.0)

    # 6) 声母清晰度：2–8 kHz 增益（只在声母帧）
    if consonant_gain is not None:
        w_c = _band_w(freqs, 2000.0, 8000.0)
        sp = sp * (1.0 + (consonant_gain[:, None] - 1.0) * w_c[None, :])

    # 7) 非周期性：气声（复用 tune 的频段策略）+ 虚声噪声化
    mean_breath = float(np.mean(breath)) if breath.size else 0.55
    try:
        ap = tune._breathiness(ap, SR, {"breath": mean_breath}, 1.0)
    except Exception:
        pass
    ap = ap + (breath * 0.30)[:, None] * _band_w(freqs, 3200.0, 8400.0)[None, :]
    ap = ap + (breath * 0.10)[:, None] * _band_w(freqs, 1200.0, 3200.0, soft=0.40)[None, :]
    ap = ap + np.clip((0.75 - voicing) * 0.45, 0.0, 0.5)[:, None] * \
        _band_w(freqs, 1000.0, 6000.0, soft=0.35)[None, :]
    return sp, np.clip(ap, 0.0, 1.0)


# ---------------------------------------------------------------- 力度 / 气口

def _gain_db(params, n, intensity):
    """每音 dB 包络：attack 起音、release 收尾、dynamics 句内拱形。

    tension 高时起音更陡（30 ms 内的爬升更硬），与"紧"的听感一致。
    """
    dt = np.arange(n) * FRAME_S
    dur = max(n * FRAME_S, 0.05)
    atk_t = np.maximum((0.004 + 0.060 * (1.0 - params["attack"])) *
                       (1.0 - (params["tension"] - 0.5) * 0.6), 0.003)
    rel_t = 0.050 + 0.350 * (1.0 - params["release"])
    fin = np.clip(dt / np.maximum(atk_t, 1e-3), 0.0, 1.0)
    fout = np.clip((dur - dt) / np.maximum(rel_t, 1e-3), 0.0, 1.0)
    hump = np.sin(np.pi * np.clip(dt / dur, 0.0, 1.0)) ** 0.8
    dyn = (params["dynamics"] - 0.5) * 3.0 * hump * intensity
    return -22.0 * (1.0 - fin) ** 1.6 - 26.0 * (1.0 - fout) ** 1.6 + dyn


def _gate_notes(y, sr, notes, r_start, fade_ms=18.0):
    """音符门：只让谱面覆盖的区间发声，避免未编辑区域漏出原唱。

    边缘用 18 ms 滑动平均做等长淡入淡出，音符之间零间隙时门保持 1。
    """
    g = np.zeros(len(y), dtype=np.float64)
    for n in notes:
        a = int(round((n["start"] - r_start) * sr))
        b = int(round((n["start"] + n["dur"] - r_start) * sr))
        a = max(0, a)
        b = min(len(y), b)
        if b > a:
            g[a:b] = 1.0
    w = max(1, int(round(fade_ms * sr / 1000.0)))
    if len(g) > 2 * w:
        from scipy.ndimage import uniform_filter1d
        g = uniform_filter1d(g, size=2 * w + 1, mode="nearest")
    return g


def _insert_breaths(y, sr, phrases, rng, r_start, level=1.0):
    """句间插气口；与下一音起音保持 30 ms 安全距。返回插入起点（秒）。

    原地叠加到 ``y``（调用方随后还要做长度/电平处理，不能丢改动）。
    """
    made = []
    if not phrases or len(phrases) < 2:
        return made
    for k in range(len(phrases) - 1):
        last = phrases[k][-1]
        nxt = phrases[k + 1][0]
        gap = nxt["start"] - (last["start"] + last["dur"])
        if gap < 0.22:
            continue
        dur = _clamp(min(gap * 0.55, gap * 0.85), 0.10, 0.45)
        t0 = last["start"] + last["dur"] + min(0.05, gap * 0.25)
        if t0 + dur > nxt["start"] - 0.03:
            dur = nxt["start"] - 0.03 - t0
            if dur < 0.06:
                continue
        i0 = int(round((t0 - r_start) * sr))
        nn = int(round(dur * sr))
        if i0 < 0 or i0 + nn > len(y):
            continue
        try:
            y[i0:i0 + nn] += tune._breath_segment(sr, nn, 0.12 * level, rng)
        except Exception:
            break
        made.append(round(t0, 3))
    return made


# ---------------------------------------------------------------- 选取

def _select_notes(notes, section, preview):
    if section:
        picked = [n for n in notes if str(n.get("section") or "") == str(section)]
        if not picked:
            avail = sorted({str(n.get("section")) for n in notes if n.get("section")})
            raise RuntimeError(f"段落 {section} 里没有音符（{base_hint}可用段落: {avail}）")
        notes = picked
    notes = sorted(notes, key=lambda n: n["start"])
    if preview:
        phr = _phrases(notes)
        if phr:
            notes = phr[0]
        if not notes:
            raise RuntimeError("谱面为空，无法 preview")
        start = notes[0]["start"]
        keep = []
        for n in notes:
            if len(keep) >= 6 or n["start"] - start > 12.0:
                break
            keep.append(n)
        notes = keep or notes[:1]
    return notes


base_hint = ""  # 由 _prepare 填，用于错误信息


def _prepare(project_path, section, preview):
    global base_hint
    base = _project_dir(project_path)
    base_hint = f"{base}；"
    project = _read_project(base)
    score, src = _load_score(base)
    notes = _select_notes(score.get("notes") or [], section, preview)
    if not notes:
        raise RuntimeError(f"谱面为空: {base}（先跑 vocalscore.build 或人声对齐）")
    wav = _vocal_path(base, score, project)
    return base, project, score, src, notes, wav


def plan(project_path, section=None):
    """给前端/工具看的渲染计划：段落、乐句、气口位置、输出名。"""
    t0 = time.time()
    base, _project, score, src, notes, wav = _prepare(project_path, section, False)
    phrases = _phrases(notes)
    r_start = max(0.0, notes[0]["start"] - 0.05)
    r_end = notes[-1]["start"] + notes[-1]["dur"] + 0.30
    breaths = []
    for i in range(len(phrases) - 1):
        last = phrases[i][-1]
        nxt = phrases[i + 1][0]
        gap = nxt["start"] - (last["start"] + last["dur"])
        if gap >= 0.22:
            breaths.append({"after": round(last["start"] + last["dur"], 3),
                            "gap": round(gap, 3)})
    resolved = [_resolve_params(score, n) for n in notes]
    avg = {k: round(float(np.mean([p[k] for p in resolved])), 3) for k in PARAM_KEYS}
    return {
        "ok": True,
        "project": str(base),
        "scoreSource": src,
        "vocal": str(wav),
        "section": section,
        "style": score.get("style"),
        "notes": len(notes),
        "noteList": [{"id": n.get("id"), "start": round(n["start"], 3),
                      "dur": round(n["dur"], 3), "midi": round(n["midi"], 2),
                      "lyric": n.get("lyric")} for n in notes],
        "phrases": len(phrases),
        "start": round(r_start, 3),
        "end": round(r_end, 3),
        "duration": round(r_end - r_start, 3),
        "breaths": breaths,
        "params": avg,
        "curves": sorted((score.get("curves") or {}).keys()),
        "elapsedSec": round(time.time() - t0, 2),
    }


# ---------------------------------------------------------------- 渲染

def render(project_path, section=None, mode="dry", sample_rate=48000, bit_depth=24,
           fmt="wav", tag=None, seed=None, use_phonemes=True, with_breaths=True,
           preview=False):
    """把编辑后的谱面真正渲染成音频。

    mode: dry | mix | both；fmt: wav | flac；tag 缺省 lead。
    返回 {"ok", "dry", "mix", "files", "report"/"reportPath", "elapsedSec", ...}。
    """
    t_start = time.time()
    if mode not in ("dry", "mix", "both"):
        raise RuntimeError(f"mode 只能是 dry/mix/both，收到 {mode!r}")
    if fmt not in ("wav", "flac"):
        raise RuntimeError(f"fmt 只能是 wav/flac，收到 {fmt!r}")
    if int(bit_depth) not in SUBTYPES:
        raise RuntimeError(f"bit_depth 只支持 16/24/32，收到 {bit_depth!r}")
    tag = str(tag or section or "lead")

    base, project, score, src, notes, wav_path = _prepare(project_path, section, preview)
    out_sr = int(sample_rate or SAMPLE_RATE or 48000)
    if out_sr <= 0:
        raise RuntimeError(f"sample_rate 非法: {sample_rate!r}")
    bit_depth = int(bit_depth)

    rs = seed if seed is not None else (score.get("seed") or project.get("seed") or 0)
    rs = int(rs)
    rng = np.random.default_rng(rs)
    curves = _Curves(score)
    style_id = str((score.get("style") or {}).get("id") or "natural")
    style_amt = _clamp01((score.get("style") or {}).get("amount", 0.7))
    tune_style = dict(tune.STYLES.get(style_id, tune.STYLES["natural"]))

    # ---- 1. 源干声（统一 48k 单声道）
    data, file_sr = dsp.load(str(wav_path), None)
    if data.size == 0:
        raise RuntimeError(f"源干声是空文件: {wav_path}")
    mono = np.asarray(data, dtype=np.float64).mean(axis=1)
    if abs(int(file_sr) - SR) > 1:
        mono = dsp.resample(mono, int(file_sr), SR).astype(np.float64)

    # ---- 2. 渲染区间
    first, last = notes[0], notes[-1]
    r_start = max(0.0, first["start"] - 0.05)
    tail = 0.30 if with_breaths else 0.15
    r_end = last["start"] + last["dur"] + tail
    if preview:
        r_end = min(r_end, first["start"] + 12.0 + 0.30)
    r_end = min(r_end, len(mono) / float(SR))
    if r_end - r_start < 0.05:
        raise RuntimeError(f"渲染区间为空: {r_start:.3f}-{r_end:.3f}s（{base}）")
    i0 = int(round(r_start * SR))
    i1 = int(round(r_end * SR))
    seg = np.asarray(mono[i0:i1], dtype=np.float64)

    # ---- 3. WORLD 分析
    f0, _t, sp, ap = tune._analyze(seg, SR)
    nf = f0.shape[0]
    nb = sp.shape[1]
    freqs = np.linspace(0.0, SR / 2.0, nb)

    # ---- 4. 逐音参数（曲线按帧覆盖）
    for n in notes:
        lo, hi, _nn = _note_frames(n, r_start, nf)
        times = r_start + np.arange(lo, hi) * FRAME_S
        n["_frames"] = (lo, hi)
        n["_p"] = _frame_params(score, n, curves, times)
    params = [{k: float(np.mean(n["_p"][k])) for k in PARAM_KEYS} for n in notes]

    # ---- 5. 时间重映射（音素分段）
    db_src = _frame_db(seg)
    f0, sp, ap, remap_info = _remap(f0, sp, ap, db_src, notes, r_start, params,
                                    bool(use_phonemes))

    # ---- 6. 目标音高 → 应用
    note_hz = np.zeros(nf)
    target_hz = np.zeros(nf)
    prev = None
    for i, n in enumerate(notes):
        lo, hi = n["_frames"]
        hi = min(hi, nf)
        if hi > lo:
            times = r_start + np.arange(lo, hi) * FRAME_S
            note_hz[lo:hi] = tune._hz(n["midi"])
            target_hz[lo:hi] = _target_pitch(
                n, prev, times, n["_p"], curves,
                np.random.default_rng(rs + 7919 + i), style_amt)
        prev = n
    f0 = tune._apply_pitch(np.ascontiguousarray(f0, dtype=np.float64),
                           note_hz, target_hz, 1.0)

    # ---- 7. 帧级参数矩阵
    def _arr(key):
        out = np.full(nf, DEFAULTS[key], dtype=np.float64)
        for n in notes:
            lo, hi = n["_frames"][0], min(n["_frames"][1], nf)
            if hi > lo:
                out[lo:hi] = n["_p"][key]
        return out

    frame_p = {k: _arr(k) for k in ("gender", "formant", "voicing", "tension",
                                    "breathiness", "vowelOpen", "vowelFront",
                                    "attack", "release", "dynamics")}

    # 声母帧（2–8 kHz 清晰度）；时长比例由 consonant 调整
    consonant_gain = None
    if use_phonemes:
        consonant_gain = np.ones(nf)
        for n in notes:
            lo, hi = n["_frames"][0], min(n["_frames"][1], nf)
            if hi <= lo:
                continue
            cons = float(np.mean(n["_p"]["consonant"]))
            ratios = _fmt_ratios(n, cons, True)
            ini = sum(ratios[k] for k, ph in enumerate(n.get("phonemes") or [])
                      if str(ph.get("type")) == "initial")
            if ini <= 0:
                continue
            cut = min(hi, lo + max(1, int(round((hi - lo) * ini))))
            g = _clamp(1.0 + (cons - 0.5) * 2.0 * 0.6, 0.2, 2.2)
            consonant_gain[lo:cut] = g
            if cut + 2 <= hi:
                consonant_gain[cut:cut + 2] = 1.0 + (g - 1.0) * 0.5

    # ---- 8. 频谱 / 非周期
    sp, ap = _shape_spectrum(sp, ap, freqs, frame_p, consonant_gain)

    # ---- 9. WORLD 合成
    import pyworld as pw
    y = pw.synthesize(np.ascontiguousarray(f0, dtype=np.float64),
                      np.ascontiguousarray(sp, dtype=np.float64),
                      np.ascontiguousarray(ap, dtype=np.float64),
                      SR, frame_period=FRAME_MS)
    y = np.asarray(y, dtype=np.float64)
    voiced_mask = db_src > (float(db_src.max()) - 35.0) if len(db_src) else None
    try:
        rms_src = float(np.sqrt(np.mean(seg[voiced_mask] ** 2)))
    except Exception:
        rms_src = float(np.sqrt(np.mean(seg ** 2)))
    rms_src = max(rms_src, 1e-6)
    rms_y = float(np.sqrt(np.mean(y ** 2))) + 1e-9
    if rms_y > 1e-6:
        y *= _clamp(rms_src / rms_y, 0.25, 4.0)

    # ---- 10. 力度包络（帧 → 采样）
    gain_db = np.zeros(nf)
    for n in notes:
        lo, hi = n["_frames"][0], min(n["_frames"][1], nf)
        if hi > lo:
            gain_db[lo:hi] = _gain_db(n["_p"], hi - lo, style_amt)
    gtime = np.arange(len(y)) / float(SR)
    frame_t = np.arange(nf) * FRAME_S
    y *= np.power(10.0, np.interp(gtime, frame_t, gain_db, left=0.0, right=0.0) / 20.0)

    # ---- 11. 虚声噪声（2–6 kHz 带通，按 voicing 逐帧加权）
    nv = np.clip((0.80 - frame_p["voicing"]) * 2.0, 0.0, 1.0)
    if float(nv.max()) > 1e-3:
        try:
            from scipy.signal import butter, lfilter
            b, a = butter(2, [2000.0, 6000.0], btype="bandpass", fs=SR)
            noise = lfilter(b, a, rng.standard_normal(len(y)))
        except Exception:
            noise = rng.standard_normal(len(y))
        ne = np.interp(gtime, frame_t, nv, left=0.0, right=0.0)
        y = y + noise * ne * (0.045 * rms_src)

    # ---- 11b. 音符门（未覆盖区间不出声）
    y *= _gate_notes(y, SR, notes, r_start)

    # ---- 12. 气口
    breaths = []
    if with_breaths:
        try:
            breaths = _insert_breaths(y, SR, _phrases(notes), rng, r_start,
                                      level=float(tune_style.get("breath", 0.55)))
        except Exception:
            breaths = []

    # ---- 13. 长度 / 电平
    want = int(round((r_end - r_start) * SR))
    if len(y) < want:
        y = np.pad(y, (0, want - len(y)))
    else:
        y = y[:want]
    peak = float(np.max(np.abs(y))) if len(y) else 0.0
    if peak > 0.98:
        y = y * (0.98 / peak)
    y = y.astype(np.float32)

    # ---- 14. 写盘
    audio_dir = base / "audio" / "vocal"
    audio_dir.mkdir(parents=True, exist_ok=True)
    suffix = "-preview" if preview else ""
    ext = ".flac" if fmt == "flac" else ".wav"
    subtype = (FLAC_SUBTYPES if fmt == "flac" else SUBTYPES)[bit_depth]
    files = {}

    def _write(name, arr):
        p = audio_dir / name
        sf.write(str(p), arr, out_sr, subtype=subtype)
        files[name.split("-edit-")[1].split("-")[0]] = str(p)
        return str(p)

    def _resample_out(arr):
        if abs(out_sr - SR) < 1:
            return np.asarray(arr, dtype=np.float32)
        return dsp.resample(arr, SR, out_sr).astype(np.float32)

    if mode in ("dry", "both"):
        dry = _resample_out(y)
        if dry.ndim > 1:
            dry = dry.mean(axis=1)
        _write(f"vocal-edit-dry-{tag}{suffix}{ext}", dry)

    if mode in ("mix", "both"):
        try:
            mix = tune._realism(y.copy().astype(np.float64), SR, tune_style,
                                style_amt, seed=rs % 100000)
        except Exception:
            mix = np.stack([y, y], axis=1)
        mix = np.asarray(mix, dtype=np.float32)
        want2 = int(round(len(y) * out_sr / float(SR)))
        if abs(out_sr - SR) >= 1:
            mix = dsp.resample(mix, SR, out_sr).astype(np.float32)
        if len(mix) < want2:
            mix = np.pad(mix, ((0, want2 - len(mix)), (0, 0)))
        else:
            mix = mix[:want2]
        pk = float(np.max(np.abs(mix))) if len(mix) else 0.0
        if pk > 0.99:
            mix = mix * (0.99 / pk)
        _write(f"vocal-edit-mix-{tag}{suffix}{ext}", mix)

    # ---- 15. 真算报告（对输出再做一次 WORLD）
    f0b, _tb, _spb, apb = tune._analyze(np.asarray(y, dtype=np.float64), SR)
    ap_freqs = np.linspace(0.0, SR / 2.0, apb.shape[1])
    ap_band = (ap_freqs >= 2000.0) & (ap_freqs <= 8000.0)
    db_out = _frame_db(np.asarray(y, dtype=np.float64))

    notes_rep, cents_list, onset_list = [], [], []
    unvoiced = 0
    octave = 0
    for n in notes:
        lo = (n["start"] - r_start) / FRAME_S
        hi = (n["start"] + n["dur"] - r_start) / FRAME_S
        # 短音（<0.30 s）把测量窗往音身中间收：默认 20%~85% 的窗口对 0.18 s 的音
        # 会吃掉起音滑音和上一个音的尾巴，中位数能偏到五六个半音去。
        if n["dur"] < 0.30:
            f0f, f1f = 0.35, 0.70
        else:
            f0f, f1f = 0.20, 0.85
        b0 = int(max(0, lo + (hi - lo) * f0f))
        b1 = int(max(b0 + 1, lo + (hi - lo) * f1f))
        seg_f0 = f0b[b0:b1]
        voiced = seg_f0[seg_f0 > 0]
        voiced_share = float(len(voiced)) / float(max(1, len(seg_f0)))
        target = tune._hz(n["midi"])
        a0, a1 = max(0, int(b0)), min(apb.shape[0], int(b1))
        aper = float(np.mean(apb[a0:a1][:, ap_band])) if a1 > a0 else None
        # 无浊音帧 / 基本是气声噪声时，音高量出来的是垃圾（整八度、几千 cents），
        # 这种不给数字，标 pitchValid=false —— 报告里宁可空着也不报假值。
        measurable = bool(len(voiced)) and voiced_share >= 0.35 and (aper is None or aper <= 0.92)
        cents = None
        reason = "" if measurable else "气声/噪声"
        if measurable:
            cents = round(1200.0 * math.log2(float(np.median(voiced)) / target), 2)
            # 短音（<0.2 s）上 harvest 的整八度错很常见：输出是照谱钉住音高的，
            # 偏差超过 6 个半音就是量错了（不是唱错了），这种也不进统计。
            if abs(cents) > 600.0:
                reason = "疑似八度测量错误"
                cents = None
                measurable = False
                octave += 1
            else:
                cents_list.append(abs(cents))
        else:
            unvoiced += 1
        guess = int(round(lo))
        on = _detect_onset(db_out, guess, span=n["dur"] / FRAME_S)
        onset_ms = round((on - guess) * FRAME_MS, 1)
        onset_list.append(abs(onset_ms))
        notes_rep.append({
            "id": n.get("id"),
            "start": round(n["start"], 3),
            "dur": round(n["dur"], 3),
            "midi": round(n["midi"], 2),
            "note": _midi_name(n["midi"]),
            "lyric": n.get("lyric") or "",
            "pitchCents": cents,
            "pitchValid": measurable,
            "pitchReason": reason,
            "voicedShare": round(voiced_share, 3),
            "onsetMs": onset_ms,
            "aperiodicity": round(aper, 4) if aper is not None else None,
        })

    def _pct(vals, q):
        return round(float(np.percentile(vals, q)), 2) if vals else None

    duration = round(len(y) / float(SR), 3)
    try:
        lufs = dsp.lufs(np.asarray(y, dtype=np.float32), SR)
    except Exception:
        lufs = None
    peak_db = round(20.0 * math.log10(max(float(np.max(np.abs(y))), 1e-9)), 2)
    aper_all = float(np.mean(apb[:, ap_band])) if apb.size else 0.0

    report = {
        "project": str(base),
        "tag": tag,
        "mode": mode,
        "format": fmt,
        "bitDepth": bit_depth,
        "sampleRate": out_sr,
        "frameMs": FRAME_MS,
        "scoreSource": src,
        "sourceVocal": str(wav_path),
        "seed": rs,
        "style": {"id": style_id, "amount": round(style_amt, 3)},
        "notes": notes_rep,
        "noteCount": len(notes_rep),
        "phrases": len(_phrases(notes)),
        "breaths": len(breaths),
        "breathTimes": breaths,
        "duration": duration,
        "lufs": lufs,
        "peakDb": peak_db,
        "pitchCents": {"median": _pct(cents_list, 50), "p90": _pct(cents_list, 90),
                       "max": round(max(cents_list), 2) if cents_list else None,
                       "measured": len(cents_list),
                       "unmeasurable": unvoiced,
                       "octaveSuspect": octave,
                       "note": "气声/噪声段与疑似整八度量错的短音未计入统计（见每音 pitchValid/pitchReason）"},
        "onsetMs": {"median": _pct(onset_list, 50), "p90": _pct(onset_list, 90)},
        "aperiodicity": round(aper_all, 4),
        "phonemeShiftMs": {
            "median": _pct([abs(x) for x in remap_info["shiftMs"]], 50)
            if remap_info["shiftMs"] else 0.0,
            "max": round(max(abs(x) for x in remap_info["shiftMs"]), 2)
            if remap_info["shiftMs"] else 0.0,
            "count": len(remap_info["shiftMs"]),
        },
        "remapped": remap_info["remapped"],
        "remapSkipped": remap_info["skipped"],
        "paramsUsed": {k: round(float(np.mean([p[k] for p in params])), 3)
                       for k in PARAM_KEYS},
        "files": dict(files),
        "elapsedSec": 0.0,
        "finished": _now(),
        "warnings": [],
    }
    if fmt == "flac" and bit_depth == 32:
        report["warnings"].append("FLAC 不支持 32-bit，已按 24-bit 写盘")
    if remap_info["remapped"] == 0 and len(notes) > 1:
        report["warnings"].append("所有音符时长变化 <2%，跳过时间重映射")
    if unvoiced:
        report["warnings"].append(
            f"{unvoiced} 个音在输出里基本是气声/噪声，音高测不准，已排除在 pitchCents 统计外")
    if octave:
        report["warnings"].append(
            f"{octave} 个短音的测量偏差超过 6 个半音，判为八度测量错误，已排除在 pitchCents 统计外")

    rep_dir = base / "report"
    rep_dir.mkdir(parents=True, exist_ok=True)
    rep_path = rep_dir / f"vocal-edit-{tag}{suffix}.json"
    report["elapsedSec"] = round(time.time() - t_start, 2)
    jdump(rep_path, report)

    file_list = [files[k] for k in ("dry", "mix") if k in files]
    return {
        "ok": True,
        "dry": files.get("dry"),
        "mix": files.get("mix"),
        "files": file_list,
        "report": str(rep_path),
        "reportPath": str(rep_path),
        "duration": duration,
        "pitchCents": report["pitchCents"],
        "lufs": lufs,
        "peakDb": peak_db,
        "aperiodicity": report["aperiodicity"],
        "elapsedSec": report["elapsedSec"],
        "notes": notes_rep,
        "remapped": remap_info["remapped"],
        "seed": rs,
        "tag": tag,
    }
