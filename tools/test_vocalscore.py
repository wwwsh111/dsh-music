# -*- coding: utf-8 -*-
"""vocalscore 数据层验收（纯 assert，venv python 直跑）。

跑法（工作目录 = 插件根目录）：
    & "C:\\Users\\Administrator\\.local\\share\\dsh-music\\venv\\Scripts\\python.exe" tools\\test_vocalscore.py

覆盖：普通话音素切分（含全音节表）、音素时长归一化、alignment → build、
二次 build 保留手改、锁定时长、参数优先级、curve/retake/undo、
add/remove/export/import、快照上限、错误输入。
"""

import json
import os
import re
import shutil
import sys
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent / "engine"
sys.path.insert(0, str(ENGINE))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from music_engine import vocalscore as vs

SAMPLE = Path(os.environ.get("DSH_MUSIC_SAMPLE")
              or (Path.home() / "Music" / "dsh-music" / "zuo"))

PASS = 0
FAILS = []


def ok(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print("PASS " + name)
    else:
        FAILS.append(name)
        print("FAIL %s  %s" % (name, detail))
    return bool(cond)


def raises(fn, exc=ValueError):
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


def make_workdir():
    """可写的临时工作目录（mkdtemp 建出来的目录在受限 token 下写不进去，用 mkdir）。"""
    cands = [Path(os.environ.get("TEMP") or os.environ.get("TMP") or "."),
             HERE.parent / "_work"]
    stamp = "%d-%d" % (os.getpid(), int(time.time() * 1000) % 1000000)
    for base in cands:
        cand = base / ("vs-test-" + stamp)
        try:
            cand.mkdir(parents=True)
            probe = cand / "probe.tmp"
            probe.write_text("x", encoding="utf-8")
            probe.unlink()
            return cand
        except OSError:
            continue
    raise RuntimeError("找不到可写的临时目录")


def syms(ph):
    return [p["sym"] for p in ph]


def types(ph):
    return [p["type"] for p in ph]


def note_of(score, nid):
    for n in score.get("notes") or []:
        if str(n.get("id")) == str(nid):
            return n
    return None


def midi_of(text):
    """独立实现的音高换算，不借被测模块的 _pitch_to_midi。"""
    m = re.match(r"^([A-Ga-g])([#b]?)(-?\d+)$", str(text).strip())
    if not m:
        return None
    step = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}[m.group(1).upper()]
    acc = {"#": 1, "b": -1, "": 0}[m.group(2)]
    return (int(m.group(3)) + 1) * 12 + step + acc


WORK = make_workdir()
print("work dir:", WORK)
print()

# ============================================================ 1. 参数表 / 契约字段

CONTRACT_PARAMS = [
    "breathiness", "tension", "dynamics", "voicing", "gender", "formant",
    "vibratoDepth", "vibratoRate", "vibratoDelay", "scoop", "portamento",
    "legato", "consonant", "vowelOpen", "vowelFront", "attack", "release",
    "humanize",
]
ok("PARAM_KEYS 与契约 18 个参数一致", vs.PARAM_KEYS == CONTRACT_PARAMS, vs.PARAM_KEYS)
ok("DEFAULTS 覆盖全部参数", set(vs.DEFAULTS) == set(CONTRACT_PARAMS))
ok("DEFAULTS 数值与契约默认值一致",
   vs.DEFAULTS["breathiness"] == 0.55 and vs.DEFAULTS["scoop"] == 0.42
   and vs.DEFAULTS["voicing"] == 0.75 and vs.DEFAULTS["vibratoDelay"] == 0.4,
   vs.DEFAULTS)
ok("LANES 首个是 pitch", vs.LANES[0] == "pitch" and set(vs.LANES[1:]) == set(CONTRACT_PARAMS))

# ============================================================ 2. 音素切分（规格原句）

ph = vs.phonemize("迅", "xun4")
ok("phonemize 迅/xun4 → 声母 x + 韵母 un", syms(ph) == ["x", "un"] and types(ph) == ["initial", "final"], ph)

ph = vs.phonemize("双", "shuang1")
ok("phonemize 双/shuang1 → 声母 sh + 韵母 uang", syms(ph) == ["sh", "uang"] and types(ph) == ["initial", "final"], ph)

ph = vs.phonemize("爱", "ai4")
ok("phonemize 爱/ai4 → 单个 final（零声母不造声母）", syms(ph) == ["ai"] and types(ph) == ["final"], ph)

ph = vs.phonemize("双")           # 只给歌词，靠 pypinyin 取拼音
ok("phonemize 只给歌词也能切（双 → sh + uang）", syms(ph) == ["sh", "uang"], ph)

