"""渲染：MIDI → 分轨音频，并按乐器挂上音色处理。

0.3.0 的问题：fluidsynth 出来什么样就什么样，GM 的「电吉他」是干净的
钢弦音色，所以整首歌听起来像钢琴小样。现在每一轨渲染完立刻进 DSP 链：

* 节奏吉他：clean DI → 前级失真 → 箱体低通（双轨各一次，pan 分左右）
* 主音吉他：更高的增益 + 延迟尾巴
* 贝斯：轻饱和 + 中低频塑形
* 鼓：瞬时整形 + 并行压缩 + 饱和 + 轻房间
* 键盘/铺底：只做高通和轻微压缩，留给混音
* 人声：不在这里渲染（走肥鱼 SVS 的真实人声），混音时再挂链

性能（2026-12）：
* 逐轨并行：fluidsynth 子进程 + numpy/scipy/pedalboard DSP 可以并发
  （实测 Pedalboard 与 scipy 的 C 扩展均释放 GIL），默认最多 8 线程，
  可用 workers 参数或环境变量 DSH_MUSIC_RENDER_WORKERS（1–8）覆盖。
* 增量缓存：audio/render-v1/.render-manifest.json 记录每轨的依赖指纹
  （缓存版本、轨 id/fx、采样率/样本数、MIDI 字节哈希、SoundFont 与箱体
  IR 的路径/大小/mtime、工程 sections 能量、profile.cab、sampler 定义与
  采样文件 stat、NORM_RMS 目标）。指纹一致且 wav 存在非空则直接复用。
  任何影响输出的依赖变化都会让该轨缓存失效；force=True 忽略缓存全部重渲。
"""

import hashlib
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import click as click_mod
from . import dsp
from .config import MELODIC_SOUNDFONT, SOUNDFONT
from .project import beats_per_bar, load_project, save_project
from .util import ensure_dir, jdump

# 改动渲染/DSP 数值路径时递增这个版本，旧缓存自动全部失效
RENDER_CACHE_VERSION = "render-cache-v2"
MANIFEST_NAME = ".render-manifest.json"
MANIFEST_SCHEMA = 1
DEFAULT_MAX_WORKERS = 8
MAX_WORKERS = 8

# 每类分轨的目标 RMS（dBFS）：决定「谁在台前」
NORM_RMS = {
    "drums": -16.5, "drum_bus": -16.5, "bass": -19.0, "vocal": -18.0,
    "amp_rhythm": -19.5, "amp_lead": -21.0,
    "keys": -26.0, "pad": -30.0, "synth": -24.0, "generic": -22.0,
}


def _mono(data):
    return np.asarray(data, dtype="float32").mean(axis=1, keepdims=True)


def _normalize_rms(data, target_db, peak_ceiling=-1.0):
    rms = float(np.sqrt(np.mean(np.asarray(data, dtype="float32") ** 2) + 1e-12))
    if rms <= 1e-9:
        return data
    g = dsp.db_to_gain(target_db) / rms
    out = data * g
    ceil = dsp.db_to_gain(peak_ceiling)
    for _ in range(3):
        peak = float(np.max(np.abs(out))) if out.size else 0.0
        if peak <= ceil:
            break
        out = dsp.soft_clip(out, ceiling_db=peak_ceiling, knee_db=3.0)
        peak = float(np.max(np.abs(out))) if out.size else 0.0
        if peak > ceil:
            out = out * (ceil / peak)
    return out.astype("float32")


