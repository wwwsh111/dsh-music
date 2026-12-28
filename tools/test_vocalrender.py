#!/usr/bin/env python
"""vocalrender（W2 虚拟歌手渲染引擎）验收测试。

跑法（工作目录 = 插件根）::

    & "C:\\Users\\Administrator\\.local\\share\\dsh-music\\venv\\Scripts\\python.exe" \
        tools\\test_vocalrender.py

做的事：
  1. 建临时工程（复制 zuo 的 alignment + 干声，只读源工程）；
  2. preview 渲 dry/both，检查文件、时长、report 字段、音准、响度；
  3. 同 seed 两次 MD5 相同 / 不同 seed MD5 不同（humanize 生效）；
  4. FLAC + 16-bit 写盘；
  5. 参数可听性：breathiness 0.1→0.9 的 aperiodicity、formant 0.5→0.9 的
     300–1100 / 1100–3000 Hz 能量比变化；
  6. 段落选取（短段落 preview）与 60 s 规模的性能；
  7. 缺素材时的中文 RuntimeError。

退出码 0 = 全部断言通过。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve()
ROOT = Path(os.environ.get("VOCALRENDER_ROOT") or HERE.parents[1])
ENGINE_ROOT = Path(os.environ.get("VOCALRENDER_ENGINE_ROOT") or (ROOT / "engine"))
SOURCE = Path(os.environ.get("VOCALRENDER_SOURCE") or
              (Path.home() / "Music" / "dsh-music" / "zuo"))

sys.path.insert(0, str(ENGINE_ROOT))
import music_engine.vocalrender as vr  # noqa: E402

FAILS: list[str] = []
LAST = [time.perf_counter()]


def tick(label):
    now = time.perf_counter()
    print(f"  · {label}: {now - LAST[0]:.2f}s（累计 {now - T0:.2f}s）")
    LAST[0] = now


def check(cond, name, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILS.append(name)


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_mono(path):
    data, sr = sf.read(str(path), always_2d=True, dtype="float32")
    return data.mean(axis=1), sr, data


def band_ratio(path, t0, t1):
    """300–1100 Hz 与 1100–3000 Hz 的能量比。"""
    x, sr, _ = read_mono(path)
    a = max(0, int(round(t0 * sr)))
    b = min(len(x), int(round(t1 * sr)))
    seg = np.asarray(x[a:b], dtype=np.float64)
    if len(seg) < 256:
        return float("nan")
    win = np.hanning(len(seg))
    spec = np.abs(np.fft.rfft(seg * win)) ** 2
    freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
    lo = spec[(freqs >= 300.0) & (freqs < 1100.0)].sum()
    hi = spec[(freqs >= 1100.0) & (freqs < 3000.0)].sum()
    return float(lo / max(hi, 1e-12))


def setup_project(tmp):
    proj = tmp / "proj"
    for rel in ("project.json", "analysis/vocal-align.json",
                "audio/vocal/vocal-lead-v1.wav"):
        src = SOURCE / rel
        if not src.is_file():
            raise SystemExit(f"源工程缺少 {src}，无法测试")
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, proj / rel)
    return proj


def write_score(proj, notes, note_index=None, params=None):
    sc = {
        "version": 1, "revision": 0,
        "source": {"vocal": "audio/vocal/vocal-lead-v1.wav"},
        "style": {"id": "natural", "amount": 0.7, "blend": []},
        "params": {}, "paramsPerNote": True,
        "notes": copy.deepcopy(notes), "curves": {}, "presets": {},
    }
    if note_index is not None and params:
        sc["notes"][note_index]["params"] = dict(params)
    (proj / "vocal").mkdir(parents=True, exist_ok=True)
    (proj / "vocal" / "score.json").write_text(
        json.dumps(sc, ensure_ascii=False), encoding="utf-8")


def main():
    global T0
    T0 = time.perf_counter()
    LAST[0] = T0
    print(f"引擎: {vr.__file__}")
    print(f"vocalscore: {'可用' if vr.vocalscore is not None else '缺席（走 _fallback_score）'}")
    print(f"源工程（只读）: {SOURCE}")

    # 注意：不用 tempfile.mkdtemp ——它建的目录带 0o700，本机沙箱下往里 mkdir 会被拒
    tmp = Path(tempfile.gettempdir()) / f"vocalrender-test-{os.getpid()}-{int(time.time())}"
    tmp.mkdir(parents=True, exist_ok=True)
    print(f"临时工程根: {tmp}")
    proj = setup_project(tmp)
    tick("复制工程")

    # ---- 1. plan
    print("\n[1] plan()")
    pl = vr.plan(proj)
    check(pl.get("ok") is True, "plan.ok")
    check(pl["notes"] > 0, "plan.notes > 0", f'{pl["notes"]} 个音')
    check(pl["scoreSource"] in ("fallback", "vocalscore.build"),
          "谱面来源明确", str(pl["scoreSource"]))
    check(abs(pl["end"] - pl["start"] - pl["duration"]) < 1e-6, "plan 时长自洽")
    print(f'    notes={pl["notes"]} phrases={pl["phrases"]} '
          f'start={pl["start"]} end={pl["end"]} '
          f'段落数={len({n.get("section") for n in vr._load_score(proj)[0]["notes"] if n.get("section")})}')

    # ---- 1b. vocalscore 缺席时的独立渲染（_fallback_score）
    print("\n[1b] vocalscore 缺席 → _fallback_score 独立渲染")
    saved_vs = vr.vocalscore
    try:
        (proj / "vocal" / "score.json").unlink(missing_ok=True)  # plan/build 可能已落盘
        vr.vocalscore = None
        pl_fb = vr.plan(proj)
        check(pl_fb["scoreSource"] == "fallback", "无 vocalscore 时走 fallback",
              str(pl_fb["scoreSource"]))
        r_fb = vr.render(proj, mode="dry", tag="fallback", seed=77, preview=True)
        tick("render(无 vocalscore, preview=True)")
        check(Path(r_fb["dry"]).is_file() and r_fb["duration"] > 0.5,
              "fallback 路径能独立出音频", f'duration={r_fb["duration"]}s')
    finally:
        vr.vocalscore = saved_vs

    # ---- 2. 主渲染：dry + mix（preview）
    print("\n[2] preview 渲染 dry + mix")
    r1 = vr.render(proj, mode="both", tag="main", seed=77, preview=True)
    tick("render(mode=both, preview=True)")
    dry = Path(r1["dry"])
    mix = Path(r1.get("mix") or "")
    check(dry.is_file(), "dry 文件存在", str(dry))
    check(dry.name.endswith("-preview.wav") and "vocal-edit-dry-" in dry.name,
          "dry 命名符合规范", dry.name)
    check(mix.is_file(), "mix 文件存在", str(mix))
    info = sf.info(str(dry))
    check(info.frames > 0, "soundfile 可读", f"{info.frames} 帧 {info.samplerate} Hz {info.subtype}")

    score, _src = vr._load_score(proj)
    notes = vr._select_notes(score["notes"], None, True)
    r_start = max(0.0, notes[0]["start"] - 0.05)
    expected = notes[-1]["start"] + notes[-1]["dur"] + 0.30 - r_start
    check(abs(r1["duration"] - expected) < 0.5, "时长与音符总长误差 <0.5 s",
          f'render={r1["duration"]}s 期望≈{expected:.2f}s')
    check(abs(info.frames / info.samplerate - r1["duration"]) < 0.05, "文件时长与 report 一致")

    _, _, mix_data = read_mono(mix)
    check(mix_data.shape[1] == 2, "mix 是立体声", str(mix_data.shape))
    check(dry != mix, "dry 与 mix 是不同文件")

    rep = json.loads(Path(r1["report"]).read_text(encoding="utf-8"))
    need = {"notes", "duration", "lufs", "peakDb", "pitchCents", "onsetMs",
            "aperiodicity", "phonemeShiftMs", "paramsUsed", "seed", "elapsedSec",
            "remapped", "frameMs", "breaths"}
    missing = need - set(rep)
    check(not missing, "report 字段齐全", f"缺 {sorted(missing)}" if missing else "")
    check(rep["seed"] == 77, "report.seed 记录正确")
    med = rep["pitchCents"]["median"]
    check(med is not None and med < 8.0, "pitchCents 中位数 <8",
          f'median={med} p90={rep["pitchCents"]["p90"]} 测量 {rep["pitchCents"]["measured"]} 音')
    check(rep["lufs"] is not None and -30.0 <= rep["lufs"] <= 0.0,
          "lufs 在 -30..0", str(rep["lufs"]))
    check(-60.0 < rep["peakDb"] <= 0.0, "peakDb 合理", str(rep["peakDb"]))
    check(rep["duration"] > 0 and rep["frameMs"] > 0, "duration/frameMs 有效")
    check(rep["paramsUsed"]["breathiness"] is not None, "paramsUsed 已解析")
    print(f'    pitchCents median={med} p90={rep["pitchCents"]["p90"]} '
          f'lufs={rep["lufs"]} peak={rep["peakDb"]}dB aper={rep["aperiodicity"]} '
          f'remapped={rep["remapped"]} phonemeShiftMs={rep["phonemeShiftMs"]}')
    print("    每音:", json.dumps(
        [{"id": n["id"], "cents": n["pitchCents"], "onsetMs": n["onsetMs"]}
         for n in rep["notes"]], ensure_ascii=False))

    # ---- 3. 确定性
    print("\n[3] 确定性（同 seed / 不同 seed）")
    r2 = vr.render(proj, mode="dry", tag="det", seed=77, preview=True)
    tick("render(seed=77, tag=det)")
    r3 = vr.render(proj, mode="dry", tag="seed78", seed=78, preview=True)
    tick("render(seed=78)")
    m1, m2, m3 = md5(dry), md5(r2["dry"]), md5(r3["dry"])
    check(m1 == m2, "同 seed 两次渲染 MD5 相同", m1)
    check(m1 != m3, "不同 seed 输出不同（humanize 生效）", f"{m1} vs {m3}")
    a1, b1 = (sf.read(str(dry), dtype="float32")[0],
              sf.read(str(r3["dry"]), dtype="float32")[0])
    n = min(len(a1), len(b1))
    diff = float(np.sqrt(np.mean((a1[:n] - b1[:n]) ** 2)))
    check(diff > 1e-6, "两 seed 的波形确实有差异", f"rms diff={diff:.2e}")

    # ---- 4. FLAC / 位深
    print("\n[4] FLAC + 16-bit")
    r4 = vr.render(proj, mode="dry", tag="flac16", seed=77, preview=True,
                   fmt="flac", bit_depth=16)
    tick("render(fmt=flac, bit_depth=16)")
    fl = Path(r4["dry"])
    finfo = sf.info(str(fl))
    check(fl.suffix == ".flac", "FLAC 扩展名", fl.name)
    check(finfo.format == "FLAC" and finfo.subtype == "PCM_16", "FLAC 16-bit 写盘",
          f"{finfo.format}/{finfo.subtype}")

    # ---- 4b. 32-bit WAV / 44.1 kHz 重采样
    print("\n[4b] 32-bit WAV + 44.1 kHz 输出重采样")
    r4b = vr.render(proj, mode="dry", tag="w32", seed=77, preview=True, bit_depth=32)
    i32 = sf.info(r4b["dry"])
    check(i32.subtype == "PCM_32", "32-bit WAV 写盘", i32.subtype)
    r4c = vr.render(proj, mode="dry", tag="sr44", seed=77, preview=True, sample_rate=44100)
    tick("render(bit_depth=32 / sample_rate=44100)")
    i44 = sf.info(r4c["dry"])
    check(i44.samplerate == 44100, "输出重采样到 44.1 kHz", str(i44.samplerate))
    check(abs(i44.frames / 44100.0 - r4c["duration"]) < 0.05, "重采样后时长不变",
          f'{i44.frames / 44100.0:.3f}s vs {r4c["duration"]}s')

    # ---- 5. 段落
    print("\n[5] section 过滤")
    sections = sorted({n.get("section") for n in score["notes"] if n.get("section")})
    shortest = min(sections, key=lambda s: vr.plan(proj, s)["duration"])
    r5 = vr.render(proj, section=shortest, mode="dry", tag="sec", seed=77, preview=True)
    tick(f"render(section={shortest}, preview=True)")
    sp = vr.plan(proj, shortest)
    sec_notes = vr._select_notes(score["notes"], shortest, True)
    sec_expected = (sec_notes[-1]["start"] + sec_notes[-1]["dur"] + 0.30 -
                    max(0.0, sec_notes[0]["start"] - 0.05))
    check(Path(r5["dry"]).is_file(), "段落渲染出文件", f"{shortest}")
    check(abs(r5["duration"] - sec_expected) < 0.5,
          "段落 preview 时长符合预期",
          f'render={r5["duration"]}s 期望≈{sec_expected:.2f}s（段落全曲 {sp["duration"]}s）')
    try:
        vr.render(proj, section="__no_such__", mode="dry", preview=True)
        check(False, "无效段落抛 RuntimeError")
    except RuntimeError as exc:
        check("可用段落" in str(exc), "无效段落抛中文 RuntimeError", str(exc)[:80])

    # ---- 5b. 气口（with_breaths）
    print("\n[5b] 句间气口 with_breaths=True / False")
    phrase_notes = vr._select_notes(score["notes"], None, True)
    gap_note = copy.deepcopy(phrase_notes[-1])
    gap_note["id"] = "gap1"
    gap_note["start"] = phrase_notes[-1]["start"] + phrase_notes[-1]["dur"] + 0.75
    write_score(proj, phrase_notes + [gap_note])
    rb = vr.render(proj, mode="dry", tag="breath", seed=95)
    rn = vr.render(proj, mode="dry", tag="nobreath", seed=95, with_breaths=False)
    tick("render(with_breaths=True / False)")
    rep_b = json.loads(Path(rb["report"]).read_text(encoding="utf-8"))
    check(rep_b["breaths"] >= 1, "乐句间隔处插入气口", f'breaths={rep_b["breaths"]}')
    t_b = rep_b["breathTimes"][0] - (phrase_notes[0]["start"] - 0.05) if rep_b["breathTimes"] else 0.0

    def seg_rms(path, t0, t1):
        x, sr, _ = read_mono(path)
        a, b = max(0, int(t0 * sr)), min(len(x), int(t1 * sr))
        seg = np.asarray(x[a:b], dtype=np.float64)
        return float(np.sqrt(np.mean(seg ** 2))) if len(seg) else 0.0

    rms_b = seg_rms(rb["dry"], t_b, t_b + 0.30)
    rms_n = seg_rms(rn["dry"], t_b, t_b + 0.30)
    check(rms_b > rms_n * 1.2, "气口段能量确实升高",
          f"with={rms_b:.5f} without={rms_n:.5f} ratio={rms_b / max(rms_n, 1e-12):.2f}")
    (proj / "vocal" / "score.json").unlink(missing_ok=True)

    # ---- 6. breathiness 可听性
    print("\n[6] breathiness 0.1 → 0.9（aperiodicity 必须上升）")
    notes6 = vr._select_notes(score["notes"], None, True)
    idx = min(2, len(notes6) - 1)
    write_score(proj, notes6, idx, {"breathiness": 0.1})
    rb1 = vr.render(proj, mode="dry", tag="br01", seed=91, preview=True)
    tick("render(breathiness=0.1)")
    write_score(proj, notes6, idx, {"breathiness": 0.9})
    rb2 = vr.render(proj, mode="dry", tag="br09", seed=91, preview=True)
    tick("render(breathiness=0.9)")
    ap1 = json.loads(Path(rb1["report"]).read_text(encoding="utf-8"))["notes"][idx]["aperiodicity"]
    ap2 = json.loads(Path(rb2["report"]).read_text(encoding="utf-8"))["notes"][idx]["aperiodicity"]
    check(ap1 is not None and ap2 is not None and ap2 > ap1 + 0.01,
          "aperiodicity 随 breathiness 上升", f"0.1→{ap1}, 0.9→{ap2}")
    print(f'    note[{idx}] aperiodicity: 0.1={ap1}  0.9={ap2}  Δ={ap2 - ap1:+.4f}')

    # ---- 7. formant 可听性
    print("\n[7] formant 0.5 → 0.9（300–1100 / 1100–3000 能量比必须变化）")
    write_score(proj, notes6, idx, {"formant": 0.5})
    rf1 = vr.render(proj, mode="dry", tag="fm05", seed=92, preview=True)
    tick("render(formant=0.5)")
    write_score(proj, notes6, idx, {"formant": 0.9})
    rf2 = vr.render(proj, mode="dry", tag="fm09", seed=92, preview=True)
    tick("render(formant=0.9)")
    n0, n1 = notes6[idx]["start"] - r_start, notes6[idx]["start"] + notes6[idx]["dur"] - r_start
    lo = max(n0 + 0.02, 0.0)
    hi = min(n1 - 0.02, n1)
    ratio05 = band_ratio(rf1["dry"], lo, hi)
    ratio09 = band_ratio(rf2["dry"], lo, hi)
    change = abs(ratio09 - ratio05) / max(ratio05, 1e-9)
    check(change > 0.05, "频段能量比变化 >5%",
          f"0.5→{ratio05:.3f}, 0.9→{ratio09:.3f}, 变化 {change * 100:.1f}%")
    print(f'    note[{idx}] band ratio: formant0.5={ratio05:.3f}  formant0.9={ratio09:.3f}  '
          f'变化 {change * 100:.1f}%')
    (proj / "vocal" / "score.json").unlink(missing_ok=True)

    # ---- 8. 性能：60 s 规模
    print("\n[8] 性能（前 60 s 音符，dry）")
    full, _ = vr._load_score(proj)
    perf_notes = [n for n in full["notes"] if n["start"] < 60.0]
    write_score(proj, perf_notes)
    t_perf = time.perf_counter()
    r6 = vr.render(proj, mode="dry", tag="perf", seed=77)
    perf_elapsed = time.perf_counter() - t_perf
    tick("render(60 s 规模)")
    check(perf_elapsed < 120.0, "60 s 规模渲染 <120 s",
          f"{r6['duration']}s 音频用时 {perf_elapsed:.1f}s")
    check(r6["duration"] > 40.0, "性能测试确实渲染了长音频", f'{r6["duration"]}s')
    print(f'    {len(perf_notes)} 音 → {r6["duration"]}s 音频，用时 {perf_elapsed:.1f}s，'
          f'report.elapsedSec={r6["elapsedSec"]}')

    # ---- 9. 错误处理
    print("\n[9] 缺素材 → 中文 RuntimeError")
    empty = tmp / "empty"
    empty.mkdir()
    shutil.copy2(proj / "project.json", empty / "project.json")
    try:
        vr.render(empty, mode="dry", preview=True)
        check(False, "缺谱面/干声抛 RuntimeError")
    except RuntimeError as exc:
        msg = str(exc)
        check(("找不到谱面" in msg or "找不到源干声" in msg) and str(empty) in msg,
              "错误信息含中文原因与路径", msg[:110])
    try:
        vr.render(tmp / "no-such-project", mode="dry")
        check(False, "工程不存在抛 RuntimeError")
    except RuntimeError as exc:
        check("工程不存在" in str(exc), "工程不存在错误信息正确", str(exc)[:80])

    es = tmp / "emptyscore"
    (es / "vocal").mkdir(parents=True)
    shutil.copy2(proj / "project.json", es / "project.json")
    (es / "vocal" / "score.json").write_text(
        json.dumps({"notes": []}, ensure_ascii=False), encoding="utf-8")
    try:
        vr.render(es, mode="dry", preview=True)
        check(False, "空谱面抛 RuntimeError")
    except RuntimeError as exc:
        check("谱面为空" in str(exc) and "score.json" in str(exc),
              "空谱面错误信息含原因与路径", str(exc)[:110])

    # ---- 汇总
    print("\n" + "=" * 70)
    total = time.perf_counter() - T0
    if FAILS:
        print(f"FAILED {len(FAILS)} 项 / 总耗时 {total:.1f}s")
        for f in FAILS:
            print("  -", f)
        return 1
    print(f"ALL PASS / 总耗时 {total:.1f}s")
    print(f"产物目录: {proj}")
    print(f'report: {Path(r1["report"])}')
    return 0


if __name__ == "__main__":
    T0 = time.perf_counter()
    try:
        code = main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        code = 1
    sys.exit(code)
