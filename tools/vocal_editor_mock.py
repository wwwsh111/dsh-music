#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vocal_editor_mock.py — 只给 vocal_editor.html 自测用的假后端（标准库实现）。

真后端是 engine/music_engine/server.py（另一个 agent 在写），本文件不参与插件运行时。
它做的事：
  * GET  /vocal/editor?project=zuo   -> engine/music_engine/vocal_editor.html
  * GET  /v1/vocal/score?project=... -> CONTRACT §3 status + 整份 score
  * POST /v1/vocal/score             -> op 派发（set/remove/phoneme/param/curve/style/retake/undo ...）
                                        全部在内存里改，不写盘
  * POST /v1/vocal/render            -> 假 report（延迟 0.7 s，字段与真 report 一致，数值是编的）
  * GET  /v1/vocal/audio?project=&file= -> 静音 WAV（8k/mono/16bit，长度 = 乐谱时长）
  * GET  /v1/vocal/styles            -> 4 套风格 + 预设

乐谱来源：C:\\Users\\Administrator\\Music\\dsh-music\\zuo\\analysis\\vocal-align.json 的真实音符
（395 个），pinyin 用 pypinyin（venv 里有）；没有 pypinyin 时音素按字符哈希兜底生成。

启动：
    C:\\Users\\Administrator\\.local\\share\\dsh-music\\venv\\Scripts\\python.exe tools\\vocal_editor_mock.py
    python tools\\vocal_editor_mock.py 8771        # 换端口
