"""ABC 记谱：先写乐谱，再渲染。

借鉴 ACE Music v1 Flash 的「符号链」：模型先产出可读、可改的 ABC 乐谱
（旋律 + 和弦），再跟着乐谱写音频。这里把同一套思路搬进规则编曲：

* `export_abc(project, base)` 把工程里的和弦进行（chordPlan）和主旋律
  （midi/vocal.mid）写成标准 ABC 文本；带歌词音节（w: 行）。
* `parse_abc(text)` 读回 ABC：音名、升降、八度、附点/分数时值、休止、
  连音线、和弦标记（绝对名如 Am / G7，也接受罗马数字）。
* 写回工程后 `project["score"] = {mode: "abc", file: "score/score.abc"}`，
  `compose()` 会按这份乐谱覆盖和弦与主旋律——改谱，音频跟着改。

ABC 记谱约定（导出）：L:1/16（一个单位 = 十六分音符 = 0.25 拍），
拍号取工程 meter，调号取工程 key，`K:Cm` / `K:F#` 这类写法。
和弦名按工程调号拼写（升号调用升号名，降号调用降号名）。
"""

from __future__ import annotations

import re
import time
from fractions import Fraction
from pathlib import Path

from . import midilib
from .lyrics import load_lyrics
from .melody import _mono, syllables
from .project import beats_per_bar, load_project, save_project
from .util import (MAJOR, MINOR, PITCH, QUALITIES, SHARP, clamp, jdump, jload,
                   key_name, midi_to_note, parse_chord, parse_key)


# ---------------------------------------------------------------- 调号 / 音名

_MAJOR_FIFTHS = {0: 0, 7: 1, 2: 2, 9: 3, 4: 4, 11: 5, 6: 6,
                 5: -1, 10: -2, 3: -3, 8: -4, 1: -5}
_SHARP_ORDER = "FCGDAEB"
_FLAT_ORDER = "BEADGCF"
_ROMAN = ["I", "II", "III", "IV", "V", "VI", "VII"]


def _as_key(value):
    """工程里的 key 可能是 dict（当前 schema）或字符串（手写/旧数据）。"""
    if isinstance(value, dict) and "pc" in value and "mode" in value:
        return {"tonic": value.get("tonic") or SHARP[int(value["pc"]) % 12],
                "pc": int(value["pc"]) % 12,
                "mode": "minor" if str(value.get("mode")).startswith("min") else "major"}
    return parse_key(value or "C")


def key_fifths(key):
    """调号升降数（正=升，负=降）。小调按关系大调算。"""
    maj_pc = key["pc"] if key["mode"] == "major" else (key["pc"] + 3) % 12
    return _MAJOR_FIFTHS.get(maj_pc, 0)


def _key_signature(fifths):
    sig = {}
    if fifths > 0:
        for letter in _SHARP_ORDER[:min(7, fifths)]:
            sig[letter] = 1
    elif fifths < 0:
        for letter in _FLAT_ORDER[:min(7, -fifths)]:
            sig[letter] = -1
    return sig