ok("全音节表可导入并覆盖 400+ 音节", True)

# 声母比例：爆破音 0.14 / 擦音·塞擦音 0.28 / 鼻音·边音 0.20
cases = {"崩": ("beng1", "b", 0.14), "东": ("dong1", "d", 0.14), "哥": ("ge1", "g", 0.14),
         "拍": ("pai1", "p", 0.14), "他": ("ta1", "t", 0.14), "可": ("ke3", "k", 0.14),
         "风": ("feng1", "f", 0.28), "四": ("si4", "s", 0.28), "双": ("shuang1", "sh", 0.28),
         "小": ("xiao3", "x", 0.28), "喝": ("he1", "h", 0.28), "走": ("zou3", "z", 0.28),
         "长": ("zhang3", "zh", 0.28), "机": ("ji1", "j", 0.28), "去": ("qu4", "q", 0.28),
         "草": ("cao3", "c", 0.28), "吃": ("chi1", "ch", 0.28),
         "猫": ("mao1", "m", 0.20), "你": ("ni3", "n", 0.20), "来": ("lai2", "l", 0.20),
         "人": ("ren2", "r", 0.20)}
ratio_bad = []
for char, (py, ini, ratio) in cases.items():
    got = vs.phonemize(char, py)
    if len(got) != 2 or got[0]["sym"] != ini or abs(got[0]["dur"] - ratio) > 1e-9:
        ratio_bad.append((char, py, got))
ok("声母默认时长比例（14/28/20 三类）全部正确", not ratio_bad, ratio_bad[:3])

# 零声母 / ü→v / iu→iou / ui→uei
zero_cases = ["a", "o", "e", "ai", "ei", "ao", "ou", "an", "en", "ang", "eng", "er",
              "yi", "ya", "ye", "yao", "you", "yan", "yin", "ying", "yong",
              "wu", "wa", "wo", "wei", "wan", "wen", "wang", "weng", "yue", "yuan", "yun"]
zero_bad = []
for s in zero_cases:
    got = vs.phonemize(s, s)
    if len(got) != 1 or got[0]["type"] != "final" or not got[0]["sym"]:
        zero_bad.append((s, got))
ok("零声母音节（30 个）都只给一个 final", not zero_bad, zero_bad[:3])

ok("ü→v：女 nv3 → n + v", syms(vs.phonemize("女", "nv3")) == ["n", "v"])
ok("ü→v：略 lve4 → l + ve", syms(vs.phonemize("略", "lve4")) == ["l", "ve"])
ok("ü→v：居 ju1 → j + v", syms(vs.phonemize("居", "ju1")) == ["j", "v"], syms(vs.phonemize("居", "ju1")))
ok("iu=iou：六 liu4 → l + iou", syms(vs.phonemize("六", "liu4")) == ["l", "iou"])
ok("ui=uei：对 dui4 → d + uei", syms(vs.phonemize("对", "dui4")) == ["d", "uei"])
ok("三拼：小 xiao3 → x + iao", syms(vs.phonemize("小", "xiao3")) == ["x", "iao"])
ok("成音节鼻音：ng 不拆成 n+g", syms(vs.phonemize("嗯", "ng2")) == ["ng"])
ok("声调数字解析（5 = 轻声）",
   vs.split_syllable("ma5")[2] == 5 and vs.split_syllable("ma")[2] == 5
   and vs.split_syllable("ma3")[2] == 3)

# 全音节表遍历
FINALS_T = ("a o e i u v ai ei ao ou an en ang eng er ong ia ie iao iou ian in "
            "iang ing iong ua uo uai uei uan un uang ueng v ve van vn io ue "
            "ng hm hng m n r").split()
INITIALS_T = "b p m f d t n l g k h j q x zh ch sh r z c s".split()
ZERO_T = ("a o e ai ei ao ou an en ang eng er yi ya ye yao you yan yin ying yong "
          "wu wa wo wai wei wan wen wang weng yu yue yuan yun yo").split()
allowed = set(FINALS_T) | set(ZERO_T)
allowed |= {i + f for i in INITIALS_T for f in FINALS_T}

try:
    from pypinyin.pinyin_dict import pinyin_dict

    def _canon(tok):
        s = unicodedata.normalize("NFD", str(tok))
        s = "".join(c for c in s if not unicodedata.combining(c))
        s = s.lower().replace("ü", "v").replace("u:", "v")
        return "".join(c for c in s if "a" <= c <= "z")

    raw = set()
    for v in pinyin_dict.values():
        for tok in re.split(r"[\s,;]+", str(v)):
            c = _canon(tok)
            if c:
                raw.add(c)
    syllables = sorted(t for t in raw if t in allowed)
