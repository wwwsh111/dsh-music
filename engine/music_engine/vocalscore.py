"""虚拟歌手编辑器 —— 谱面数据层（W1）

这一层只碰数据：读对齐表 / 歌词、切拼音音素、算参数、维护 `vocal/score.json`
的修订号与撤销快照。**不读音频、不做 DSP、不做合成**——那些是 vocalrender 的事。

设计约束（见 CONTRACT.md §1–§3）：
  * 时间一律秒（工程时间轴绝对位置），音高用 MIDI 号，音分偏移用 cents；
  * 音符 `dur` 是秒；音素 `dur` 也是秒，同一音符内音素时长之和 == 音符 `dur`；
    而 `phonemize()` 返回的是**比例**（和为 1.0），落盘前才乘上音符时长；
  * `load/save` 之外的所有写操作都走 `edit()`，统一校验、排序、原子写盘、
    revision 自增、history 追加；
  * 不 import tune（避免循环依赖 + 省掉 WORLD/pedalboard 的导入开销），
    tune.STYLES 的参数映射在下面硬编码成 `_TUNE_STYLES`。
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import re
import shutil
from pathlib import Path

SCORE_VERSION = 1
SNAPSHOT_KEEP = 10          # 撤销快照只留最近 10 份
MIN_NOTE_DUR = 0.02         # §3：dur > 0.02
MAX_HISTORY = 200

# ---------------------------------------------------------------- 参数表 §1.2

DEFAULTS = {
    "breathiness": 0.55,
    "tension": 0.5,
    "dynamics": 0.55,
    "voicing": 0.75,
    "gender": 0.5,
    "formant": 0.5,
    "vibratoDepth": 0.5,
    "vibratoRate": 0.5,
    "vibratoDelay": 0.4,
    "scoop": 0.42,
    "portamento": 0.5,
    "legato": 0.5,
    "consonant": 0.5,
    "vowelOpen": 0.5,
    "vowelFront": 0.5,
    "attack": 0.5,
    "release": 0.5,
    "humanize": 0.5,
}

PARAM_KEYS = list(DEFAULTS)                  # 18 个（CONTRACT §1.2 表格行数）
LANES = ["pitch", *PARAM_KEYS]
PITCH_MIN, PITCH_MAX = -1200.0, 1200.0        # pitch lane 单位是 cents

# tune.py:STYLES 的四套风格（键是英文小写）。这里不 import tune：
# 硬编码一份副本，tune.STYLES 改了要同步改这里。
_TUNE_STYLES = {
    "natural": dict(vibrato=0.52, vib_rate=5.6, scoop=0.42, drift=0.5, legato=0.5,
                    dynamics=0.55, breath=0.55, air=0.55, comp=3.0, body=0.55,
                    formant=0.0),
    "ballad": dict(vibrato=0.88, vib_rate=5.2, scoop=0.7, drift=0.45, legato=0.82,
                   dynamics=0.85, breath=0.8, air=0.6, comp=2.6, body=0.7,
                   formant=-0.15),
    "power": dict(vibrato=0.36, vib_rate=5.9, scoop=0.28, drift=0.35, legato=0.45,
                  dynamics=0.72, breath=0.35, air=0.82, comp=4.0, body=0.45,
                  formant=0.12),
    "cute": dict(vibrato=0.48, vib_rate=6.15, scoop=0.62, drift=0.55, legato=0.55,
                 dynamics=0.48, breath=0.65, air=0.78, comp=2.8, body=0.35,
                 formant=0.35),
}
STYLE_IDS = list(_TUNE_STYLES)

# ---------------------------------------------------------------- 普通话音素

# 双字母声母必须排在单字母前面，否则 shuang 会被切 s + huang。
# y/w 不算声母：yi/ya/wu/wa 是拼写规则，零声母（CONTRACT §2 phonemize 要求）。
_INITIALS = ("zh", "ch", "sh",
             "b", "p", "m", "f", "d", "t", "n", "l", "g", "k", "h",
             "j", "q", "x", "r", "z", "c", "s")

# 零声母拼写 → 实际韵母（按拼音规则还原）
_ZERO_INITIAL = {
    "yi": "i", "ya": "ia", "ye": "ie", "yao": "iao", "you": "iou",
    "yan": "ian", "yin": "in", "ying": "ing", "yong": "iong",
    "yu": "v", "yue": "ve", "yuan": "van", "yun": "vn", "yo": "io",
    "wu": "u", "wa": "ua", "wo": "uo", "wai": "uai", "wei": "uei",
    "wan": "uan", "wen": "uen", "wang": "uang", "weng": "ueng",
}

# 韵母缩写还原。un 按契约 §1 的示例（xun4 → x + un）保持原样，不还原成 uen。
_RESTORE_FINAL = {"iu": "iou", "ui": "uei"}

# j/q/x 后面的 u 其实读 ü：ju→v、jue→ve、juan→van。
# jun/xun 按契约示例保留 "un"（CONTRACT §2 phonemize 明确要求 xun4 → x + un）。
_UMLAUT_JV = {"u": "v", "ue": "ve", "uan": "van"}

# 成音节鼻音/叹词，不能按声母切（ng 拆成 n+g 是错的）
_SYLLABIC = ("ng", "hm", "hng", "m", "n", "r")

# 合法韵母表，用于自检与回退（符号沿用拼音串，不是 IPA）
FINALS = (
    "a", "o", "e", "ai", "ei", "ao", "ou", "an", "en", "ang", "eng", "er",
    "i", "ia", "ie", "iao", "iou", "ian", "in", "iang", "ing", "iong",
    "u", "ua", "uo", "uai", "uei", "uan", "un", "uang", "ueng", "ong",
    "v", "ve", "van", "vn", "io", "ue", "ng", "hm", "hng", "m", "n", "r",
)

# 声母默认时长占比：爆破音 0.14 / 擦音·塞擦音 0.28 / 鼻音·边音·半元音 0.20
_INITIAL_RATIO = {
    "b": 0.14, "d": 0.14, "g": 0.14, "p": 0.14, "t": 0.14, "k": 0.14,
    "f": 0.28, "s": 0.28, "sh": 0.28, "x": 0.28, "h": 0.28,
    "z": 0.28, "zh": 0.28, "j": 0.28, "q": 0.28, "c": 0.28, "ch": 0.28,
    "m": 0.20, "n": 0.20, "l": 0.20, "r": 0.20,
}

_EN_VOWELS = "aeiou"
_JA_CONSONANTS = ("ky", "sh", "ch", "ts", "ny", "hy", "my", "ry", "gy", "by",
                  "py", "dy", "ty", "j", "k", "s", "t", "n", "h", "m", "y", "r",
                  "w", "g", "z", "d", "b", "p", "f", "v")
_JA_VOWELS = "aiueo"


# ---------------------------------------------------------------- 通用小工具

def _now():
    return datetime.datetime.now().replace(microsecond=0).isoformat()


def _clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def _clamp01(v):
    return _clamp(float(v), 0.0, 1.0)


def _as_float(value, field, lo=None, hi=None):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 必须是数字: {value!r}")
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError(f"{field} 不是有限数字: {value!r}")
    if lo is not None and v < lo:
        raise ValueError(f"{field} 不能小于 {lo}（收到 {v}）")
    if hi is not None and v > hi:
        raise ValueError(f"{field} 不能大于 {hi}（收到 {v}）")
    return v


def _score_path(path):
    """project 目录 / project.json / vocal/score.json / score.json 都能接受。"""
    p = Path(path)
    if p.is_dir():
        return p / "vocal" / "score.json"
    if p.name == "project.json":
        return p.parent / "vocal" / "score.json"
    if p.suffix == ".json":
        return p
    if p.suffix == "":
        return p / "vocal" / "score.json"
    return p


def _project_dir(path):
    p = Path(path)
    if p.is_dir():
        return p
    if p.name == "project.json":
        return p.parent
    if p.name.startswith("score"):
        return p.parent.parent
    return p.parent


def _revnum(p):
    m = re.search(r"rev-(\d+)", Path(p).name)
    return int(m.group(1)) if m else -1


def _jdump_atomic(path, obj):
    """tmp + os.replace：中途崩了也不会留下半份 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- 拼音 → 音素

