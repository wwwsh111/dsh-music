"""编曲分层：把「每段该有哪些层」写成可审计的规则。

compose 里的乐器函数管「怎么弹」，这里管「该不该出现」：

* :func:`plan_layers`  给每个段落一份目标分层表（按能量与角色）
* :func:`apply_policy` 按软策略删掉明显违规的主奏音符
* :func:`layer_audit`  把实际写出的音符映射回段落，和分层表对照

音符时间在 compose 里是秒 ``(midi, start_sec, dur_sec, vel)``，段落边界在
arr 里是「小节 + 每小节拍数」。spb（每拍秒数）由调用方传入；省略时按
「音符总跨度 / 全曲总拍数」推一个，够审计用——compose 一律传真值。
"""

from .roles import canon_role

# 同响度层级的乐器主奏：每段最多 2 条，主歌/前奏/尾奏一条都不该有。
LEAD_TRACKS = {"lead", "gtr_lead"}

# 轨道占的频段（用于冲突提示）。
BAND_OF = {
    "drums": "低+高", "bass": "低", "pad": "中低", "keys": "中",
    "guitar": "中", "gtr_rhythm_l": "中", "gtr_rhythm_r": "中",
    "gtr_lead": "中高", "lead": "中高", "vocal": "中", "vocal-harmony": "中",
}

# 稳定排序：叠层顺序从下到上（节奏组 → 和声 → 主奏）。
LAYER_ORDER = ["drums", "bass", "guitar", "gtr_rhythm_l", "gtr_rhythm_r",
               "keys", "pad", "gtr_lead", "lead"]

ROCK_GENRES = {"rock", "metal", "punk", "emo", "vocalrock"}

# 人声不参与分层表（它由 melody 决定），只进频段表。
NON_LAYER_TRACKS = {"vocal", "vocal-harmony"}

# 前奏/尾奏是对称的两头：只留和声与节奏吉他，不放鼓、贝斯、主奏。
QUIET_ROLES = ("intro", "outro")

# 这些角色不允许出现主奏；主歌留白是把副歌抬起来的最低成本。
NO_LEAD_ROLES = ("intro", "outro", "verse")

# 拍的小容差：performance.apply 会给音符几十毫秒的偏移，
# 落在段落边界上的音符算给后一段，不能被误判成上一段的尾巴。
_TOL = 0.05


def _is_rock(genre):
    return str(genre or "").strip().lower() in ROCK_GENRES


def _is_lead_track(tid):
    """审计用的主奏判定。

    policy 只动 LEAD_TRACKS（lead/gtr_lead），但工程里可能有 gtr_lead_l/r、
    lead_2 这类变体；审计按名字含 lead 认，才能把「主奏 >2」抓出来。
    """
    tid = str(tid or "")
    return tid in LEAD_TRACKS or "lead" in tid


def plan_layers(role, energy, genre=None):
    """返回该段的目标分层（顺序即叠层顺序）。

    阈值：drums 0.3 / bass 0.35 / keys 常驻 / pad 0.45 / 节奏吉他 0.55 /
    主奏 0.75 或 chorus·solo。再按角色精修：
    intro·outro 去掉鼓和贝斯（两头轻），verse 去掉主奏，bridge 留白
    （只留 drums/bass/keys/pad）。
    """
    role = canon_role(role or "")
    energy = float(energy or 0.0)
    rock = _is_rock(genre)
    layers = set()

    if energy >= 0.3 or role in ("intro", "solo", "outro"):
        layers.add("drums")
    if energy >= 0.35:
        layers.add("bass")
    layers.add("keys")  # 常驻：和声是段落之间唯一的粘合剂
    if energy >= 0.45:
        layers.add("pad")
    # 节奏吉他在 0.45 入场（原来 0.55）：语料/成片里主歌是有吉他的，
    # 0.55 让主歌只剩鼓贝斯键盘，副歌一进来吉他才出现，听感是「突然加轨」。
    if energy >= 0.45:
        layers.add("gtr_rhythm_l")
        if rock:
            layers.add("gtr_rhythm_r")
    if energy >= 0.75 or role in ("chorus", "solo"):
        layers.add("gtr_lead" if rock else "lead")

    if role in QUIET_ROLES:
        # 两头对称：只撤贝斯和铺底，鼓留镲（compose 在这两段只写 crash/ride/hat
        # 和末尾军鼓滚奏，撤掉反而把「推进感」删了）。
        layers -= {"bass", "pad"}
        layers &= {"drums", "keys", "pad", "gtr_rhythm_l", "gtr_rhythm_r", "guitar"}
        layers.add("gtr_rhythm_l")  # 前奏的吉他 riff 是 design 的一部分，别被能量阈值挤掉
    elif role == "verse":
        layers -= {"lead", "gtr_lead"}
        layers -= {"pad"}  # 主歌去掉铺底：留给预副歌加进来，副歌才有「垫厚」这一级
    elif role == "bridge":
        # 桥段留白：鼓可以留（后面还要顶回副歌），其余重层撤掉
        layers &= {"drums", "bass", "keys", "pad"}

    return [layer for layer in LAYER_ORDER if layer in layers]


