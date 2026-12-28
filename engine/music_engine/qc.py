"""成片质量体检（QC）：对混音 / 母带成品做有依据的客观测量与阈值判定。

职责
----
* 只读工程与音频，不修改工程文件（仅在 write=True 时写 ``report/qc.json``）；
* 给出全部实测数字（metrics）、逐项检查（checks）、结论（verdict / score / summary）；
* 供 ``music_qc`` 接口与离线验收闸门 ``tools/music_gate.py``（S6）共用。

口径
----
* 测量优先于自报：总是重新读取落盘音频测量，不信任 render/master 报告里的数字；
* 测不到就如实写 ``None`` 并给出「无法测量」提示，不编造；
* 阈值是工程经验门限（见 ``docs/QC.md``），不是听感评分，不能替代人耳。
"""

from __future__ import annotations

import math
import os
import time
import warnings
from pathlib import Path

import numpy as np

from . import dsp
from .project import load_project
from .util import jdump, jload

QC_VERSION = "1.0"
ROLE_LABELS = {"master": "母带", "mix": "混音", "other": "其它音频"}
DB_FLOOR = -120.0

# 阈值常量：改这里必须同步 docs/QC.md 与 tools/music_gate.py 的 QC 行说明。
THRESHOLDS = {
    # 响度 / 真峰值
    "loudness_pass_lu": 0.8,
    "loudness_warn_lu": 1.5,
    "tp_master_pass_over": 0.05,
    "tp_master_warn_over": 0.5,
    "tp_relaxed_pass_db": -0.1,     # mix / other 放宽后的通过线
    # 削波 / 峰值
    "clip_warn": 1,
    "clip_fail": 10,
    "peak_pass_db": -0.1,
    # 直流偏置（线性 |mean|）
    "dc_pass": 0.005,
    "dc_warn": 0.02,
    # 静音（dsp.silence_stats 口径：50 ms 块，峰值 < -60 dBFS 记静音）
    "silence_pass": 0.05,
    "silence_warn": 0.15,
    "silence_floor_db": -60.0,
    # 立体声相关度
    "stereo_fail_below": -0.2,
    "stereo_warn_below": 0.05,
    "stereo_warn_above": 0.98,
    # 波峰因数（dB）
    "master_crest_fail_low": 5.0,
    "master_crest_warn_low": 6.5,
    "master_crest_warn_high": 18.0,
    "master_crest_fail_high": 22.0,
    "mix_crest_fail_low": 4.0,
    "mix_crest_warn_low": 5.0,
    "mix_crest_warn_high": 22.0,
    "mix_crest_fail_high": 26.0,
    # 响度范围 / 左右平衡 / 频谱
    "lra_warn_low": 1.0,
    "lra_warn_high": 18.0,
    "lr_pass_db": 1.5,
    "lr_warn_db": 3.0,
    "centroid_low": 200.0,
    "centroid_high": 5500.0,
    # 频段能量占比（相对总能量，dB）
    "band_low_min_db": -35.0,       # sub + bass 过低 → 低频偏薄
    "band_air_min_db": -20.0,       # air (>6k) 过低 → 高频暗淡
    "band_mud_max_db": -1.5,        # lowmid + mid 过高 → 中频淤积
}

# 频段定义（Hz，右开区间；最后一段向上到 Nyquist）
BAND_DEFS = (
    ("sub", 0.0, 60.0),
    ("bass", 60.0, 250.0),
    ("lowmid", 250.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("high", 2000.0, 6000.0),
    ("air", 6000.0, None),
)

_MAX_SCORE = 100
_FAIL_PENALTY = 15
_WARN_PENALTY = 5


# ------------------------------------------------------------------ 基础工具

def _base_dir(project_path) -> Path:
    p = Path(str(project_path))
    return p.parent if p.is_file() else p


def _same_path(a, b) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except Exception:
        return False


def _read_json(path: Path):
    try:
        if path.is_file():
            return jload(path, None)
    except Exception:
        return None
    return None


def _db_amp(x) -> float:
    """线性幅值 → dB（下限 DB_FLOOR，避免 -inf / NaN 进 JSON）。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return DB_FLOOR
    if not math.isfinite(v) or v <= 1e-12:
        return DB_FLOOR
    return max(DB_FLOOR, 20.0 * math.log10(v))


def _r(v, nd=2):
    """四舍五入并保证结果有限；None 原样返回。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, nd)


def _candidate_paths(base: Path, rep: dict, key: str, fallback_rel: str):
    """报告里登记的路径（相对 base 解析）+ 约定默认位置。"""
    out = []
    v = (rep or {}).get(key) if isinstance(rep, dict) else None
    if v:
        p = Path(str(v))
        out.append(p if p.is_absolute() else base / p)
    out.append(base / fallback_rel)
    return out