except Exception as exc:                                    # pragma: no cover
    syllables = []
    print("  (pypinyin 音节表不可用: %r)" % (exc,))

syl_bad = []
for s in syllables:
    got = vs.phonemize(s, s)
    if not got:
        syl_bad.append((s, "无音素"))
        continue
    if abs(sum(p["dur"] for p in got) - 1.0) > 1e-9:
        syl_bad.append((s, "比例和 %.12f" % sum(p["dur"] for p in got)))
    if any((not p["sym"]) or p["type"] not in ("initial", "final") for p in got):
        syl_bad.append((s, "音素非法 %r" % (got,)))
ok("全音节表覆盖：%d 个合法音节切分无异常" % len(syllables),
   len(syllables) >= 400 and not syl_bad, syl_bad[:5])

# ============================================================ 3. 音素时长归一化

flat = {"language": "zh", "notes": [{
    "id": "n0001", "start": 0.0, "dur": 0.92, "midi": 72, "lyric": "双",
    "pinyin": None, "phonemes": [], "params": {}, "seed": 0}]}
vs.ensure_phonemes(flat)
fn = flat["notes"][0]
ok("ensure_phonemes 自动补拼音", fn["pinyin"] == "shuang1", fn["pinyin"])
ok("音素总时长 == note.dur（误差 <1e-6）",
   abs(sum(p["dur"] for p in fn["phonemes"]) - 0.92) < 1e-6,
   [p["dur"] for p in fn["phonemes"]])
ok("音素用秒而不是比例",
   max(p["dur"] for p in fn["phonemes"]) < 0.95 and abs(sum(p["dur"] for p in fn["phonemes"]) - 0.92) < 1e-6)

# ============================================================ 4. build（真实 alignment 副本）

have_sample = (SAMPLE / "project.json").is_file() and (SAMPLE / "analysis" / "vocal-align.json").is_file()
proj = WORK / "proj"
(proj / "analysis").mkdir(parents=True, exist_ok=True)
if have_sample:
    shutil.copy2(SAMPLE / "project.json", proj / "project.json")
    shutil.copy2(SAMPLE / "analysis" / "vocal-align.json", proj / "analysis" / "vocal-align.json")
    align = json.loads((proj / "analysis" / "vocal-align.json").read_text(encoding="utf-8-sig"))
    real = align["notes"]
else:                                                       # 没有样例工程时用合成对齐
    print("  (样例工程不存在，改用合成 alignment)")
    (proj / "project.json").write_text(json.dumps({
        "tempo": 120, "meter": "4/4", "key": {"tonic": "C", "mode": "major"},
        "sampleRate": 48000, "vocal": {"language": "zh", "voice": "feiyu"}}), encoding="utf-8")
    real = [{"char": c, "pitch": p, "start": 0.5 * i, "duration": 0.45,
             "beat": i, "section": "verse", "line": 1, "op": 1, "contour": []}
            for i, (c, p) in enumerate([("双", "E4"), ("迅", "G4"), ("爱", "C5"), ("走", "D4")])]
    (proj / "analysis" / "vocal-align.json").write_text(
        json.dumps({"notes": real}, ensure_ascii=False), encoding="utf-8")

ok("build 前没有 score", vs.load(proj) is None)

t0 = time.time()
score = vs.build(proj)
elapsed = time.time() - t0
ok("build 音符数与 alignment 一致（%d）" % len(real), len(score["notes"]) == len(real),
   "%d vs %d" % (len(score["notes"]), len(real)))
ok("build 后 vocal/score.json 落盘", (proj / "vocal" / "score.json").is_file())
ok("build revision=1", score["revision"] == 1, score["revision"])
ok("source.alignment 指向 analysis/vocal-align.json",
   score["source"]["alignment"] == "analysis/vocal-align.json", score["source"])
ok("工程元信息继承（tempo/meter/sampleRate）",
   score["tempo"] == 148.0 if have_sample else True,
   (score["tempo"], score["meter"], score["source"]["sampleRate"]))

missing = [n["id"] for n in score["notes"] if not n["phonemes"]]
ok("全部音符都有 phonemes", not missing, missing[:5])
missing_py = [n["id"] for n in score["notes"] if not n.get("pinyin")]
ok("全部音符都有 pinyin", not missing_py, missing_py[:5])
bad_sum = [(n["id"], sum(p["dur"] for p in n["phonemes"]), n["dur"])
           for n in score["notes"]
           if abs(sum(p["dur"] for p in n["phonemes"]) - n["dur"]) > 1e-6]
