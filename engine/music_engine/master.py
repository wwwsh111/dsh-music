"""母带：把混音推到目标响度，并守住真峰值。

0.3.0 用 ffmpeg 的 alimiter（只是采样峰值限制，不是真峰值限制），
靠「留 0.8 dB 余量」碰运气。0.4.0 试过 pedalboard 的 Limiter，但实测它
不管 threshold_db 给多少，输出峰值都钉在 0 dBFS（等于硬削波），
真峰值守不住。最终方案：自己做「软限幅 + 迭代增益」——

    增益 → soft_clip（tanh 折进上限）→ 量真峰值 → 超标就整体退一点
    → 量 LUFS → 差多少补多少，最多 8 轮

软限幅只在接近上限的那部分做非线性，主体不被压，所以响度能一级一级推上去；
每一步都复测 4 倍过采样的真峰值，宁少 0.3 LU 也不超 -1 dBTP。
"""

import subprocess
from pathlib import Path

import numpy as np

from . import dsp
from .project import load_project, save_project
from .util import ensure_dir, jdump


# 常用交付目标（不是平台官方规范：Spotify/YouTube 公开写 -14 LUFS，
# Apple Music 约 -16，播客普遍 -16 且留更多峰值余量；以平台最新文档为准）
PRESETS = {
    "streaming": {"lufs": -14.0, "tp": -1.0},
    "spotify": {"lufs": -14.0, "tp": -1.0},
    "youtube": {"lufs": -14.0, "tp": -1.0},
    "apple": {"lufs": -16.0, "tp": -1.0},
    "podcast": {"lufs": -16.0, "tp": -1.5},
    "loud": {"lufs": -10.0, "tp": -1.0},
}


def _fade(data, sr, fade_in=0.05, fade_out=0.0):
    out = data.copy()
    n_in = max(1, int(sr * fade_in))
    if n_in < out.shape[0]:
        out[:n_in] *= np.linspace(0.0, 1.0, n_in)[:, None]
    n_out = max(0, int(sr * fade_out))
    if n_out and n_out < out.shape[0]:
        out[-n_out:] *= np.linspace(1.0, 0.0, n_out)[:, None]
    return out


def _limit(data, sr, ceiling_db=-1.0, release_ms=90.0):
    """前瞻限幅：峰值前先降增益，峰值处不硬削（soft_clip 只在旧版本回退用）。"""
    try:
        return dsp.limiter(np.asarray(data, dtype="float32"), sr,
                           ceiling_db=float(ceiling_db),
                           lookahead_ms=6.0, release_ms=float(release_ms))
    except Exception:
        return dsp.soft_clip(np.asarray(data, dtype="float32"),
                             ceiling_db=float(ceiling_db), knee_db=5.0)


_SUBTYPES = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT"}


def _dither(data, bits=16, seed=7):
    """兼容旧调用名；实现放在 dsp，导出与母带共用同一份抖动。"""
    return dsp.dither(data, bits, seed)