# --------------------------------------------------------------- 段落区间

def _section_order(arr):
    """把 arr 展开成按 startBar 排序的区间表（拍坐标，0 起）。"""
    spans = []
    for sid, a in (arr or {}).items():
        a = a or {}
        bpb = float(a.get("bpb") or 4.0)
        try:
            start_bar = int(a.get("startBar") or 1)
        except (TypeError, ValueError):
            start_bar = 1
        bars = max(0.0, float(a.get("bars") or 0.0))
        start = (start_bar - 1) * bpb
        spans.append({"sec": sid,
                      "role": canon_role(a.get("role") or ""),
                      "start": start,
                      "end": start + bars * bpb,
                      "bars": bars,
                      "bpb": bpb,
                      "energy": float(a.get("energy") or 0.0)})
    spans.sort(key=lambda s: (s["start"], s["sec"]))
    return spans


def _infer_spb(tracks, arr):
    """由「最后一个音符的结束秒 / 全曲总拍数」推每拍秒数。

    数据本来就是拍坐标时比值约等于 1；数据是秒时就是真实 spb。
    推不出来（没有音符/没有段落）就按 1 处理。
    """
    total_beats = 0.0
    for a in (arr or {}).values():
        a = a or {}
        bpb = float(a.get("bpb") or 4.0)
        total_beats += max(0.0, float(a.get("bars") or 0.0)) * bpb
    last = 0.0
    for notes in (tracks or {}).values():
        for note in notes or []:
            try:
                last = max(last, float(note[1]) + max(0.0, float(note[2])))
            except (TypeError, ValueError, IndexError):
                continue
    if total_beats <= 0 or last <= 0:
        return 1.0
    ratio = last / total_beats
    if 0.1 <= ratio <= 3.0:
        return ratio
    return 1.0