def _role_for_path(base: Path, path: Path, master_rep, mix_rep) -> str:
    for c in _candidate_paths(base, master_rep, "master", "audio/master/master-v1.wav"):
        if _same_path(path, c):
            return "master"
    for c in _candidate_paths(base, mix_rep, "mix", "audio/mix/mix-v1.wav"):
        if _same_path(path, c):
            return "mix"
    return "other"


# ------------------------------------------------------------------ 各指标

def _spectral_metrics(d64: np.ndarray, sr: int):
    """一次 Welch 同时给出谱质心与 6 频段能量（旧实现重复算了两次 welch）。"""
    bands = {name: DB_FLOOR for name, _, _ in BAND_DEFS}
    shares = {name: DB_FLOOR for name, _, _ in BAND_DEFS}
    centroid = None
    d = np.asarray(d64, dtype="float64")
    mono = dsp._fast_mono(d)
    n = int(mono.size)
    if n == 0:
        return centroid, bands, shares
    nperseg = min(8192, n)
    if nperseg < 16:
        return centroid, bands, shares
    try:
        got = dsp._welch_psd(mono, sr, nperseg)
        if got is None:
            from scipy.signal import welch
            f, pxx = welch(mono, fs=sr, nperseg=nperseg)
        else:
            f, pxx = got
    except Exception:
        return centroid, bands, shares
    if n >= 4096:
        try:
            s = float(pxx.sum())
            centroid = round(float((f * pxx).sum() / s), 1) if s > 0 else None
        except Exception:
            centroid = None
    energies = {}
    for name, lo, hi in BAND_DEFS:
        if hi is None:
            m = f >= lo
        else:
            m = (f >= lo) & (f < hi)
        if not m.any():
            energies[name] = 0.0
            continue
        try:
            e = float(np.trapezoid(pxx[m], f[m]))
        except Exception:
            e = float(np.sum(pxx[m]))
        energies[name] = max(e, 0.0)
    total = sum(energies.values())
    if not math.isfinite(total) or total <= 1e-15:
        return centroid, bands, shares
    for name, _, _ in BAND_DEFS:
        e = max(energies[name], 1e-15)
        bands[name] = round(max(DB_FLOOR, 10.0 * math.log10(e)), 2)
        shares[name] = round(max(DB_FLOOR, 10.0 * math.log10(max(e / total, 1e-12))), 2)
    return centroid, bands, shares


def _band_metrics(data: np.ndarray, sr: int):
    """Welch PSD 积分算 6 个频段的绝对能量 dB 与相对总能量占比 dB。

    频段：sub(<60) / bass(60–250) / lowmid(250–500) / mid(500–2000) /
          high(2000–6000) / air(>6000)。全部频段覆盖 0–Nyquist。
    静音/过短时返回全部 DB_FLOOR。
    """
    _, bands, shares = _spectral_metrics(np.asarray(data, dtype="float64"), sr)
    return bands, shares


def _lra_rms_fallback(d: np.ndarray, sr: int):
    """LRA 回退：3 秒 RMS 窗（1 s 步进、-70 dB 绝对门限）。"""
    try:
        n = d.shape[0]
        win = max(1, int(round(sr * 3.0)))
        hop = max(1, int(round(sr * 1.0)))
        if n < win:
            rms = float(np.sqrt(np.mean(d ** 2)))
            if rms <= 1e-6:
                return None, "none"
            return 0.0, "rms-window"
        vals = []
        for s in range(0, n - win + 1, hop):
            seg = d[s:s + win]
            r = float(np.sqrt(np.mean(seg ** 2)))
            if r > 1e-6:
                db = 20.0 * math.log10(r)
                if db >= -70.0:
                    vals.append(db)
        if not vals:
            return None, "none"
        arr = np.asarray(vals, dtype="float64")
        lo, hi = np.percentile(arr, [10, 95])
        return round(float(hi - lo), 2), "rms-window"
    except Exception:
        return None, "none"


def _lra_from_raw(lra_raw, d64: np.ndarray, sr: int):
    if lra_raw is not None:
        try:
            lra = float(lra_raw)
            if math.isfinite(lra) and lra >= 0.0:
                return round(lra, 2), "pyloudnorm"
        except Exception:
            pass
    return _lra_rms_fallback(d64, sr)


def _loudness_range(data: np.ndarray, sr: int):
    """EBU R128 响度范围（3 s 短时窗，10–95 分位差）。

    优先用与 pyloudnorm 完全同式、但复用 K 加权滤波结果的快速实现
    （3 s 块、0.97 重叠、-70 LUFS 绝对门限 + -20 LU 相对门限）；失败/不可用
    则回退到 3 s RMS 窗（1 s 步进、-70 dB 绝对门限）。
    返回 ``(value_or_None, method)``。
    """
    d = np.asarray(data, dtype="float64")
    if d.ndim == 1:
        d = d[:, None]
    if d.shape[0] == 0:
        return None, "none"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            _, lra_raw = dsp.loudness_pair(data, sr, want_lufs=False,
                                           want_lra=True)
        except Exception:
            lra_raw = None
        return _lra_from_raw(lra_raw, d, sr)


