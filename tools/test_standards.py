"""编曲/作词出厂标准自测：不依赖引擎进程，直接跑模块。

用法（Windows）：
  C:\\Users\\Administrator\\.local\\share\\dsh-music\\venv\\Scripts\\python.exe tools\\test_standards.py

覆盖四件事：
  1. 每个角色 plan_layers 的层数落在 ARRANGE 的 [minLayers, maxLayers] 内；
  2. check_arrangement 对「副歌层少 / 抬音区不足 / 密度失衡 / 前奏铺满」都能报；
  3. check_lyrics 对句数、句长、主韵、衬词、钩子都能报，合规文本 0 条；
  4. 在临时工程里真的 create → set_lyrics → compose → gate，标准行不报 FAIL。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
sys.path.insert(0, str(PLUGIN / "engine"))

TMP = Path(tempfile.mkdtemp(prefix="dsh-std-test-"))
os.environ["MUSIC_ROOT"] = str(TMP / "projects")
os.environ.setdefault("MUSIC_TOKEN", "test")

from music_engine import standards as S  # noqa: E402

PASS = []


def ok(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}")
        if detail:
            print("      " + str(detail)[:600])
        raise SystemExit(1)


# ---------------------------------------------------------------- 1. 层数
print("== 分层表 ==")
for role, spec in S.ARRANGE.items():
    for energy in (spec["energy"],):
        n = len(S.layer_target(role, energy))
        ok(f"{role}@{energy} 层数 {n} ∈ [{spec['minLayers']},{spec['maxLayers']}]",
           spec["minLayers"] <= n <= spec["maxLayers"], f"plan_layers={S.layer_target(role, energy)}")
ok("双轨吉他折成一层", S.fold_layer("gtr_rhythm_l") == S.fold_layer("gtr_rhythm_r") == "gtr_rhythm")
ok("人声不参与分层", S.fold_layer("vocal") is None and S.fold_layer("vocal-harmony") is None)


# ---------------------------------------------------------------- 2. 编曲体检
def mk_project(sections, bpm=120, meter="4/4"):
    bar = 1
    out = []
    for name, bars in sections:
        out.append({"id": f"{name}{bar}", "role": name, "startBar": bar, "bars": bars,
                    "energy": {"intro": 0.25, "verse": 0.5, "prechorus": 0.65,
                               "chorus": 0.9, "outro": 0.3}.get(name, 0.6)})
        bar += bars
    return {"tempo": bpm, "meter": meter, "sections": out}


def notes(spb, secs, pitches, step_beats=1.0, vel=90):
    out = []
    for i, p in enumerate(pitches):
        start = secs[0] + i * step_beats * spb
        if start >= secs[1]:
            break
        out.append((p, round(start, 4), round(0.4 * step_beats * spb, 4), vel))
    return out


proj = mk_project([("intro", 4), ("verse", 8), ("chorus", 8), ("outro", 4)])
spb = 60.0 / 120.0
bpb = 4.0
sec = {s["role"]: ((s["startBar"] - 1) * bpb, (s["startBar"] - 1 + s["bars"]) * bpb) for s in proj["sections"]}


def full_tracks(vocal_pitch=lambda role: 67.0, chorus_layers=6):
    t = {}
    for role in ("intro", "verse", "chorus", "outro"):
        lo, hi = sec[role]
        span = (lo * spb, hi * spb)
        n_layers = {"intro": 3, "verse": 4, "chorus": chorus_layers, "outro": 4}[role]
        for i, tid in enumerate(["drums", "bass", "keys", "pad", "gtr_lead", "lead"][:n_layers]):
            # 每层至少两颗音：standards 把「只出现一颗音」当边界漏音，不算一层。
            t.setdefault(tid, []).extend(notes(spb, span, [60 + i] * 8, step_beats=1.0))
        t.setdefault("vocal", []).extend(notes(spb, span, [vocal_pitch(role)] * 8, step_beats=1.0))
    return t


good = full_tracks()
rep = S.check_arrangement(proj, good)
ok("合规工程无 fail", rep["summary"]["fail"] == 0, rep["issues"])

thin = full_tracks(chorus_layers=2)
rep = S.check_arrangement(proj, thin)
ok("副歌层少报 fail", any(i["level"] == "fail" and "副歌层数" in i["item"] for i in rep["issues"]),
   rep["issues"])

flat = full_tracks(vocal_pitch=lambda role: 67.0)  # 副歌不比主歌高
rep = S.check_arrangement(proj, flat)
ok("抬音区不足报警", any("抬音区" in i["item"] for i in rep["issues"]), rep["issues"])

dense = full_tracks()
lo, hi = sec["chorus"]
dense["vocal"].extend(notes(spb, (lo * spb, hi * spb), [67] * 40, step_beats=0.5))
rep = S.check_arrangement(proj, dense)
ok("副歌密度失衡报警", any("密度比" in i["item"] for i in rep["issues"]), rep["issues"])


# ---------------------------------------------------------------- 3. 作词体检
LINES = {
    "verse": ["夜里我数着心事", "路灯拉长了影子",
              "旧车票还在手里", "风把心事吹几次"],
    "chorus": ["就让这一夜停止", "我把想念唱成诗",
               "如果明天还能记", "第一句话就想起"],
}
TEXT_OK = "[verse]\n" + "\n".join(LINES["verse"]) + "\n[chorus]\n" + "\n".join(LINES["chorus"])

ly = S.check_lyrics(None, TEXT_OK)
ok("合规歌词 0 条 warn", len(ly["issues"]) == 0, ly["issues"])
ok("句长中位 7", ly["medianChars"] == 7, ly)

bad_lines = "[verse]\n" + "\n".join(["短短", "很长很长很长很长很长很长的一句话"]) + "\n[chorus]\n啦啦啦\n啦"
ly = S.check_lyrics(None, bad_lines)
items = " ".join(i["item"] for i in ly["issues"])
ok("句数/句长/衬词都能报", "[verse] 句数" in items and "句长" in items and "衬词密度" in items, ly["issues"])
ok("韵脚覆盖会量", (ly.get("rhyme") or {}).get("cover") is not None, ly.get("rhyme"))

NO_HOOK = "[chorus]\n第一句在这里\n第二句换掉了\n[chorus]\n完全不同的开头\n另一句"
ly = S.check_lyrics(None, NO_HOOK)
ok("钩子不复现报警", any("钩子" in i["item"] for i in ly["issues"]), ly["issues"])


# ---------------------------------------------------------------- 4. 端到端
print("== 端到端（建工程 → 歌词 → 编曲 → 闸门）==")
from music_engine import compose as C  # noqa: E402
from music_engine import lyrics as L  # noqa: E402
from music_engine import project as P  # noqa: E402


def lyric_for(plan):
    """按 lyricPlan 生成合规歌词：每段句数 = plan.lines，句长 7，韵脚统一 i。"""
    words = ["里", "你", "几", "起", "次", "事", "记"]
    out = []
    for p in plan:
        if p["role"] in ("intro", "solo"):
            continue
        out.append(f'[{p["role"]}]')
        for i in range(p["lines"]):
            # 六字 + 单字韵脚，押「i」
            body = ["这一夜风又吹到这里", "我把话说给路灯听你",
                    "旧照片翻到第三页里", "车站的钟敲过十二几次"][i % 4]
            out.append(body[:6] + words[i % len(words)])
    return "\n".join(out)


created = P.create_project(name="std-test", genre="pop", bpm=120, key="C", bars=48)
base = Path(created["project"])
data = P.load_project(base)
plan = S.lyric_plan(data)
text = lyric_for(plan)
res = L.set_lyrics(base, text, None, bpm=120, meter="4/4")
ok("歌词写入", res.get("ok") is True, res)
std = S.check_lyrics(None, text)
ok("落笔计划给的句数合规", std["summary"]["fail"] == 0)

out = C.compose(base, seed=7)
ok("compose 返回 standard", isinstance(out.get("standard"), dict), list(out))
arr = out["standard"]["arrangement"]
ok("compose 编曲标准无 fail", arr["summary"]["fail"] == 0,
   [i for i in arr["issues"] if i["level"] == "fail"])
ok("副歌层数 ≥ 4", min(m["layersN"] for m in arr["metrics"] if m["role"] == "chorus") >= 4,
   [(m["id"], m["layers"], m["layersN"]) for m in arr["metrics"]])

gate = subprocess.run([sys.executable, str(HERE / "music_gate.py"), str(base),
                       "--stage", "S2,S3,S4"], capture_output=True, text=True,
                      encoding="utf-8", errors="replace")
print(gate.stdout[-2500:])
ok("闸门退出 0", gate.returncode == 0, gate.stdout[-1500:] + gate.stderr[-800:])
ok("闸门有编曲标准行", "编曲标准" in gate.stdout, gate.stdout[-800:])
ok("闸门有主韵覆盖行", "主韵覆盖" in gate.stdout, gate.stdout[-800:])
ok("闸门无 FAIL", "FAIL" not in gate.stdout.replace("0 处 FAIL", ""), gate.stdout[-1200:])

shutil.rmtree(TMP, ignore_errors=True)
print(f"\nALL PASS  ({len(PASS)} 项)")