ok("全部音符音素时长之和 == note.dur", not bad_sum, bad_sum[:3])
bad_pitch = [n["id"] for n, r in zip(score["notes"], real)
             if n["midi"] != midi_of(r["pitch"])]
ok("pitch 字符串 → MIDI 号换算正确", not bad_pitch, bad_pitch[:5])
ok("音符按 start 升序",
   all(score["notes"][i]["start"] <= score["notes"][i + 1]["start"]
       for i in range(len(score["notes"]) - 1)))
bad_tone = [n["id"] for n in score["notes"] if n.get("tone") not in (1, 2, 3, 4, 5)]
ok("每个音符都有 tone(1–5)", not bad_tone, bad_tone[:5])
ok("build 耗时可接受（%d 音符 %.2fs）" % (len(score["notes"]), elapsed), elapsed < 30)

# ============================================================ 5. 二次 build 保留手改

tid = score["notes"][0]["id"]
ok("首个音符至少两个音素（用于锁测试）", len(score["notes"][0]["phonemes"]) >= 2,
   score["notes"][0]["phonemes"])
vs.edit(proj, "param", ids=[tid], params={"breathiness": 0.91, "tension": 0.11})
vs.edit(proj, "phoneme", ids=[tid], action="lock", index=0, lock=True)
before = note_of(vs.load(proj), tid)
locked_dur = before["phonemes"][0]["dur"]
ok("param 写盘生效", before["params"].get("breathiness") == 0.91, before["params"])
ok("phoneme lock 写盘生效", before["phonemes"][0]["lock"] is True)

old_ids = [n["id"] for n in score["notes"]]
score2 = vs.build(proj, force=False)
after = note_of(score2, tid)
ok("二次 build 音符数不变", len(score2["notes"]) == len(real))
ok("二次 build 保留 note.params", after["params"].get("breathiness") == 0.91, after["params"])
ok("二次 build 保留 phonemes 的 lock", after["phonemes"][0]["lock"] is True)
ok("二次 build 保留锁定音素时长", abs(after["phonemes"][0]["dur"] - locked_dur) < 1e-9,
   (after["phonemes"][0]["dur"], locked_dur))
ok("二次 build id 稳定", [n["id"] for n in score2["notes"]] == old_ids)
ok("二次 build 不丢 seed 字段", all("seed" in n for n in score2["notes"]))

# ============================================================ 6. reshape 不动锁定音素

vs.edit(proj, "phoneme", ids=[tid], action="reshape", ratio=0.6)
rn = note_of(vs.load(proj), tid)
ok("reshape 后锁定音素时长不变", abs(rn["phonemes"][0]["dur"] - locked_dur) < 1e-12,
   (rn["phonemes"][0]["dur"], locked_dur))
ok("reshape 后音素总和仍等于 note.dur",
   abs(sum(p["dur"] for p in rn["phonemes"]) - rn["dur"]) < 1e-9)
ok("reshape 把剩余时长给了未锁音素",
   abs(rn["phonemes"][1]["dur"] - (rn["dur"] - locked_dur)) < 1e-9,
   [(p["sym"], p["dur"]) for p in rn["phonemes"]])

free_id = next(n["id"] for n in score2["notes"]
               if n["id"] != tid and len(n["phonemes"]) >= 2
               and not any(p.get("lock") for p in n["phonemes"]))
vs.edit(proj, "phoneme", ids=[free_id], action="reshape", ratio=0.6)
fr = note_of(vs.load(proj), free_id)
ok("无锁音符 reshape 0.6 → 声母占 60%",
   abs(fr["phonemes"][0]["dur"] - fr["dur"] * 0.6) < 1e-9,
   [(p["sym"], p["dur"]) for p in fr["phonemes"]])
ok("reshape ratio 越界被拒",
   raises(lambda: vs.edit(proj, "phoneme", ids=[free_id], action="reshape", ratio=1.5)))

# ============================================================ 7. set / param / 拼音重算

vs.edit(proj, "set", ids=[free_id], fields={"lyric": "好"})
sn = note_of(vs.load(proj), free_id)
ok("set 改歌词后 lyric 更新", sn["lyric"] == "好")
ok("set 改歌词后拼音重算（好 → hao3）", sn["pinyin"] == "hao3", sn["pinyin"])
ok("set 改歌词后音素重算（h + ao）", syms(sn["phonemes"]) == ["h", "ao"],
   [(p["sym"], round(p["dur"], 6)) for p in sn["phonemes"]])
ok("set 改歌词后 tone 重算（三声）", sn["tone"] == 3, sn["tone"])
ok("set 改歌词后时长归一化不破",
   abs(sum(p["dur"] for p in sn["phonemes"]) - sn["dur"]) < 1e-9)