def _repo_stereo_metrics(data_f32: np.ndarray, sr: int):
    """立体声相关度、S/M 宽度、左右平衡。单声道返回 (None, None, 0.0)。"""
    ch = data_f32.shape[1] if data_f32.ndim == 2 else 1
    if ch < 2:
        return None, None, 0.0
    d = np.asarray(data_f32, dtype="float64")
    l, r = d[:, 0], d[:, 1]
    size = int(l.size) if l.size else 1
    el2 = float(np.dot(l, l))
    er2 = float(np.dot(r, r))
    elr = float(np.dot(l, r))
    # 与 dsp.stereo_correlation 同口径：<1024 采样返回 None；恒定声道给 1.0；
    # 否则 Pearson 相关。M/S 能量与左右 RMS 由同一组二次型推出，省掉
    # l±r 与 L²/R² 的多次全量扫描和临时数组。
    try:
        if d.shape[0] < 1024:
            corr = None
        else:
            ml = float(np.mean(l))
            mr = float(np.mean(r))
            vl = max(el2 / size - ml * ml, 0.0)
            vr = max(er2 / size - mr * mr, 0.0)
            if math.sqrt(vl) < 1e-9 or math.sqrt(vr) < 1e-9:
                corr = 1.0
            else:
                cov = elr / size - ml * mr
                corr = round(float(cov / math.sqrt(vl * vr)), 3)
            corr = _r(corr, 3)
    except Exception:
        corr = None
    mid_e = 0.25 * (el2 + er2 + 2.0 * elr) / size
    side_e = max(0.0, 0.25 * (el2 + er2 - 2.0 * elr) / size)
    if mid_e <= 1e-12:
        stm = None if side_e <= 1e-12 else 120.0
    else:
        stm = 10.0 * math.log10(max(side_e, 1e-15) / mid_e)
        stm = max(DB_FLOOR, stm)
    stm = _r(stm, 2)
    rl = _db_amp(math.sqrt(el2 / size))
    rr = _db_amp(math.sqrt(er2 / size))
    if rl <= DB_FLOOR and rr <= DB_FLOOR:
        lr = 0.0
    else:
        lr = max(-120.0, min(120.0, rl - rr))
    return corr, stm, _r(lr, 2)


# ------------------------------------------------------------------ 检查项

def _check(cid, label, value, target, level, hint=""):
    return {"id": cid, "label": label, "value": value, "target": target,
            "level": level, "hint": hint}