def master(project_path=None, mix_path=None, target_lufs=None, true_peak=-1.0,
           preset=None, fade_out=None, fmt="wav", bit_depth=24, dither=None,
           start=None, end=None):
    fmt = str(fmt or "wav").lower().lstrip(".")
    if fmt not in ("wav", "flac", "mp3"):
        raise ValueError(f"不支持的导出格式 {fmt}；可用 wav / flac / mp3")
    try:
        bit_depth = int(bit_depth or 24)
    except (TypeError, ValueError):
        raise ValueError("bitDepth 只能是 16 / 24 / 32")
    if bit_depth not in _SUBTYPES:
        raise ValueError("bitDepth 只能是 16 / 24 / 32（32 = 32-bit float）")
    if dither is None:
        dither = bit_depth == 16
    base = None
    project = None
    if project_path:
        project = load_project(project_path)
        base = Path(project_path)
        if base.is_file():
            base = base.parent
        mix_path = mix_path or str(base / "audio" / "mix" / "mix-v1.wav")
    if not mix_path:
        raise ValueError("需要 mix 路径或 project")
    mix_path = str(mix_path)

    sr = int((project or {}).get("sampleRate") or 48000)
    pre = PRESETS.get(str(preset).lower()) if preset else None
    target = float(target_lufs if target_lufs is not None else (pre or {}).get("lufs") or
                   (project or {}).get("mix", {}).get("targets", {}).get("lufs", -9))
    tp = float((pre or {}).get("tp", true_peak))

    data, _ = dsp.load(mix_path, sr)
    data = dsp.ensure_stereo(data)
    full = round(data.shape[0] / sr, 2)
    rng_out = None
    if start is not None or end is not None:
        s = max(0.0, float(start or 0.0))
        e = min(full, float(end)) if end is not None else full
        if e - s < 0.05:
            raise ValueError("导出区间太短：至少留 0.05 秒")
        data = data[int(round(s * sr)):int(round(e * sr))]
        rng_out = [round(s, 3), round(e, 3)]
    duration = round(data.shape[0] / sr, 2)

    fade = fade_out if fade_out is not None else (project or {}).get("mix", {}).get("fadeOut")
    fade = max(0.0, min(float(fade or 0.0), duration / 2.0 if duration else 0.0))
    if fade > 0:
        data = _fade(data, sr, 0.05, fade)

    lufs_in = dsp.lufs(data, sr)
    tp_in = dsp.true_peak(data, sr)
    crest_in = dsp.crest_factor(data)
    if lufs_in is None:
        raise RuntimeError("读不到输入响度（缺 pyloudnorm/soundfile）")

    gain = target - lufs_in
    # 混音侧已经把整体推到「目标-3 dB」，正常只需再补 3 dB 左右。输入特别轻
    # （外部 mixdown / 旧工程）时最多也只补 6 dB：再往上只能靠限幅削峰，
    # 宁可少 2 LU 也不要为了数字把鼓点削平。
    # 0.21.0：上限从 6 dB 放到 15 dB。以前为防「数字好看、鼓点削平」一刀切 6 dB，
    # 但编曲/mix 出来的实际响度常在 -15~-18 LUFS，5–6 dB 的限幅器自身吃掉的峰值
    # 余量就把它吃掉一半——结果目标 -10 LUFS 永远差 2–3 LU，QC 如实判 fail。
    # 现在让迭代增益继续往上顶，由前瞻限幅 + 真峰值复核守上限，并在最后如实报告
    # 达成响度与限幅程度（overCompressed 仍按 crest 掉 >3 dB 判定）。
    gain = min(gain, 15.0)
    out = data
    hist = []
    # 过采样域限幅 + 自适应迭代：
    # 旧实现每轮在 1× 域限幅（削完再重采样会冒头 ~2.9 dB，最后只能整体退
    # 2.4 dB），固定 8 轮每次 +delta*0.85，收敛慢且白丢动态。现在改用
    # 2× 域限幅（dsp.limiter_os）守住真峰值，再按 limiter 的压缩损失估计
    # 斜率（首轮）与割线斜率（后续轮）直接跳到目标增益，最多 4 轮。
    # OS2 限幅后真峰值比 ceiling 高约 1.2 dB，ceiling 留 1.3 dB 余量。
    os_ceiling = tp - 1.3
    slope_est = None
    prev_gain = None
    prev_lufs = None
    max_iters = 4
    for i in range(max_iters):
        cand = data * np.float32(dsp.db_to_gain(gain))
        cand = dsp.limiter_os(cand, sr, ceiling_db=float(os_ceiling),
                              oversample=2, lookahead_ms=6.0, release_ms=90.0)
        cand_tp = dsp.true_peak(cand, sr)
        # 极少数频谱让过采样域仍有微小冒头：整体退到严格 ≤ 上限
        if cand_tp is not None and cand_tp > tp:
            cand = cand * np.float32(dsp.db_to_gain(tp - cand_tp - 0.05))
            cand_tp = dsp.true_peak(cand, sr)
        cand_lufs = dsp.lufs(cand, sr)
        hist.append({"iter": i + 1, "gainDb": round(gain, 2),
                     "lufs": cand_lufs, "truePeak": cand_tp})
        out = cand
        if cand_lufs is None:
            break
        delta = target - cand_lufs
        if abs(delta) <= 0.2 and (cand_tp if cand_tp is not None else -99) <= tp:
            break
        if len(hist) == 1:
            # 限幅损失 loss 越大，曲线斜率越小：首轮用 1/(1+loss) 估计，
            # 一阶近似把「增益每多推 1 dB，限幅吃掉多少」直接算进去。
            loss = max(0.0, (lufs_in + gain) - cand_lufs)
            slope = 1.0 / (1.0 + loss)
            slope = min(1.0, max(0.15, slope))
        else:
            if prev_gain is not None and prev_lufs is not None and abs(gain - prev_gain) > 1e-6:
                sec = (cand_lufs - prev_lufs) / (gain - prev_gain)
                slope = min(1.5, max(0.05, sec)) if sec > 0 else (slope_est or 0.5)
            else:
                slope = slope_est or 0.5
        slope_est = slope
        prev_gain, prev_lufs = gain, cand_lufs
        new_gain = min(gain + delta / slope, 15.0)
        if abs(new_gain - gain) < 1e-4:
            break
        gain = new_gain

    # 最后一次安全衰减：宁可少 0.1 LU，也不要 dBTP 超标
    tp_out = dsp.true_peak(out, sr)
    if tp_out is not None and tp_out > tp:
        out = out * np.float32(dsp.db_to_gain(tp - tp_out - 0.05))

    out_dir = ensure_dir((base / "audio" / "master") if base else Path("master"))
    if dither and bit_depth < 32:
        out = _dither(out, bit_depth)
    main_ext = "mp3" if fmt == "mp3" else fmt
    main = out_dir / f"master-v1.{main_ext}"
    mp3 = out_dir / "master-v1.mp3"
    mp3_proc = None
    mp3_returncode = None
    if fmt == "mp3":
        tmp_wav = out_dir / "master-v1.tmp.wav"
        dsp.save(tmp_wav, out, sr, subtype=_SUBTYPES[bit_depth])
        r = subprocess.run(["ffmpeg", "-y", "-i", str(tmp_wav), "-b:a", "320k",
                            "-c:a", "libmp3lame", str(mp3)], capture_output=True, text=True,
                           timeout=300)
        tmp_wav.unlink(missing_ok=True)
        mp3_returncode = r.returncode
    else:
        dsp.save(main, out, sr, subtype=_SUBTYPES[bit_depth])
        # wav/flac 主文件已落盘：mp3 编码放后台，与 QC/频谱测量并行（省 ~0.6s）
        mp3_proc = subprocess.Popen(
            ["ffmpeg", "-y", "-i", str(main), "-b:a", "320k",
             "-c:a", "libmp3lame", str(mp3)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    lufs_out = dsp.lufs(out, sr)
    crest_out = dsp.crest_factor(out)
    tp_out = dsp.true_peak(out, sr)
    if tp_out is not None and tp_out > tp:
        # dither/量化后仍可能冒一点：最终严格复核，再退一点
        out = out * np.float32(dsp.db_to_gain(tp - tp_out - 0.03))
        tp_out = dsp.true_peak(out, sr)
        lufs_out = dsp.lufs(out, sr)
        crest_out = dsp.crest_factor(out)
        if base is not None:
            # out 已落盘；需要重写主文件才严格一致（极少触发）
            try:
                dsp.save(main, out, sr, subtype=_SUBTYPES[bit_depth])
            except Exception:
                pass
    converged = bool(
        lufs_out is not None and abs(float(lufs_out) - target) <= 0.2000001
        and tp_out is not None and float(tp_out) <= tp + 1e-9)
    report = {
        "input": mix_path, "master": str(main), "mp3": str(mp3),
        "format": fmt, "bitDepth": bit_depth, "dither": bool(dither),
        "range": rng_out, "fullDuration": full,
        "targetLufs": target, "truePeakCeiling": tp, "preset": preset,
        "lufsIn": lufs_in, "truePeakIn": tp_in,
        "lufsOut": lufs_out, "truePeakOut": tp_out,
        "crestIn": crest_in,
        "crestOut": crest_out,
        "lufsTargetMissed": round(abs(target - (lufs_out or target)), 2),
        # 旧判据 crest < 7.0 在实际输出 crest=7.2 时判 false，等于漏报。
        # 改成看「瞬态被吃掉多少」：进母带后 crest 掉超过 3 dB 视为压过头。
        # 0.21.0：同样是掉 3 dB，把 crest 从 15 掉到 9.6 和掉到 6 是两回事——
        # 目标 -10 LUFS 本身就需要限幅；只有「掉 >3 dB 且输出 crest < 8 dB」
        # 同时成立才报 overCompressed，和闸门 crest ≥ 7 的压扁警戒线对齐。
        "overCompressed": bool(crest_in is not None and crest_out is not None
                               and (crest_in - crest_out) > 3.0 and crest_out < 8.0),
        "bandsOut": [],
        "duration": duration, "fadeOut": round(fade, 2),
        "iterations": hist,
        "retries": max(0, len(hist) - 1),
        "converged": converged,
        "mp3Ok": False,
    }
    qc_info = None
    bands_fut = None
    if base is not None:
        try:
            bands_fut = dsp._get_pool().submit(dsp.band_energies, out, sr)
        except Exception:
            bands_fut = None
    if base is not None:
        project.setdefault("renders", {})["master"] = "master-v1"
        save_project(base, project)
        jdump(base / "report" / "master-v1.json", report)
        # 母带落盘后顺手做一次成片体检（QC）——借鉴 ACE「一键成歌并给结果摘要」，
        # 母带返回里直接带上 verdict / score / 关键指标，用户不用再手动调一次。
        # QC 失败不影响母带本身：母带已经写好了，这里只记录错误。
        try:
            from . import qc as qc_mod
            q = qc_mod.qc(base, write=True)
            if isinstance(q, dict) and q.get("ok") is not False:
                qc_info = {"verdict": (q.get("qc") or {}).get("verdict") or q.get("verdict"),
                           "score": (q.get("qc") or {}).get("score", q.get("score")),
                           "summary": q.get("summary"),
                           "report": q.get("report"),
                           "issues": (q.get("qc") or {}).get("issues")}
        except Exception as exc:  # noqa: BLE001
            qc_info = {"error": f"{type(exc).__name__}: {exc}"}
            report["qcError"] = qc_info["error"]
    if mp3_proc is not None:
        try:
            mp3_proc.communicate(timeout=300)
            mp3_returncode = mp3_proc.returncode
        except Exception:
            try:
                mp3_proc.kill()
                mp3_proc.communicate(timeout=10)
            except Exception:
                pass
            mp3_returncode = -1
    mp3_ok = (mp3_returncode == 0)
    bands_out = []
    if bands_fut is not None:
        try:
            bands_out = bands_fut.result(timeout=120)
        except Exception:
            bands_out = []
    elif base is not None:
        try:
            bands_out = dsp.band_energies(out, sr)
        except Exception:
            bands_out = []
    report["mp3Ok"] = mp3_ok
    if base is not None:
        report["bandsOut"] = bands_out
        try:
            jdump(base / "report" / "master-v1.json", report)
        except Exception:
            pass
    return {"ok": True, "master": str(main), "mp3": str(mp3), "format": fmt,
            "bitDepth": bit_depth, "dither": bool(dither), "range": rng_out,
            "metrics": {k: report[k] for k in ("lufsOut", "truePeakOut", "crestOut",
                                               "lufsIn", "truePeakIn", "duration")},
            "qc": qc_info,
            "next": ["music_qc", "music_preview", "music_export"]}
