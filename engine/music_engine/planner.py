"""可编辑的总谱（plan.yaml）：像改一份制作方案一样改整首歌。

借鉴 ACE Music v1 Flash 的「先计划，再生成」：模型在写任何音符前先把
tempo / key / 拍号 / 段落 / 和弦写出来，人能读、能改。这里把同一层搬到
dsh-music：`music_plan` 把工程导出为 <project>/plan.yaml（带中文注释的 YAML），
改完 `action=apply` 校验后写回工程并能立刻重编。

plan.yaml 结构：
    title: 歌名
    genre: citypop            # 曲风 id（music_genres list 可查）
    tempo: 110                # BPM 40–240
    key: C                    # C / Am / F#m / Bb ...
    meter: 4/4                # 4/4 3/4 6/8 12/8 2/4
    seed: 7
    brief: 放松的城市夜晚      # 风格/情绪提示（写进 project.modifiers）
    vocal:
      language: zh
      voice: feiyu
      style: cute
    sections:
      - id: intro1
        role: intro
        bars: 4
        energy: 0.25
        chords: [vi, IV, vi, IV]   # 可选：每小节一个罗马数字和弦，如 [i, bVI, bIII, bVII]
        # 也可写 [{bar: 0, beat: 0, chord: i}, {bar: 0, beat: 2, chord: bVII}]
        lyrics:                    # 可选：该段歌词（一行一句）；写了就替换该段歌词
          - ...
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import yaml

from .genres import get_genre
from .lyrics import load_lyrics, set_lyrics
from .project import METERS, beats_per_bar, load_project, save_project
from .util import parse_chord, parse_key

_VALID_METERS = set(METERS) if "METERS" in globals() else {"4/4", "3/4", "2/4", "6/8", "12/8"}

_HEADER = """# dsh-music 总谱 plan.yaml —— 改完用 music_plan action=apply 写回工程并按谱重编
# 字段说明：
#   title / genre / tempo / key / meter / seed / brief（风格情绪）
#   vocal: language(zh/en/ja/yue) / voice / style
#   sections: 按顺序排列的段落；id 唯一；role 是 canonical 角色（intro/verse/prechorus/
#             chorus/bridge/solo/outro 等）；bars 小节数；energy 0–1；
#             chords 可选：每小节一个罗马数字和弦（i, IV, V7, bVII, vi, Imaj7...）
#             或 [{bar: 段内0起, beat: 拍, chord: 符号}]；留空则自动生成和声进行；
#             lyrics 可选：该段歌词行，写了就替换歌词文件里这一段。
# 校验失败会指出具体字段；写回后原工程 project.json 会同步更新。
"""


def plan_path(project_path):
    p = Path(project_path)
    if p.is_file():
        p = p.parent
    return p / "plan.yaml"


def plan_from_project(project, base=None):
    """工程 -> plan dict（不含注释）。"""
    lyrics = load_lyrics(base) if base is not None else None
    vocal = project.get("vocal") or {}
    out = {
        "title": project.get("title") or project.get("id"),
        "genre": project.get("genre"),
        "tempo": float(project.get("tempo") or 120),
        "key": (project.get("key") or {}).get("tonic", "") + ("m" if (project.get("key") or {}).get("mode") == "minor" else ""),
        "meter": project.get("meter") or "4/4",
        "seed": int(project.get("seed") or 1),
        "brief": " ".join(project.get("modifiers") or []),
        "vocal": {
            "language": vocal.get("language") or "zh",
            "voice": vocal.get("voice") or "feiyu",
            "style": vocal.get("style") or "cute",
        },
        "sections": [],
    }
    if out["tempo"] == int(out["tempo"]):
        out["tempo"] = int(out["tempo"])
    # 歌词按段名索引
    lyr_by_sec = {}
    for ls in (lyrics or {}).get("sections") or []:
        sid = ls.get("section")
        lines = []
        for ln in ls.get("lines") or []:
            t = ln.get("text") if isinstance(ln, dict) else str(ln)
            if t:
                lines.append(t)
        if lines:
            lyr_by_sec[sid] = lines
    for sec in project.get("sections") or []:
        item = {"id": sec.get("id"), "role": sec.get("role"),
                "bars": int(sec.get("bars") or 0), "energy": float(sec.get("energy") or 0.6)}
        plan = sec.get("chordPlan") or []
        if plan:
            # 只保留每小节一个和弦的简单进行；有半小节变化时用完整表
            simple = all(abs(float(c.get("beat") or 0)) < 1e-6 and int(c.get("bar") or 0) == i
                         for i, c in enumerate(plan))
            if simple:
                item["chords"] = [c.get("chord") for c in plan]
            else:
                item["chords"] = [{"bar": int(c.get("bar") or 0), "beat": float(c.get("beat") or 0),
                                   "chord": c.get("chord")} for c in plan]
        else:
            item["chords"] = list(sec.get("chords") or [])
        lines = lyr_by_sec.get(sec.get("id"))
        if lines:
            item["lyrics"] = lines
        out["sections"].append(item)
    return out


def dump_plan(plan):
    body = yaml.safe_dump(plan, allow_unicode=True, sort_keys=False, width=110)
    return _HEADER + body


def write_plan(project_path, plan=None):
    p = Path(project_path)
    if p.is_file():
        p = p.parent
    if plan is None:
        plan = plan_from_project(load_project(p), p)
    text = dump_plan(plan)
    fp = p / "plan.yaml"
    fp.write_text(text, encoding="utf-8")
    return fp, text


def _chord_list(sid, raw, bars, bpb):
    """校验一段的 chords，返回 chordPlan 列表 [{bar, beat, chord}]。"""
    if raw is None or raw == []:
        return None
    out = []
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[\s,|]+", raw.strip()) if x]
    if not isinstance(raw, list):
        raise ValueError(f"段 {sid}: chords 必须是列表或字符串")
    if all(isinstance(x, str) for x in raw):
        # 字符串列表 = 每小节一个和弦（第 i 个符号落在第 i 小节第 0 拍）
        for i, sym in enumerate(raw):
            out.append({"bar": int(i), "beat": 0.0, "chord": str(sym)})
    else:
        for item in raw:
            if not isinstance(item, dict) or not item.get("chord"):
                raise ValueError(f"段 {sid}: chords 的每一项要么是罗马数字字符串，要么是 {{bar, beat, chord}}")
            out.append({"bar": int(item.get("bar") or 0), "beat": float(item.get("beat") or 0.0),
                        "chord": str(item["chord"])})
    out.sort(key=lambda c: (c["bar"], c["beat"]))
    for c in out:
        if c["bar"] < 0 or c["bar"] >= bars:
            raise ValueError(f"段 {sid}: 和弦 {c['chord']} 所在小节 bar={c['bar']} 超出该段 {bars} 小节（从 0 数）")
        if c["beat"] < 0 or c["beat"] >= bpb + 1e-9:
            raise ValueError(f"段 {sid}: 和弦 {c['chord']} 的 beat={c['beat']} 超出小节拍数 {bpb}")
    return out


def validate_plan(plan):
    """校验 plan dict；返回规范化后的拷贝或抛 ValueError（指出具体字段）。"""
    if not isinstance(plan, dict):
        raise ValueError("plan.yaml 顶层必须是一个映射")
    errs = []
    data = {}
    data["title"] = str(plan.get("title") or "song").strip()[:80] or "song"
    genre = str(plan.get("genre") or "").strip().lower()
    try:
        pack = get_genre(genre)
        data["genre"] = genre
    except Exception:
        raise ValueError(f"genre={plan.get('genre')!r} 无法识别（music_genres list 查看可用曲风）")
    try:
        tempo = float(plan.get("tempo") or 120)
        if not (40 <= tempo <= 240):
            raise ValueError()
        data["tempo"] = int(tempo) if tempo == int(tempo) else round(tempo, 2)
    except Exception:
        raise ValueError(f"tempo={plan.get('tempo')!r} 非法（BPM 需在 40–240 之间）")
    try:
        key_obj = parse_key(str(plan.get("key") or "C"))
        data["key"] = str(plan.get("key") or "C")
    except Exception as exc:
        raise ValueError(f"key={plan.get('key')!r} 无法识别: {exc}")
    meter = str(plan.get("meter") or "4/4").replace(" ", "")
    if meter not in _VALID_METERS:
        raise ValueError(f"meter={meter!r} 不支持；可用：{', '.join(sorted(_VALID_METERS))}")
    data["meter"] = meter
    try:
        data["seed"] = int(plan.get("seed") or 1)
    except Exception:
        raise ValueError(f"seed={plan.get('seed')!r} 必须是整数")
    brief = plan.get("brief") or ""
    if isinstance(brief, list):
        brief = " ".join(str(x) for x in brief)
    data["brief"] = str(brief).strip()
    vocal = plan.get("vocal") or {}
    if not isinstance(vocal, dict):
        raise ValueError("vocal 必须是映射 {language, voice, style}")
    lang = str(vocal.get("language") or "zh").lower()
    if lang not in ("zh", "en", "ja", "yue", "ko", "auto"):
        raise ValueError(f"vocal.language={lang!r} 不支持（zh/en/ja/yue/ko/auto）")
    data["vocal"] = {"language": lang,
                     "voice": str(vocal.get("voice") or "feiyu"),
                     "style": str(vocal.get("style") or "cute")}
    sections = plan.get("sections")
    if not isinstance(sections, list) or not sections:
        raise ValueError("sections 不能为空：至少一个段落")
    bpb = beats_per_bar(meter)
    seen = set()
    norm_secs = []
    for idx, sec in enumerate(sections):
        if not isinstance(sec, dict):
            raise ValueError(f"sections[{idx}] 必须是映射")
        sid = str(sec.get("id") or "").strip()
        if not sid:
            raise ValueError(f"sections[{idx}] 缺少 id")
        if not re.match(r"^[A-Za-z0-9_\-]+$", sid):
            raise ValueError(f"sections[{idx}].id={sid!r} 只能含字母数字_-")
        if sid in seen:
            raise ValueError(f"sections[{idx}].id={sid!r} 重复")
        seen.add(sid)
        role = str(sec.get("role") or "verse").strip().lower()
        try:
            bars = int(sec.get("bars") or 0)
        except Exception:
            raise ValueError(f"段 {sid}: bars={sec.get('bars')!r} 必须是整数")
        if not (1 <= bars <= 64):
            raise ValueError(f"段 {sid}: bars={bars} 超出范围（1–64）")
        try:
            energy = float(sec.get("energy") if sec.get("energy") is not None else 0.6)
        except Exception:
            raise ValueError(f"段 {sid}: energy={sec.get('energy')!r} 必须在 0–1")
        if not (0 <= energy <= 1):
            raise ValueError(f"段 {sid}: energy={energy} 必须在 0–1")
        try:
            chords = _chord_list(sid, sec.get("chords"), bars, bpb)
            if chords:
                for c in chords:
                    parse_chord(c["chord"], key_obj)
        except ValueError as exc:
            if "和弦" in str(exc) or "无法识别" in str(exc):
                raise
            raise
        item = {"id": sid, "role": role, "bars": bars, "energy": round(energy, 3)}
        if chords:
            item["chords"] = chords
        ly = sec.get("lyrics")
        if ly:
            if isinstance(ly, str):
                ly = [ln.strip() for ln in ly.splitlines() if ln.strip()]
            if not isinstance(ly, list):
                raise ValueError(f"段 {sid}: lyrics 必须是字符串列表")
            item["lyrics"] = [str(x).strip() for x in ly if str(x).strip()]
        norm_secs.append(item)
    total = sum(s["bars"] for s in norm_secs)
    if total > 400:
        raise ValueError(f"总小节数 {total} 过大（上限 400）")
    data["sections"] = norm_secs
    data["_raw"] = plan
    return data


def apply_plan(project_path, yaml_text=None, compose=True, seed=None):
    """解析并写回 plan.yaml -> project.json；可选立即重编。"""
    p = Path(project_path)
    if p.is_file():
        p = p.parent
    project = load_project(p)
    if yaml_text is None:
        fp = p / "plan.yaml"
        if not fp.exists():
            raise ValueError("找不到 plan.yaml；先运行 music_plan action=get 生成，或传 yaml/file")
        yaml_text = fp.read_text(encoding="utf-8-sig")
    try:
        raw = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"plan.yaml 不是合法 YAML: {exc}")
    data = validate_plan(raw)
    project["title"] = data["title"]
    project["genre"] = data["genre"]
    project["tempo"] = data["tempo"]
    project["key"] = parse_key(data["key"])
    project["meter"] = data["meter"]
    project["seed"] = data["seed"]
    project["modifiers"] = [x for x in re.split(r"[\s,，]+", data["brief"]) if x]
    project.setdefault("vocal", {}).update(data["vocal"])

    # 段落：重建 startBar，保留歌词文件里的文本（除非 plan 给了 lyrics）
    old_secs = {s.get("id"): s for s in project.get("sections") or []}
    new_sections = []
    plan_chords = {}
    start = 1
    lyrics_text_parts = []
    any_plan_lyrics = False
    for s in data["sections"]:
        sec = {"id": s["id"], "role": s["role"], "startBar": start, "bars": s["bars"],
               "energy": s["energy"]}
        old = old_secs.get(s["id"]) if old_secs else None
        if old and old.get("groove"):
            sec["groove"] = old["groove"]
        if s.get("chords"):
            plan_chords[s["id"]] = s["chords"]
            sec["chordPlan"] = [{"bar": c["bar"], "beat": c["beat"], "chord": c["chord"]} for c in s["chords"]]
            sec["chords"] = [c["chord"] for c in s["chords"]]
        elif old:
            if old.get("chords"):
                sec["chords"] = old["chords"]
            if old.get("chordPlan"):
                sec["chordPlan"] = old["chordPlan"]
        if s.get("lyrics"):
            any_plan_lyrics = True
            lyrics_text_parts.append(f"[{s['id']}]\n" + "\n".join(s["lyrics"]))
        else:
            # 沿用现有歌词（load_lyrics 之后按段名拼）
            pass
        new_sections.append(sec)
        start += s["bars"]

    # 保存旧的曲风参数等：plan 改了 genre 时删掉旧的 genrePack 让 compose 重新解析
    if old_secs and project.get("genrePack") and data["genre"] != old_secs.get("_genre"):
        pass
    project["sections"] = new_sections
    if plan_chords:
        project["planChords"] = plan_chords
    else:
        project.pop("planChords", None)

    # 歌词：plan 里给了任一段歌词时，合并现有歌词（保留未写的段）后写回
    if any_plan_lyrics:
        existing = load_lyrics(p).get("text") or ""
        # 解析现有文本按 [段名] 分块
        blocks = {}
        cur = None
        for ln in existing.splitlines():
            m = re.match(r"^\s*\[([^\]]+)\]\s*$", ln)
            if m:
                cur = m.group(1).strip()
                blocks[cur] = []
            elif cur is not None:
                blocks[cur].append(ln)
        for s in data["sections"]:
            if s.get("lyrics"):
                blocks[s["id"]] = list(s["lyrics"])
        merged = []
        for s in new_sections:
            if blocks.get(s["id"]):
                merged.append(f"[{s['id']}]")
                merged.extend([x for x in blocks[s["id"]] if x.strip()])
                merged.append("")
        set_lyrics(p, "\n".join(merged).strip() + "\n")

    save_project(p, project)
    write_plan(p, {k: v for k, v in plan_from_project(project, p).items()})
    res = {"ok": True, "project": str(p), "file": str(p / "plan.yaml"),
           "title": data["title"], "genre": data["genre"], "tempo": data["tempo"],
           "key": data["key"], "meter": data["meter"],
           "sections": [{"id": s["id"], "role": s["role"], "bars": s["bars"], "energy": s["energy"]} for s in data["sections"]],
           "totalBars": sum(s["bars"] for s in data["sections"]),
           "customChords": sorted(plan_chords.keys())}
    if compose:
        from . import compose as compose_mod
        out = compose_mod.compose(p, seed=seed)
        res["compose"] = {"ok": out.get("ok"), "durationSec": out.get("durationSec"),
                          "vocalNotes": out.get("vocalNotes"), "score": out.get("score")}
    return res


def plan_action(project_path, args=None):
    args = args or {}
    action = (args.get("action") or args.get("op") or "get").lower()
    p = Path(project_path)
    if p.is_file():
        p = p.parent
    if action in ("get", "show", "export", "status"):
        project = load_project(p)
        fp = p / "plan.yaml"
        if fp.exists():
            text = fp.read_text(encoding="utf-8-sig")
            source = "file"
        else:
            fp, text = write_plan(p, plan_from_project(project, p))
            source = "generated"
        if args.get("output"):
            out = Path(args["output"])
            if not out.is_absolute():
                out = p / out
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
        return {"ok": True, "project": str(p), "action": "get", "source": source,
                "file": str(fp), "yaml": text,
                "hint": "改这份 YAML 后用 music_plan action=apply（或直接传 yaml 文本）写回并重编"}
    if action in ("apply", "save", "set", "write"):
        text = args.get("yaml") or args.get("text") or args.get("plan")
        file_arg = args.get("file")
        if not text and file_arg:
            f = Path(file_arg)
            if not f.is_absolute():
                f = p / f
            if not f.exists():
                raise ValueError(f"找不到 plan 文件: {file_arg}")
            text = f.read_text(encoding="utf-8-sig")
        if not text:
            fp = p / "plan.yaml"
            if not fp.exists():
                raise ValueError("需要 yaml（plan 文本）或 file；也可先 action=get 生成 plan.yaml")
            text = fp.read_text(encoding="utf-8-sig")
        return apply_plan(p, text, compose=bool(args.get("compose", True)), seed=args.get("seed"))
    if action in ("reset", "clear"):
        project = load_project(p)
        project.pop("planChords", None)
        save_project(p, project)
        fp, text = write_plan(p, plan_from_project(project, p))
        return {"ok": True, "project": str(p), "action": "reset", "file": str(fp),
                "message": "plan.yaml 已按当前工程重新生成；自定义和弦覆盖已清除"}
    raise ValueError(f"未知 action: {action}（可用 get/apply/reset）")