def _norm_pinyin(token):
    """归一化：小写、ü/u: → v、剥掉声调数字。返回 (音节, tone)。"""
    t = str(token or "").strip().lower()
    t = t.replace("u:", "v").replace("ü", "v").replace("ê", "e")
    m = re.search(r"([1-5])$", t)
    tone = int(m.group(1)) if m else 5      # 5 或无声调 = 轻声
    if m:
        t = t[:m.start()]
    t = re.sub(r"[^a-z]", "", t)
    return t, tone


def split_syllable(pinyin):
    """一个普通话音节 → (声母|None, 韵母, tone)。

    零声母音节返回 (None, 韵母, tone)，不凭空造声母。
    """
    syl, tone = _norm_pinyin(pinyin)
    if not syl:
        return None, "", tone
    if syl in _SYLLABIC:
        return None, syl, tone
    if syl in _ZERO_INITIAL:
        return None, _ZERO_INITIAL[syl], tone
    for ini in _INITIALS:                    # 长声母优先
        if syl.startswith(ini):
            rest = syl[len(ini):]
            if not rest:                     # 整个音节就是声母字母（m/n 这类）
                continue
            rest = _RESTORE_FINAL.get(rest, rest)
            if ini in ("j", "q", "x"):
                rest = _UMLAUT_JV.get(rest, rest)
            return ini, rest, tone
    return None, _RESTORE_FINAL.get(syl, syl), tone


def _pinyin_for(lyric, language="zh"):
    """用 pypinyin 给歌词算带声调数字的拼音（多字用空格隔开）。"""
    text = str(lyric or "").strip()
    if not text:
        return ""
    try:
        from pypinyin import Style, lazy_pinyin
    except Exception:                        # 没装 pypinyin 就只返回空
        return ""
    try:
        raw = lazy_pinyin(text, style=Style.TONE3, neutral_tone_with_five=True,
                          errors="ignore")
    except Exception:
        return ""
    return " ".join(t for t in raw if t)


def _syllable_tokens(lyric, pinyin, language):
    """把「歌词 + 拼音」拆成音节 token 列表。"""
    text = str(lyric or "").strip()
    py = str(pinyin or "").strip()
    if py:
        return [t for t in re.split(r"[\s,，、]+", py) if t]
    if not text:
        return []
    if (language or "zh").lower()[:2] in ("en", "ja", "jp"):
        return [text]
    full = _pinyin_for(text, language)
    return [t for t in full.split() if t]


def _phonemize_en(word):
    """英文：按元音簇切 onset / nucleus / coda。"""
    w = re.sub(r"[^a-z]", "", str(word or "").lower())
    if not w:
        return []
    vowels = _EN_VOWELS
    idx = [i for i, c in enumerate(w) if c in vowels]
    if not idx:
        idx = [i for i, c in enumerate(w) if c == "y"]
    if not idx:
        return [{"sym": w, "type": "final", "dur": 1.0, "lock": False, "gain": 1.0}]
    start = idx[0]
    k = start
    while k + 1 < len(w) and w[k + 1] in vowels:
        k += 1
    onset, nucleus, coda = w[:start], w[start:k + 1], w[k + 1:]
    out = []
    if onset:
        out.append({"sym": onset, "type": "initial", "dur": 0.22,
                    "lock": False, "gain": 1.0})
    out.append({"sym": nucleus, "type": "final", "dur": 0.56,
                "lock": False, "gain": 1.0})
    if coda:
        out.append({"sym": coda, "type": "coda", "dur": 0.22,
                    "lock": False, "gain": 1.0})
    return out


def _phonemize_ja(text):
    """日文罗马音：按 CV 切，剩余辅音当 coda。"""
    w = re.sub(r"[^a-z]", "", str(text or "").lower())
    if not w:
        return []
    out = []
    i = 0
    while i < len(w):
        cons = ""
        for c in _JA_CONSONANTS:             # 长辅音优先（sh/ch/ts/ky...）
            if w.startswith(c, i):
                cons = c
                break
        if cons:
            i += len(cons)
        if i < len(w) and w[i] in _JA_VOWELS:
            j = i
            while j < len(w) and w[j] in _JA_VOWELS and j - i < 2:
                j += 1
            if cons:
                out.append({"sym": cons, "type": "initial", "dur": 0.2,
                            "lock": False, "gain": 1.0})
            out.append({"sym": w[i:j], "type": "final", "dur": 0.8,
                        "lock": False, "gain": 1.0})
            i = j
        elif cons:
            # 后面不是元音：ん / 促音 / 词尾辅音
            out.append({"sym": cons, "type": "coda" if out else "final",
                        "dur": 0.2 if out else 1.0, "lock": False, "gain": 1.0})
        else:
            out.append({"sym": w[i], "type": "final", "dur": 1.0,
                        "lock": False, "gain": 1.0})
            i += 1
    return out


def _normalize_ratios(phonemes, weight=1.0):
    """把音素时长归一化到和为 weight；最后一个吃掉浮点余量。"""
    out = [dict(p) for p in phonemes if p.get("sym")]
    if not out:
        return []
    total = sum(max(float(p.get("dur") or 0.0), 0.0) for p in out)
    if total <= 0:
        for p in out:
            p["dur"] = weight / len(out)
        return out
    acc = 0.0
    for i, p in enumerate(out):
        if i == len(out) - 1:
            p["dur"] = weight - acc
        else:
            p["dur"] = weight * (max(float(p.get("dur") or 0.0), 0.0) / total)
            acc += p["dur"]
        p["dur"] = max(float(p["dur"]), 0.0)
        p["lock"] = bool(p.get("lock", False))
        p["gain"] = float(p.get("gain", 1.0) or 1.0)
        p.setdefault("type", "final")
    return out


def phonemize(lyric, pinyin=None, language="zh"):
    """歌词 → 音素列表（`dur` 是**比例**，和为 1.0）。

    zh：声母 + 韵母；零声母只有一个 final。每个音节最多两个音素，
    tone 由 `split_syllable` 单独给出（写进 note.tone）。
    en：onset/nucleus/coda。ja：罗马音 CV 切分。
    """
    lang = (str(language or "zh")).lower()[:2]
    text = str(lyric or "")
    if lang == "en":
        return _normalize_ratios(_phonemize_en(text if not pinyin else (text or pinyin)))
    if lang in ("ja", "jp"):
        return _normalize_ratios(_phonemize_ja(text if not pinyin else (text or pinyin)))

    tokens = _syllable_tokens(text, pinyin, lang)
    if not tokens:
        return []
    out = []
    share = 1.0 / len(tokens)                # 多音节平分（正常一音一字）
    for tok in tokens:
        ini, fin, _tone = split_syllable(tok)
        if not fin:
            continue
        if ini is None:
            out.append({"sym": fin, "type": "final", "dur": share,
                        "lock": False, "gain": 1.0})
        else:
            r = _INITIAL_RATIO.get(ini, 0.20)
            out.append({"sym": ini, "type": "initial", "dur": share * r,
                        "lock": False, "gain": 1.0})
            out.append({"sym": fin, "type": "final", "dur": share * (1.0 - r),
                        "lock": False, "gain": 1.0})
    return _normalize_ratios(out)


# ---------------------------------------------------------------- 音素落盘比例

def _scale_phonemes(phonemes, total):
    """比例 → 秒：同一音符内音素时长之和严格等于 total。"""
    ratios = _normalize_ratios(phonemes, 1.0)
    if not ratios:
        return []
    total = max(float(total), 0.0)
    acc = 0.0
    for i, p in enumerate(ratios):
        if i == len(ratios) - 1:
            p["dur"] = max(total - acc, 0.0)
        else:
            p["dur"] = total * p["dur"]
            acc += p["dur"]
    return ratios