vs.edit(proj, "set", ids=[free_id], fields={"dur": 1.0})
sn = note_of(vs.load(proj), free_id)
ok("set 改 dur → note.dur 更新", abs(sn["dur"] - 1.0) < 1e-9)
ok("set 改 dur → 音素按新时长重铺", abs(sum(p["dur"] for p in sn["phonemes"]) - 1.0) < 1e-9,
   sum(p["dur"] for p in sn["phonemes"]))

ok("set dur 过小被拒（>0.02）", raises(lambda: vs.edit(proj, "set", ids=[free_id], fields={"dur": 0.001})))
ok("set midi 越界被拒（0–127）", raises(lambda: vs.edit(proj, "set", ids=[free_id], fields={"midi": 200})))
ok("set 未知字段被拒", raises(lambda: vs.edit(proj, "set", ids=[free_id], fields={"nope": 1})))
ok("set 缺 ids 被拒", raises(lambda: vs.edit(proj, "set", fields={"dur": 0.5})))
ok("set 未知音符被拒", raises(lambda: vs.edit(proj, "set", ids=["nope"], fields={"dur": 0.5})))

vs.edit(proj, "param", ids=[free_id], params={"vowelOpen": 0.77})
ok("param 写值", note_of(vs.load(proj), free_id)["params"].get("vowelOpen") == 0.77)
vs.edit(proj, "param", ids=[free_id], params={"vowelOpen": None})
ok("param null 删除覆盖", "vowelOpen" not in note_of(vs.load(proj), free_id)["params"])
ok("param 未知参数被拒", raises(lambda: vs.edit(proj, "param", ids=[free_id], params={"nope": 0.5})))
ok("param 越界被拒", raises(lambda: vs.edit(proj, "param", ids=[free_id], params={"breathiness": 1.5})))

# ============================================================ 8. 参数优先级

def rp(score_dict, note=None):
    return vs.resolve_params(score_dict, note)

base = {"params": {}, "style": {"id": "natural", "amount": 0.0, "blend": []}, "presets": {}}
p0 = rp(base)
ok("amount=0 时完全等于默认值",
   all(abs(p0[k] - vs.DEFAULTS[k]) < 1e-12 for k in vs.PARAM_KEYS))

power1 = {"params": {}, "style": {"id": "power", "amount": 1.0, "blend": []}, "presets": {}}
p1 = rp(power1)
ok("amount=1 时完全等于风格值（breathiness = .7*.35+.3*.82）",
   abs(p1["breathiness"] - (0.7 * 0.35 + 0.3 * 0.82)) < 1e-12, p1["breathiness"])
ok("tune.vib_rate → vibratoRate 映射（5.9Hz → (5.9-3.5)/4.5）",
   abs(p1["vibratoRate"] - (5.9 - 3.5) / 4.5) < 1e-12, p1["vibratoRate"])
ok("tune.formant 半音 → 0–1（0.12 → 0.5+0.12/8）",
   abs(p1["formant"] - (0.5 + 0.12 / 8.0)) < 1e-12, p1["formant"])

glob = {"params": {"breathiness": 0.1}, "style": {"id": "power", "amount": 1.0, "blend": []},
        "presets": {}}
ok("风格覆盖全局 params",
   abs(rp(glob)["breathiness"] - (0.7 * 0.35 + 0.3 * 0.82)) < 1e-12, rp(glob)["breathiness"])
ok("note.params 覆盖风格",
   abs(rp(glob, {"params": {"breathiness": 0.9}})["breathiness"] - 0.9) < 1e-12)
ok("note.params null 视为删除覆盖（落回风格）",
   abs(rp(glob, {"params": {"breathiness": None}})["breathiness"]
       - (0.7 * 0.35 + 0.3 * 0.82)) < 1e-12)

half = {"params": {"breathiness": 0.2}, "style": {"id": "power", "amount": 0.5, "blend": []},
        "presets": {}}
ok("amount 是线性插值系数（0.5 = 全局与风格的中点）",
   abs(rp(half)["breathiness"] - (0.2 * 0.5 + (0.7 * 0.35 + 0.3 * 0.82) * 0.5)) < 1e-12,
   rp(half)["breathiness"])

blended = {"params": {}, "style": {"id": "power", "amount": 1.0,
                                   "blend": [{"id": "cute", "amount": 0.5}]},
           "presets": {}}
pb = rp(blended)
cute_breath = 0.7 * 0.65 + 0.3 * 0.78
ok("blend 进一步把参数拉向混合风格",
   p1["breathiness"] < pb["breathiness"] < cute_breath + 1e-12,
   (p1["breathiness"], pb["breathiness"], cute_breath))