def _build_checks(metrics: dict, role: str, has_loudness_target: bool, explicit_tp: bool = False) -> list:
    T = THRESHOLDS
    checks = []
    lufs = metrics["lufsIntegrated"]
    tp = metrics["truePeakDb"]
    tgt_lufs = metrics["targetLufs"]
    tgt_tp = metrics["targetTruePeak"]
    clip_n = metrics["clipCount"]
    dc = metrics["dcOffset"]
    dc_pct = metrics["dcOffsetPct"]
    sil = metrics["silenceRatio"]
    sil_long = metrics["longestSilenceSec"]
    ch = metrics["channels"]
    corr = metrics["stereoCorrelation"]
    stm = metrics["sideToMidDb"]
    crest = metrics["crestDb"]
    lra = metrics["loudnessRangeLU"]
    lr = metrics["lrBalanceDb"]
    centroid = metrics["spectralCentroidHz"]
    shares = metrics["bandShareDb"]
    peak = metrics["peakDb"]

    # 1. 数值有限性
    nf = metrics["nonFiniteSamples"]
    if nf == 0:
        checks.append(_check("finite", "数值有限性", f"{nf} 个 NaN/Inf 样本", "0 个",
                             "pass", "全部样本均为有限数值"))
    else:
        checks.append(_check("finite", "数值有限性", f"{nf} 个 NaN/Inf 样本", "0 个",
                             "fail", "音频里存在 NaN/Inf：导出/渲染链有数值异常，重渲或重导后复检"))
    checks[-1]["id"] = "finite"

    # 2. 时长
    dur = metrics["durationSec"]
    if math.isfinite(dur) and dur > 0:
        checks.append(_check("duration", "时长", f"{dur:.2f} s", "> 0 s",
                             "pass", "时长有效"))
    else:
        checks.append(_check("duration", "时长", f"{dur:.2f} s", "> 0 s",
                             "fail", "音频时长为 0 或异常：检查导出区间与文件完整性"))

    # 3. 综合响度
    if not has_loudness_target:
        checks.append(_check(
            "loudness", "综合响度",
            f"{lufs:.2f} LUFS" if lufs is not None else "—（无法测量）",
            "参考（无目标）", "pass",
            "非母带/混音文件，只报实测，不按响度目标判定"))
    else:
        if lufs is None:
            checks.append(_check(
                "loudness", "综合响度", "—（无法测量）", f"{tgt_lufs:.1f} LUFS",
                "fail", "无法测得综合响度（静音或分析库不可用）：确认音频非静音，且 pyloudnorm/soundfile 可用"))
        else:
            diff = lufs - tgt_lufs
            ad = abs(diff)
            extra = "（混音通常为母带预留约 -3 dB 余量，最终以母带为准）" if role == "mix" else ""
            if ad <= T["loudness_pass_lu"]:
                lvl, hint = "pass", f"响度贴合目标（偏差 {diff:+.2f} LU）"
            elif ad <= T["loudness_warn_lu"]:
                lvl, hint = "warn", f"偏差 {diff:+.2f} LU（0.8–1.5 LU）：可接受，重跑 music_master 可更贴近目标{extra}"
            else:
                lvl, hint = "fail", f"偏差 {diff:+.2f} LU（超过 1.5 LU）：用 music_master 按目标响度重新母带{extra}"
            checks.append(_check(
                "loudness", "综合响度", f"{lufs:.2f} LUFS（偏差 {diff:+.2f} LU）",
                f"{tgt_lufs:.1f} LUFS（±0.8 过 / ±1.5 警）", lvl, hint))

    # 4. 真峰值
    if role == "master":
        pass_lim = tgt_tp + T["tp_master_pass_over"]
        warn_lim = tgt_tp + T["tp_master_warn_over"]
        if tp <= pass_lim:
            lvl, hint = "pass", "真峰值守住上限，留有余量"
        elif tp <= warn_lim:
            lvl, hint = "warn", f"超出目标 {tp - tgt_tp:+.2f} dB：重跑 music_master 并留 0.3–0.5 dB 余量"
        else:
            lvl, hint = "fail", f"严重超出目标 {tp - tgt_tp:+.2f} dB：平台转码会失真，必须重母带/降峰值"
        checks.append(_check(
            "truePeak", "真峰值", f"{tp:.2f} dBTP",
            f"≤ {tgt_tp:.2f} dBTP（超 0.05 警 / 0.5 失败）", lvl, hint))
    else:
        if explicit_tp:
            pass_lim = tgt_tp + T["tp_master_pass_over"]
            tgt_txt = f"≤ {pass_lim:.2f} dBTP（按指定上限，超限仅警告）"
        else:
            pass_lim = T["tp_relaxed_pass_db"]
            tgt_txt = f"≤ {pass_lim:.2f} dBTP（{ROLE_LABELS[role]}放宽：仅警告）"
        if tp <= pass_lim:
            lvl, hint = "pass", "真峰值未触顶"
        else:
            lvl, hint = "warn", f"真峰值超过 {pass_lim:.2f} dBTP：转码易削波，建议降 0.5–1 dB 或重母带"
        checks.append(_check(
            "truePeak", "真峰值", f"{tp:.2f} dBTP", tgt_txt, lvl, hint))

    # 5. 削波
    if clip_n == 0:
        lvl, hint = "pass", "无样本达到 |x| ≥ 0.999"
    elif clip_n <= T["clip_fail"]:
        lvl, hint = "warn", f"{clip_n} 个样本达到削波线：降低母线/限幅器输出 0.5–1 dB 后重母带"
    else:
        lvl, hint = "fail", f"{clip_n} 个样本达到削波线（≥0.999）：明显硬削，重混/重母带并压住峰值"
    checks.append(_check(
        "clipping", "削波样本", f"{clip_n} 个（{metrics['clipRatio'] * 100:.3f}%）",
        "0 个（1–10 警告，>10 失败）", lvl, hint))

    # 6. 直流偏置
    if dc <= T["dc_pass"]:
        lvl, hint = "pass", "直流偏置在正常范围"
    elif dc <= T["dc_warn"]:
        lvl, hint = "warn", "存在直流偏置：检查合成/录制链，总线加 20 Hz 高通去直流"
    else:
        lvl, hint = "fail", "明显直流偏置：会吃掉动态余量并污染低频，去直流后重导"
    checks.append(_check(
        "dcOffset", "直流偏置", f"|dc| {dc:.5f}（{dc_pct:.3f}%）",
        "≤ 0.005（≤ 0.02 警告）", lvl, hint))

    # 7. 静音占比
    if sil <= T["silence_pass"]:
        lvl, hint = "pass", f"静音占比正常（最长连续 {sil_long:.2f} s）"
    elif sil <= T["silence_warn"]:
        lvl, hint = "warn", f"静音占比 {sil * 100:.1f}% 偏高：检查段落空档或轨道是否漏渲"
    else:
        lvl, hint = "fail", f"大面积静音（{sil * 100:.1f}%）：有轨道/段落没出声或导出区间错误，回查 render/mix"
    checks.append(_check(
        "silence", "静音占比", f"{sil * 100:.1f}%（最长连续 {sil_long:.2f} s）",
        "≤ 5%（≤ 15% 警告；-60 dBFS / 50 ms 块）", lvl, hint))

    # 8. 立体声
    if ch < 2:
        checks.append(_check("stereo", "立体声相关度", "单声道", "双声道才判", "pass",
                             "单声道文件，不判立体声相关度"))
    elif corr is None:
        checks.append(_check("stereo", "立体声相关度", "—（无法测量）",
                             "-0.2 ≤ corr ≤ 0.98（0.05–0.98 理想）", "warn",
                             "音频过短，无法测量立体声相关度"))
    else:
        stm_s = f"{stm:+.1f} dB" if stm is not None else "—"
        if corr < T["stereo_fail_below"]:
            lvl, hint = "fail", "左右声道反相：单声道折叠会抵消，检查声像/相位/延迟效果"
        elif corr < T["stereo_warn_below"]:
            lvl, hint = "warn", "相关性过低：单声道兼容性差，检查相位或过宽的立体声处理"
        elif corr > T["stereo_warn_above"]:
            lvl, hint = "warn", "几乎单声道：立体声宽度不足，检查 pan 与立体声处理"
        else:
            lvl, hint = "pass", "立体声相关度正常"
        checks.append(_check(
            "stereo", "立体声相关度", f"corr {corr:.3f} · S/M {stm_s}",
            "-0.2 ≤ corr ≤ 0.98（0.05–0.98 理想）", lvl, hint))

    # 9. 波峰因数
    if role == "master":
        f_lo, w_lo, w_hi, f_hi = (T["master_crest_fail_low"], T["master_crest_warn_low"],
                                  T["master_crest_warn_high"], T["master_crest_fail_high"])
        tgt_c = f"{w_lo:.1f}–{w_hi:.0f} dB（<{f_lo:.0f} 或 >{f_hi:.0f} 失败）"
    else:
        f_lo, w_lo, w_hi, f_hi = (T["mix_crest_fail_low"], T["mix_crest_warn_low"],
                                  T["mix_crest_warn_high"], T["mix_crest_fail_high"])
        tgt_c = f"{w_lo:.0f}–{w_hi:.0f} dB（<{f_lo:.0f} 或 >{f_hi:.0f} 失败）"
    if crest < f_lo:
        lvl, hint = "fail", "动态被压扁：降低限幅/压缩量，重混或把响度目标降 1–2 LU"
    elif crest < w_lo:
        lvl, hint = "warn", "波峰因数偏低：瞬态偏弱，减少限幅/压缩"
    elif crest > f_hi:
        lvl, hint = "fail", "波峰因数过高：峰值远高于主体，检查异常尖峰或限幅未生效"
    elif crest > w_hi:
        lvl, hint = "warn", "动态偏大：可适当压缩/限幅让整体更紧实"
    else:
        lvl, hint = "pass", "波峰因数正常"
    checks.append(_check("crest", "波峰因数", f"{crest:.2f} dB", tgt_c, lvl, hint))

    # 10. 响度范围
    if lra is None:
        lvl, hint = "warn", "无法测量响度范围（静音或过短）"
    elif lra < T["lra_warn_low"]:
        lvl, hint = "warn", "动态过平（LRA < 1 LU）：响度几乎一条直线，检查过度压缩/限幅"
    elif lra > T["lra_warn_high"]:
        lvl, hint = "warn", "动态范围过宽（LRA > 18 LU）：段落响度差大，检查编排/自动化"
    else:
        lvl, hint = "pass", "响度范围正常"
    checks.append(_check(
        "loudnessRange", "响度范围（LRA）",
        f"{lra:.2f} LU" if lra is not None else "—",
        f"{T['lra_warn_low']:.1f}–{T['lra_warn_high']:.0f} LU（3 s 窗 10–95 分位）", lvl, hint))

    # 11. 左右平衡
    lr_abs = abs(lr)
    if lr_abs <= T["lr_pass_db"]:
        lvl, hint = "pass", "左右能量平衡"
    elif lr_abs <= T["lr_warn_db"]:
        lvl, hint = "warn", "左右声像轻微偏移：检查 pan 与各轨电平"
    else:
        lvl, hint = "fail", "左右严重失衡：一侧过响/过轻，检查 pan 或声道丢失"
    checks.append(_check(
        "lrBalance", "左右平衡（L-R）", f"{lr:+.2f} dB",
        f"|Δ| ≤ {T['lr_pass_db']:.1f} dB（≤ {T['lr_warn_db']:.0f} 警告）", lvl, hint))

    # 12. 频谱质心
    if centroid is None:
        lvl, hint = "warn", "无法测量频谱质心（静音或过短）"
    elif centroid < T["centroid_low"]:
        lvl, hint = "warn", "音色偏暗/偏闷：高频能量很低，检查编曲配器与高频处理"
    elif centroid > T["centroid_high"]:
        lvl, hint = "warn", "音色偏亮/偏刺：高频能量过强，检查高频激励与齿音"
    else:
        lvl, hint = "pass", "频谱质心落在常见音乐范围"
    checks.append(_check(
        "spectralCentroid", "频谱质心",
        f"{centroid:.0f} Hz" if centroid is not None else "—",
        f"{T['centroid_low']:.0f}–{T['centroid_high']:.0f} Hz", lvl, hint))

    # 13. 频段平衡 · 低频（sub + bass 占比）
    low_share = shares["sub"] + shares["bass"]  # 已是 dB 比值，需按能量相加再取 dB
    try:
        low_db = 10.0 * math.log10(max(10 ** (shares["sub"] / 10.0) + 10 ** (shares["bass"] / 10.0), 1e-12))
    except Exception:
        low_db = DB_FLOOR
    low_db = max(DB_FLOOR, low_db)
    if low_db < T["band_low_min_db"]:
        lvl, hint = "warn", "低频偏薄：sub+bass 能量不足，检查底鼓/贝斯及低切设置"
    else:
        lvl, hint = "pass", "低频能量充足"
    checks.append(_check(
        "bandLow", "频段平衡·低频", f"sub+bass {low_db:.1f} dB（{100 * 10 ** (low_db / 10.0):.1f}%）",
        f"≥ {T['band_low_min_db']:.0f} dB（相对总能量）", lvl, hint))

    # 14. 频段平衡 · 高频（air > 6k 占比）
    air_db = shares["air"]
    if air_db < T["band_air_min_db"]:
        lvl, hint = "warn", "高频暗淡：air(>6k) 能量不足，可适当提亮高频或加空气感"
    else:
        lvl, hint = "pass", "高频能量正常"
    checks.append(_check(
        "bandHigh", "频段平衡·高频", f"air(>6k) {air_db:.1f} dB（{100 * 10 ** (air_db / 10.0):.2f}%）",
        f"≥ {T['band_air_min_db']:.0f} dB（相对总能量）", lvl, hint))

    # 15. 频段平衡 · 中频淤积（lowmid + mid 占比）
    try:
        mud_db = 10.0 * math.log10(max(10 ** (shares["lowmid"] / 10.0) + 10 ** (shares["mid"] / 10.0), 1e-12))
    except Exception:
        mud_db = DB_FLOOR
    mud_db = max(DB_FLOOR, mud_db)
    if mud_db > T["band_mud_max_db"]:
        lvl, hint = "warn", "中频淤积（mud）：lowmid+mid 能量占比过高，考虑 250–2k 轻度衰减或频段避让"
    else:
        lvl, hint = "pass", "中低频没有明显淤积"
    checks.append(_check(
        "bandMid", "频段平衡·中频", f"lowmid+mid {mud_db:.1f} dB（{100 * 10 ** (mud_db / 10.0):.1f}%）",
        f"≤ {T['band_mud_max_db']:.1f} dB（相对总能量）", lvl, hint))

    # 16. 采样峰值
    if peak > 0.0:
        lvl, hint = "fail", "采样峰值超过 0 dBFS：浮点溢出/硬削波，必须降增益后重导"
    elif peak > T["peak_pass_db"]:
        lvl, hint = "warn", "采样峰值顶满（>-0.1 dBFS）：没有余量，转码易削波，建议再降 0.3–1 dB"
    else:
        lvl, hint = "pass", "采样峰值留有余量"
    checks.append(_check(
        "peakDb", "采样峰值", f"{peak:.2f} dBFS",
        f"≤ {T['peak_pass_db']:.1f} dBFS（>-0.1 警告，>0 失败）", lvl, hint))

    return checks