def _fit_phonemes(note, target=None):
    """把已有音素重新铺满音符时长：锁定段不动，差额摊给未锁段。"""
    ph = note.get("phonemes") or []
    if not ph:
        return
    target = float(note["dur"] if target is None else target)
    if target <= 0:
        return
    locked = [p for p in ph if p.get("lock")]
    free = [p for p in ph if not p.get("lock")]
    locked_sum = sum(float(p.get("dur") or 0.0) for p in locked)
    if locked_sum > target * (1.0 + 1e-9):
        # 锁定段本身就超长了：只能等比压回去，否则总时长守不住
        k = target / locked_sum if locked_sum else 0.0
        for p in locked:
            p["dur"] = float(p["dur"]) * k
        locked_sum = target
        free = []
    rest = max(target - locked_sum, 0.0)
    if free:
        w = sum(max(float(p.get("dur") or 0.0), 1e-9) for p in free)
        for p in free:
            p["dur"] = rest * (max(float(p.get("dur") or 0.0), 1e-9) / w)
    total = sum(float(p.get("dur") or 0.0) for p in ph)
    diff = target - total
    holder = free[-1] if free else ph[-1]
    if abs(diff) > 1e-12:
        holder["dur"] = max(float(holder.get("dur") or 0.0) + diff, 0.0)


def _apply_new_phonemes(note, ratios, old=None, keep_locks=True):
    """换一套音素比例，同时尽量留住旧音素上的 lock/gain。"""
    total = float(note.get("dur") or 0.0)
    if not ratios:
        note["phonemes"] = []
        return
    new = _scale_phonemes(ratios, total)
    if keep_locks and old:
        by_sym = {}
        for p in old:
            if p.get("lock"):
                by_sym.setdefault(p.get("sym"), p)
        for p in new:
            lock = by_sym.get(p.get("sym"))
            if lock is not None:
                p["lock"] = True
                p["gain"] = float(lock.get("gain", 1.0) or 1.0)
                p["dur"] = float(lock.get("dur") or p["dur"])
    note["phonemes"] = new
    _fit_phonemes(note)


def ensure_phonemes(score):
    """给缺音素/缺拼音的音符补上；返回补了几个音符。"""
    lang = score.get("language") or "zh"
    fixed = 0
    for note in score.get("notes") or []:
        _ensure_note_pinyin(note, lang)
        if not note.get("phonemes"):
            ratios = phonemize(note.get("lyric"), note.get("pinyin"), lang)
            if ratios:
                note["phonemes"] = _scale_phonemes(ratios, float(note.get("dur") or 0.0))
                fixed += 1
        else:
            _fit_phonemes(note)
    return fixed


def _ensure_note_pinyin(note, lang="zh"):
    if not note.get("pinyin") and note.get("lyric"):
        note["pinyin"] = _pinyin_for(note["lyric"], lang) or None
    py = note.get("pinyin")
    if py:
        _ini, _fin, tone = split_syllable(str(py).split()[0])
        note["tone"] = tone
    return note


# ---------------------------------------------------------------- 参数解析

def _style_values(style_id, presets=None):
    """风格 id → §1.2 参数（归一化）。presets 优先，其次内置四套。"""
    if not style_id:
        return {}
    presets = presets or {}
    if style_id in presets:
        return {k: _clamp01(v) for k, v in presets[style_id].items()
                if k in PARAM_KEYS and v is not None}
    raw = _TUNE_STYLES.get(style_id)
    if raw is None:
        return {}
    return {
        "vibratoDepth": _clamp01(raw["vibrato"]),
        # 3.5–8 Hz ↔ 0–1（CONTRACT §1.2 vibratoRate）
        "vibratoRate": _clamp01((float(raw["vib_rate"]) - 3.5) / 4.5),
        "scoop": _clamp01(raw["scoop"]),
        "humanize": _clamp01(raw["drift"]),
        "legato": _clamp01(raw["legato"]),
        "dynamics": _clamp01(raw["dynamics"]),
        # air 是高频空气感，跟气声同源：breath 为主、air 为辅
        "breathiness": _clamp01(0.7 * float(raw["breath"]) + 0.3 * float(raw["air"])),
        # comp 是压缩比 2.0–4.5，越压越硬 → 张力
        "tension": _clamp01((float(raw["comp"]) - 2.0) / 2.5),
        # body 是低中频厚度 → 真声比例
        "voicing": _clamp01(raw["body"]),
        # tune 的 formant 是半音偏移，§1.2 的 0.5 = 不动、满量程 ±4 半音
        "formant": _clamp01(0.5 + float(raw["formant"]) / 8.0),
    }


def _style_chain(score):
    """[（风格参数, amount）...]：主风格在前，blend 依次叠加。"""
    style = score.get("style") or {}
    presets = score.get("presets") or {}
    chain = []
    sid = style.get("id")
    if sid:
        vals = _style_values(sid, presets)
        if vals:
            chain.append((vals, _clamp01(style.get("amount", 1.0))))
    for b in style.get("blend") or []:
        if not isinstance(b, dict):
            continue
        vals = _style_values(b.get("id"), presets)
        if vals:
            chain.append((vals, _clamp01(b.get("amount", 0.0))))
    return chain


_STYLE_NAMES = {"natural": "自然", "ballad": "抒情", "power": "力量", "cute": "甜嗓"}


def style_list():
    """内置风格清单（server 的 /v1/vocal/styles 用）：[{id,name,params,builtin}]。"""
    out = []
    for sid in STYLE_IDS:
        out.append({
            "id": sid,
            "name": _STYLE_NAMES.get(sid, sid),
            "params": _style_values(sid),
            "builtin": True,
        })
    return out


def resolve_params(score, note=None):
    """优先级：note.params > 风格（按 amount 插值）> 全局 params > DEFAULTS。"""
    out = {k: float(DEFAULTS[k]) for k in PARAM_KEYS}
    for k, v in (score.get("params") or {}).items():
        if k in out and v is not None:
            out[k] = _clamp01(v)
    for vals, amount in _style_chain(score):
        for k, v in vals.items():
            if k in out:
                out[k] = _clamp01(out[k] * (1.0 - amount) + float(v) * amount)
    for k, v in ((note or {}).get("params") or {}).items():
        if k in out and v is not None:       # null = 删掉覆盖，落回下一层
            out[k] = _clamp01(v)
    return out


# ---------------------------------------------------------------- 曲线

def curve_value(score, lane, t):
    """线性/step/smooth 插值；端外取最近值；没有点返回 None。"""
    pts = (score.get("curves") or {}).get(lane) or []
    if not pts:
        return None
    pts = sorted(pts, key=lambda p: float(p.get("t", 0.0)))
    t = float(t)
    if t <= float(pts[0]["t"]):
        return float(pts[0]["v"])
    if t >= float(pts[-1]["t"]):
        return float(pts[-1]["v"])
    for i in range(len(pts) - 1):
        p0, p1 = pts[i], pts[i + 1]
        t0, t1 = float(p0["t"]), float(p1["t"])
        if t0 <= t <= t1:
            if t1 - t0 <= 1e-12:
                return float(p1["v"])
            shape = p1.get("shape") or p0.get("shape") or "linear"
            v0, v1 = float(p0["v"]), float(p1["v"])
            if shape == "step":
                return v0
            u = (t - t0) / (t1 - t0)
            if shape == "smooth":
                import math
                u = 0.5 - 0.5 * math.cos(math.pi * u)
            return v0 + (v1 - v0) * u
    return float(pts[-1]["v"])


# ---------------------------------------------------------------- 读盘 / 写盘