def _pc_name(pc, fifths):
    """音级名：升号调用升号名，降号调用降号名。"""
    names = (["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
             if fifths >= 0 else
             ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"])
    return names[pc % 12]


def _abc_key(key, fifths):
    return _pc_name(key["pc"], fifths) + ("m" if key["mode"] == "minor" else "")


def _spell_pc(pc, fifths):
    """pitch class -> (字母, 变音 -1/0/1)。优先调号内写法，其次按调号方向选升/降。"""
    sig = _key_signature(fifths)
    # 无升降号的 C 大调 / A 小调：按常见调外音拼写选（C# Eb F# Ab Bb），Bb 远比 A# 常见
    c_pref = {1: 1, 3: -1, 6: 1, 8: -1, 10: -1}.get(pc % 12) if fifths == 0 else None
    candidates = []
    for letter, natural in PITCH.items():
        delta = (pc - natural) % 12
        if delta == 0:
            candidates.append((letter, 0))
        elif delta == 1:
            candidates.append((letter, 1))
        elif delta == 11:
            candidates.append((letter, -1))

    def rank(item):
        letter, acc = item
        # 调号里已经有的变化音最优；本位音次之；其余按调号方向
        if sig.get(letter, 0) == acc:
            score = 0
        elif acc == 0:
            score = 1
        elif c_pref is not None:
            score = 2 if acc == c_pref else 3
        elif (fifths >= 0 and acc == 1) or (fifths < 0 and acc == -1):
            score = 2
        else:
            score = 3
        return (score, abs(acc), 0 if letter in "CDEFGAB" else 1)

    return sorted(candidates, key=rank)[0]


def _abc_pitch(midi, fifths, state=None):
    """MIDI -> ABC 音名（不含时值），state 记录本小节临时变音。"""
    pc = int(midi) % 12
    letter, acc = _spell_pc(pc, fifths)
    sig_acc = _key_signature(fifths).get(letter, 0)
    octave = int(midi) // 12 - 1
    current = sig_acc
    if state is not None:
        current = state.get((letter, octave), sig_acc)
        state[(letter, octave)] = acc
    marker = ""
    if acc != current:
        if acc > 0:
            marker = "^" * acc
        elif acc < 0:
            marker = "_" * (-acc)
        else:
            marker = "="
    if octave >= 5:
        body = letter.lower() + "'" * (octave - 5)
    else:
        body = letter.upper() + "," * (4 - octave)
    return marker + body


def _units(duration_units, rate=1):
    """时值（单位数）→ ABC 时值后缀；rate 是基本单位倍率（1 = 一个十六分音符）。"""
    if duration_units == 1 and rate == 1:
        return ""
    if rate != 1:
        return f"{duration_units}/{rate}" if rate > 1 else f"{duration_units * -rate}"
    return str(duration_units)


# ---------------------------------------------------------------- 和弦名互转

_INTERVALS_TO_Q = {tuple(v): k for k, v in QUALITIES.items()}
_Q_ALIASES = {
    "": "", "maj": "", "M": "", "major": "",
    "m": "m", "min": "m", "minor": "m", "-": "m",
    "7": "7", "dom7": "7",
    "maj7": "maj7", "M7": "maj7", "Δ": "maj7", "major7": "maj7",
    "m7": "m7", "min7": "m7", "-7": "m7",
    "dim": "dim", "°": "dim", "o": "dim",
    "dim7": "dim7", "°7": "dim7", "o7": "dim7",
    "sus4": "sus4", "sus": "sus4", "sus2": "sus2",
    "add9": "add9", "9": "9", "maj9": "maj9", "M9": "maj9", "m9": "m9",
    "6": "6", "m6": "m6",
}


def roman_to_chord_name(symbol, key, fifths=None):
    """工程里的罗马数字和弦（i / bVII / V7/ii）→ ABC 的绝对和弦名（Cm / Bb / G7）。"""
    if fifths is None:
        fifths = key_fifths(key)
    sym = str(symbol).strip()
    ch = parse_chord(sym, key)
    q = _INTERVALS_TO_Q.get(tuple(ch.get("intervals") or []), "")
    # 临时借用和弦按符号方向拼写：bVII 在 C 大调写 Bb（不是 A#），#iv 在 F 大调写 B（不是 Cb）
    spell_fifths = 1 if sym.startswith("#") else (-1 if sym.startswith("b") else fifths)
    return _pc_name(ch["root_pc"], spell_fifths) + q


def absolute_to_roman(symbol, key):
    """ABC 里的绝对和弦名（Am / F / G7 / Bb）→ 工程里的罗马数字。"""
    s = str(symbol or "").strip()
    m = re.match(r"^([A-Ga-g])([#b♭♯]?)(.*)$", s)
    if not m:
        raise ValueError(f"无法识别的和弦: {symbol}")
    pc = PITCH[m.group(1).upper()]
    acc = m.group(2)
    if acc in ("#", "♯"):
        pc += 1
    elif acc in ("b", "♭"):
        pc -= 1
    pc %= 12
    raw_q = m.group(3).strip()
    # ABC 和弦里常见斜杠低音（G/B）：保留和弦，忽略转位
    raw_q = raw_q.split("/")[0].strip()
    if raw_q not in _Q_ALIASES:
        raise ValueError(f"无法识别的和弦性质: {symbol}（支持 {', '.join(sorted(set(_Q_ALIASES.values())))}）")
    q = _Q_ALIASES[raw_q]
    degrees = MINOR if key["mode"] == "minor" else MAJOR
    rel = (pc - key["pc"]) % 12
    roman = None
    # 先找调内级数（精确匹配优先），再找半音借用（# / b）
    for name, val in zip(_ROMAN, degrees):
        if rel == val:
            roman = name
            break
    if roman is None:
        prefer_flat = acc in ("b", "♭")
        order = (11, 1) if prefer_flat else (1, 11)
        for want in order:
            for name, val in zip(_ROMAN, degrees):
                if (rel - val) % 12 == want:
                    roman = ("b" if want == 11 else "#") + name
                    break
            if roman is not None:
                break
    if roman is None:
        raise ValueError(f"和弦 {symbol} 无法映射到调内级数")
    minorish = q in ("m", "m7", "m9", "m6", "dim", "dim7")
    if minorish:
        roman = roman.lower()
    # 校验产出的罗马数字能过 parse_chord
    out = roman + ("" if q in ("", "m") else q)
    parse_chord(out, key)
    return out


def _normalize_chord(symbol, key):
    """罗马数字原样保留；绝对名转罗马数字。"""
    s = str(symbol or "").strip()
    if not s:
        return None
    try:
        parse_chord(s, key)
        return s
    except Exception:
        return absolute_to_roman(s, key)


# ---------------------------------------------------------------- 导出

def _match_meta(notes, meta):
    """把 midi 音符和 vocal-align 的 meta（字/段/行）对齐。

    performance.apply 会给音符加毫秒级抖动，所以优先按顺序配对，
    对不上再按时间最近配对。
    """
    if not meta:
        return [None] * len(notes)
    ms = sorted([m for m in meta if isinstance(m, dict)], key=lambda m: float(m.get("start") or 0))
    if len(ms) == len(notes):
        close = sum(1 for n, m in zip(notes, ms) if abs(float(m.get("start") or 0) - n["start"]) < 0.35)
        if close >= max(1, int(len(notes) * 0.8)):
            return ms
    remain = list(ms)
    out = []
    for n in notes:
        best = None
        bi = None
        for i, m in enumerate(remain):
            d = abs(float(m.get("start") or 0) - n["start"])
            if d < 0.2 and (best is None or d < best):
                best, bi = d, i
        if bi is not None:
            out.append(remain.pop(bi))
        else:
            out.append(None)
    return out


def _project_chord_events(project):
    """[(全局十六分单位, 绝对和弦名, 罗马符号)]，按位置排序。"""
    key = _as_key(project.get("key"))
    fifths = key_fifths(key)
    bpb = beats_per_bar(project)
    events = []
    for sec in project.get("sections") or []:
        sec_start_u = int(round((int(sec.get("startBar") or 1) - 1) * bpb * 4))
        plan = sec.get("chordPlan")
        if plan:
            for c in plan:
                sym = c.get("chord") or c.get("symbol")
                if not sym:
                    continue
                try:
                    name = roman_to_chord_name(sym, key, fifths)
                except Exception:
                    name = str(sym)
                pos_u = int(sec_start_u + round((float(c.get("bar") or 0) * bpb
                                                 + float(c.get("beat") or 0.0)) * 4))
                events.append((pos_u, name, str(sym)))
        else:
            for i, sym in enumerate(sec.get("chords") or []):
                if not sym:
                    continue
                try:
                    name = roman_to_chord_name(sym, key, fifths)
                except Exception:
                    name = str(sym)
                events.append((sec_start_u + i * bpb * 4, name, str(sym)))
    events.sort(key=lambda x: (x[0], x[1]))
    # 同一位置只留最后一个
    dedup = []
    for ev in events:
        if dedup and dedup[-1][0] == ev[0]:
            dedup[-1] = ev
        else:
            dedup.append(ev)
    return dedup


def export_abc(project, base=None, include_lyrics=True):
    """把工程的和弦 + 主旋律导出为标准 ABC 文本。"""
    key = _as_key(project.get("key"))
    fifths = key_fifths(key)
    bpb = float(beats_per_bar(project))
    bpb_u = int(round(bpb * 4))
    bpm = float(project.get("tempo") or 120)
    spb = 60.0 / bpm if bpm else 0.5
    sections = project.get("sections") or []
    base = Path(base) if base else None
    meter = str(project.get("meter") or "4/4")

    notes = []
    meta = []
    if base is not None and (base / "midi" / "vocal.mid").exists():
        try:
            notes, _m = midilib.read(base / "midi" / "vocal.mid")
            notes.sort(key=lambda n: (n["start"], n["pitch"]))
            al = jload(base / "analysis" / "vocal-align.json", {}) or {}
            meta = al.get("notes") or []
        except Exception:
            notes, meta = [], []
    metas = _match_meta(notes, meta)

    # 量化到 1/16 音符网格（0.25 拍 = 1 单位）
    note_units = []
    for n, m in zip(notes, metas):
        su = int(round(n["start"] / spb * 4))
        du = max(1, int(round((float(n["end"]) - float(n["start"])) / spb * 4)))
        note_units.append({"start": max(0, su), "end": max(0, su) + du,
                           "pitch": int(n["pitch"]),
                           "char": (m or {}).get("char") if m else None})
    chords = _project_chord_events(project)

    total_u = int(round(sum(float(s.get("bars") or 0) for s in sections) * bpb_u))
    total_u = max(total_u, max([n["end"] for n in note_units] or [0]))
    header = []
    header.append("X:1")
    header.append(f"T:{project.get('title') or 'dsh-music song'}")
    header.append(f"C:{project.get('genre') or 'music'} / dsh-music")
    header.append(f"M:{meter}")
    header.append("L:1/16")
    header.append(f"Q:1/4={int(round(bpm))}")
    header.append(f"K:{_abc_key(key, fifths)}")
    header.append(f"% key={key_name(key)} fifths={fifths:+d} bpm={bpm:g} "
                  f"bars={int(round(total_u / max(1, bpb_u)))} "
                  f"notes={len(note_units)} chords={len(chords)}")
    header.append("% 改这份乐谱后用 music_score action=apply 写回工程，再 music_compose 即可按谱重编。")
    header.append("% 时值单位：L:1/16（1 = 十六分音符 = 0.25 拍）；和弦写在音符前，例如 \"Am\" C2 D2 E2")
    lines = list(header)

    chord_by_pos = {}
    for pos_u, name, _sym in chords:
        chord_by_pos.setdefault(pos_u, []).append(name)
    ci_sorted = sorted(chord_by_pos)
    used_chord = set()

    for sec in sections:
        bars = int(sec.get("bars") or 0)
        sec_start = (int(sec.get("startBar") or 1) - 1) * bpb_u
        sec_end = sec_start + bars * bpb_u
        lines.append("")
        lines.append(f"% [{sec.get('id')}] role={sec.get('role')} bars={bars} energy={sec.get('energy')}")
        tokens = []
        words = []
        for bar in range(bars):
            bar_start = sec_start + bar * bpb_u
            bar_end = bar_start + bpb_u
            state = {}
            cursor = bar_start
            # 本小节里的旋律片段（含跨小节连音线拆段）
            segments = []
            for n in note_units:
                if n["start"] < bar_end and n["end"] > bar_start:
                    s = max(n["start"], bar_start)
                    e = min(n["end"], bar_end)
                    if e <= s:
                        continue
                    tie_in = n["start"] < bar_start
                    tie_out = n["end"] > bar_end
                    lyric = None if tie_in else n["char"]
                    segments.append({"start": s, "end": e, "pitch": n["pitch"],
                                     "lyric": lyric, "tie_out": tie_out})
            seg_map = {}
            for seg in segments:
                seg_map.setdefault(seg["start"], []).append(seg)
            for lst in seg_map.values():
                lst.sort(key=lambda s: (-s["end"], s["pitch"]))
            # 本小节和弦位置（绝对单位）
            local_chords = sorted(p for p in ci_sorted if bar_start <= p < bar_end)
            chord_i = 0
            while cursor < bar_end:
                while chord_i < len(local_chords) and local_chords[chord_i] <= cursor:
                    pos = local_chords[chord_i]
                    if pos not in used_chord:
                        for name in chord_by_pos[pos]:
                            tokens.append(f'"{name}"')
                        used_chord.add(pos)
                    chord_i += 1
                if cursor in seg_map and seg_map[cursor]:
                    seg = seg_map[cursor].pop(0)
                    seg_end = seg["end"]
                    tie_out = bool(seg["tie_out"])
                    # 长音跨过和弦变化：拆成连音线两段，让和弦贴准拍点
                    next_chord = None
                    for p in local_chords:
                        if p > cursor:
                            next_chord = p
                            break
                    if next_chord is not None and next_chord < seg_end:
                        seg_map.setdefault(next_chord, []).insert(0, {
                            "start": next_chord, "end": seg_end, "pitch": seg["pitch"],
                            "lyric": None, "tie_out": tie_out})
                        seg_end = next_chord
                        tie_out = True
                    units = max(1, seg_end - cursor)
                    tok = _abc_pitch(seg["pitch"], fifths, state) + _units(units)
                    if tie_out:
                        tok += "-"
                    tokens.append(tok)
                    words.append(seg["lyric"] if seg["lyric"] else "*")
                    cursor = seg_end
                    continue
                # 找下一个事件
                nxt = bar_end
                pending_starts = [s for s in seg_map if s >= cursor and seg_map[s]]
                if pending_starts:
                    nxt = min(nxt, min(pending_starts))
                if chord_i < len(local_chords):
                    nxt = min(nxt, local_chords[chord_i])
                if nxt <= cursor:
                    nxt = cursor + 1
                nxt = min(nxt, bar_end)
                gap = nxt - cursor
                if gap > 0:
                    tokens.append("z" + _units(gap))
                    cursor = nxt
            tokens.append("|")
        lines.append(" ".join(tokens))
        if include_lyrics and any(w != "*" for w in words):
            lines.append("w: " + " ".join(words))
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- 解析

_DUR_RE = re.compile(r"^(\d*)(/{1,2})(\d*)$")
_NUM_RE = re.compile(r"^\d+$")


def _factor(spec):
    """ABC 时值修饰 -> Fraction 倍率。"" "=1, /2, //, 3/2, 2。"""
    spec = (spec or "").strip()
    if not spec:
        return Fraction(1)
    if _NUM_RE.match(spec):
        return Fraction(int(spec))
    m = _DUR_RE.match(spec)
    if m:
        num = int(m.group(1)) if m.group(1) else 1
        den = int(m.group(3)) if m.group(3) else 2
        if m.group(2) == "//":
            den *= 2
        if den == 0:
            raise ValueError(f"非法时值: {spec}")
        return Fraction(num, den)
    raise ValueError(f"无法识别的时值修饰: {spec}")


def _parse_abc_key(text):
    s = (text or "").strip()
    m = re.match(r"^([A-Ga-g])([#b]?)\s*(m|min|minor|maj|major)?", s)
    if not m:
        raise ValueError(f"无法识别的 ABC 调号: {text}")
    tok = m.group(1) + (m.group(2) or "")
    if m.group(3) and m.group(3).lower().startswith("m") and not m.group(3).lower().startswith("maj"):
        tok += "m"
    return parse_key(tok)


def parse_abc(text):
    """解析 ABC 文本 -> 音符/和弦（拍为单位的浮点数）+ 头部信息。

    支持：<X,T,M,L,Q,K> 头字段；^ ^^ _ __ = 变音；' , 八度；2 /2 3/2 时值；
    z 休止；- 连音线；> < 附点节奏；"和弦名"；行尾小节线；w: 歌词行（忽略，
    歌词由工程里的 lyrics 提供）。
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("ABC 乐谱为空")
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    header = {"M": "4/4", "L": "1/8"}
    body_parts = []
    body_started = False
    for ln in raw_lines:
        stripped = ln.strip()
        if not body_started:
            if not stripped or stripped.startswith("%"):
                continue
            m = re.match(r"^([A-Za-z]):\s*(.*)$", stripped)
            if m:
                field, val = m.group(1), m.group(2).split("%")[0].strip()
                header[field] = val
                if field == "K":
                    body_started = True
                continue
            body_started = True
        body_parts.append(ln)
    if "K" not in header:
        raise ValueError("ABC 缺少 K: 调号头字段")
    key = _parse_abc_key(header["K"])
    meter = header.get("M") or "4/4"
    m = re.match(r"^(\d+)\s*/\s*(\d+)$", meter.strip())
    if not m:
        raise ValueError(f"无法识别的拍号 M:{meter}")
    meter_pair = (int(m.group(1)), int(m.group(2)))
    ltext = (header.get("L") or "1/8").strip()
    lm = re.match(r"^(\d+)\s*/\s*(\d+)$", ltext)
    if not lm:
        raise ValueError(f"无法识别的默认时值 L:{ltext}")
    unit_beats = Fraction(4 * int(lm.group(1)), int(lm.group(2)))
    key_sig = _key_signature(key_fifths(key))

    body = "\n".join(body_parts)
    i, n = 0, len(body)
    pos = Fraction(0)             # 以 L 单位计的位置
    bar_acc = {}
    events = []
    chords = []
    warnings = []
    tie_pending = False
    next_mul = Fraction(1)
    last_written = Fraction(0)

    def skip_line(idx):
        j = body.find("\n", idx)
        return n if j < 0 else j + 1

    while i < n:
        ch = body[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "%":
            i = skip_line(i)
            continue
        if body.startswith("w:", i) or body.startswith("W:", i):
            i = skip_line(i)
            continue
        if ch == '"':
            j = body.find('"', i + 1)
            if j < 0:
                raise ValueError("和弦标记缺少收尾引号")
            raw = body[i + 1:j].strip()
            try:
                sym = _normalize_chord(raw, key)
                if sym:
                    chords.append({"beat": float(pos * unit_beats), "symbol": sym, "raw": raw})
            except Exception as exc:
                warnings.append(f"忽略无法识别的和弦 {raw}: {exc}")
            i = j + 1
            continue
        if ch in "|:]":
            bar_acc = {}
            i += 1
            continue
        if ch == "[":
            j = body.find("]", i)
            if j < 0:
                raise ValueError("方括号未闭合")
            inner = body[i + 1:j].strip()
            fm = re.match(r"^([A-Za-z]):\s*(.*)$", inner)
            if fm:
                if fm.group(1) == "L":
                    mm = re.match(r"^(\d+)\s*/\s*(\d+)$", fm.group(2).strip())
                    if mm:
                        unit_beats = Fraction(4 * int(mm.group(1)), int(mm.group(2)))
                elif fm.group(1) == "K":
                    k2 = _parse_abc_key(fm.group(2))
                    if k2["pc"] != key["pc"] or k2["mode"] != key["mode"]:
                        warnings.append("行内换调暂不改变工程调性，仍按头部调号解析")
                i = j + 1
                continue
            raise ValueError("暂不支持 ABC 和弦音符 [..]；主旋律请写成单音，例如 C2 E2 G2")
        if ch in "{}!":
            close = {"{": "}", "!": "!"}[ch]
            j = body.find(close, i + 1)
            i = j + 1 if j >= 0 else n
            continue
        if ch in "~.HLMOPSTuv":
            i += 1
            continue
        if ch in "^_=":
            pass  # 落到音符解析
        if ch in "-":
            if events:
                tie_pending = True
            i += 1
            continue
        if ch in "><":
            if events and not tie_pending:
                last = events[-1]
                old = last_written if last_written > 0 else Fraction(last["dur_units"])
                if ch == ">":
                    last["dur_units"] = Fraction(last["dur_units"]) + old * Fraction(1, 2)
                    pos += old * Fraction(1, 2)
                    next_mul = Fraction(1, 2)
                else:
                    last["dur_units"] = max(Fraction(1, 16), Fraction(last["dur_units"]) - old * Fraction(1, 2))
                    pos -= old * Fraction(1, 2)
                    next_mul = Fraction(3, 2)
                last_written = Fraction(last["dur_units"])
                last["durBeats"] = float(Fraction(last["dur_units"]) * unit_beats)
            i += 1
            continue
        # 音符 / 休止
        nm = re.match(r"^(\^{1,2}|_{1,2}|=)?([A-Ga-g])([,\']*)(\d*(?:/{1,2}\d*)?)", body[i:])
        if nm:
            acc_tok, letter_raw, oct_mod, dur_spec = nm.groups()
            factor = _factor(dur_spec)
            letter = letter_raw.upper()
            octave = 4 if letter_raw.isupper() else 5
            octave -= oct_mod.count(",")
            octave += oct_mod.count("'")
            if acc_tok is None:
                acc = bar_acc.get((letter, octave), key_sig.get(letter, 0))
            elif acc_tok == "=":
                acc = 0
                bar_acc[(letter, octave)] = 0
            elif acc_tok.startswith("^"):
                acc = len(acc_tok)
                bar_acc[(letter, octave)] = acc
            else:
                acc = -len(acc_tok)
                bar_acc[(letter, octave)] = acc
            midi = (octave + 1) * 12 + PITCH[letter] + acc
            if not (0 <= midi <= 127):
                raise ValueError(f"音高超出 MIDI 范围: {letter_raw}{oct_mod}")
            dur_units = factor * next_mul
            next_mul = Fraction(1)
            if tie_pending and events:
                last = events[-1]
                last["dur_units"] = Fraction(last["dur_units"]) + dur_units
                last["durBeats"] = float(Fraction(last["dur_units"]) * unit_beats)
                tie_pending = False
                last_written = dur_units
            else:
                events.append({"pitch": midi, "start_units": pos, "dur_units": dur_units,
                               "startBeat": float(pos * unit_beats),
                               "durBeats": float(dur_units * unit_beats)})
                last_written = dur_units
            pos += dur_units
            i += nm.end()
            continue
        rm = re.match(r"^([zZxX])(\d*(?:/{1,2}\d*)?)", body[i:])
        if rm:
            factor = _factor(rm.group(2))
            if rm.group(1) in "xX":
                factor = Fraction(1)
            next_mul = Fraction(1)
            pos += factor * next_mul
            i += rm.end()
            continue
        raise ValueError(f"ABC 第 {body[:i].count(chr(10)) + 1} 个正文行附近有无法识别的字符: {ch!r}")

    notes_by_start = {}
    for ev in events:
        notes_by_start.setdefault(ev["startBeat"], []).append(ev)
    out_notes = []
    for ev in sorted(events, key=lambda e: (e["startBeat"], e["pitch"])):
        out_notes.append({"pitch": ev["pitch"], "startBeat": ev["startBeat"],
                          "durBeats": ev["durBeats"]})
    chords.sort(key=lambda c: c["beat"])
    return {
        "ok": True,
        "header": {k: header.get(k) for k in ("X", "T", "M", "L", "Q", "K")},
        "key": {"tonic": key["tonic"], "pc": key["pc"], "mode": key["mode"]},
        "meter": list(meter_pair),
        "unitBeats": float(unit_beats),
        "notes": out_notes,
        "chords": chords,
        "polyphony": int(max([len(v) for v in notes_by_start.values()] or [0])),
        "totalBeats": float(pos * unit_beats),
        "warnings": warnings,
    }


# ---------------------------------------------------------------- 写回工程

def active_score(project, base):
    """compose 入口：工程处于 ABC 模式时返回解析后的乐谱，否则 None。"""
    cfg = project.get("score") or {}
    if cfg.get("mode") != "abc":
        return None
    base = Path(base)
    if base.is_file():
        base = base.parent
    rel = cfg.get("file") or "score/score.abc"
    fp = base / rel
    if not fp.exists():
        raise ValueError("工程处于 ABC 乐谱模式，但找不到 score/score.abc；"
                         "用 music_score action=apply 写回，或 action=clear 切回自动编曲")
    parsed = parse_abc(fp.read_text(encoding="utf-8-sig"))
    parsed["file"] = str(fp)
    return parsed


def apply_chords_to_arr(project, arr, parsed):
    """把 ABC 里的和弦按拍点覆盖到 arr[section]["chords"]。返回覆盖数量。"""
    chords = parsed.get("chords") or []
    if not chords:
        return 0
    bpb = beats_per_bar(project)
    count = 0
    for sec in project.get("sections") or []:
        sid = sec.get("id")
        a = arr.get(sid)
        if not a:
            continue
        sec_start = (int(sec.get("startBar") or 1) - 1) * bpb
        sec_end = sec_start + int(sec.get("bars") or 0) * bpb
        local = []
        for c in chords:
            b = float(c["beat"])
            if sec_start - 1e-6 <= b < sec_end - 1e-6:
                rel = b - sec_start
                bar = int(rel // bpb + 1e-9)
                beat = round(rel - bar * bpb, 4)
                local.append((bar, beat, c["symbol"]))
        if not local:
            continue
        local.sort(key=lambda x: (x[0], x[1]))
        # 段落开头没有和弦标记时，用第一个和弦补齐
        if local[0][0] != 0 or local[0][1] > 1e-6:
            local.insert(0, (0, 0.0, local[0][2]))
        a["chords"] = local
        count += len(local)
    return count


def vocal_from_abc(project, parsed, lyrics):
    """按解析出的 ABC 主旋律构建 vocal 轨 (notes, meta)，歌词按音节依次落上。"""
    key = project.get("key") or "C"
    bpm = float(project.get("tempo") or 120)
    spb = 60.0 / bpm if bpm else 0.5
    bpb = float(beats_per_bar(project))
    parsed_notes = sorted(parsed.get("notes") or [], key=lambda e: (e["startBeat"], e["pitch"]))
    if not parsed_notes:
        return [], [], [], []
    sections = project.get("sections") or []

    def sec_of(beat):
        for sec in sections:
            st = (int(sec.get("startBar") or 1) - 1) * bpb
            if st - 1e-6 <= beat < st + int(sec.get("bars") or 0) * bpb - 1e-6:
                return sec
        return sections[-1] if sections else {"id": "s1", "startBar": 1}

    # 歌词音节表
    syl = []
    lines_iter = []
    for sec in (lyrics or {}).get("sections") or []:
        for ln in sec.get("lines") or []:
            text = ln.get("text") if isinstance(ln, dict) else str(ln)
            chars = syllables(text or "")
            lines_iter.append(text or "")
            syl.extend(chars)
    if not syl:
        syl = ["啊"] * len(parsed_notes)
    warnings = []
    if len(syl) < len(parsed_notes):
        warnings.append(f"歌词音节 {len(syl)} 个少于乐谱音符 {len(parsed_notes)} 个：多出的音符不唱词")
    if len(syl) > len(parsed_notes):
        warnings.append(f"歌词音节 {len(syl)} 个多于乐谱音符 {len(parsed_notes)} 个：多出的 {len(syl) - len(parsed_notes)} 个字没有音符")

    lead_notes, lead_meta = [], []
    for i, ev in enumerate(parsed_notes):
        beat = float(ev["startBeat"])
        dur_beats = float(ev["durBeats"])
        t = beat * spb
        dur = max(0.05, dur_beats * spb * 0.95)
        char = syl[i] if i < len(syl) else ""
        sec = sec_of(beat)
        pitch = int(clamp(int(ev["pitch"]), 0, 127))
        lead_notes.append((pitch, t, dur, 104))
        lead_meta.append({"char": char, "pitch": midi_to_note(pitch),
                          "start": round(t, 3), "duration": round(dur, 3),
                          "beat": round(beat, 3), "section": sec.get("id"),
                          "op": "abc", "line": 0, "contour": None})
    # 单音约束（SVS 会拒绝重叠）：沿用 melody._mono 的规则
    before = len(lead_notes)
    lead_notes = _mono(lead_notes, lead_meta)
    if len(lead_notes) != before:
        keep = {round(n[1], 3) for n in lead_notes}
        lead_meta = [m for m in lead_meta if round(m.get("start", -1), 3) in keep]
    parsed["_vocalWarnings"] = warnings
    return lead_notes, lead_meta, [], []


def apply_abc(project_path, text, compose=True, seed=None):
    """校验并把 ABC 写回工程；compose=True 时立刻按新乐谱重编。"""
    p = Path(project_path)
    if p.is_file():
        p = p.parent
    project = load_project(p)
    key = _as_key(project.get("key"))
    parsed = parse_abc(text)
    if parsed["key"]["pc"] != key["pc"] or parsed["key"]["mode"] != key["mode"]:
        raise ValueError(f"ABC 调号 K:{parsed['header'].get('K')} 与工程调性 {project.get('key')} 不一致；"
                         f"请改 K: 头字段，或在 plan 里改 key")
    pm = project.get("meter") or "4/4"
    mm = re.match(r"^(\d+)\s*/\s*(\d+)$", pm)
    if mm and (int(mm.group(1)), int(mm.group(2))) != tuple(parsed["meter"]):
        raise ValueError(f"ABC 拍号 M:{parsed['header'].get('M')} 与工程拍号 {pm} 不一致；"
                         f"请改 M: 头字段，或在 plan 里改 meter")
    total_beats = sum(int(s.get("bars") or 0) for s in project.get("sections") or []) * beats_per_bar(project)
    bpb = beats_per_bar(project)
    if parsed["totalBeats"] > total_beats + bpb + 1e-6:
        over = (parsed["totalBeats"] - total_beats) / bpb
        raise ValueError(f"ABC 乐谱长度 {parsed['totalBeats']:.2f} 拍超出工程 {total_beats:.2f} 拍约 {over:.1f} 小节；"
                         f"请在 plan 里增加小节，或删短乐谱")
    fp = p / "score" / "score.abc"
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(text.rstrip() + "\n", encoding="utf-8")
    project["score"] = {
        "mode": "abc", "file": "score/score.abc", "source": "user",
        "notes": len(parsed["notes"]), "chords": len(parsed["chords"]),
        "totalBeats": round(parsed["totalBeats"], 3), "polyphony": parsed["polyphony"],
        "warnings": parsed["warnings"], "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_project(p, project)
    res = {"ok": True, "project": str(p), "mode": "abc", "file": str(fp),
           "notes": len(parsed["notes"]), "chords": len(parsed["chords"]),
           "totalBeats": round(parsed["totalBeats"], 3),
           "keys": parsed["key"], "meter": parsed["meter"],
           "warnings": parsed["warnings"],
           "message": "ABC 已写回；再跑 music_compose 会按这份乐谱生成人声旋律与和弦"}
    if compose:
        from . import compose as compose_mod
        out = compose_mod.compose(p, seed=seed)
        res["compose"] = {"ok": out.get("ok"), "vocalNotes": out.get("vocalNotes"),
                          "durationSec": out.get("durationSec"),
                          "standard": (out.get("standard") or {}).get("summary")
                          if isinstance(out.get("standard"), dict) else None}
    return res


def score_action(project_path, args=None):
    """music_score 的引擎侧实现：get / apply / clear / status。"""
    args = args or {}
    action = (args.get("action") or args.get("op") or "get").lower()
    p = Path(project_path)
    if p.is_file():
        p = p.parent
    project = load_project(p)
    base = p
    cfg = project.get("score") or {}
    fp = base / "score" / "score.abc"
    if action in ("get", "export", "show", "read"):
        if cfg.get("mode") == "abc" and fp.exists():
            text = fp.read_text(encoding="utf-8-sig")
            source = "user"
        else:
            text = export_abc(project, base=base)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(text, encoding="utf-8")
            source = "generated"
        if args.get("output"):
            out = Path(args["output"])
            if not out.is_absolute():
                out = base / out
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
        return {"ok": True, "project": str(p), "mode": cfg.get("mode") or "auto",
                "source": source, "file": str(fp),
                "notes": (cfg.get("notes") if source == "user" else (cfg.get("notes") or None)),
                "abc": text,
                "hint": ("这份是旧谱（用户已 apply）；改完用 action=apply 写回再 compose"
                         if source == "generated" else
                         "当前按这份 ABC 渲染；改完重新 action=apply 并 compose")}
    if action in ("apply", "save", "set", "write"):
        text = args.get("text")
        file_arg = args.get("file")
        if not text and file_arg:
            f = Path(file_arg)
            if not f.is_absolute():
                f = base / f
            if not f.exists():
                raise ValueError(f"找不到 ABC 文件: {file_arg}")
            text = f.read_text(encoding="utf-8-sig")
        if not text:
            raise ValueError("需要 text（ABC 文本）或 file（ABC 文件路径）")
        return apply_abc(p, text, compose=bool(args.get("compose", True)),
                         seed=args.get("seed"))
    if action in ("clear", "auto", "reset"):
        project.pop("score", None)
        save_project(p, project)
        return {"ok": True, "project": str(p), "mode": "auto",
                "message": "已切回自动编曲；再跑 music_compose 会重新生成旋律与和弦"}
    if action in ("status", "info"):
        return {"ok": True, "project": str(p), "mode": cfg.get("mode") or "auto",
                "score": cfg, "file": str(fp), "exists": fp.exists()}
    raise ValueError(f"未知 action: {action}（可用 get/apply/clear/status）")