# ------------------------------------------------------------------ 对外接口

def qc(project_path, file=None, target_lufs=None, true_peak=None, write=True):
    """成片质量体检。返回 dict，结构见 docs/QC.md。

    project_path : 工程目录或 project.json 路径
    file         : 可选，指定被检音频（相对路径按工程目录解析，绝对路径照用）
    target_lufs  : 可选，覆盖响度目标（LUFS）
    true_peak    : 可选，覆盖真峰值上限（dBTP）
    write        : True 时写 <工程>/report/qc.json
    """
    p = Path(str(project_path))
    base = p.parent if p.is_file() else p
    project = load_project(project_path)  # 工程不存在时抛 ValueError
    if not isinstance(project, dict):
        project = {}

    master_rep = _read_json(base / "report" / "master-v1.json")
    mix_rep = _read_json(base / "report" / "mix-v1.json")
    master_rep = master_rep if isinstance(master_rep, dict) else {}
    mix_rep = mix_rep if isinstance(mix_rep, dict) else {}

    if file is None:
        audio_path, role = None, None
        for c in _candidate_paths(base, master_rep, "master", "audio/master/master-v1.wav"):
            if c.is_file():
                audio_path, role = c, "master"
                break
        if audio_path is None:
            for c in _candidate_paths(base, mix_rep, "mix", "audio/mix/mix-v1.wav"):
                if c.is_file():
                    audio_path, role = c, "mix"
                    break
        if audio_path is None:
            raise ValueError("找不到成片音频，请先运行 music_master 或 music_mix")
    else:
        fp = Path(str(file))
        if not fp.is_absolute():
            fp = base / fp
        if not fp.is_file():
            raise ValueError(f"找不到音频文件: {fp}")
        audio_path = fp
        role = _role_for_path(base, fp, master_rep, mix_rep)

    audio_path = Path(audio_path)
    role_label = ROLE_LABELS.get(role, ROLE_LABELS["other"])

    # ---- 目标值：实参优先，其次报告 / 工程设置 ----
    mix_targets = ((project.get("mix") or {}).get("targets") or {}) if isinstance(project, dict) else {}
    if target_lufs is not None:
        tgt_lufs = float(target_lufs)
        has_loudness_target = True
    elif role == "master":
        tv = master_rep.get("targetLufs")
        if tv is None:
            tv = mix_targets.get("lufs")
        tgt_lufs = float(tv) if tv is not None else -9.0
        has_loudness_target = True
    elif role == "mix":
        tv = mix_targets.get("lufs")
        tgt_lufs = float(tv) if tv is not None else -9.0
        has_loudness_target = True
    else:
        tgt_lufs = None  # 其他音频：用实测值，只报信息
        has_loudness_target = False

    if true_peak is not None:
        tgt_tp = float(true_peak)
    elif role == "master":
        cv = master_rep.get("truePeakCeiling")
        tgt_tp = float(cv) if cv is not None else -1.0
    else:
        cv = mix_targets.get("truePeak")
        tgt_tp = float(cv) if cv is not None else -1.0

    # ---- 读音频 ----
    try:
        import soundfile as sf
        data, sr = sf.read(str(audio_path), always_2d=True, dtype="float32")
    except Exception as exc:
        raise ValueError(f"无法读取音频: {audio_path}（{exc}）") from exc
    if data.ndim == 1:
        data = data[:, None]
    data = np.asarray(data, dtype="float32")
    n, ch = int(data.shape[0]), int(data.shape[1]) if data.ndim == 2 else 1
    sr = int(sr)

    # 非有限样本：检测后替换为 0 再算其它指标，避免 NaN 污染全部结果
    finite_mask = np.isfinite(data) if data.size else np.ones(data.shape, dtype=bool)
    nonfinite = int(np.size(data) - int(np.count_nonzero(finite_mask))) if data.size else 0
    clean = np.where(finite_mask, data, 0.0).astype("float32") if nonfinite else data
    d64 = clean.astype("float64")

    duration = (n / sr) if sr > 0 else 0.0
    peak_lin = float(np.max(np.abs(d64))) if n > 0 else 0.0
    peak_db = _db_amp(peak_lin)
    rms_lin = float(np.sqrt(np.mean(d64 ** 2))) if n > 0 else 0.0
    rms_db = _db_amp(rms_lin)
    crest_db = round(peak_db - rms_db, 2) if n > 0 else 0.0
    if crest_db < 0.0:
        crest_db = 0.0

    # 真峰值（4x 过采样，逐声道；静音给 DB_FLOOR）
    try:
        tp_db = float(dsp.true_peak(clean, sr)) if n > 0 else DB_FLOOR
    except Exception:
        tp_db = DB_FLOOR
    if not math.isfinite(tp_db):
        tp_db = DB_FLOOR
    tp_db = round(max(DB_FLOOR, tp_db), 2)

    # 综合响度 + 响度范围：一次 K 加权滤波同时算出 BS.1770-4 LUFS 与
    # EBU R128 LRA（原实现分别调 pyloudnorm 两次，共 1.4s+）。
    lufs_val = None
    lra_val, lra_method = None, "none"
    if n > 0:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                lv, lra_raw = dsp.loudness_pair(clean, sr, want_lufs=True,
                                                want_lra=True)
            except Exception:
                lv, lra_raw = None, None
            try:
                if lv is not None and math.isfinite(float(lv)):
                    lufs_val = round(float(lv), 2)
            except Exception:
                lufs_val = None
            lra_val, lra_method = _lra_from_raw(lra_raw, d64, sr)
    lra_val = _r(lra_val, 2)

    # 削波 / 直流
    if data.size:
        clip_count = int(np.count_nonzero(np.abs(d64) >= 0.999))
        clip_ratio = clip_count / float(d64.size)
        dc = float(np.mean(d64))
    else:
        clip_count, clip_ratio, dc = 0, 0.0, 0.0
    dc_abs = abs(dc)
    dc_pct = dc_abs * 100.0

    # 静音（dsp.silence_stats 口径：50 ms 块，峰值 < -60 dBFS 记静音）
    try:
        sil_stats = dsp.silence_stats(clean, sr, floor_db=THRESHOLDS["silence_floor_db"])
    except Exception:
        sil_stats = {"longestSilence": 0.0, "silentRatio": 0.0}
    sil_ratio = _r(sil_stats.get("silentRatio", 0.0), 4)
    sil_long = _r(sil_stats.get("longestSilence", 0.0), 2)

    # 立体声 / 平衡
    corr, stm_db, lr_db = _repo_stereo_metrics(clean, sr)

    # 频谱：一次 Welch 同时算谱质心与 6 频段能量（旧实现各算一次）。
    try:
        centroid, bands_db, band_share_db = _spectral_metrics(d64, sr)
        centroid = _r(centroid, 1) if centroid is not None and math.isfinite(float(centroid)) else None
    except Exception:
        centroid = None
        bands_db, band_share_db = _band_metrics(clean, sr)

    metrics = {
        "durationSec": round(duration, 3),
        "sampleRate": sr,
        "channels": ch,
        "peakDb": round(peak_db, 2),
        "truePeakDb": round(tp_db, 2),
        "lufsIntegrated": lufs_val,
        "loudnessRangeLU": lra_val,
        "loudnessRangeMethod": lra_method,
        "rmsDb": round(rms_db, 2),
        "crestDb": round(crest_db, 2),
        "clipCount": clip_count,
        "clipRatio": round(clip_ratio, 6),
        "nonFiniteSamples": nonfinite,
        "dcOffset": round(dc_abs, 5),
        "dcOffsetPct": round(dc_pct, 4),
        "silenceRatio": sil_ratio,
        "longestSilenceSec": sil_long,
        "stereoCorrelation": corr,
        "sideToMidDb": stm_db,
        "lrBalanceDb": lr_db,
        "spectralCentroidHz": centroid,
        "bandsDb": bands_db,
        "bandShareDb": band_share_db,
        "targetLufs": round(tgt_lufs, 2) if (tgt_lufs is not None) else (lufs_val if lufs_val is not None else None),
        "targetTruePeak": round(tgt_tp, 2),
    }

    checks = _build_checks(metrics, role, has_loudness_target, true_peak is not None)
    issues = [c for c in checks if c.get("level") != "pass"]
    n_fail = sum(1 for c in checks if c.get("level") == "fail")
    n_warn = sum(1 for c in checks if c.get("level") == "warn")
    verdict = "fail" if n_fail else ("warn" if n_warn else "pass")
    score = max(0, _MAX_SCORE - _FAIL_PENALTY * n_fail - _WARN_PENALTY * n_warn)

    lufs_s = f"{lufs_val:.1f}" if lufs_val is not None else "—"
    if has_loudness_target and tgt_lufs is not None:
        tgt_s = f"{tgt_lufs:.1f}"
    else:
        tgt_s = "无目标"
    summary = f"{verdict} · {score} 分 · LUFS {lufs_s}（目标 {tgt_s}）· 真峰值 {tp_db:.2f} dBTP"
    if issues:
        labels = "、".join(str(c["label"]) for c in issues[:3])
        more = " 等" if len(issues) > 3 else ""
        summary += f" · {len(issues)} 项待查：{labels}{more}"

    qc_block = {
        "file": str(audio_path.resolve()),
        "role": role,
        "roleLabel": role_label,
        "metrics": metrics,
        "checks": checks,
        "issues": issues,
        "verdict": verdict,
        "score": int(score),
        "summary": summary,
    }

    report_path = base / "report" / "qc.json"
    report_obj = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "version": QC_VERSION,
        "file": qc_block["file"],
        "role": role,
        "roleLabel": role_label,
        "metrics": metrics,
        "checks": checks,
        "issues": issues,
        "verdict": verdict,
        "score": qc_block["score"],
        "summary": summary,
    }
    if write:
        jdump(report_path, report_obj)

    if verdict == "fail":
        if role == "master":
            nxt = ["music_master", "music_gate"]
        elif role == "mix":
            nxt = ["music_mix", "music_master", "music_gate"]
        else:
            nxt = ["music_gate"]
    elif role != "master":
        nxt = ["music_master", "music_gate"]
    else:
        nxt = ["music_gate"]

    return {
        "ok": True,
        "project": str(base.resolve()),
        "qc": qc_block,
        "report": str(report_path.resolve()),
        "summary": summary,
        "next": nxt,
    }


def read_report(project_path):
    """读 <工程>/report/qc.json；不存在或无法解析返回 None。"""
    try:
        base = _base_dir(project_path)
        p = base / "report" / "qc.json"
        if not p.is_file():
            return None
        data = jload(p, None)
        return data if isinstance(data, dict) else None
    except Exception:
        return None