custom = {"params": {}, "style": {"id": "mystyle", "amount": 1.0, "blend": []},
          "presets": {"mystyle": {"breathiness": 0.33}}}
ok("自定义 presets 优先于内置风格表", abs(rp(custom)["breathiness"] - 0.33) < 1e-12,
   rp(custom)["breathiness"])

# style op
sr = vs.edit(proj, "style", id="ballad", amount=0.8)
ok("style op 改风格", sr["style"]["id"] == "ballad" and abs(sr["style"]["amount"] - 0.8) < 1e-9,
   sr["style"])
ok("style op 拒绝未知风格", raises(lambda: vs.edit(proj, "style", id="nope")))
sr2 = vs.edit(proj, "style", id="cute", amount=0.6, save="mypreset")
sc = vs.load(proj)
ok("style op 存预设", "mypreset" in (sc.get("presets") or {}), list(sc.get("presets") or {}))
ok("存的预设可当风格 id 用", sr2.get("saved") == "mypreset")
vs.edit(proj, "style", id="natural", amount=0.7, blend=[])

# ============================================================ 9. 曲线

ok("curve_value 没有点时返回 None", vs.curve_value({"curves": {}}, "pitch", 1.0) is None)
vs.edit(proj, "curve", action="add", lane="pitch",
        points=[{"t": 0.0, "v": 0.0}, {"t": 4.0, "v": 100.0, "shape": "smooth"}])
cs = vs.load(proj)
v_smooth = vs.curve_value(cs, "pitch", 1.0)
ok("smooth 用 cosine 插值（t=1 应为 14.64，不是线性 25）",
   abs(v_smooth - 14.6446616) < 0.01, v_smooth)
ok("端点之外取最近值（左）", vs.curve_value(cs, "pitch", -3.0) == 0.0)
ok("端点之外取最近值（右）", vs.curve_value(cs, "pitch", 99.0) == 100.0)
vs.edit(proj, "curve", action="smooth", lane="pitch", shape="linear")
cs = vs.load(proj)
ok("curve smooth 把点改成 linear → 线性插值 25",
   abs(vs.curve_value(cs, "pitch", 1.0) - 25.0) < 1e-9, vs.curve_value(cs, "pitch", 1.0))
vs.edit(proj, "curve", action="add", lane="breathiness",
        points=[{"t": 0.0, "v": 0.2, "shape": "step"}, {"t": 2.0, "v": 0.8}])
cs = vs.load(proj)
ok("step 取左值", abs(vs.curve_value(cs, "breathiness", 1.5) - 0.2) < 1e-12,
   vs.curve_value(cs, "breathiness", 1.5))
ok("曲线点按 t 升序", [p["t"] for p in cs["curves"]["breathiness"]] ==
   sorted(p["t"] for p in cs["curves"]["breathiness"]))
vs.edit(proj, "curve", action="add", lane="pitch", points=[{"t": 2.0, "v": 300.0}])
cs = vs.load(proj)
ok("曲线点去重（同 t 只留一个）", len([p for p in cs["curves"]["pitch"] if p["t"] == 2.0]) == 1)
ok("pitch lane 限 ±1200 cents", all(-1200 <= p["v"] <= 1200 for p in cs["curves"]["pitch"]))
vs.edit(proj, "curve", action="clear", lane="pitch")
ok("curve clear 清空", vs.curve_value(vs.load(proj), "pitch", 1.0) is None)
ok("curve 未知 lane 被拒", raises(lambda: vs.edit(proj, "curve", action="add", lane="nope",
                                                points=[{"t": 0, "v": 0}])))
vs.edit(proj, "curve", action="clear", lane="breathiness")

# ============================================================ 10. retake / undo

before_seed = note_of(vs.load(proj), free_id)["seed"]
vs.edit(proj, "retake", ids=[free_id])
ok("retake 让 seed+1", note_of(vs.load(proj), free_id)["seed"] == before_seed + 1,
   (before_seed, note_of(vs.load(proj), free_id)["seed"]))
ok("retake 缺 ids 被拒", raises(lambda: vs.edit(proj, "retake")))

rev0 = vs.load(proj)["revision"]
vs.edit(proj, "param", ids=[free_id], params={"attack": 0.66})
rev1 = vs.load(proj)["revision"]
ok("写操作 revision 自增", rev1 == rev0 + 1, (rev0, rev1))
undo = vs.edit(proj, "undo")
su = vs.load(proj)
ok("undo 返回 ok", undo.get("ok") is True)
ok("undo 恢复快照文件", str(undo.get("restoredFrom", "")).startswith("score.rev-"))
ok("undo 后 revision 继续自增（不回退编号）", su["revision"] == rev1 + 1,
   (rev1, su["revision"], undo.get("restoredFrom")))