def load(path):
    """读 score.json；缺文件返回 None（不写盘）。"""
    sp = _score_path(path)
    if not sp.exists():
        return None
    try:
        with open(sp, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    _normalize_score(data)
    return data


def _normalize_score(score):
    """补齐必填字段、按 start 排序、清掉重复 id。就地修改。"""
    score.setdefault("version", SCORE_VERSION)
    score.setdefault("revision", 0)
    score.setdefault("notes", [])
    score.setdefault("curves", {})
    score.setdefault("presets", {})
    score.setdefault("history", [])
    score.setdefault("params", {})
    score.setdefault("source", {})
    score.setdefault("style", {"id": "natural", "amount": 0.7, "blend": []})
    score.setdefault("language", "zh")
    score.setdefault("paramsPerNote", True)
    seen = set()
    notes = []
    for i, n in enumerate(score.get("notes") or []):
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "")
        if not nid or nid in seen:
            cand = f"n{i + 1:04d}"
            while cand in seen:
                cand = f"n{len(seen) + 1:04d}"
            nid = cand
        n["id"] = nid
        seen.add(nid)
        n["start"] = float(n.get("start") or 0.0)
        n["dur"] = max(float(n.get("dur") or 0.0), 0.0)
        n["midi"] = float(n.get("midi") or 0.0)
        n.setdefault("lyric", "")
        n.setdefault("pinyin", None)
        n.setdefault("phonemes", [])
        n.setdefault("params", {})
        n.setdefault("seed", 0)
        notes.append(n)
    notes.sort(key=lambda n: (n["start"], n["midi"]))
    score["notes"] = notes
    curves = {}
    for lane, pts in (score.get("curves") or {}).items():
        if not isinstance(pts, list):
            continue
        clean = []
        for p in pts:
            try:
                item = {"t": float(p["t"]), "v": float(p["v"])}
                if p.get("shape"):
                    item["shape"] = p["shape"]
                clean.append(item)
            except (KeyError, TypeError, ValueError):
                continue
        clean.sort(key=lambda p: p["t"])
        curves[lane] = clean
    score["curves"] = curves
    return score


def _snapshot(score_path, revision):
    """写盘前把旧文件复制成 score.rev-<n>.json，只留最近 10 份。"""
    if not score_path.exists():
        return None
    snap = score_path.with_name(f"score.rev-{int(revision)}.json")
    try:
        shutil.copy2(score_path, snap)
    except OSError:
        return None
    snaps = sorted(score_path.parent.glob("score.rev-*.json"), key=_revnum)
    for old in snaps[:-SNAPSHOT_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass
    return snap


def save(path, score, op=None, summary=None):
    """原子写盘：revision 自增、updated 刷新、history 追加一条摘要。"""
    sp = _score_path(path)
    _normalize_score(score)
    old_rev = int(score.get("revision") or 0)
    _snapshot(sp, old_rev)
    rev = old_rev + 1
    score["revision"] = rev
    score["version"] = SCORE_VERSION
    score["updated"] = _now()
    hist = score.setdefault("history", [])
    hist.append({"op": op or "save", "at": score["updated"], "revision": rev,
                 "summary": summary or f"rev {rev}"})
    del hist[:-MAX_HISTORY]
    _jdump_atomic(sp, score)
    return rev


def autosave(project_path, score):
    """写 <project>/vocal/score.json。"""
    return save(_score_path(project_path), score, op="autosave")


def _write_raw(score_path, score):
    """不拍快照、不追加 history 的写盘（undo 专用，避免 undo 被自己的快照弹回去）。"""
    _normalize_score(score)
    score["version"] = SCORE_VERSION
    score["updated"] = _now()
    _jdump_atomic(score_path, score)
    return int(score.get("revision") or 0)


# ---------------------------------------------------------------- 工程元数据

def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _pitch_to_midi(text):
    """"E5" / "C#4" / "Bb3" / 76 / "76" → MIDI 号（浮点）。"""
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text or "").strip()
    if not s:
        raise ValueError("空音高")
    try:
        return float(s)
    except ValueError:
        pass
    m = re.match(r"^([A-Ga-g])([#b♯♭]?)(-?\d+)?$", s)
    if not m:
        raise ValueError(f"看不懂的音高: {text!r}")
    step = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}[m.group(1).upper()]
    acc = 1 if m.group(2) in ("#", "♯") else (-1 if m.group(2) in ("b", "♭") else 0)
    octave = int(m.group(3)) if m.group(3) else 4
    return float((octave + 1) * 12 + step + acc)


def _project_meta(base):
    proj = _read_json(base / "project.json", {}) or {}
    vocal = proj.get("vocal") or {}
    key = proj.get("key")
    if isinstance(key, dict):
        key_txt = " ".join(str(x) for x in (key.get("tonic"), key.get("mode")) if x)
    else:
        key_txt = str(key or "")
    lang = vocal.get("language")
    if not lang:
        ly = _read_json(base / "lyrics" / "lyrics.json", {}) or {}
        lang = ly.get("language") or "zh"
    return {
        "tempo": float(proj.get("tempo") or proj.get("bpm") or 120.0),
        "meter": str(proj.get("meter") or "4/4"),
        "key": key_txt or None,
        "voice": vocal.get("voice") or "feiyu",
        "language": (lang or "zh")[:2],
        "sampleRate": int(proj.get("sampleRate") or 48000),
        "styleId": vocal.get("style"),
    }


def _pick_vocal(base):
    d = base / "audio" / "vocal"
    for name in ("vocal-lead-v1.wav", "vocal-v1.wav", "vocal-tuned-dry.wav",
                 "vocal-tuned-lead.wav"):
        if (d / name).is_file():
            return f"audio/vocal/{name}"
    if d.is_dir():
        skip = ("raw", "harmony", "tuned", "ab", "guide", "backup", "preview")
        cands = [p for p in d.glob("*.wav")
                 if not any(k in p.name.lower() for k in skip)]
        if cands:
            newest = max(cands, key=lambda p: p.stat().st_mtime)
            return f"audio/vocal/{newest.name}"
    return None


def _source_info(base, prev=None):
    prev = prev or {}
    align = base / "analysis" / "vocal-align.json"
    midi = base / "midi" / "vocal.mid"
    meta = _project_meta(base)
    return {
        "vocal": _pick_vocal(base) or prev.get("vocal"),
        "alignment": "analysis/vocal-align.json" if align.is_file() else None,
        "score": "midi/vocal.mid" if midi.is_file() else None,
        "sampleRate": meta["sampleRate"],
    }


# ---------------------------------------------------------------- 读对齐 / MIDI

def _read_alignment(base):
    for name in ("vocal-align.json", "vocal-harmony-align.json"):
        p = base / "analysis" / name
        data = _read_json(p, None)
        if data and data.get("notes"):
            return p, data["notes"]
    return None, None


def _midi_notes(path):
    """midi/vocal.mid → 音符（没有歌词，只能给音高与时间）。"""
    try:
        import mido
    except Exception:
        return None
    try:
        mf = mido.MidiFile(str(path))
    except Exception:
        return None
    out = []
    for track in mf.tracks:
        ticks = 0
        tempo = 500000
        active = {}
        for msg in track:
            ticks += msg.time
            sec = mido.tick2second(ticks, mf.ticks_per_beat, tempo)
            if msg.type == "set_tempo":
                tempo = msg.tempo
            elif msg.type == "note_on" and msg.velocity > 0:
                active[msg.note] = sec
            elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
                st = active.pop(msg.note, None)
                if st is not None and sec - st > MIN_NOTE_DUR:
                    out.append({"start": st, "dur": sec - st, "midi": float(msg.note),
                                "lyric": "", "section": None, "line": None})
    out.sort(key=lambda n: n["start"])
    return out or None


# ---------------------------------------------------------------- build

def _raw_note(raw, seq, lang):
    """对齐表 / MIDI 的一条原始记录 → 谱面音符骨架。"""
    start = float(raw.get("start") or 0.0)
    dur = float(raw.get("dur", raw.get("duration")) or 0.0)
    if raw.get("midi") is not None:
        midi = float(raw["midi"])
    else:
        midi = _pitch_to_midi(raw.get("pitch"))
    lyric = str(raw.get("lyric", raw.get("char")) or "")
    pinyin = raw.get("pinyin") or None
    if not pinyin and lyric:
        pinyin = _pinyin_for(lyric, lang) or None
    note = {
        "id": f"n{seq:04d}",
        "start": round(start, 6),
        "dur": max(dur, 0.0),
        "midi": midi,
        "lyric": lyric,
        "pinyin": pinyin,
        "phonemes": [],
        "params": {},
        "seed": 0,
        "section": raw.get("section"),
        "line": raw.get("line"),
    }
    if pinyin:
        _ini, _fin, tone = split_syllable(str(pinyin).split()[0])
        note["tone"] = tone
    ratios = phonemize(lyric, pinyin, lang)
    if ratios:
        note["phonemes"] = _scale_phonemes(ratios, note["dur"])
    return note