def _render_midi(midi, wav, quiet=True, font=None):
    """渲染一个 MIDI 轨。鼓走 FluidR3（鼓组最全），旋律走 GeneralUser（吉他采样多）。"""
    cmd = ["fluidsynth", "-ni", "-g", "0.9", "-r", "48000"]
    if quiet:
        cmd += ["-o", "synth.reverb.active=0", "-o", "synth.chorus.active=0"]
    cmd += ["-F", str(wav), str(font or SOUNDFONT), str(midi)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except FileNotFoundError:
        raise ValueError("找不到 fluidsynth")
    if r.returncode != 0 or not wav.exists():
        raise RuntimeError(f"fluidsynth 渲染失败（{Path(midi).name}）：{r.stderr[-400:]}")


def _apply_fx(tid, fx, data, sr, project):
    """按 fx 名挂处理链；返回 (音频, 说明)。"""
    note = fx
    if fx == "drum_bus":
        energy_avg = sum(s.get("energy", 0.6) for s in project["sections"]) / max(
            1, len(project["sections"]))
        data = dsp.drum_bus(data, sr, punch=0.35 + 0.25 * energy_avg, room=0.09)
    elif fx == "bass":
        data = dsp.bass_chain(_mono(data), sr, drive=4.0)
    elif fx == "amp_rhythm":
        # 左右两轨给不同的箱体截止，叠起来频响更宽
        left = tid.endswith("_l")
        cab = (project.get("profile") or {}).get("cab") or "cab_modern_uk.wav"
        data = dsp.guitar_amp(_mono(data), sr, drive=15.0 if left else 17.0,
                              tone=0.52 if left else 0.62,
                              presence=0.45 if left else 0.55, cab=cab)
        data = _mono(data)
    elif fx == "amp_lead":
        cab = (project.get("profile") or {}).get("cab") or "cab_modern_uk.wav"
        data = dsp.guitar_amp(_mono(data), sr, drive=24.0, tone=0.66, presence=0.7, cab=cab)
        data = _mono(data)
        data = dsp.delay(data, sr, time_s=0.36, feedback=0.22, wet=0.12, pingpong=False)
    elif fx in ("keys", "pad"):
        try:
            from pedalboard import Compressor, HighpassFilter, Pedalboard
            board = Pedalboard([HighpassFilter(cutoff_frequency_hz=110),
                                Compressor(threshold_db=-18.0, ratio=2.2,
                                           attack_ms=12.0, release_ms=180.0)])
            data = board(data.T, sr).T.astype("float32")
        except Exception:
            pass
    elif fx == "synth":
        try:
            from pedalboard import Chorus, HighpassFilter, Pedalboard
            board = Pedalboard([HighpassFilter(cutoff_frequency_hz=140),
                                Chorus(rate_hz=0.5, depth=0.15, mix=0.25)])
            data = board(data.T, sr).T.astype("float32")
        except Exception:
            pass
    return data, note


def _render_sampler(project, tid, tr, midi, sr, n_samples):
    """采样器轨：读 midi 的音符，用采样器把它们弹出来。"""
    from . import midilib
    from . import sampler as sampler_mod
    defs = {str(s.get("id")): s for s in (project.get("samplers") or [])}
    sid = str(tr.get("sampler"))
    if sid not in defs:
        raise ValueError(f"轨 {tid} 指定了采样器 {sid}，但工程里没有这个采样器定义")
    if not Path(midi).exists():
        return np.zeros((n_samples, 2), dtype="float32"), f"sampler:{sid}（没有 midi，空轨）"
    notes, _meta = midilib.read(midi)
    data, report = sampler_mod.render_notes(notes, defs[sid], sr, n_samples)
    return data, f"sampler:{sid} 音符 {report.get('placed', 0)} 个，模式 {report.get('mode')}"


# ------------------------------------------------------------------ 指纹

def _stat_sig(path):
    """文件依赖签名：路径 + 大小 + mtime_ns。缺失时也给出稳定标记。"""
    p = Path(str(path))
    try:
        st = p.stat()
        return {"path": str(p), "size": int(st.st_size), "mtimeNs": int(st.st_mtime_ns)}
    except OSError:
        return {"path": str(p), "missing": True}


def _sha1_bytes(data):
    return hashlib.sha1(data).hexdigest()


def _sha1_file(path):
    h = hashlib.sha1()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _cab_ir_sig(cab_value):
    """_apply_fx 实际使用的箱体 IR 文件签名。"""
    name = cab_value if isinstance(cab_value, str) and cab_value else "cab_modern_uk.wav"
    cab_dir = getattr(dsp, "_CAB_DIR", None)
    if cab_dir is None:
        cab_dir = Path(dsp.__file__).resolve().parent.parent / "assets" / "ir"
    return _stat_sig(Path(cab_dir) / name)


def _sampler_sample_sig(defn):
    """sampler 轨读取的采样文件（support file / libraryKey 回落）签名。"""
    if not isinstance(defn, dict):
        return None
    raw = str(defn.get("file") or "")
    p = Path(raw)
    if not p.exists() and defn.get("libraryKey"):
        try:
            from . import library
            p = Path(str(library.audio_path(ident=str(defn["libraryKey"]))))
        except Exception:
            pass
    return _stat_sig(p)


def _track_fingerprint(project, tr, base, sr, n_samples, tid, fx, midi):
    """计算单轨渲染依赖指纹（sha1）。

    宁可多算依赖：缓存版本、轨 id/fx、NORM_RMS 目标、采样率/样本数、MIDI
    字节哈希、两个 SoundFont 的路径/大小/mtime、sections 能量（drum_bus 用）、
    profile.cab 及箱体 IR 文件、sampler 定义 JSON 与采样文件 stat。
    """
    midi_path = Path(midi)
    payload = {
        "cache": RENDER_CACHE_VERSION,
        "tid": str(tid),
        "fx": str(fx),
        "sr": int(sr),
        "nSamples": int(n_samples),
        "normRmsTarget": NORM_RMS.get(fx, -22.0),
        "midiRel": tr.get("midi", f"midi/{tid}.mid"),
        "midiSha1": _sha1_file(midi_path),
        "soundfonts": {
            "SOUNDFONT": _stat_sig(SOUNDFONT),
            "MELODIC_SOUNDFONT": _stat_sig(MELODIC_SOUNDFONT),
        },
        "trackSampler": tr.get("sampler"),
    }
    # 只有鼓总线读取 sections 能量；只有 amp 轨读取 profile.cab / 箱体 IR
    if fx == "drum_bus" or str(tid) == "drums":
        payload["sections"] = [
            [int(s.get("bars", 0)), float(s.get("energy", 0.6))]
            for s in (project.get("sections") or [])
        ]
        if str(tid) == "drums":
            payload["usesSoundfont"] = _stat_sig(SOUNDFONT)
    if fx in ("amp_rhythm", "amp_lead"):
        cab = (project.get("profile") or {}).get("cab")
        payload["profileCab"] = cab
        payload["cabIr"] = _cab_ir_sig(cab)
    if tr.get("sampler") is not None:
        defs = {str(s.get("id")): s for s in (project.get("samplers") or [])}
        sid = str(tr.get("sampler"))
        defn = defs.get(sid)
        payload["samplerId"] = sid
        payload["samplerDef"] = defn
        payload["samplerFile"] = _sampler_sample_sig(defn)
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ manifest

def _load_manifest(path):
    """读取 manifest；损坏/缺失/结构不符都当空处理（→ 全量重渲）。"""
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        return {}
    tracks = data.get("tracks")
    if not isinstance(tracks, dict):
        return {}
    out = {}
    for tid, entry in tracks.items():
        if isinstance(tid, str) and isinstance(entry, dict) and entry.get("fingerprint"):
            out[tid] = entry
    return out


def _write_manifest(path, tracks):
    """原子写 manifest：先写同目录临时文件，再 os.replace。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    obj = {
        "schema": MANIFEST_SCHEMA,
        "cacheVersion": RENDER_CACHE_VERSION,
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tracks": tracks,
    }
    tmp = path.with_name(
        f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        tmp.write_text(
            json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, default=str),
            encoding="utf-8")
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.05)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------ 渲染

def _normalize_only(only):
    """only 支持 'drums,bass' 字符串或 list/tuple/set；空值 = 全部轨。"""
    if not only:
        return None
    if isinstance(only, str):
        parts = [p.strip() for p in only.split(",")]
    elif isinstance(only, (list, tuple, set)):
        parts = [str(p).strip() for p in only]
    else:
        parts = [str(only).strip()]
    wanted = {p for p in parts if p}
    return wanted or None


def _resolve_workers(requested, n_tasks):
    """workers 解析：显式参数 > 环境变量 DSH_MUSIC_RENDER_WORKERS > 默认 min(轨数, cpu, 8)。"""
    cpu = os.cpu_count() or 4
    default = min(max(1, int(n_tasks)), cpu, DEFAULT_MAX_WORKERS)
    raw = requested
    if raw is None:
        env = os.environ.get("DSH_MUSIC_RENDER_WORKERS")
        if env is not None and str(env).strip() != "":
            raw = env
    if raw is not None and str(raw).strip() != "":
        try:
            w = int(str(raw).strip())
        except (TypeError, ValueError):
            w = None
        if w is not None:
            w = max(1, min(MAX_WORKERS, w))
            default = min(w, max(1, int(n_tasks))) if n_tasks else max(1, min(w, cpu))
    return max(1, int(default))


def _render_track(base, project, tr, tid, fx, sr, n_samples, out, tmp, midi):
    """单轨完整渲染（可在工作线程里跑）：与旧实现逐步骤一致，不改数值路径。"""
    raw = tmp / f"{tid}.wav"
    if tr.get("sampler"):
        # 通道机架：这条轨不用 SoundFont，而是把自己导入的采样按音高弹出来
        data, note = _render_sampler(project, tid, tr, midi, sr, n_samples)
    else:
        # 鼓单独用 FluidR3：鼓组数量和 kick 采样都比 GeneralUser 多得多
        font = SOUNDFONT if tid == "drums" else MELODIC_SOUNDFONT
        _render_midi(midi, raw, quiet=(fx != "generic"), font=font)
        data, _rate = dsp.load(raw, sr)
        data = dsp.fit_length(dsp.ensure_stereo(data), n_samples)
        if tid == "drums":
            data = dsp.ensure_stereo(data)
        data, note = _apply_fx(tid, fx, data, sr, project)
    target = NORM_RMS.get(fx, -22.0)
    data = _normalize_rms(dsp.fit_length(data, n_samples), target)
    wav = out / f"{tid}.wav"
    dsp.save(wav, data, sr, subtype="FLOAT")
    note_entry = {
        "fx": note, "rmsTarget": target,
        "rms": round(20 * np.log10(float(np.sqrt(np.mean(data ** 2) + 1e-12))), 2),
        "peak": dsp.true_peak(data, sr),
    }
    size = int(wav.stat().st_size) if wav.exists() else 0
    return {"kind": "rendered", "file": str(wav), "note": note_entry, "wavSize": size}


def render(project_path, quality=None, only=None, click=False, count_in_bars=1,
           workers=None, force=False):
    t_start = time.perf_counter()
    project = load_project(project_path)
    base = Path(project_path)
    if base.is_file():
        base = base.parent
    if not Path(SOUNDFONT).exists():
        raise ValueError(f"SoundFont 不存在: {SOUNDFONT}")
    sr = int(project.get("sampleRate") or 48000)
    out = ensure_dir(base / "audio" / "render-v1")
    tmp = ensure_dir(base / "audio" / "render-v1" / ".raw")
    manifest_path = out / MANIFEST_NAME
    total_bars = sum(int(s["bars"]) for s in project["sections"])
    seconds = total_bars * beats_per_bar(project) * 60.0 / float(project["tempo"])
    n_samples = int(round(seconds * sr))

    tracks = project.get("tracks") or []
    current_tids = {str(tr.get("id")) for tr in tracks}
    wanted = _normalize_only(only)

    entries = _load_manifest(manifest_path)
    # 工程里已经移除的轨：从 manifest 清理并删掉旧 wav（保守：只删 manifest 里
    # 有、当前 tracks 里没有的；文件必须位于 audio/render-v1 下）
    for old_tid in list(entries.keys()):
        if old_tid not in current_tids:
            entries.pop(old_tid, None)
            try:
                if Path(old_tid).name == old_tid:
                    old_wav = out / f"{old_tid}.wav"
                    if old_wav.exists() and old_wav.resolve().parent == out.resolve():
                        old_wav.unlink()
            except OSError:
                pass

    # 先按原 tracks 顺序筛出本次要处理的轨（保持旧的跳过规则）
    selected = []
    for tr in tracks:
        tid = tr["id"]
        fx = tr.get("fx") or "generic"
        if wanted is not None and tid not in wanted:
            continue
        if fx == "vocal" or tid.startswith("vocal"):
            continue  # 人声由肥鱼 SVS 唱，MIDI 只给混音阶段定位
        midi = base / tr.get("midi", f"midi/{tid}.mid")
        if not midi.exists():
            continue
        selected.append((tr, tid, fx, midi))

    worker_count = _resolve_workers(workers, len(selected))
    results = {}
    to_render = []
    for tr, tid, fx, midi in selected:
        fp = _track_fingerprint(project, tr, base, sr, n_samples, tid, fx, midi)
        wav = out / f"{tid}.wav"
        entry = entries.get(tid)
        hit = False
        if not force and isinstance(entry, dict) and isinstance(entry.get("note"), dict):
            try:
                ok_wav = wav.exists() and wav.stat().st_size > 0
            except OSError:
                ok_wav = False
            if ok_wav and entry.get("fingerprint") == fp:
                hit = True
        if hit:
            results[tid] = {"kind": "reused", "file": str(wav),
                            "note": dict(entry["note"])}
        else:
            to_render.append((tr, tid, fx, midi, fp))

    def _commit(tid, fp, res):
        entries[tid] = {
            "fingerprint": fp,
            "wav": f"{tid}.wav",
            "size": int(res.get("wavSize") or 0),
            "note": res["note"],
        }
        results[tid] = res

    if to_render:
        pool_size = min(worker_count, len(to_render))
        if pool_size <= 1:
            for tr, tid, fx, midi, fp in to_render:
                try:
                    res = _render_track(base, project, tr, tid, fx, sr, n_samples,
                                        out, tmp, midi)
                except BaseException:
                    _write_manifest(manifest_path, entries)
                    raise
                _commit(tid, fp, res)
        else:
            completed = []
            first_error = None
            with ThreadPoolExecutor(max_workers=pool_size,
                                    thread_name_prefix="dsh-render") as ex:
                futures = [
                    (ex.submit(_render_track, base, project, tr, tid, fx, sr,
                               n_samples, out, tmp, midi), tid, fp)
                    for tr, tid, fx, midi, fp in to_render
                ]
                for fut, tid, fp in futures:
                    try:
                        res = fut.result()
                    except BaseException as exc:
                        if first_error is None:
                            first_error = exc
                        continue
                    completed.append((tid, fp, res))
            for tid, fp, res in completed:
                _commit(tid, fp, res)
            if first_error is not None:
                # 保留已经成功落盘的轨，失败的异常继续向上抛
                if completed:
                    _write_manifest(manifest_path, entries)
                raise first_error
        _write_manifest(manifest_path, entries)
    elif selected:
        # 全部命中缓存时也要落盘：把本次清理掉的已移除轨从 manifest 写回
        _write_manifest(manifest_path, entries)

    # 按原 tracks 顺序组装 files / notes（确定性）
    files, notes, reused, rendered = {}, {}, [], []
    for tr in tracks:
        tid = tr["id"]
        res = results.get(tid)
        if res is None:
            continue
        files[tid] = res["file"]
        notes[tid] = res["note"]
        if res["kind"] == "reused":
            reused.append(tid)
        else:
            rendered.append(tid)

    project.setdefault("renders", {})["current"] = "render-v1"
    save_project(base, project)
    click_info = None
    if click:
        try:
            click_info = click_mod.write(base, sr=sr, count_in_bars=count_in_bars)
        except Exception as exc:  # 点击轨失败不该毁掉已经渲好的分轨
            click_info = {"ok": False, "error": str(exc)}
    elapsed = round(time.perf_counter() - t_start, 3)
    jdump(base / "report" / "render-v1.json",
          {"files": files, "notes": notes, "soundfont": str(SOUNDFONT),
           "melodicSoundfont": str(MELODIC_SOUNDFONT),
           "seconds": round(seconds, 3), "sampleRate": sr,
           "meter": project.get("meter") or "4/4",
           "click": click_info,
           "reused": reused, "rendered": rendered,
           "workers": worker_count, "elapsedSec": elapsed})
    return {"ok": True, "project": str(base), "render": "render-v1",
            "stems": files, "seconds": round(seconds, 3), "processing": notes,
            "meter": project.get("meter") or "4/4", "click": click_info,
            "reused": reused, "rendered": rendered,
            "elapsedSec": elapsed, "workers": worker_count}