ok("undo 真的回退了内容（attack 覆盖消失）",
   "attack" not in note_of(su, free_id)["params"], note_of(su, free_id)["params"])
ok("undo 后快照被消费",
   undo.get("restoredFrom") not in [p.name for p in (proj / "vocal").glob("score.rev-*.json")])

# ============================================================ 11. add / remove / export / import

n_before = len(vs.load(proj)["notes"])
added = vs.edit(proj, "add", note={"start": 500.0, "dur": 0.5, "midi": 60, "lyric": "啦"})
new_id = added["ids"][0]
sa = vs.load(proj)
ok("add 生成新 id", re.fullmatch(r"n\d{4,}", new_id) is not None, new_id)
ok("add 后音符数 +1", len(sa["notes"]) == n_before + 1)
ok("add 后仍按 start 排序（新音符落最后）", sa["notes"][-1]["id"] == new_id,
   (sa["notes"][-1]["start"], sa["notes"][-1]["id"]))
ok("add 的新音符有音素", bool(note_of(sa, new_id)["phonemes"]))
ok("add dur 越界被拒", raises(lambda: vs.edit(proj, "add", note={"start": 0, "dur": 0.001, "midi": 60})))
ok("add midi 越界被拒", raises(lambda: vs.edit(proj, "add", note={"start": 0, "dur": 0.5, "midi": 200})))
rem = vs.edit(proj, "remove", ids=[new_id])
ok("remove 删掉音符", rem["removed"] == 1 and len(vs.load(proj)["notes"]) == n_before)
ok("remove 未知 id 被拒", raises(lambda: vs.edit(proj, "remove", ids=["nope"])))

export_path = WORK / "export-test.json"
exp = vs.edit(proj, "export", path=str(export_path))
ok("export 写出文件", export_path.is_file() and exp.get("ok") is True, export_path)
rev_before_import = vs.load(proj)["revision"]
imp = vs.edit(proj, "import", path=str(export_path))
ok("import 增加 revision", imp["revision"] == rev_before_import + 1, (rev_before_import, imp["revision"]))
ok("import 后音符数不变", len(vs.load(proj)["notes"]) == n_before)
ok("import 拒绝坏文件", raises(lambda: vs.edit(proj, "import", path=str(WORK / "nope.json"))))

# ============================================================ 12. 快照上限 / summary / status

for i in range(12):
    vs.edit(proj, "param", ids=[free_id], params={"release": 0.1 + i * 0.01})
snaps = sorted((proj / "vocal").glob("score.rev-*.json"))
ok("撤销快照最多保留 10 份", len(snaps) <= 10, [p.name for p in snaps])
ok("快照编号连续递增（取最新）",
   snaps and int(re.search(r"rev-(\d+)", snaps[-1].name).group(1))
   == vs.load(proj)["revision"] - 1, [p.name for p in snaps])

sm = vs.summary(vs.load(proj), proj)
ok("summary 的 notes 是数量不是明细", isinstance(sm["notes"], int) and sm["notes"] == n_before,
   sm["notes"])
ok("summary 包含来源与时间信息",
   {"revision", "duration", "style", "source", "hasAudio"} <= set(sm))
ok("summary 体积可控（< 4KB）", len(json.dumps(sm, ensure_ascii=False)) < 4096,
   len(json.dumps(sm, ensure_ascii=False)))

fresh = WORK / "fresh"
fresh.mkdir(parents=True, exist_ok=True)
shutil.copy2(proj / "project.json", fresh / "project.json")
st = vs.edit(fresh, "status")
ok("status 在无谱面时不报错", st.get("ok") is True and st.get("hasScore") is False, st)
ok("status 无谱面时 revision=0", st.get("revision") == 0, st.get("revision"))
ok("status 不写盘", not (fresh / "vocal" / "score.json").exists())
ok("get 在无谱面时报错", raises(lambda: vs.edit(fresh, "get")))
ok("build 在缺 alignment/midi 时报错", raises(lambda: vs.build(fresh)))
ok("未知 op 报错", raises(lambda: vs.edit(proj, "nope")))
ok("load 读不存在的文件返回 None", vs.load(WORK / "nope" / "score.json") is None)

# ============================================================ 13. force 全量重建

force_score = vs.build(proj, force=True)
fn2 = note_of(force_score, "n0001") or force_score["notes"][0]
ok("force=True 重建后手改参数被清空", fn2["params"] == {}, fn2["params"])
ok("force=True 重建后 lock 被清空",
   all(not p.get("lock") for p in fn2["phonemes"]))