def _merge_prev(new_notes, prev):
    """已有谱面按 start±20ms + midi 相同匹配，复用 id/params/phonemes/seed。"""
    old = [n for n in (prev.get("notes") or []) if isinstance(n, dict)]
    used = set()
    next_num = 1
    for n in old:
        m = re.fullmatch(r"n(\d+)", str(n.get("id") or ""))
        if m:
            next_num = max(next_num, int(m.group(1)) + 1)
    for n in new_notes:
        hit = None
        for i, o in enumerate(old):
            if i in used:
                continue
            if (abs(float(o.get("start") or 0.0) - n["start"]) <= 0.020
                    and abs(float(o.get("midi") or 0.0) - n["midi"]) < 0.01):
                hit = (i, o)
                break
        if hit is None:
            n["id"] = f"n{next_num:04d}"
            next_num += 1
        else:
            i, o = hit
            used.add(i)
            if o.get("id"):
                n["id"] = str(o["id"])
            n["params"] = copy.deepcopy(o.get("params") or {})
            n["seed"] = int(o.get("seed") or 0)
            if o.get("phonemes"):
                n["phonemes"] = _scale_phonemes(o["phonemes"], n["dur"])
    return new_notes


def _default_style(meta, presets=None):
    sid = meta.get("styleId") or "natural"
    if sid not in _TUNE_STYLES and sid not in (presets or {}):
        sid = "natural"
    return {"id": sid, "amount": 0.7, "blend": []}


def build(project_path, force=False, notes=None):
    """生成 / 补全 score.json。

    force=False：读旧谱面，按 start±20ms + 同 midi 复用旧音符的 id/params/
    phonemes（含 lock）/seed；force=True：全量重建（丢手改）。
    """
    base = _project_dir(project_path)
    if not (base / "project.json").exists() and not (base / "analysis").exists():
        raise ValueError(f"工程不存在: {base}")
    prev = None if force else load(base)
    meta = _project_meta(base)

    if notes is not None:
        raws = list(notes)
        src = _source_info(base, (prev or {}).get("source"))
    else:
        align_path, align_notes = _read_alignment(base)
        if align_notes:
            raws = align_notes
            src = _source_info(base, (prev or {}).get("source"))
        else:
            midi_path = base / "midi" / "vocal.mid"
            raws = _midi_notes(midi_path) if midi_path.is_file() else None
            if not raws:
                raise ValueError(
                    f"{base} 既没有 analysis/vocal-align.json，也没有可用的 "
                    f"midi/vocal.mid；先跑一次人声对齐")
            src = _source_info(base, (prev or {}).get("source"))

    lang = (prev or {}).get("language") or meta["language"]
    new_notes = [_raw_note(raw, i + 1, lang) for i, raw in enumerate(raws)]
    if prev:
        new_notes = _merge_prev(new_notes, prev)

    score = {
        "version": SCORE_VERSION,
        "revision": int((prev or {}).get("revision") or 0),
        "updated": _now(),
        "source": src,
        "tempo": float((prev or {}).get("tempo") or meta["tempo"]),
        "meter": (prev or {}).get("meter") or meta["meter"],
        "key": (prev or {}).get("key") or meta["key"],
        "voice": (prev or {}).get("voice") or meta["voice"],
        "language": lang,
        "style": copy.deepcopy((prev or {}).get("style")
                               or _default_style(meta, (prev or {}).get("presets"))),
        "params": copy.deepcopy((prev or {}).get("params") or dict(DEFAULTS)),
        "paramsPerNote": True,
        "notes": new_notes,
        "curves": copy.deepcopy((prev or {}).get("curves") or {}),
        "presets": copy.deepcopy((prev or {}).get("presets") or {}),
        "history": copy.deepcopy((prev or {}).get("history") or []),
    }
    _normalize_score(score)
    ensure_phonemes(score)
    save(base, score, op="build",
         summary=f"{'重建' if force else '合并'}{len(score['notes'])} 个音符"
                 f"（{'alignment' if src.get('alignment') else 'midi'}）")
    return score


# ---------------------------------------------------------------- 摘要

def summary(score, project_path=None):
    """给工具看的紧凑摘要：不进 notes 明细。"""
    notes = score.get("notes") or []
    ph = sum(len(n.get("phonemes") or []) for n in notes)
    dur = max((float(n.get("start") or 0.0) + float(n.get("dur") or 0.0)
               for n in notes), default=0.0)
    src = score.get("source") or {}
    vocal = src.get("vocal")
    base = Path(project_path) if project_path else None
    has_audio = bool(vocal) and base is not None and (base / vocal).is_file()
    sections = sorted({str(n.get("section")) for n in notes if n.get("section")})
    out = {
        "revision": int(score.get("revision") or 0),
        "updated": score.get("updated"),
        "notes": len(notes),
        "phonemes": ph,
        "duration": round(dur, 3),
        "tempo": score.get("tempo"),
        "meter": score.get("meter"),
        "key": score.get("key"),
        "voice": score.get("voice"),
        "language": score.get("language"),
        "style": copy.deepcopy(score.get("style") or {}),
        "params": copy.deepcopy(score.get("params") or {}),
        "source": copy.deepcopy(src),
        "hasAudio": has_audio,
        "sections": sections,
        "curves": {k: len(v) for k, v in (score.get("curves") or {}).items() if v},
        "presets": sorted((score.get("presets") or {}).keys()),
        "history": len(score.get("history") or []),
    }
    # server.py 里是 {"project": ..., **summary}：这里绝不能返回 project=None 把路径冲掉
    if base is not None:
        out["project"] = str(base)
    return out


# ---------------------------------------------------------------- edit 子操作

def _find_notes(score, ids):
    notes = score.get("notes") or []
    if not ids:
        return list(notes)
    ids = [str(i) for i in ids]
    found = [n for n in notes if str(n.get("id")) in ids]
    missing = [i for i in ids if i not in {str(n.get("id")) for n in found}]
    if missing:
        raise ValueError(f"音符不存在: {', '.join(missing)}")
    return found


def _normalize_ids(kw):
    ids = kw.get("ids")
    if ids is None and kw.get("id") is not None:
        ids = [kw["id"]]
    if ids is None:
        return []
    if isinstance(ids, (str, int)):
        ids = [ids]
    return [str(i) for i in ids]


def _require_ids(kw, op):
    """写操作必须有明确的目标 id：不传 id 等于改整份谱面，一律拒绝。"""
    ids = _normalize_ids(kw)
    if not ids:
        raise ValueError(f"{op} 需要 ids（或 id）")
    return ids


def _check_param_value(key, value):
    if key not in PARAM_KEYS:
        raise ValueError(f"未知参数: {key}（可用: {', '.join(PARAM_KEYS)}）")
    return _clamp01(_as_float(value, key, 0.0, 1.0))


def _op_status(project, score, **kw):
    if score is None:
        base = _project_dir(project)
        src = _source_info(base)
        return {"ok": True, "project": str(base), "revision": 0, "notes": 0,
                "phonemes": 0, "duration": 0.0, "style": None, "source": src,
                "hasAudio": bool(src.get("vocal")), "hasScore": False,
                "needsBuild": bool(src.get("alignment") or src.get("score"))}
    out = summary(score, project)
    out["ok"] = True
    out["hasScore"] = True
    return out


def _op_build(project, score, **kw):
    out = build(project, force=bool(kw.get("force")), notes=kw.get("notes"))
    res = summary(out, _project_dir(project))
    res["ok"] = True
    res["built"] = True
    res["hasScore"] = True
    return res


