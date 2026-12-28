import csv
import shutil
import uuid
from pathlib import Path

from . import dsp
from .project import beats_per_bar, load_project
from .util import ensure_dir, jdump

BEATS_PER_BAR = 4
_SUBTYPES = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT"}


def _bpb(project):
    return beats_per_bar(project)


def _sec(project):
    bpm = float(project["tempo"])
    bpb = _bpb(project)
    total = sum(int(s["bars"]) for s in project["sections"])
    return total * bpb * 60.0 / bpm


def _audacity_labels(project, path):
    bpm = float(project["tempo"])
    bpb = _bpb(project)
    rows = []
    for s in project["sections"]:
        start = (int(s["startBar"]) - 1) * bpb * 60.0 / bpm
        end = start + int(s["bars"]) * bpb * 60.0 / bpm
        rows.append(f"{start:.6f}\t{end:.6f}\t{s['id']}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _guid(*parts):
    return "{" + str(uuid.uuid5(uuid.NAMESPACE_URL, "dsh-music:" + ":".join(map(str, parts)))).upper() + "}"


def _q(text):
    return '"' + str(text).replace('"', "'") + '"'


def _reaper_rpp(project, out, seconds, ext="wav"):
    bpm = float(project["tempo"])
    meter = str(project.get("meter") or "4/4")
    m_num, m_den = (meter.split("/") + ["4", "4"])[:2]
    lines = [
        '<REAPER_PROJECT 0.1 "7.0/linux" 1700000000',
        "  RIPPLE 0",
        "  GROUPOVERRIDE 0 0 0",
        "  AUTOXFADE 1",
        "  ENVATTACH 1",
        "  POOLEDENVATTACH 0",
        "  MIXERUIFLAGS 11 48",
        f"  TEMPO {bpm:g} {m_num} {m_den}",
        "  PLAYRATE 1 1 0 -1 0 0.0025",
        "  <MASTERFADER",
        "    VOLPAN 1 0 1 -1",
        "  >",
    ]
    used = 0
    for i, t in enumerate(project.get("tracks") or []):
        tid = t.get("id")
        wav = out / "stems" / f"{tid}.{ext}"
        if not wav.exists():
            continue
        used += 1
        gain = float(t.get("gainDb", -6))
        lin = 10 ** (gain / 20.0)
        pan = float(t.get("pan") or 0)
        lines += [
            f"  <TRACK {_guid(project['id'], tid, 'track')}",
            f"    NAME {_q(tid)}",
            "    PEAKCOL 16576",
            "    BEAT -1",
            "    VOLPAN %.4f %.3f -1 -1 1" % (lin, pan),
            "    MUTESOLO 0 0 0",
            "    IPHASE 0",
            "    PLAYOFFS 0 1",
            "    ISBUS 0 0",
            "    BUSCOMP 0 0 0 0 0",
            "    SHOWINMIX 1 0.6667 0.5 1 0.5 0 0 0",
            "    FREEMODE 0",
            "    SEL 0",
            "    REC 0 0 1 0 0 0 0 0",
            "    VU 2",
            "    TRACKHEIGHT 0 0 0 0 0 0",
            "    INQ 0 0 0 0.5 100 0 0 100",
            "    NCHAN 2",
            "    FX 1",
            f"    TRACKID {_guid(project['id'], tid, 'trackid')}",
            "    PERF 0",
            "    MIDIOUT -1",
            "    MAINSEND 1 0",
            "    <ITEM",
            "      POSITION 0",
            "      SNAPOFFS 0",
            f"      LENGTH {seconds:.6f}",
            "      LOOP 1",
            "      ALLTAKES 0",
            "      FADEIN 1 0 0 1 0 0 0",
            "      FADEOUT 1 0 0 1 0 0 0",
            "      MUTE 0 0",
            "      SEL 0",
            f"      IGUID {_guid(project['id'], tid, 'item')}",
            "      IID 1",
            f"      NAME {_q(tid)}",
            "      VOLPAN 1 0 1 -1",
            "      SOFFS 0",
            "      PLAYRATE 1 1 0 -1 0 0.0025",
            "      CHANMODE 0",
            f"      GUID {_guid(project['id'], tid, 'itemguid')}",
            "      <SOURCE WAVE",
            f"        FILE {_q('../stems/' + tid + '.' + ext)}",
            "      >",
            "    >",
            "  >",
        ]
    lines.append(">")
    (out / "session" / "session.rpp").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return used


def _write_stem(src, dest, sr, bits, dither, start, end):
    data, rate = dsp.load(src, sr=sr)
    if start is not None or end is not None:
        s = max(0.0, float(start or 0.0))
        e = float(end) if end is not None else data.shape[0] / float(rate)
        data = data[int(round(s * rate)):int(round(e * rate))]
        if data.shape[0] < int(0.02 * rate):
            raise ValueError("导出区间太短：至少留 0.02 秒")
    if dither and bits < 32:
        data = dsp.dither(data, bits)
    dsp.save(dest, data, sr, subtype=_SUBTYPES[bits])


def export(project_path, daw="generic", sample_rate=48000, bit_depth=24,
           fmt="wav", dither=None, start_sec=None, end_sec=None):
    fmt = str(fmt or "wav").lower().lstrip(".")
    if fmt not in ("wav", "flac"):
        raise ValueError(f"分轨格式只支持 wav / flac，收到 {fmt}")
    try:
        sr = int(sample_rate or 48000)
        bits = int(bit_depth or 24)
    except (TypeError, ValueError):
        raise ValueError("sampleRate / bitDepth 必须是整数")
    if not (8000 <= sr <= 192000):
        raise ValueError("sampleRate 超出 8000–192000")
    if bits not in _SUBTYPES:
        raise ValueError("bitDepth 只能是 16 / 24 / 32")
    if fmt == "flac" and bits == 32:
        raise ValueError("FLAC 不支持 32-bit float；改用 wav 或 24-bit")
    if dither is None:
        dither = bits == 16
    ext = fmt
    project = load_project(project_path)
    base = Path(project_path)
    if base.is_file():
        base = base.parent
    out = ensure_dir(base / "export" / "v1")
    for sub in ("stems", "midi", "session", "lyrics", "preview"):
        ensure_dir(out / sub)
    stems_dir = out / "stems"
    for old in stems_dir.glob("*"):
        if old.is_file():
            old.unlink()

    renders = base / "audio" / (project.get("renders", {}).get("current") or "render-v1")
    for wav in sorted(renders.glob("*.wav")):
        _write_stem(wav, stems_dir / f"{wav.stem}.{ext}", sr, bits, dither,
                    start_sec, end_sec)
    vocal_dir = base / "audio" / "vocal"
    if vocal_dir.exists():
        vox = sorted(vocal_dir.glob("vocal-*.wav"))
        if vox:
            _write_stem(vox[-1], stems_dir / f"vocal.{ext}", sr, bits, dither,
                        start_sec, end_sec)
    for mid in sorted((base / "midi").glob("*.mid")):
        shutil.copy2(mid, out / "midi" / mid.name)

    bpm = project["tempo"]
    bpb = _bpb(project)
    seconds = _sec(project)
    with (out / "session" / "markers.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["section", "startBar", "bars", "startSec"])
        for s in project["sections"]:
            sec = (s["startBar"] - 1) * bpb * 60.0 / bpm
            w.writerow([s["id"], s["startBar"], s["bars"], round(sec, 3)])
    _audacity_labels(project, out / "session" / "audacity_labels.txt")

    lyrics = base / "lyrics" / "lyrics.txt"
    if lyrics.exists():
        shutil.copy2(lyrics, out / "lyrics" / "lyrics.txt")
        lines = [l.strip() for l in lyrics.read_text(encoding="utf-8").splitlines() if l.strip()]
        with (out / "lyrics" / "lyrics.lrc").open("w", encoding="utf-8") as f:
            t = 0.0
            for line in lines:
                m, s = divmod(t, 60)
                f.write(f"[{int(m):02d}:{s:05.2f}]{line}\n")
                t += bpb * 60.0 / bpm

    notes = f"""# MIX NOTES — {project.get('title')}

- Genre: {project.get('genre')}  BPM: {project.get('tempo')}  Key: {project['key']['tonic']} {project['key']['mode']}  Meter: {project.get('meter', '4/4')}
- Target LUFS: {project.get('mix', {}).get('targets', {}).get('lufs')}  TP: -1
- Stems: {sr} Hz / {bits}-bit {fmt.upper()}，等长，峰值留 -6 dBFS
- Range: {f'{start_sec}–{end_sec}s' if (start_sec is not None or end_sec is not None) else '整首'}
- Dither: {'开（TPDF）' if dither else '关'}

## 每轨建议
"""
    for t in project.get("tracks", []):
        notes += f"- {t['id']}: gain {t.get('gainDb')} dB, pan {t.get('pan')}\n"
    notes += "\n人声：HPF 80 Hz、压缩 3:1、3 kHz +1.5 dB、板混响 12%。\n"
    (out / "MIX_NOTES.md").write_text(notes, encoding="utf-8")

    tracks_used = 0
    if daw == "reaper":
        tracks_used = _reaper_rpp(project, out, seconds, ext)

    importmd = f"""# 导入说明

工程：{project.get('title') or project.get('id')}　拍号：{project.get('meter') or '4/4'}　
BPM：{project.get('tempo')}　导出的 stems：{fmt.upper()} / {sr} Hz / {bits}-bit

## Audacity
1. 新建工程，采样率 {sr} Hz。
2. 拖入 `stems/*.{ext}`（每轨一条）。
3. 文件 → 导入 → 标签：选择 `session/audacity_labels.txt` 生成段落标记。
4. 混完导出 {sr} Hz/{bits}-bit WAV，交给 music_master。

## Reaper
1. 直接打开 `session/session.rpp`（BPM、拍号、轨道名、增益/声像已写好）。
2. 需要 MIDI 时再拖入 `midi/*.mid`。
3. 按 `MIX_NOTES.md` 加效果链。

## Ardour / LMMS / 其他 DAW
导入 `stems/`（{fmt.upper()}）与 `midi/`，按 `session/markers.csv` 建段落标记。
"""
    (out / "IMPORT.md").write_text(importmd, encoding="utf-8")
    jdump(out / "project.json", project)
    return {"ok": True, "export": str(out), "daw": daw,
            "reaperTracks": tracks_used, "seconds": round(seconds, 3),
            "format": fmt, "sampleRate": sr, "bitDepth": bits, "dither": bool(dither),
            "range": [start_sec, end_sec],
            "files": [str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()]}