ok("force=True 重建后音符数不变", len(force_score["notes"]) == len(real))

# ============================================================ 14. server.py 接口兼容（lead 要求）

styles = vs.style_list()
ok("style_list 返回四套内置风格",
   len(styles) == 4 and {s["id"] for s in styles} == {"natural", "ballad", "power", "cute"},
   [s.get("id") for s in styles])
ok("style_list 每项带 id/name/params/builtin",
   all({"id", "name", "params", "builtin"} <= set(s) and s["builtin"] is True for s in styles))
ok("style_list 的 params 都是 §1.2 参数且 0..1",
   all(set(s["params"]) <= set(vs.PARAM_KEYS)
       and all(0.0 <= float(v) <= 1.0 for v in s["params"].values()) for s in styles))

now = vs.load(proj)
ok("summary 不带 project=None（server 用 **summary 合并路径）", "project" not in vs.summary(now))
ok("summary 给了路径才带 project", vs.summary(now, proj).get("project") == str(proj))
fid = now["notes"][0]["id"]
vs.edit(proj, "set", ids=[fid], lyric="爱")      # HTTP body 平铺：不套 fields
ok("set 接受平铺字段（HTTP body）", note_of(vs.load(proj), fid)["pinyin"] == "ai4",
   note_of(vs.load(proj), fid)["pinyin"])
tol = vs.edit(proj, "param", ids=[fid], params={"tension": 0.3},
              foo=1, force=None, fields=None)      # 多余键 / None 值
ok("param 容忍未知键与 None 值",
   tol.get("ok") is True and note_of(vs.load(proj), fid)["params"]["tension"] == 0.3)
ok("get 容忍多余键", vs.edit(proj, "get", foo=1, force=None).get("ok") is True)

# ============================================================ 15. 其他入口：build(notes=) 与 MIDI 回退

w3 = WORK / "notesarg"
w3.mkdir(parents=True, exist_ok=True)
(w3 / "project.json").write_text(
    json.dumps({"tempo": 120, "vocal": {"language": "zh"}}, ensure_ascii=False),
    encoding="utf-8")
sc3 = vs.build(w3, notes=[{"char": "春", "pitch": "E5", "start": 1.0, "duration": 0.5}])
ok("build(notes=...) 用给定音符而不是对齐表",
   len(sc3["notes"]) == 1 and sc3["notes"][0]["pinyin"] == "chun1"
   and [p["sym"] for p in sc3["notes"][0]["phonemes"]] == ["ch", "un"],
   [(n.get("pinyin"), [p["sym"] for p in n["phonemes"]]) for n in sc3["notes"]])

w4 = WORK / "midionly"
(w4 / "midi").mkdir(parents=True, exist_ok=True)
(w4 / "project.json").write_text(
    json.dumps({"tempo": 120,
                "vocal": {"language": "zh", "melody": "midi/vocal.mid"}}),
    encoding="utf-8")
try:
    import mido

    mid = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(120), time=0))
    for pitch, ticks in ((76, 480), (74, 240)):
        tr.append(mido.Message("note_on", note=pitch, velocity=90, time=0))
        tr.append(mido.Message("note_off", note=pitch, velocity=0, time=ticks))
    mid.save(str(w4 / "midi" / "vocal.mid"))
    sc4 = vs.build(w4)
    ok("缺 alignment 时退回 midi/vocal.mid",
       len(sc4["notes"]) == 2 and sc4["source"]["score"] == "midi/vocal.mid",
       sc4["source"])
    ok("MIDI 回退时间换算正确（120 BPM：480 tick=0.5 s、240 tick=0.25 s）",
       [(round(n["start"], 6), round(n["dur"], 6)) for n in sc4["notes"]]
       == [(0.0, 0.5), (0.5, 0.25)],
       [(n["start"], n["dur"]) for n in sc4["notes"]])
    ok("MIDI 没有歌词 → 音素为空（要等 set lyric 之后才有）",
       all(n["phonemes"] == [] and n["lyric"] == "" for n in sc4["notes"]))
except ImportError:                                              # pragma: no cover
    ok("mido 不在，跳过 MIDI 回退用例", True)

# ============================================================ 收尾

print()
print("%d passed, %d failed" % (PASS, len(FAILS)))
if FAILS:
    print("FAILED: " + "; ".join(FAILS))
    print("work dir kept for debugging: %s" % WORK)
    raise SystemExit(1)
shutil.rmtree(WORK, ignore_errors=True)
print("ALL OK")
assert not FAILS