"""

import io
import json
import math
import os
import re
import sys
import tempfile
import time
import traceback
import wave
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FIXTURE = os.environ.get("VOCAL_EDITOR_FIXTURE") or os.path.join(ROOT, "examples", "vocal-align.json")

# 页面位置：正式树里的 engine/music_engine/ 优先；也允许同目录 / 上级目录放一份便于自测
HTML_CANDIDATES = [
    os.environ.get("VOCAL_EDITOR_HTML") or "",
    os.path.join(ROOT, "engine", "music_engine", "vocal_editor.html"),
    os.path.join(ROOT, "vocal_editor.html"),
    os.path.join(HERE, "vocal_editor.html"),
]
HTML_PATH = next((p for p in HTML_CANDIDATES if p and os.path.exists(p)), HTML_CANDIDATES[1])

PORT = 8770
if len(sys.argv) > 1:
    try:
        PORT = int(sys.argv[1])
    except ValueError:
        pass

# ---------------------------------------------------------------- 参数表（CONTRACT §1.2）

DEFAULTS = {
    "breathiness": 0.55, "tension": 0.5, "dynamics": 0.55, "voicing": 0.75,
    "gender": 0.5, "formant": 0.5, "vibratoDepth": 0.5, "vibratoRate": 0.5,
    "vibratoDelay": 0.4, "scoop": 0.42, "portamento": 0.5, "legato": 0.5,
    "consonant": 0.5, "vowelOpen": 0.5, "vowelFront": 0.5, "attack": 0.5,
    "release": 0.5, "humanize": 0.5,
}
PARAM_KEYS = list(DEFAULTS.keys())
LANES = ["pitch"] + PARAM_KEYS

STYLES = [
    {"id": "natural", "name": "自然 Natural", "builtin": True,
     "params": {"breathiness": 0.55, "tension": 0.45, "dynamics": 0.55, "humanize": 0.5}},
    {"id": "ballad", "name": "抒情 Ballad", "builtin": True,
     "params": {"breathiness": 0.72, "tension": 0.34, "dynamics": 0.62, "vibratoDepth": 0.58}},
    {"id": "power", "name": "力量 Power", "builtin": True,
     "params": {"breathiness": 0.30, "tension": 0.78, "dynamics": 0.60, "consonant": 0.66}},
    {"id": "whisper", "name": "气声 Whisper", "builtin": True,
     "params": {"breathiness": 0.92, "tension": 0.22, "voicing": 0.38, "dynamics": 0.40}},
]
PRESETS = {"soft-a": {"breathiness": 0.8, "tension": 0.3}}

# ---------------------------------------------------------------- 拼音 / 音素

INITIALS = ["zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l", "g", "k",
            "h", "j", "q", "x", "r", "z", "c", "s", "y", "w"]
TONE_RE = re.compile(r"([1-5])$")

try:  # pypinyin 在引擎 venv 里有；没有就降级
    from pypinyin import lazy_pinyin

    def pinyin_of(text):
        if not text:
            return ""
        try:
            out = lazy_pinyin(text)
            return out[0] if out else ""
        except Exception:
            return ""
except Exception:  # pragma: no cover
    lazy_pinyin = None

    def pinyin_of(text):
        return ""


FALLBACK_INI = ["s", "sh", "x", "j", "q", "z", "h", "l", "m", "n", "d", "t", "g", "k", "b", "p"]
FALLBACK_FIN = ["an", "ang", "ong", "ing", "en", "ai", "ei", "ao", "ou", "iu", "u", "i", "a", "e", "o"]


def _hash32(s):
    h = 2166136261
    for ch in s:
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return h


def split_pinyin(py):
    """把 'xun4' 拆成 [('x','initial'), ('un','final')]，返回 (parts, tone)。"""
    py = (py or "").strip().lower()
    tone = 5
    m = TONE_RE.search(py)
    if m:
        tone = int(m.group(1))
        py = py[:m.start()]
    if not py:
        return [], tone

    ini = ""
    for c in INITIALS:
        if py.startswith(c) and len(py) > len(c):
            ini = c
            break
    fin = py[len(ini):]
    coda = ""
    if fin.endswith("ng") and len(fin) > 2:
        coda, fin = "ng", fin[:-2]
    elif fin.endswith("n") and len(fin) > 1:
        coda, fin = "n", fin[:-1]

    parts = []
    if ini:
        parts.append({"sym": ini, "type": "initial"})
    if fin:
        parts.append({"sym": fin, "type": "final"})
    if coda:
        parts.append({"sym": coda, "type": "coda"})
    return (parts or [{"sym": py, "type": "final"}]), tone


WEIGHT = {"initial": 0.32, "final": 0.56, "coda": 0.20}


def normalized(parts):
    """把音素 dur 归一化到总和 1.0（CONTRACT §2 W1 phonemize）。"""
    if not parts:
        return parts
    ws = [max(0.02, WEIGHT.get(p["type"], 0.3)) for p in parts]
    s = sum(ws)
    out = []
    for p, w in zip(parts, ws):
        out.append({"sym": p["sym"], "type": p["type"], "dur": round(w / s, 4),
                    "lock": bool(p.get("lock", False)), "gain": float(p.get("gain", 1.0))})
    diff = round(1.0 - sum(p["dur"] for p in out), 4)  # 修掉舍入误差
    out[-1]["dur"] = round(out[-1]["dur"] + diff, 4)
    return out


def phonemize(lyric, pinyin):
    parts, tone = split_pinyin(pinyin)
    if not parts:
        h = _hash32(lyric or "a")
        parts = [{"sym": FALLBACK_INI[h % len(FALLBACK_INI)], "type": "initial"},
                 {"sym": FALLBACK_FIN[(h >> 8) % len(FALLBACK_FIN)], "type": "final"}]
    return normalized(parts), tone


# ---------------------------------------------------------------- fixture -> score

PITCH_RE = re.compile(r"^([A-G])([#b]?)(-?\d+)$")
PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def midi_of(name):
    m = PITCH_RE.match(str(name or "C4").strip())
    if not m:
        return 60
    base = PC[m.group(1)]
    acc = 1 if m.group(2) == "#" else (-1 if m.group(2) == "b" else 0)
    return 12 * (int(m.group(3)) + 1) + base + acc


def synth_notes():
    """fixture 缺失时的兜底：一段像样的旋律，保证页面不空。"""
    seq = [64, 67, 69, 71, 72, 71, 69, 67, 64, 66, 67, 69, 71, 69, 67, 64]
    lyric = "计计划划写写满满三三页页纸纸还还停停在在第第"
    out = []
    t = 2.0
    for i in range(24):
        m = seq[i % 16]
        out.append({"char": lyric[i % len(lyric)], "pitch": "C%d" % (4 + (m - 60) // 12),
                    "start": round(t, 3), "duration": 0.42, "beat": 0,
                    "section": "verse", "op": "", "line": i // 8, "contour": ""})
        t += 0.62
    return out


def build_score():
    raw = []
    try:
        with io.open(FIXTURE, "r", encoding="utf-8") as f:
            raw = json.load(f).get("notes") or []
    except Exception as exc:
        print("[mock] fixture 读取失败：%s" % exc)
    if not raw:
        raw = synth_notes()

    notes = []
    for i, n in enumerate(raw):
        lyric = (n.get("char") or "").strip()
        pinyin = pinyin_of(lyric)
        phs, tone = phonemize(lyric, pinyin)
        notes.append({
            "id": "n%04d" % (i + 1),
            "start": round(float(n.get("start") or 0.0), 3),
            "dur": round(max(0.03, float(n.get("duration") or 0.2)), 3),
            "midi": midi_of(n.get("pitch")),
            "lyric": lyric,
            "pinyin": pinyin,
            "tone": tone,
            "phonemes": phs,
            "params": {},
            "seed": 0,
            "section": n.get("section") or "",
            "line": int(n.get("line") or 0),
        })
    notes.sort(key=lambda x: x["start"])

    duration = max((n["start"] + n["dur"]) for n in notes) if notes else 0.0

    pitch, breath = [], []
    t = 0.0
    while t < duration:
        pitch.append({"t": round(t, 2),
                      "v": round(26 * math.sin(t * 0.72) + 11 * math.sin(t * 2.31 + 1.2), 1)})
        breath.append({"t": round(t, 2),
                       "v": round(min(0.97, max(0.03, 0.55 + 0.26 * math.sin(t * 0.41 + 0.8))), 3)})
        t += 1.0

    return {
        "version": 1,
        "revision": 1,
        "updated": datetime.now().isoformat(timespec="seconds"),
        "source": {
            "vocal": "audio/vocal/vocal-lead-v1.wav",
            "alignment": "analysis/vocal-align.json",
            "score": "midi/vocal.mid",
            "sampleRate": 48000,
        },
        "tempo": 148.0,
        "meter": "4/4",
        "key": "E minor",
        "voice": "feiyu",
        "language": "zh",
        "style": {"id": "natural", "amount": 0.7, "blend": []},
        "params": dict(DEFAULTS),
        "paramsPerNote": True,
        "notes": notes,
        "curves": {"pitch": pitch, "breathiness": breath},
        "presets": dict(PRESETS),
        "history": [{"op": "build", "at": datetime.now().isoformat(timespec="seconds"),
                     "summary": "mock fixture"}],
    }


# ---------------------------------------------------------------- 内存状态与 op 派发

STATE = {"score": None, "snapshots": [], "renderSeq": 0}


def score():
    if STATE["score"] is None:
        STATE["score"] = build_score()
    return STATE["score"]


def snapshot(sc):
    STATE["snapshots"].append(json.loads(json.dumps(sc)))
    del STATE["snapshots"][:-10]


def touch(sc, op, summary=""):
    sc["revision"] = int(sc.get("revision") or 0) + 1
    sc["updated"] = datetime.now().isoformat(timespec="seconds")
    sc.setdefault("history", []).append({"op": op, "at": sc["updated"], "summary": summary})


def _ids(body):
    ids = body.get("ids")
    if ids is None and body.get("id") is not None:
        ids = [body["id"]]
    return list(ids or [])


def duration_of(sc):
    return round(max([n["start"] + n["dur"] for n in sc.get("notes", [])] or [0.0]), 3)


def split_pair(phs, index, ratio):
    """把第 index 与 index+1 个音素的合计时长按 ratio 重新分配。"""
    if index < 0 or index + 1 >= len(phs):
        return
    a, b = phs[index], phs[index + 1]
    if a.get("lock"):
        return
    total = a["dur"] + b["dur"]
    r = min(0.95, max(0.05, float(ratio)))
    a["dur"] = round(total * r, 4)
    b["dur"] = round(total - a["dur"], 4)


def op_phoneme(sc, body):
    action = (body.get("action") or "").strip()
    ids = _ids(body)
    targets = [n for n in sc["notes"] if (not ids or n["id"] in ids)]
    index = int(body.get("index") or 0)
    ratio = body.get("ratio")
    count = 0
    for n in targets:
        phs = n.get("phonemes") or []
        if not phs:
            continue
        if action == "reshape":
            if ratio is None:
                continue
            k = min(max(index, 0), max(len(phs) - 2, 0))
            split_pair(phs, k, float(ratio))
            count += 1
        elif action == "lock":
            idx = min(max(index, 0), len(phs) - 1)
            phs[idx]["lock"] = bool(body.get("lock", True))
            count += 1
        elif action == "gain":
            idx = min(max(index, 0), len(phs) - 1)
            phs[idx]["gain"] = round(max(0.0, min(4.0, float(body.get("gain", 1.0)))), 3)
            count += 1
        elif action == "reset":
            phs2, _ = phonemize(n.get("lyric", ""), n.get("pinyin", ""))
            for a, b in zip(phs, phs2):
                a["dur"] = b["dur"]
                a["gain"] = 1.0
            n["phonemes"] = phs
            count += 1
        elif action == "split":
            idx = min(max(index, 0), len(phs) - 1)
            a = phs[idx]
            if a["dur"] > 0.08:
                half = round(a["dur"] / 2, 4)
                a["dur"] = half
                phs.insert(idx + 1, {"sym": a["sym"] + "·", "type": a["type"],
                                     "dur": half, "lock": False, "gain": 1.0})
                count += 1
        elif action == "merge":
            if 0 <= index < len(phs) - 1:
                a, b = phs[index], phs[index + 1]
                a["dur"] = round(a["dur"] + b["dur"], 4)
                a["sym"] = a["sym"] + b["sym"]
                del phs[index + 1]
                count += 1
    return {"ok": True, "changed": count}


def op_curve(sc, body):
    lane = body.get("lane") or "pitch"
    if lane not in LANES:
        raise ValueError("未知 lane: %s" % lane)
    action = body.get("action") or "list"
    curves = sc.setdefault("curves", {})
    pts = curves.setdefault(lane, [])
    if action == "list":
        return {"ok": True, "lane": lane, "points": pts}
    if action == "add":
        add = body.get("points") or [{"t": body.get("t"), "v": body.get("v")}]
        for p in add:
            if p.get("t") is None or p.get("v") is None:
                continue
            pts.append({"t": round(float(p["t"]), 3), "v": round(float(p["v"]), 3)})
    elif action == "set":
        if body.get("points") is not None:
            pts[:] = [{"t": round(float(p["t"]), 3), "v": round(float(p["v"]), 3)}
                      for p in body["points"] if p.get("t") is not None]
        else:
            t = float(body.get("t"))
            for p in pts:
                if abs(p["t"] - t) < 1e-6:
                    p["v"] = round(float(body.get("v")), 3)
    elif action == "remove":
        t = body.get("t")
        if t is None:
            raise ValueError("remove 需要 t")
        pts[:] = [p for p in pts if abs(p["t"] - float(t)) > 1e-6]
    elif action == "clear":
        pts[:] = []
    elif action == "smooth":
        if len(pts) >= 3:
            src = [p["v"] for p in pts]
            for i in range(1, len(pts) - 1):
                pts[i]["v"] = round((src[i - 1] + 2 * src[i] + src[i + 1]) / 4.0, 3)
        elif len(pts) == 2:
            pts[0]["v"] = pts[1]["v"] = round((pts[0]["v"] + pts[1]["v"]) / 2, 3)
    elif action == "scale":
        f = float(body.get("factor") or 1.0)
        for p in pts:
            p["v"] = round(p["v"] * f, 3)
    else:
        raise ValueError("未知 curve action: %s" % action)
    pts.sort(key=lambda p: p["t"])
    curves[lane] = pts
    return {"ok": True, "lane": lane, "points": pts}


def dispatch(body):
    sc = score()
    op = (body.get("op") or "").strip()

    if op == "status":
        pass
    elif op == "build":
        if body.get("force"):
            snapshot(sc)
            STATE["score"] = build_score()
            sc = STATE["score"]
            touch(sc, "build", "force")
    elif op == "get":
        return {"ok": True, "score": sc}
    elif op == "set":
        snapshot(sc)
        ids = _ids(body)
        fields = body.get("fields") or {}
        allowed = {"start", "dur", "midi", "lyric", "pinyin", "section", "line",
                   "seed", "phonemes", "params"}
        for n in sc["notes"]:
            if ids and n["id"] not in ids:
                continue
            for k, v in fields.items():
                if k not in allowed or v is None:
                    continue
                if k == "start":
                    v = round(float(v), 3)
                    if v < 0:
                        raise ValueError("start 不能为负：%s" % v)
                if k == "dur":
                    v = round(float(v), 3)
                    if v < 0.02:
                        raise ValueError("dur 必须 > 0.02：%s" % v)
                if k == "midi":
                    v = int(round(float(v)))
                    if not 0 <= v <= 127:
                        raise ValueError("midi 必须在 0..127：%s" % v)
                if k == "lyric":
                    v = str(v)
                    n["pinyin"] = pinyin_of(v)
                    phs, tone = phonemize(v, n["pinyin"])
                    n["tone"] = tone
                    old = n.get("phonemes") or []
                    for i, p in enumerate(phs):  # 保留已锁定音素的时长
                        if i < len(old) and old[i].get("lock"):
                            p["dur"] = old[i]["dur"]
                            p["lock"] = True
                    n["phonemes"] = phs
                n[k] = v
        sc["notes"].sort(key=lambda x: x["start"])
        touch(sc, "set", ",".join("%s=%s" % (k, v) for k, v in fields.items())[:80])
    elif op == "add":
        snapshot(sc)
        src = body.get("note") or {}
        nid = "n%d" % (len(sc["notes"]) + 1)
        while any(n["id"] == nid for n in sc["notes"]):
            nid += "x"
        lyric = str(src.get("lyric") or "a")
        py = src.get("pinyin") or pinyin_of(lyric)
        phs, tone = phonemize(lyric, py)
        sc["notes"].append({
            "id": nid, "start": round(float(src.get("start") or 0.0), 3),
            "dur": round(max(0.03, float(src.get("dur") or 0.3)), 3),
            "midi": int(src.get("midi") or 60), "lyric": lyric, "pinyin": py, "tone": tone,
            "phonemes": phs, "params": {}, "seed": 0,
            "section": src.get("section") or "", "line": int(src.get("line") or 0),
        })
        sc["notes"].sort(key=lambda x: x["start"])
        touch(sc, "add", nid)
    elif op == "remove":
        snapshot(sc)
        ids = set(_ids(body))
        sc["notes"] = [n for n in sc["notes"] if n["id"] not in ids]
        touch(sc, "remove", "%d notes" % len(ids))
    elif op == "phoneme":
        snapshot(sc)
        res = op_phoneme(sc, body)
        touch(sc, "phoneme", "%s -> %s" % (body.get("action"), res.get("changed")))
    elif op == "param":
        snapshot(sc)
        ids = set(_ids(body))
        params = body.get("params") or {}
        allowed = set(PARAM_KEYS)
        for n in sc["notes"]:
            if ids and n["id"] not in ids:
                continue
            np = n.get("params") or {}
            for k, v in params.items():
                if k not in allowed:
                    continue
                if v is None:
                    np.pop(k, None)
                else:
                    np[k] = round(max(0.0, min(1.0, float(v))), 4)
            n["params"] = np
        touch(sc, "param", ",".join(sorted(params)))
    elif op == "curve":
        snapshot(sc)
        res = op_curve(sc, body)
        touch(sc, "curve", "%s/%s" % (body.get("lane"), body.get("action")))
        return {"ok": True, "revision": sc["revision"], "curve": res}
    elif op == "style":
        snapshot(sc)
        if body.get("id"):
            sc["style"]["id"] = body["id"]
            if body.get("amount") is not None:
                sc["style"]["amount"] = round(max(0.0, min(1.0, float(body["amount"]))), 3)
            if body.get("blend") is not None:
                sc["style"]["blend"] = body["blend"]
        if body.get("save"):
            sc.setdefault("presets", {})[str(body["save"])] = dict(sc["params"])
        touch(sc, "style", json.dumps(sc["style"], ensure_ascii=False))
    elif op == "retake":
        snapshot(sc)
        ids = set(_ids(body))
        for n in sc["notes"]:
            if not ids or n["id"] in ids:
                n["seed"] = int(n.get("seed") or 0) + 1
        touch(sc, "retake", "seed+1")
    elif op == "undo":
        if STATE["snapshots"]:
            prev = STATE["snapshots"].pop()
            prev["revision"] = max(int(prev.get("revision") or 1), sc["revision"]) + 1
            prev["updated"] = datetime.now().isoformat(timespec="seconds")
            STATE["score"] = prev
            sc = STATE["score"]
            touch(sc, "undo", "restored")
        else:
            return {"ok": False, "error": "没有可撤销的历史（mock 只留最近 10 份）"}
    elif op == "export":
        path = body.get("path")
        if not path:
            raise ValueError("export 需要 path")
        with io.open(path, "w", encoding="utf-8") as f:
            json.dump(sc, f, ensure_ascii=False, indent=1)
        return {"ok": True, "path": path}
    elif op == "import":
        path = body.get("path")
        if not path or not os.path.exists(path):
            raise ValueError("import 需要存在的 path")
        snapshot(sc)
        with io.open(path, "r", encoding="utf-8") as f:
            STATE["score"] = json.load(f)
        sc = STATE["score"]
        touch(sc, "import", path)
    else:
        raise ValueError("未知 op: %r" % op)

    return status_of(sc)


def status_of(sc):
    notes = sc.get("notes", [])
    return {
        "ok": True,
        "project": "zuo",
        "revision": sc.get("revision"),
        "notes": len(notes),
        "phonemes": sum(len(n.get("phonemes") or []) for n in notes),
        "duration": duration_of(sc),
        "tempo": sc.get("tempo"),
        "style": sc.get("style"),
        "source": sc.get("source"),
        "hasAudio": True,
        "score": sc,
    }


# ---------------------------------------------------------------- 静音 WAV

def silent_wav(duration):
    duration = max(1.0, min(400.0, float(duration or 1.0)))
    path = os.path.join(tempfile.gettempdir(), "vocal-editor-mock-%ds.wav" % int(round(duration)))
    if os.path.exists(path) and os.path.getsize(path) > 44:
        return path
    sr = 8000
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        left = int(sr * duration)
        chunk = b"\x00\x00" * min(sr, left)
        while left > 0:
            k = min(sr, left)
            w.writeframes(b"\x00\x00" * k)
            left -= k
    return path


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "VocalEditorMock/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        msg = fmt % args
        if " 200 " not in msg:  # 只打印非 200，别把终端刷满
            sys.stderr.write("[mock] %s %s\n" % (self.address_string(), msg))

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code, obj):
        self._send(code, obj)

    # -- GET ------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        try:
            if path in ("/", "/vocal/editor", "/vocal/editor/"):
                if not os.path.exists(HTML_PATH):
                    return self._send(500, {"ok": False, "error": "找不到 %s" % HTML_PATH})
                with io.open(HTML_PATH, "r", encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/v1/vocal/score":
                return self._json(200, status_of(score()))
            if path == "/v1/vocal/styles":
                return self._json(200, {"ok": True, "styles": STYLES, "presets": PRESETS})
            if path == "/v1/vocal/audio":
                with open(silent_wav(duration_of(score())), "rb") as f:
                    data = f.read()
                return self._send(200, data, "audio/wav")
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            return self._json(404, {"ok": False, "error": "mock 没有这个路由: %s" % path})
        except Exception as exc:
            traceback.print_exc()
            return self._json(500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})

    # -- POST -----------------------------------------------------
    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception as exc:
            return self._json(400, {"ok": False, "error": "body 不是 JSON: %s" % exc})

        try:
            if u.path == "/v1/vocal/score":
                res = dispatch(body)
                return self._json(200 if res.get("ok") else 400, res)
            if u.path == "/v1/vocal/render":
                return self._json(200, fake_render(body))
            return self._json(404, {"ok": False, "error": "mock 没有这个路由: %s" % u.path})
        except Exception as exc:
            return self._json(400, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def fake_render(body):
    """假渲染：等 0.7 s，返回字段齐全但数值是编的 report（页面只吃字段名）。"""
    sc = score()
    STATE["renderSeq"] += 1
    seq = STATE["renderSeq"]
    time.sleep(0.7)
    mode = body.get("mode") or "both"
    fmt = (body.get("format") or "wav").lower()
    bit = int(body.get("bitDepth") or 24)
    tag = body.get("tag") or ("mock%d" % seq)
    # 真后端返回的是绝对路径（Windows 反斜杠）；project 是绝对路径时也照样拼，用来测页面的 relFile()
    proj = str(body.get("project") or "")
    base = ""
    if proj and (":" in proj or proj.startswith("/") or "\\" in proj):
        base = proj.rstrip("\\/") + "\\"
    files = []
    if mode in ("dry", "both"):
        files.append("%saudio\\vocal\\vocal-edit-dry-%s.%s" % (base, tag, fmt))
    if mode in ("mix", "both"):
        files.append("%saudio\\vocal\\vocal-edit-mix-%s.%s" % (base, tag, fmt))
    report = {
        "ok": True,
        "project": proj or "zuo",
        "mode": mode, "format": fmt, "bitDepth": bit,
        "preview": bool(body.get("preview")),
        "tag": tag,
        "files": files,
        "file": files[-1] if files else "",
        "notes": len(sc.get("notes", [])),
        "duration": duration_of(sc),
        "lufs": round(-14.6 + 0.3 * math.sin(seq), 2),
        "peakDb": -1.2,
        "pitchCents": {"median": 6.4, "p90": 17.8, "max": 41.2},
        "onsetMs": {"median": 21.0, "p90": 48.0},
        "aperiodicity": 0.31,
        "phonemeShiftMs": {"count": 37, "median": 12.5},
        "paramsUsed": dict(DEFAULTS),
        "seed": 0,
        "elapsedSec": 0.7,
        "frameMs": 10,
        "mock": True,
    }
    return {"ok": True, "report": report, "files": files, "file": report["file"],
            "dry": files[0] if mode in ("dry", "both") else None,
            "mix": files[-1] if mode in ("mix", "both") else None}


def main():
    if not os.path.exists(HTML_PATH):
        print("[mock] 警告：%s 还不存在" % HTML_PATH)
    if not os.path.exists(FIXTURE):
        print("[mock] 警告：fixture 不存在，用兜底旋律：%s" % FIXTURE)
    print("[mock] vocal editor mock -> http://127.0.0.1:%d/vocal/editor?project=zuo" % PORT)
    print("[mock] html: %s" % HTML_PATH)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[mock] bye")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