def _resolve_spb(tracks, arr, spb):
    try:
        value = float(spb or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    return value if value > 0 else _infer_spb(tracks, arr)


def _note_beat(note, spb):
    try:
        return float(note[1]) / spb
    except (TypeError, ValueError, IndexError, ZeroDivisionError):
        return None


def _find_span(beat, spans):
    """beat 落在哪个段；边界上算给后一段（见 _TOL）。"""
    if beat is None:
        return None
    for span in spans:
        if beat < span["start"] - _TOL:
            return None
        if beat < span["end"] - _TOL:
            return span
    return None


# --------------------------------------------------------------- 审计

def layer_audit(tracks, arr, spb=None):
    """把实际音符映射回段落，和 plan_layers 的目标分层对照。

    返回 ``{"perSection", "leadCount", "issues", "bands"}``：
    perSection 每段 expected/present/missing/extra；leadCount 每段主奏条数；
    bands 是频段分工（byTrack / perSection / conflicts）。
    issues 只报三件明显的事：主奏 >2、主歌·前奏·尾奏出现主奏、该有声部整段空。
    """
    spb = _resolve_spb(tracks, arr, spb)
    spans = _section_order(arr)

    present_hits = {s["sec"]: set() for s in spans}
    lead_count_raw = {s["sec"]: 0 for s in spans}
    bands_by_track = {}
    for tid, notes in (tracks or {}).items():
        if not notes:
            continue
        bands_by_track[tid] = BAND_OF.get(tid) or ("中高" if _is_lead_track(tid) else "未知")
        hit = set()
        for note in notes:
            span = _find_span(_note_beat(note, spb), spans)
            if span is not None:
                hit.add(span["sec"])
        for sid in hit:
            present_hits[sid].add(tid)
            if _is_lead_track(tid):
                lead_count_raw[sid] += 1

    per_section = []
    lead_count = {}
    issues = []
    bands_per_section = {}
    conflicts = []

    for span in spans:
        sid = span["sec"]
        role = span["role"]
        data = (arr.get(sid) or {})
        expected = list(data.get("layers") or [])
        if not expected:
            # 老工程/手工 arr 没有 layers：按规则现场补一份，别让审计空转
            expected = plan_layers(role, span["energy"])

        hits = present_hits.get(sid) or set()
        present = [layer for layer in LAYER_ORDER
                   if layer in hits and layer not in NON_LAYER_TRACKS]
        present += sorted(tid for tid in hits
                          if tid not in LAYER_ORDER and tid not in NON_LAYER_TRACKS)
        missing = [layer for layer in expected if layer not in present]
        extra = [layer for layer in present if layer not in expected]
        leads = lead_count_raw.get(sid) or 0
        lead_count[sid] = leads

        per_section.append({"sec": sid, "role": role, "expected": expected,
                            "present": present, "missing": missing,
                            "extra": extra})

        if role in NO_LEAD_ROLES and leads:
            issues.append(f"「{sid}」段不该有主奏（{leads} 条）")
        elif leads > 2:
            issues.append(f"「{sid}」段主奏 {leads} 条（lead/gtr_lead），建议 ≤2")
        if not present and expected:
            issues.append(f"「{sid}」段应有 {'/'.join(expected)}，实际没有音符")

        band_map = {}
        for tid in hits:
            band = BAND_OF.get(tid) or ("中高" if _is_lead_track(tid) else "未知")
            band_map.setdefault(band, []).append(tid)
        bands_per_section[sid] = band_map
        for band in ("低", "中高"):
            tids = band_map.get(band) or []
            if len(tids) >= 3:
                conflicts.append(f"「{sid}」{band}频段 {len(tids)} 轨："
                                 f"{'/'.join(sorted(tids))}")

    bands = {"byTrack": bands_by_track, "perSection": bands_per_section,
             "conflicts": conflicts}
    return {"perSection": per_section, "leadCount": lead_count,
            "issues": issues, "bands": bands}


# --------------------------------------------------------------- 策略

_OFF_VALUES = {"off", "none", "false", "no", "0"}


def apply_policy(tracks, arr, strict="soft", spb=None):
    """按编排策略清理 tracks，返回 ``(tracks, removed)``。

    strict="soft"（默认）只删两类明显违规的音符：
      1) intro/outro 里的 lead/gtr_lead；
      2) verse 里的 lead/gtr_lead。
    其余音符一律不动；只删音符、不删轨道——被删空的轨道保留原键、值置 []
    （写 MIDI 的循环已经跳过空列表，_track_table 也跳过空轨道），
    这样调用方永远不用防 KeyError。
    ``removed`` 形如 ``{"gtr_lead": ["outro8"]}``，记录每个轨在哪些段被删过。
    """
    tracks = dict(tracks or {})
    if str(strict).strip().lower() in _OFF_VALUES or strict is None:
        return tracks, {}

    spb = _resolve_spb(tracks, arr, spb)
    spans = _section_order(arr)
    removed = {}
    for tid in list(tracks.keys()):
        if tid not in LEAD_TRACKS:
            continue
        notes = tracks.get(tid) or []
        if not notes:
            continue
        keep = []
        cut = []
        for note in notes:
            span = _find_span(_note_beat(note, spb), spans)
            role = span["role"] if span is not None else None
            if role in NO_LEAD_ROLES:
                if span["sec"] not in cut:
                    cut.append(span["sec"])
                continue
            keep.append(note)
        if cut:
            tracks[tid] = keep
            removed[tid] = cut
    return tracks, removed


# --------------------------------------------------------------- 执行分层

_LAYER_FOLD = {"gtr_rhythm_l": "gtr_rhythm_l", "gtr_rhythm_r": "gtr_rhythm_r",
               "guitar": "gtr_rhythm_l", "guitar_l": "gtr_rhythm_l",
               "gtr_lead_l": "gtr_lead", "gtr_lead_r": "gtr_lead",
               "lead_2": "lead"}


def apply_layers(tracks, arr, spb=None):
    """按 ``arr[sid]["layers"]`` 真正撤掉该段不该出现的层，返回 ``(tracks, removed)``。

    和 :func:`apply_policy` 的分工：policy 管「主奏不该在哪些段」（删音符前先判角色），
    这里管「这一段的编制表」——段落计划说只有 drums/keys/gtr，那 bass/pad 在这段
    的音符就删掉。这是编曲标准真正「每次生效」的那一步：没有它，层数表只是文案。

    只删音符、不删轨道键（空列表照旧跳过写 MIDI），``removed`` 形如
    ``{"bass": ["intro1", "outro7"]}``，可直接并进 policy 的 removed。
    """
    tracks = dict(tracks or {})
    spb = _resolve_spb(tracks, arr, spb)
    spans = _section_order(arr)
    if not spans:
        return tracks, {}

    allowed = {}
    for span in spans:
        data = arr.get(span["sec"]) or {}
        plan = list(data.get("layers") or [])
        if not plan:
            plan = plan_layers(span["role"], span["energy"])
        allowed[span["sec"]] = set(plan)

    removed = {}
    for tid in list(tracks.keys()):
        if tid in NON_LAYER_TRACKS:
            continue
        notes = tracks.get(tid) or []
        if not notes:
            continue
        layer = _LAYER_FOLD.get(tid, tid)
        keep, cut = [], []
        for note in notes:
            span = _find_span(_note_beat(note, spb), spans)
            if span is None or layer in allowed[span["sec"]]:
                keep.append(note)
            elif span["sec"] not in cut:
                cut.append(span["sec"])
        if cut:
            tracks[tid] = keep
            removed.setdefault(tid, []).extend(cut)
    return tracks, removed