def _op_get(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    t0, t1 = kw.get("from"), kw.get("to")
    data = copy.deepcopy(score)
    if t0 is not None or t1 is not None:
        lo = float(t0) if t0 is not None else -1e9
        hi = float(t1) if t1 is not None else 1e9
        data["notes"] = [n for n in data["notes"]
                         if float(n["start"]) + float(n["dur"]) >= lo
                         and float(n["start"]) <= hi]
        curves = {}
        for lane, pts in (data.get("curves") or {}).items():
            keep = [p for p in pts if lo <= float(p["t"]) <= hi]
            before = [p for p in pts if float(p["t"]) < lo]
            after = [p for p in pts if float(p["t"]) > hi]
            if before:
                keep.insert(0, before[-1])       # 保留左右各一个端点，插值不断
            if after:
                keep.append(after[0])
            curves[lane] = keep
        data["curves"] = curves
    return {"ok": True, "score": data, "revision": data.get("revision")}


_FIELDS = ("start", "dur", "midi", "lyric", "pinyin", "section", "line", "seed")


def _apply_fields(note, fields, score):
    lang = score.get("language") or "zh"
    lyric_changed = False
    pinyin_changed = False
    for key, val in fields.items():
        if key not in _FIELDS:
            raise ValueError(f"set 不支持字段 {key}（可用: {', '.join(_FIELDS)}）")
        if key == "start":
            note["start"] = round(_as_float(val, "start", 0.0, 86400.0), 6)
        elif key == "dur":
            note["dur"] = round(_as_float(val, "dur", MIN_NOTE_DUR, 120.0), 6)
            _fit_phonemes(note)
        elif key == "midi":
            note["midi"] = _as_float(val, "midi", 0.0, 127.0)
        elif key == "lyric":
            note["lyric"] = str(val or "")
            lyric_changed = True
        elif key == "pinyin":
            note["pinyin"] = (str(val).strip() or None) if val is not None else None
            pinyin_changed = True
        elif key == "section":
            note["section"] = None if val is None else str(val)
        elif key == "line":
            note["line"] = None if val is None else int(_as_float(val, "line", 0, 9999))
        elif key == "seed":
            note["seed"] = int(_as_float(val, "seed", 0, 10 ** 9))
    if lyric_changed or pinyin_changed:
        if lyric_changed and "pinyin" not in fields:
            note["pinyin"] = _pinyin_for(note["lyric"], lang) or None
        old = note.get("phonemes") or []
        ratios = phonemize(note["lyric"], note.get("pinyin"), lang)
        _apply_new_phonemes(note, ratios, old=old, keep_locks=True)
        _ensure_note_pinyin(note, lang)
    return note


def _op_set(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    ids = _require_ids(kw, "set")
    fields = kw.get("fields")
    if fields is None:
        # HTTP body 可能把字段平铺在顶层（{"op":"set","ids":[...],"lyric":"字"}）
        fields = {k: kw[k] for k in _FIELDS if k in kw}
    elif isinstance(fields, dict):
        fields = dict(fields)
        for k in _FIELDS:                  # fields 优先，平铺键补空
            if k in kw and k not in fields:
                fields[k] = kw[k]
    else:
        raise ValueError("fields 必须是字典")
    # body 里的 null 不该被当成值（尤其数字字段）
    for k in ("start", "dur", "midi", "seed"):
        if k in fields and fields[k] is None:
            fields.pop(k)
    if not fields:
        raise ValueError("set 需要 fields（start/dur/midi/lyric/pinyin/section/line/seed）")
    notes = _find_notes(score, ids)
    for n in notes:
        _apply_fields(n, fields, score)
    score["notes"].sort(key=lambda n: (n["start"], n["midi"]))
    rev = save(project, score, op="set",
               summary=f"改 {len(notes)} 个音符: {', '.join(fields)}")
    return {"ok": True, "revision": rev, "ids": [n["id"] for n in notes],
            "updated": len(notes)}


def _op_add(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    raw = kw.get("note") or kw.get("notes")
    if raw is None:
        # 也接受平铺：{"op":"add","start":..,"dur":..,"midi":..,"lyric":"字"}
        flat = {k: kw[k] for k in ("start", "dur", "midi", "lyric", "pinyin",
                                   "section", "line", "seed", "params") if k in kw}
        if flat:
            raw = flat
    if isinstance(raw, list):
        raws = raw
    elif isinstance(raw, dict):
        raws = [raw]
    else:
        raise ValueError("add 需要 note 字典（start/dur/midi/lyric）")
    lang = score.get("language") or "zh"
    existing = score.get("notes") or []
    nums = [int(m.group(1)) for n in existing
            if (m := re.fullmatch(r"n(\d+)", str(n.get("id") or "")))]
    seq = max(nums, default=0)
    added = []
    for r in raws:
        if not isinstance(r, dict):
            raise ValueError("note 必须是字典")
        if r.get("start") is None or r.get("dur") is None or r.get("midi") is None:
            raise ValueError("新音符必须有 start / dur / midi")
        if _as_float(r["dur"], "dur", MIN_NOTE_DUR, 120.0) < MIN_NOTE_DUR:
            raise ValueError(f"dur 必须大于 {MIN_NOTE_DUR}")
        _as_float(r["midi"], "midi", 0.0, 127.0)
        _as_float(r["start"], "start", 0.0, 86400.0)
        seq += 1
        one = dict(r)
        one.setdefault("lyric", "")
        note = _raw_note(one, seq, lang)
        note["id"] = f"n{seq:04d}"
        note["params"] = {k: _check_param_value(k, v)
                          for k, v in (r.get("params") or {}).items() if v is not None}
        note["seed"] = int(r.get("seed") or 0)
        if r.get("section") is not None:
            note["section"] = str(r["section"])
        if r.get("line") is not None:
            note["line"] = int(r["line"])
        if not note["phonemes"]:
            ratios = phonemize(note["lyric"], note["pinyin"], lang)
            note["phonemes"] = _scale_phonemes(ratios, note["dur"])
        added.append(note)
    existing.extend(added)
    score["notes"] = existing
    score["notes"].sort(key=lambda n: (n["start"], n["midi"]))
    rev = save(project, score, op="add", summary=f"新增 {len(added)} 个音符")
    return {"ok": True, "revision": rev, "ids": [n["id"] for n in added]}


def _op_remove(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    ids = _require_ids(kw, "remove")
    notes = _find_notes(score, ids)
    drop = {str(n["id"]) for n in notes}
    score["notes"] = [n for n in (score.get("notes") or [])
                      if str(n.get("id")) not in drop]
    rev = save(project, score, op="remove", summary=f"删除 {len(drop)} 个音符")
    return {"ok": True, "revision": rev, "removed": len(drop), "ids": sorted(drop)}


def _distribute(note, targets):
    """按目标比例重排音素；锁定段时长不动，差额摊给未锁段。"""
    ph = note.get("phonemes") or []
    if not ph:
        return 0
    target_total = float(note.get("dur") or 0.0)
    locks = [p for p in ph if p.get("lock")]
    free = [p for p in ph if not p.get("lock")]
    if not free:
        return 0
    locked_sum = sum(float(p.get("dur") or 0.0) for p in locks)
    rest = max(target_total - locked_sum, 0.0)
    if len(targets) == len(ph):
        weights = [max(float(t), 0.0) for t in targets]
    elif len(ph) == 2 and len(targets) == 1:
        weights = [max(float(targets[0]), 0.0), max(1.0 - float(targets[0]), 0.0)]
    else:
        weights = [1.0 / len(ph)] * len(ph)
    wsum = sum(weights[i] for i, p in enumerate(ph) if not p.get("lock"))
    if wsum <= 0:
        weights = [0.0 if p.get("lock") else 1.0 for p in ph]
        wsum = sum(weights)
    for i, p in enumerate(ph):
        if p.get("lock"):
            continue
        p["dur"] = rest * (weights[i] / wsum)
    _fit_phonemes(note)
    return len(ph)


def _phoneme_note(note, action, kw):
    ph = note.get("phonemes") or []
    changed = 0
    index = kw.get("index")
    index = int(index) if index is not None else None

    def pick(i):
        if not ph:
            raise ValueError(f"音符 {note.get('id')} 没有音素")
        if i < 0 or i >= len(ph):
            raise ValueError(f"音符 {note.get('id')} 的音素下标越界: {i}（共 {len(ph)}）")
        return ph[i]

    if action == "split":
        i = 0 if index is None else index
        p = pick(i)
        ratio = kw.get("ratio", 0.5)
        ratio = 0.5 if ratio is None else _clamp01(_as_float(ratio, "ratio", 0.01, 0.99))
        if kw.get("dur") is not None:
            part = _as_float(kw["dur"], "dur", 0.0, float(p["dur"]))
        else:
            part = float(p["dur"]) * ratio
        syms = kw.get("symbols") or kw.get("sym")
        left_sym, right_sym = p["sym"], p["sym"]
        if isinstance(syms, (list, tuple)) and len(syms) >= 2:
            left_sym, right_sym = str(syms[0]), str(syms[1])
        left = {"sym": left_sym, "type": p.get("type", "final"), "dur": part,
                "lock": False, "gain": float(p.get("gain", 1.0) or 1.0)}
        right = {"sym": right_sym, "type": p.get("type", "final"),
                 "dur": max(float(p["dur"]) - part, 0.0), "lock": False,
                 "gain": float(p.get("gain", 1.0) or 1.0)}
        ph[i:i + 1] = [left, right]
        changed = 1
    elif action == "merge":
        i = 0 if index is None else index
        a = pick(i)
        b = pick(i + 1)
        if a.get("lock") or b.get("lock"):
            return 0                          # 锁定段不动
        sym = f"{a['sym']}{b['sym']}".strip()
        typ = a.get("type") if a.get("type") != "coda" else b.get("type", "final")
        merged = {"sym": sym, "type": typ,
                  "dur": float(a["dur"]) + float(b["dur"]),
                  "lock": False,
                  "gain": (float(a.get("gain", 1.0) or 1.0)
                           + float(b.get("gain", 1.0) or 1.0)) / 2.0}
        ph[i:i + 2] = [merged]
        changed = 1
    elif action == "reshape":
        ratio = kw.get("ratio")
        if ratio is None:
            raise ValueError("reshape 需要 ratio（声母占比 0–1，或 [声母, 韵母] 比例）")
        if isinstance(ratio, (list, tuple)):
            targets = [max(float(x), 0.0) for x in ratio]
        else:
            targets = [_clamp01(_as_float(ratio, "ratio", 0.0, 1.0))]
        changed = _distribute(note, targets)
    elif action == "lock":
        want = kw.get("lock")
        want = True if want is None else bool(want)
        if index is None:
            for p in ph:
                p["lock"] = want
                changed += 1
        else:
            pick(index)["lock"] = want
            changed = 1
    elif action == "gain":
        i = 0 if index is None else index
        g = kw.get("gain", 1.0)
        g = _as_float(g, "gain", 0.0, 4.0)
        pick(i)["gain"] = g
        changed = 1
    elif action == "reset":
        lang = kw.get("_language") or "zh"
        old = ph[:] if ph else []
        ratios = phonemize(note.get("lyric"), note.get("pinyin"), lang)
        _apply_new_phonemes(note, ratios, old=old, keep_locks=True)
        changed = 1
    else:
        raise ValueError("phoneme action 只支持 split|merge|reshape|lock|gain|reset")
    if ph:
        _fit_phonemes(note)
    return changed


def _op_phoneme(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    action = str(kw.get("action") or "").strip().lower()
    if not action:
        raise ValueError("phoneme 需要 action")
    ids = _require_ids(kw, "phoneme")
    notes = _find_notes(score, ids)
    kw = dict(kw)
    kw["_language"] = score.get("language") or "zh"
    total = 0
    for n in notes:
        total += _phoneme_note(n, action, kw)
    rev = save(project, score, op="phoneme",
               summary=f"{action} {len(notes)} 个音符 / {total} 段音素")
    return {"ok": True, "revision": rev, "notes": len(notes), "changed": total}


def _op_param(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    ids = _require_ids(kw, "param")
    params = kw.get("params") or {}
    if not isinstance(params, dict) or not params:
        raise ValueError("param 需要 params 字典")
    clean = {}
    for k, v in params.items():
        if v is None:
            if k not in PARAM_KEYS:
                raise ValueError(f"未知参数: {k}")
            clean[k] = None
        else:
            clean[k] = _check_param_value(k, v)
    notes = _find_notes(score, ids)
    for n in notes:
        over = n.setdefault("params", {})
        for k, v in clean.items():
            if v is None:
                over.pop(k, None)             # null = 删掉覆盖
            else:
                over[k] = v
    rev = save(project, score, op="param",
               summary=f"{len(notes)} 个音符写 {len(clean)} 个参数")
    return {"ok": True, "revision": rev, "notes": len(notes), "params": clean}


def _lane_limits(lane):
    if lane == "pitch":
        return PITCH_MIN, PITCH_MAX
    return 0.0, 1.0


def _check_point(lane, t, v, shape=None):
    lo, hi = _lane_limits(lane)
    t = _as_float(t, "t", 0.0, 86400.0)
    v = _clamp(_as_float(v, f"{lane} 值", lo, hi), lo, hi)
    p = {"t": round(t, 6), "v": round(v, 6)}
    if shape in ("linear", "step", "smooth"):
        p["shape"] = shape
    elif shape is not None:
        raise ValueError("shape 只支持 linear|step|smooth")
    return p


def _op_curve(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    lane = str(kw.get("lane") or "").strip()
    if lane not in LANES:
        raise ValueError(f"未知 lane: {lane}（可用: {', '.join(LANES)}）")
    action = str(kw.get("action") or "list").strip().lower()
    curves = score.setdefault("curves", {})
    pts = list(curves.get(lane) or [])

    if action == "list":
        return {"ok": True, "lane": lane, "points": pts,
                "revision": score.get("revision")}

    if action == "clear":
        curves[lane] = []
        rev = save(project, score, op="curve", summary=f"清空 {lane} 曲线")
        return {"ok": True, "revision": rev, "lane": lane, "points": []}

    if action == "scale":
        factor = _as_float(kw.get("factor", 1.0), "factor", -10.0, 10.0)
        lo, hi = _lane_limits(lane)
        pts = [{**p, "v": _clamp(float(p["v"]) * factor, lo, hi)} for p in pts]
        curves[lane] = pts
        rev = save(project, score, op="curve",
                   summary=f"{lane} 曲线 ×{factor:g}")
        return {"ok": True, "revision": rev, "lane": lane, "points": pts}

    if action == "smooth":
        shape = kw.get("shape") or "smooth"
        if shape not in ("linear", "step", "smooth"):
            raise ValueError("shape 只支持 linear|step|smooth")
        t0 = kw.get("t0", kw.get("from"))
        t1 = kw.get("t1", kw.get("to"))
        lo = float(t0) if t0 is not None else -1e9
        hi = float(t1) if t1 is not None else 1e9
        n = 0
        for p in pts:
            if lo <= float(p["t"]) <= hi:
                p["shape"] = shape
                n += 1
        curves[lane] = pts
        rev = save(project, score, op="curve",
                   summary=f"{lane} 曲线 {n} 个点设为 {shape}")
        return {"ok": True, "revision": rev, "lane": lane, "points": pts,
                "smoothed": n}

    if action == "add":
        new = kw.get("points")
        if new is None:
            new = [{"t": kw.get("t"), "v": kw.get("v"), "shape": kw.get("shape")}]
        if not isinstance(new, list):
            raise ValueError("points 必须是 [{t,v}, ...]")
        for p in new:
            if not isinstance(p, dict) or p.get("t") is None or p.get("v") is None:
                raise ValueError("曲线点必须是 {t, v}")
            pts.append(_check_point(lane, p["t"], p["v"], p.get("shape")))
        pts = _dedupe_points(pts)
        curves[lane] = pts
        rev = save(project, score, op="curve",
                   summary=f"{lane} 加 {len(new)} 个点")
        return {"ok": True, "revision": rev, "lane": lane, "points": pts}

    if action == "set":
        new = kw.get("points")
        if new is not None:
            if not isinstance(new, list):
                raise ValueError("points 必须是 [{t,v}, ...]")
            pts = _dedupe_points([_check_point(lane, p["t"], p["v"], p.get("shape"))
                                  for p in new])
        else:
            if kw.get("t") is None or kw.get("v") is None:
                raise ValueError("set 需要 points，或 t + v")
            pts = _dedupe_points(pts + [_check_point(lane, kw["t"], kw["v"],
                                                    kw.get("shape"))])
        curves[lane] = pts
        rev = save(project, score, op="curve", summary=f"{lane} 曲线写 {len(pts)} 点")
        return {"ok": True, "revision": rev, "lane": lane, "points": pts}

    if action == "remove":
        if kw.get("index") is not None:
            i = int(kw["index"])
            if i < 0 or i >= len(pts):
                raise ValueError(f"曲线点下标越界: {i}（共 {len(pts)}）")
            pts.pop(i)
        elif kw.get("t") is not None:
            t = float(kw["t"])
            before = len(pts)
            pts = [p for p in pts if abs(float(p["t"]) - t) > 1e-6]
            if len(pts) == before:
                raise ValueError(f"{lane} 在 t={t} 没有曲线点")
        elif kw.get("points") is not None:
            drop = {round(float(p["t"]), 6) for p in kw["points"]}
            pts = [p for p in pts if round(float(p["t"]), 6) not in drop]
        else:
            raise ValueError("remove 需要 t 或 index（或 points）")
        curves[lane] = pts
        rev = save(project, score, op="curve",
                   summary=f"{lane} 删点 → {len(pts)} 点")
        return {"ok": True, "revision": rev, "lane": lane, "points": pts}

    raise ValueError("curve action 只支持 list|add|set|remove|clear|smooth|scale")


def _dedupe_points(pts):
    """按 t 排序；同一时刻只留一个点（后来的覆盖）。"""
    out = {}
    for p in sorted(pts, key=lambda p: float(p["t"])):
        out[round(float(p["t"]), 6)] = p
    return [out[k] for k in sorted(out)]


def _op_style(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    presets = score.setdefault("presets", {})
    style = dict(score.get("style") or {"id": "natural", "amount": 0.7, "blend": []})
    saved = None

    sid = kw.get("id")
    if sid is not None:
        sid = str(sid)
        if sid not in _TUNE_STYLES and sid not in presets:
            raise ValueError(f"未知风格: {sid}（内置 {', '.join(STYLE_IDS)}；"
                             f"预设 {', '.join(sorted(presets)) or '无'}）")
        style["id"] = sid
    if kw.get("amount") is not None:
        style["amount"] = _clamp01(_as_float(kw["amount"], "amount", 0.0, 1.0))
    if kw.get("blend") is not None:
        blend = []
        for b in kw["blend"]:
            if not isinstance(b, dict) or not b.get("id"):
                raise ValueError("blend 每一项需要 {id, amount}")
            bid = str(b["id"])
            if bid not in _TUNE_STYLES and bid not in presets:
                raise ValueError(f"未知风格: {bid}")
            blend.append({"id": bid,
                          "amount": _clamp01(_as_float(b.get("amount", 0.3),
                                                       "blend.amount", 0.0, 1.0))})
        style["blend"] = blend
    score["style"] = style

    name = kw.get("save") or kw.get("preset")
    if name:
        name = str(name)
        vals = _style_values(style.get("id"), presets) if style.get("id") else {}
        if not vals:
            vals = {k: v for k, v in (score.get("params") or {}).items()
                    if k in PARAM_KEYS}
        if not vals:
            vals = dict(DEFAULTS)
        if not re.fullmatch(r"[\w\-\u4e00-\u9fa5]{1,32}", name):
            raise ValueError(f"预设名只能用字母数字下划线横线: {name}")
        presets[name] = {k: round(float(v), 6) for k, v in vals.items()}
        saved = name

    rev = save(project, score, op="style",
               summary=f"风格 {style.get('id')} @{style.get('amount')}"
                       f"{' + 存预设 ' + saved if saved else ''}")
    res = {"ok": True, "revision": rev, "style": style,
           "params": _style_values(style.get("id"), presets)}
    if saved:
        res["saved"] = saved
    return res


def _op_retake(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    ids = _require_ids(kw, "retake")
    notes = _find_notes(score, ids)
    for n in notes:
        n["seed"] = int(n.get("seed") or 0) + 1
    rev = save(project, score, op="retake",
               summary=f"{len(notes)} 个音符 seed+1")
    return {"ok": True, "revision": rev, "notes": len(notes),
            "seeds": {n["id"]: n["seed"] for n in notes}}


def _op_undo(project, score, **kw):
    sp = _score_path(project)
    snaps = sorted(sp.parent.glob("score.rev-*.json"), key=_revnum)
    if not snaps:
        raise ValueError("没有可撤销的快照（vocal/score.rev-*.json 为空）")
    snap = snaps[-1]
    data = _read_json(snap, None)
    if not isinstance(data, dict):
        snap.unlink(missing_ok=True)
        raise ValueError(f"撤销快照损坏，已删除: {snap.name}")
    cur_rev = int((score or {}).get("revision") or 0)
    data["version"] = SCORE_VERSION
    data["revision"] = cur_rev + 1
    hist = data.setdefault("history", [])
    hist.append({"op": "undo", "at": _now(), "revision": data["revision"],
                 "summary": f"回退到 {snap.name}"})
    del hist[:-MAX_HISTORY]
    _write_raw(sp, data)
    snap.unlink(missing_ok=True)
    _normalize_score(data)
    return {"ok": True, "revision": data["revision"],
            "restoredFrom": snap.name, "notes": len(data.get("notes") or [])}


def _op_export(project, score, **kw):
    if score is None:
        raise ValueError("还没有谱面：先 op=build")
    target = kw.get("path")
    if not target:
        raise ValueError("export 需要 path")
    p = Path(str(target))
    if not p.is_absolute():
        p = _project_dir(project) / p
    _jdump_atomic(p, score)
    return {"ok": True, "revision": score.get("revision"), "path": str(p)}


def _op_import(project, score, **kw):
    src = kw.get("path")
    if not src:
        raise ValueError("import 需要 path")
    p = Path(str(src))
    if not p.is_absolute():
        p = _project_dir(project) / p
    data = _read_json(p, None)
    if not isinstance(data, dict) or not isinstance(data.get("notes"), list):
        raise ValueError(f"不是有效的谱面 JSON: {p}")
    cur = score or {}
    data["revision"] = int(cur.get("revision") or 0)
    data.setdefault("version", SCORE_VERSION)
    _normalize_score(data)
    ensure_phonemes(data)
    rev = save(project, data, op="import",
               summary=f"导入 {p.name}（{len(data['notes'])} 音符）")
    out = summary(data, _project_dir(project))
    out["ok"] = True
    out["revision"] = rev
    return out


_OPS = {
    "status": _op_status,
    "build": _op_build,
    "get": _op_get,
    "set": _op_set,
    "add": _op_add,
    "remove": _op_remove,
    "phoneme": _op_phoneme,
    "param": _op_param,
    "curve": _op_curve,
    "style": _op_style,
    "retake": _op_retake,
    "undo": _op_undo,
    "export": _op_export,
    "import": _op_import,
}


def edit(project_path, op, **kw):
    """§3 的全部 op 入口。成功返回 {"ok": True, ...}；参数错抛 ValueError。"""
    key = str(op or "").strip().lower()
    fn = _OPS.get(key)
    if fn is None:
        raise ValueError(f"未知 op: {op}（可用: {', '.join(_OPS)}）")
    score = load(project_path)
    return fn(project_path, score, **kw)


__all__ = [
    "DEFAULTS", "PARAM_KEYS", "LANES", "STYLE_IDS", "FINALS",
    "load", "save", "autosave", "build", "phonemize", "split_syllable",
    "ensure_phonemes", "resolve_params", "curve_value", "edit", "summary",
    "style_list",
]
