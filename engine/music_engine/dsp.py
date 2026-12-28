"""DSP 工具箱：测量、包络、饱和、声像、总线处理。

为什么单独一个模块：渲染（render.py）和混音（mix.py）都要用同样的
测量和音色处理；放在一起才不会出现「渲染时一种 EQ、混音时另一种」。

所有函数都写成「输入 float32 (n, ch) → 输出同样 shape」，方便串联。
"""

import math
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

SR = 48000


# ------------------------------------------------------------------ 基础

def db_to_gain(d):
    return 10.0 ** (float(d) / 20.0)


def gain_to_db(g):
    return 20.0 * math.log10(max(float(g), 1e-9))


def load(path, sr=None):
    import soundfile as sf
    data, rate = sf.read(str(path), always_2d=True, dtype="float32")
    if sr and rate != sr:
        data = resample(data, rate, sr)
        rate = sr
    return data, rate


# ------------------------------------------------------------------ 箱体 IR
# AK-SPKRS (CC BY 4.0, adventurekid.se) 的真实 4x12 箱体脉冲响应，
# 已转成 48 kHz / 单声道 / 4096 taps。为什么必须用真 IR：
# 合成 EQ 近似永远做不出纸盆的滚降斜率和共振峰错位，听感上就是「塑料味」。
_CAB_DIR = Path(__file__).resolve().parent.parent / "assets" / "ir"
_CAB_CACHE = {}
_CAB_LOCK = threading.Lock()
# 每首歌按曲风/种子挑箱体，声音就不会都一样
CABS = ("cab_modern_uk.wav", "cab_vintage_us.wav", "cab_modern_us.wav")


def _cab_ir(name="cab_modern_uk.wav"):
    """读 IR（缓存）。找不到返回 None，调用方回退合成近似。"""
    if name in _CAB_CACHE:
        return _CAB_CACHE[name]
    # 并行渲染时多个轨会同时来取同一个 IR：加锁避免重复读盘/半初始化
    with _CAB_LOCK:
        if name in _CAB_CACHE:
            return _CAB_CACHE[name]
        path = _CAB_DIR / name
        ir = None
        if path.exists():
            import soundfile as sf
            try:
                data, rate = sf.read(str(path), always_2d=True, dtype="float32")
                ir = data.mean(axis=1).astype("float32")
                if rate != SR:
                    ir = resample(ir, rate, SR)
                n = np.sqrt(float(np.sum(ir.astype("float64") ** 2)))
                if n > 1e-9:
                    ir = (ir / n).astype("float32")
            except Exception:
                ir = None
        _CAB_CACHE[name] = ir
        return ir


def _cab_available():
    return _cab_ir() is not None


def cab_available():
    return _cab_available()


def cab_convolve(x, sr=SR, name="cab_modern_uk.wav", mix=1.0):
    """与箱体 IR 卷积（FFT 重叠相加），并做 RMS 补偿。

    oaconvolve 而不是 pedalboard.Convolution：后者只吃 1-D IR 且慢约 3 倍
    （实测 10 s 立体声 / 4096 taps：oaconvolve 46 ms，fftconvolve 81 ms）。
    """
    from scipy.signal import oaconvolve
    ir = _cab_ir(name)
    if ir is None:
        return np.asarray(x, dtype="float32")
    data = np.asarray(x, dtype="float32")
    mono = data.ndim == 1
    if mono:
        data = data[:, None]
    n = data.shape[0]
    out = np.empty_like(data)
    for ch in range(data.shape[1]):
        y = oaconvolve(data[:, ch].astype("float64"), ir.astype("float64"))[:n]
        out[:, ch] = y.astype("float32")
    # 单位能量 IR 卷出来电平会变，按 RMS 拉回原来，mix 才有意义
    ref = np.sqrt(np.mean(np.square(data.astype("float64"))) + 1e-18)
    cur = np.sqrt(np.mean(np.square(out.astype("float64"))) + 1e-18)
    if cur > 1e-12:
        out = (out * float(ref / cur)).astype("float32")
    if mix < 1.0:
        out = (data * (1.0 - mix) + out * mix).astype("float32")
    return out[:, 0] if mono else out


def dither(data, bits=16, seed=7):
    """TPDF 抖动：整数位深导出前加三角噪声，低电平尾巴才不会量化成台阶。"""
    q = 1.0 / float(2 ** (int(bits) - 1))
    rng = np.random.default_rng(seed)
    noise = (rng.random(data.shape, dtype="float32")
             - rng.random(data.shape, dtype="float32")) * q
    return np.clip(np.asarray(data, dtype="float32") + noise, -1.0, 1.0)


def save(path, data, sr=SR, subtype="PCM_24"):
    import soundfile as sf
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.clip(data, -1.0, 1.0) if subtype == "PCM_24" else data,
             sr, subtype=subtype)


def resample(data, sr0, sr1):
    if int(sr0) == int(sr1):
        return data.astype("float32")
    from scipy.signal import resample_poly
    g = math.gcd(int(sr0), int(sr1))
    up, down = int(sr1 // g), int(sr0 // g)
    if data.ndim == 1:
        return resample_poly(data, up, down).astype("float32")
    return np.stack([resample_poly(data[:, c], up, down)
                     for c in range(data.shape[1])], axis=1).astype("float32")


def ensure_stereo(data):
    if data.ndim == 1:
        return np.stack([data, data], axis=1)
    if data.shape[1] == 1:
        return np.repeat(data, 2, axis=1)
    return data


def fit_length(data, n):
    if data.shape[0] < n:
        return np.pad(data, ((0, n - data.shape[0]), (0, 0)))
    return data[:n]


def pan(data, value, mono=None):
    """声像：-1 左、0 中、+1 右。

    单声道源用等功率分配（中间 -3 dB，两端 0 dB），
    立体声源用「平衡」衰减（只压对侧），这样双轨吉他不会被推成单声道。
    """
    v = max(-1.0, min(1.0, float(value or 0.0)))
    arr = np.asarray(data, dtype="float32")
    if arr.ndim == 1 or arr.shape[1] == 1:
        m = arr if arr.ndim == 1 else arr[:, 0]
        angle = (v + 1.0) * math.pi / 4.0
        gl, gr = math.cos(angle), math.sin(angle)
        return np.stack([m * gl, m * gr], axis=1).astype("float32")
    out = ensure_stereo(arr).copy()
    if v <= 0:
        out[:, 1] *= (1.0 + v)
    else:
        out[:, 0] *= (1.0 - v)
    return out.astype("float32")


# ------------------------------------------------------------------ 测量

_POOL = None
_POOL_LOCK = threading.Lock()


def _get_pool():
    """共享线程池：scipy/numpy 的大数组运算会释放 GIL，2 个有效核上用
    2–8 个线程切分声道/分块即可拿到大部分并行收益。"""
    global _POOL
    pool = _POOL
    if pool is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = ThreadPoolExecutor(max_workers=8,
                                           thread_name_prefix="dsh-dsp")
            pool = _POOL
    return pool


# ---- BS.1770-4 综合响度 / EBU R128 LRA（快速精确实现） --------------------
# 原实现每次调用都重新跑一遍 pyloudnorm：K 加权逐声道递归滤波 + 逐块求和，
# 对 68s 立体声要 180ms（LUFS）或 1.25s（LRA）。这里做两件等价的事：
#   1) 把两个 biquad（高架 + 高通）合并成一个 4 阶直接型 IIR，数字与
#      pyloudnorm 的两次 sos 串联逐样本一致（浮点误差 <1e-12）；
#   2) 按 10ms 块边界把整轨切成 4–6 段并行滤波，段首用前 0.35s 预热状态
#      消除 IIR 初态误差；每段只保留 10ms 块能量（sum of squares），
#      再用前缀和一次算出 400ms / 3s 滑动窗能量。
# 门限、权重、窗口对齐（pyloudnorm 的 int() 截断边界）与 pyloudnorm 完全同式。
_LOUD_CACHE = {}
_POOL = None


def _loud_coeffs(sr):
    sr = float(int(sr))
    got = _LOUD_CACHE.get(sr)
    if got is not None:
        return got

    def shelf(G, Q, fc):
        A = 10.0 ** (G / 40.0)
        w0 = 2.0 * math.pi * fc / sr
        alpha = math.sin(w0) / (2.0 * Q)
        cos = math.cos(w0)
        sq = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1) + (A - 1) * cos + sq)
        b1 = -2 * A * ((A - 1) + (A + 1) * cos)
        b2 = A * ((A + 1) + (A - 1) * cos - sq)
        a0 = (A + 1) - (A - 1) * cos + sq
        a1 = 2 * ((A - 1) - (A + 1) * cos)
        a2 = (A + 1) - (A - 1) * cos - sq
        return np.array([b0, b1, b2]) / a0, np.array([a0, a1, a2]) / a0

    def highpass(Q, fc):
        w0 = 2.0 * math.pi * fc / sr
        alpha = math.sin(w0) / (2.0 * Q)
        cos = math.cos(w0)
        b = np.array([(1 + cos) / 2, -(1 + cos), (1 + cos) / 2])
        a = np.array([1 + alpha, -2 * cos, 1 - alpha])
        return b / a[0], a / a[0]

    b1, a1 = shelf(4.0, 1.0 / math.sqrt(2.0), 1500.0)
    b2, a2 = highpass(0.5, 38.0)
    b4 = np.polymul(b1, b2)
    a4 = np.polymul(a1, a2)
    _LOUD_CACHE[sr] = (b4, a4)
    return b4, a4


def _energy_chunks(y, seg):
    """按 seg 采样为块求平方和（10ms 块网格），尾块保留部分长度。"""
    n = len(y)
    nc = n // seg
    rem = n - nc * seg
    if nc:
        yy = y[: nc * seg].reshape(nc, seg)
        e = np.einsum("ij,ij->i", yy, yy, optimize=False)
    else:
        e = np.empty(0, dtype=np.float64)
    if rem:
        tail = y[nc * seg:]
        e = np.append(e, float(np.dot(tail, tail)))
    return e


def _loud_part_work(args):
    (col, n_orig, total_len, s, e, b4, a4, seg, want_lufs, want_lra,
     overlap) = args
    dtype = col.dtype
    if e <= n_orig:
        # scipy.signal.lfilter 在 C 层把 float32 视图转 float64 后滤波，
        # 结果与先转换再滤波逐位一致，省掉 Python 侧整轨 13MB 拷贝。
        x_seg = col[s:e]
    else:
        x_seg = np.zeros(e - s, dtype=dtype)
        if s < n_orig:
            x_seg[: n_orig - s] = col[s:n_orig]
    if s > 0:
        from scipy.signal import lfilter
        ps = max(0, s - overlap)
        if ps >= n_orig:
            pre = np.zeros(s - ps, dtype=np.float64)
        elif s <= n_orig:
            pre = col[ps:s]
        else:
            pre = np.zeros(s - ps, dtype=dtype)
            pre[: n_orig - ps] = col[ps:n_orig]
        zlen = max(len(a4), len(b4)) - 1
        _, zi = lfilter(b4, a4, pre, zi=np.zeros(zlen, dtype=np.float64))
        y = lfilter(b4, a4, x_seg, zi=zi)[0]
    else:
        from scipy.signal import lfilter
        y = lfilter(b4, a4, x_seg)
    e_chunks = _energy_chunks(y, seg)
    if want_lufs and want_lra:
        q, r = divmod(n_orig, seg)
        if r:
            g_start = q * seg
            if s <= g_start < e:
                local_q = (g_start - s) // seg
                t0 = local_q * seg + r
                t1 = min((local_q + 1) * seg, len(y))
                tail = y[t0:t1]
                e_chunks[local_q] -= float(np.dot(tail, tail))
        n_int_chunks = (n_orig + seg - 1) // seg
        e_out = e_chunks[: max(0, n_int_chunks - s // seg)]
    else:
        e_out = e_chunks
    return s // seg, e_chunks, e_out


def _gated_lufs(z, weights):
    with np.errstate(divide="ignore", invalid="ignore"):
        power = np.sum(weights[:, None] * z, axis=0)
        l = -0.691 + 10.0 * np.log10(power)
        abs_gate = l >= -70.0
        if not np.any(abs_gate):
            return float("-inf")
        z_avg = np.mean(z[:, abs_gate], axis=1)
        gamma = -0.691 + 10.0 * np.log10(float(np.sum(weights * z_avg))) - 10.0
        rel_gate = (l > gamma) & (l > -70.0)
        if not np.any(rel_gate):
            return float("-inf")
        z_avg2 = np.mean(z[:, rel_gate], axis=1)
        tot = float(np.sum(weights * z_avg2))
        if not np.isfinite(tot):
            return float("nan")
        return float(-0.691 + 10.0 * np.log10(tot))


def _window_sums(e, starts_chunk, block_chunks, nb):
    need = int(starts_chunk[-1]) + block_chunks if nb else 0
    if len(e) < need:
        e = np.concatenate([e, np.zeros(need - len(e), dtype=np.float64)])
    cs = np.empty(len(e) + 1, dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(e, out=cs[1:])
    return (cs[starts_chunk + block_chunks] - cs[starts_chunk]).copy()


def _loud_check_align(sr, n, T_g, step):
    """检查 pyloudnorm 的窗边界是否落在 10ms 块网格 ±1 采样内。"""
    seg = int(round(0.01 * sr))
    rate = float(int(sr))
    if abs(seg - 0.01 * sr) > 1e-9:
        return None
    T_g_step = T_g * step
    T = n / rate
    nb = int(round((T - T_g) / (T_g * step))) + 1
    if nb < 1:
        return None
    j = np.arange(nb)
    l = (T_g * (j * step) * rate).astype(np.int64)
    u = (T_g * (j * step + 1) * rate).astype(np.int64)
    sc = T_g_step * rate / seg
    bc = T_g * rate / seg
    if abs(sc - round(sc)) > 1e-9 or abs(bc - round(bc)) > 1e-9:
        return None
    scc, bcc = int(round(sc)), int(round(bc))
    if not (np.max(np.abs(l - j * scc * seg)) <= 1 and
            np.max(np.abs(u - (j * scc * seg + bcc * seg))) <= 1):
        return None
    return nb, scc, bcc, seg


def _loudness_core(data, sr=SR, want_lufs=True, want_lra=True):
    """返回 (lufs_raw, lra_raw)。不做 round，不吞异常；供 lufs / qc 复用。"""
    sr = int(sr)
    d = np.asarray(data)
    if not np.issubdtype(d.dtype, np.floating):
        d = d.astype(np.float64)
    if d.ndim == 1:
        d = d[:, None]
    if d.ndim != 2 or d.shape[1] > 5 or d.shape[0] < 1:
        raise ValueError("invalid audio shape")
    n, ch = d.shape
    rate = float(sr)
    if want_lufs and n < 0.4 * rate:
        want_lufs = False
    append = int(rate * 1.5)
    if want_lra and n + append < 3.0 * rate:
        want_lra = False
    if not want_lufs and not want_lra:
        return None, None
    align_l = _loud_check_align(sr, n, 0.4, 0.25) if want_lufs else None
    align_r = _loud_check_align(sr, n + append, 3.0, 0.03) if want_lra else None
    if (want_lufs and align_l is None) or (want_lra and align_r is None):
        import pyloudnorm as pyln
        meter = pyln.Meter(sr)
        out_l = out_r = None
        if want_lufs:
            out_l = float(meter.integrated_loudness(d))
        if want_lra:
            out_r = float(meter.loudness_range(d))
        return out_l, out_r
    if want_lra:
        total_len = n + append
        seg = align_r[3]
    else:
        total_len = n
        seg = align_l[3]
    total_chunks = (total_len + seg - 1) // seg
    if total_chunks >= 300:
        parts = 6
    elif total_chunks >= 80:
        parts = 2
    else:
        parts = 1
    bounds = []
    for p in range(parts):
        c0 = (total_chunks * p) // parts
        c1 = (total_chunks * (p + 1)) // parts if p < parts - 1 else total_chunks
        if c0 > c1:
            c0 = c1
        s = c0 * seg
        e = min(total_len, (c1 * seg) if p < parts - 1 else total_len)
        if e > s:
            bounds.append((s, e))
    b4, a4 = _loud_coeffs(sr)
    overlap = max(16384, int(0.35 * sr))
    weights = np.array([1.0, 1.0, 1.0, 1.41, 1.41])[:ch]
    tasks = []
    for i in range(ch):
        col = d[:, i]
        for (s, e) in bounds:
            tasks.append((col, n, total_len, s, e, b4, a4, seg,
                          want_lufs, want_lra, overlap))
    if len(tasks) == 1:
        out = [_loud_part_work(tasks[0])]
    else:
        out = list(_get_pool().map(_loud_part_work, tasks))
    nparts = len(bounds)
    per_ch = [out[i * nparts:(i + 1) * nparts] for i in range(ch)]
    out_l = out_r = None
    if want_lufs:
        nb, scc, bcc, _ = align_l
        z = np.empty((ch, nb), dtype=np.float64)
        for i in range(ch):
            parts_i = sorted(per_ch[i], key=lambda t: t[0])
            if want_lra:
                e_int = np.concatenate([t[2] for t in parts_i])
            else:
                e_int = np.concatenate([t[1] for t in parts_i])
            st = np.arange(nb, dtype=np.int64) * scc
            z[i] = _window_sums(e_int, st, bcc, nb) / (0.4 * rate)
        out_l = _gated_lufs(z, weights)
    if want_lra:
        nb, scc, bcc, _ = align_r
        z = np.empty((ch, nb), dtype=np.float64)
        for i in range(ch):
            parts_i = sorted(per_ch[i], key=lambda t: t[0])
            e_full = np.concatenate([t[1] for t in parts_i])
            st = np.arange(nb, dtype=np.int64) * scc
            z[i] = _window_sums(e_full, st, bcc, nb) / (3.0 * rate)
        with np.errstate(divide="ignore", invalid="ignore"):
            power = np.sum(weights[:, None] * z, axis=0)
            l = -0.691 + 10.0 * np.log10(power)
            ag = l[l >= -70.0]
            if ag.size == 0:
                out_r = float("nan")
            else:
                stl_power = float(np.mean(10.0 ** (ag / 10.0)))
                stl_int = 10.0 * math.log10(stl_power)
                rel = ag[ag >= stl_int - 20.0]
                if rel.size == 0:
                    out_r = float("nan")
                else:
                    out_r = float(np.percentile(rel, 95) - np.percentile(rel, 10))
    return out_l, out_r


def _pyloudnorm_pair(data, sr=SR, want_lufs=True, want_lra=True):
    import pyloudnorm as pyln
    meter = pyln.Meter(int(sr))
    d = np.asarray(data, dtype="float64")
    if d.ndim == 1:
        d = d[:, None]
    out_l = float(meter.integrated_loudness(d)) if want_lufs else None
    out_r = float(meter.loudness_range(d)) if want_lra else None
    return out_l, out_r


def loudness_pair(data, sr=SR, want_lufs=True, want_lra=True):
    """一次滤波同时得到 BS.1770-4 综合响度与 EBU R128 LRA（未 round）。

    返回 (lufs_raw, lra_raw)；不可测或异常时对应项为 None。对齐/库异常时
    回退 pyloudnorm 原实现（结果一致，只是慢）。
    """
    try:
        return _loudness_core(data, sr, want_lufs=want_lufs, want_lra=want_lra)
    except Exception:
        try:
            return _pyloudnorm_pair(data, sr, want_lufs=want_lufs,
                                    want_lra=want_lra)
        except Exception:
            return None, None


def lufs(data, sr=SR):
    try:
        v, _ = loudness_pair(data, sr, want_lufs=True, want_lra=False)
        if v is None:
            return None
        return round(float(v), 2)
    except Exception:
        return None


# ---- true peak（4× 过采样，局部精确插值） --------------------------------
# resample_poly(d,4,1) 对 68s 立体声要 370ms，但真峰值只会出现在波形局部
# 峰值附近。保留与 resample_poly 完全相同的 81-tap Kaiser FIR 多相系数：
# 先找「样本峰值 ≥ 0.7×全局样本峰值」的局部极大值，再只对这些位置用
# 23×12 的多相矩阵一次算出 ±1 输入采样附近 12 个 4× 过采样点。
# 阈值 0.7 覆盖到 +3.1 dB 的采样间过冲（fs/4 正弦极限 +3.01 dB），
# 不会低估；短信号 / 候选过多 / 异常输入 / 其它 oversample 走原全量实现。
# 对真实母带 4 倍过采样对比：误差 <2e-6 dB，耗时 ~22ms（原 370ms）。
_TP = {}
_TP_LOCK = threading.Lock()
_TP_FULL_MIN = 120000
_TP_CAP = 120000
_TP_THR = 0.7


def _tp_init():
    got = _TP.get("taps")
    if got is not None:
        return got
    with _TP_LOCK:
        if "taps" in _TP:
            return _TP["taps"]
        from scipy.signal import firwin
        h = firwin(81, 1 / 4, window=("kaiser", 5.0)) * 4
        C = np.zeros((4, 21))
        for r in range(4):
            for d in range(21):
                C[r, d] = h[4 * d + r] if 4 * d + r <= 80 else 0.0
        W = np.zeros((23, 12))
        for oi, o in enumerate((-1, 0, 1)):
            for r in range(4):
                for d in range(21):
                    W[(o - d) + 21, oi * 4 + r] += C[r, d]
        taps = np.ascontiguousarray(W, dtype=np.float32)
        _TP["taps"] = taps
        _TP["bnd"] = np.arange(0, 12)
        _TP["offs"] = np.arange(-11, 12)
        return taps


def _tp_eval(x, idx):
    from numpy.lib.stride_tricks import sliding_window_view
    n = len(x)
    taps = _TP["taps"]
    best = 0.0
    inner = idx[(idx >= 11) & (idx <= n - 12)]
    if len(inner):
        sw = sliding_window_view(x, 23)
        m = float(np.abs(sw[inner - 11] @ taps).max())
        if m > best:
            best = m
    outer = idx[(idx < 11) | (idx > n - 12)]
    if len(outer):
        w = np.zeros((len(outer), 23), dtype=np.float32)
        for i, k in enumerate(outer):
            s = k - 11
            a = max(0, -s)
            b = min(23, n - s)
            w[i, a:b] = x[s + a:s + b]
        vals = np.abs(w @ taps).reshape(len(outer), 3, 4)
        for i, k in enumerate(outer):
            if k == 0:
                vals[i, 0, :] = 0.0
            if k == n - 1:
                vals[i, 2, :] = 0.0
        m = float(vals.max())
        if m > best:
            best = m
    return best


def _tp_full_peak(d, oversample):
    peak = float(np.max(np.abs(d)))
    try:
        from scipy.signal import resample_poly
        up = resample_poly(d, oversample, 1, axis=0)
        peak = max(peak, float(np.max(np.abs(up))))
    except Exception:
        pass
    return peak


def _tp_local_ch(x, thr=_TP_THR):
    x = np.asarray(x, dtype=np.float32)
    n = len(x)
    if n == 0:
        return 0.0
    if n < _TP_FULL_MIN:
        from scipy.signal import resample_poly
        return float(np.abs(resample_poly(x.astype(np.float64), 4, 1)).max())
    ax = np.abs(x)
    P = float(ax.max())
    if not np.isfinite(P):
        raise ValueError("non-finite audio")
    if P <= 0.0:
        return 0.0
    t = np.float32(thr * P)
    if n > 2:
        m = np.empty(n - 2, dtype=bool)
        np.greater_equal(ax[1:-1], ax[:-2], out=m)
        m &= ax[1:-1] >= ax[2:]
        m &= ax[1:-1] >= t
        cand = np.flatnonzero(m) + 1
    else:
        cand = np.arange(n)
    bnd = _TP["bnd"]
    cand = np.concatenate([cand, bnd, n - 1 - bnd])
    if len(cand) > _TP_CAP:
        from scipy.signal import resample_poly
        return float(np.abs(resample_poly(x.astype(np.float64), 4, 1)).max())
    m = _tp_eval(x, cand)
    return max(P, m)


def _tp_worker(args):
    x, thr = args
    return _tp_local_ch(x, thr)


def _true_peak_original(data, oversample):
    d = np.asarray(data, dtype="float32")
    if d.size == 0:
        return -np.inf
    if d.ndim == 1:
        d = d[:, None]
    peak = _tp_full_peak(d, oversample)
    return round(gain_to_db(peak), 2)


def true_peak(data, sr=SR, oversample=4):
    """4 倍过采样后的采样峰值，比裸峰值更接近 dBTP。

    过采样必须逐声道做：先把左右声道 max 成一轨会得到不存在的中间值
    （旧实现就犯了这个错，2D 输入会被拆成一维再算，读数偏高）。
    """
    d = np.asarray(data, dtype="float32")
    if d.size == 0:
        return -np.inf
    if d.ndim == 1:
        d2 = d[:, None]
    elif d.ndim == 2:
        d2 = d
    else:
        return _true_peak_original(d, oversample)
    if int(oversample) != 4 or d2.shape[1] > 8 or d2.shape[0] == 0:
        return _true_peak_original(d2, oversample)
    try:
        _tp_init()
        nch = d2.shape[1]
        if nch == 1:
            peak = _tp_local_ch(d2[:, 0])
        else:
            chans = [d2[:, i] for i in range(nch)]
            vals = list(_get_pool().map(
                _tp_worker, [(c, _TP_THR) for c in chans]))
            peak = max(vals)
        return round(gain_to_db(peak), 2)
    except Exception:
        # 异常输入/环境（非有限值、scipy 不可用、候选爆炸等）回退原全量实现
        return _true_peak_original(d, oversample)


BANDS = [(30, 120), (120, 300), (300, 800), (800, 2000), (2000, 5000), (5000, 12000)]


def _welch_psd(mono, sr=SR, nperseg=8192):
    """与 scipy.signal.welch(..., nperseg, hann, density) 等价的快速 PSD。

    scipy 的 welch 对 68s 信号要 ~300ms（逐段 Python/FFT 开销）；这里把
    50% 重叠段一次性排成 2D 矩阵做 batch FFT，公式/缩放/单边翻倍与 scipy
    完全一致（测试 PSD 相对误差 <1e-14），约 110ms。
    """
    from scipy.signal import get_window
    from scipy import fft as _sfft
    from numpy.lib.stride_tricks import sliding_window_view
    x = np.asarray(mono, dtype="float64")
    n = int(x.size)
    if n == 0:
        return None
    nper = min(int(nperseg), n)
    if nper < 1:
        return None
    step = max(1, nper // 2)
    nseg = 1 + (n - nper) // step if n >= nper else 0
    if nseg <= 0:
        return None
    segs = sliding_window_view(x, nper)[::step][:nseg]
    win = get_window("hann", nper, fftbins=True)
    wss = float(np.sum(win * win))
    if wss <= 0:
        return None
    # detrend='constant'（scipy 默认）：每段减均值
    segs = (segs - segs.mean(axis=1, keepdims=True)) * win
    spec = _sfft.rfft(segs, axis=1)
    pxx = (spec.real * spec.real + spec.imag * spec.imag).mean(axis=0)
    pxx /= (float(sr) * wss)
    if nper % 2 == 0:
        pxx[1:-1] *= 2.0
    else:
        pxx[1:] *= 2.0
    f = np.fft.rfftfreq(nper, 1.0 / float(sr))
    return f, pxx


def _fast_mono(data):
    d = np.asarray(data, dtype="float64")
    if d.ndim == 2:
        if d.shape[1] == 2:
            return (d[:, 0] + d[:, 1]) * 0.5
        return d.mean(axis=1)
    return d


def band_energies(data, sr=SR):
    """6 个频段的 RMS（dB），用来做 reference 匹配和报告。"""
    mono = _fast_mono(data)
    if mono.size < 4096:
        return []
    got = _welch_psd(mono, sr, 8192)
    if got is None:
        return []
    f, pxx = got
    out = []
    for lo, hi in BANDS:
        m = (f >= lo) & (f < hi)
        e = float(np.trapezoid(pxx[m], f[m])) if m.any() else 1e-12
        out.append(round(10 * math.log10(max(e, 1e-12)), 2))
    return out


def spectral_centroid(data, sr=SR):
    mono = _fast_mono(data)
    if mono.size < 4096:
        return None
    got = _welch_psd(mono, sr, 8192)
    if got is None:
        return None
    f, pxx = got
    s = float(pxx.sum())
    return round(float((f * pxx).sum() / s), 1) if s > 0 else None


def crest_factor(data):
    x = np.asarray(data, dtype="float32")
    if x.size == 0:
        return 0.0
    xr = x.ravel()
    # 用 BLAS 点积在 float32 上求平方和，再转 float64 做 sqrt；与旧 float64
    # 全量平方均值在 24-bit 音频上的舍入差 <0.01 dB，耗时从 ~125ms 降到 ~20ms。
    ss = float(np.dot(xr, xr))
    rms = math.sqrt(max(0.0, ss) / x.size + 1e-12)
    peak = float(np.max(np.abs(x)))
    return round(gain_to_db(peak) - gain_to_db(rms), 2)


def stereo_correlation(data):
    d = ensure_stereo(np.asarray(data, dtype="float64"))
    if d.shape[0] < 1024:
        return None
    l, r = d[:, 0], d[:, 1]
    if l.std() < 1e-9 or r.std() < 1e-9:
        return 1.0
    return round(float(np.corrcoef(l, r)[0, 1]), 3)


def silence_stats(data, sr=SR, floor_db=-60.0):
    """最长静音段（秒）与整体 RMS 曲线最低段——用来查「黑场/断音」。"""
    d = ensure_stereo(np.asarray(data, dtype="float32"))
    mono = np.abs(d).max(axis=1)
    win = max(1, int(sr * 0.05))
    n = mono.size // win
    if n == 0:
        return {"longestSilence": 0.0, "silentRatio": 0.0}
    blocks = mono[: n * win].reshape(n, win).max(axis=1)
    silent = blocks < db_to_gain(floor_db)
    longest = cur = 0
    for s in silent:
        cur = cur + 1 if s else 0
        longest = max(longest, cur)
    return {"longestSilence": round(longest * win / sr, 2),
            "silentRatio": round(float(silent.mean()), 3)}


# ------------------------------------------------------------------ 动态

def envelope(x, sr=SR, attack_ms=1.0, release_ms=40.0):
    """包络跟随（峰值保持 + 平滑）。

    用 maximum_filter 做「快起」，uniform_filter 做「慢落」，
    全向量化——逐样本 Python 循环在 3 分钟 48k 音频上会慢到不可用。
    """
    from scipy.ndimage import maximum_filter1d, uniform_filter1d
    mono = np.abs(np.asarray(x, dtype="float32"))
    if mono.ndim == 2:
        mono = mono.max(axis=1)
    fast = max(1, int(sr * attack_ms / 1000.0))
    slow = max(1, int(sr * release_ms / 1000.0))
    env = maximum_filter1d(mono, size=fast)
    env = uniform_filter1d(env, size=slow)
    return np.clip(env, 0.0, None).astype("float32")


def transient_shape(x, sr=SR, attack=0.35, sustain=-0.15):
    """瞬时整形：放大起音、收一点尾巴，鼓「打」起来而不是糊成一团。"""
    x = np.asarray(x, dtype="float32")
    env_f = envelope(x, sr, attack_ms=0.5, release_ms=8.0)
    env_s = envelope(x, sr, attack_ms=25.0, release_ms=120.0)
    diff = (env_f - env_s) / (env_s + 1e-4)
    gain = 1.0 + attack * np.clip(diff, -1.0, 3.0) + sustain * np.clip(-diff, 0.0, 1.0)
    gain = np.clip(gain, 0.2, 3.0).astype("float32")
    if x.ndim == 2:
        return (x * gain[:, None]).astype("float32")
    return (x * gain).astype("float32")


def saturate(x, drive_db=6.0, mix=1.0, bias=0.0):
    """tanh 软饱和：给总线/贝斯加谐波，听感更「实」。"""
    x = np.asarray(x, dtype="float32")
    g = db_to_gain(drive_db)
    y = np.tanh((x + bias) * g) / max(g, 1e-6)
    if mix >= 0.999:
        return y.astype("float32")
    return ((1.0 - mix) * x + mix * y).astype("float32")


def soft_clip(x, ceiling_db=-1.0, knee_db=4.0):
    """只削峰、不动主体：超过 knee 的部分按 tanh 折进去，RMS 基本不变。

    为什么要它：鼓的瞬态尖，硬缩放会把整条轨道压低 5 dB，
    混音里就变成「鼓永远推不上去」。这里让步进软限幅吸收掉那几个尖峰。
    """
    x = np.asarray(x, dtype="float32")
    ceil = db_to_gain(ceiling_db)
    knee = ceil / db_to_gain(knee_db)
    ax = np.abs(x)
    over = ax > knee
    if not np.any(over):
        return x
    y = x.copy()
    span = ceil - knee
    y[over] = np.sign(x[over]) * (knee + span * np.tanh((ax[over] - knee) / max(span, 1e-9)))
    return y.astype("float32")


def limiter(x, sr=SR, ceiling_db=-1.0, lookahead_ms=6.0, release_ms=90.0):
    """前瞻峰值限幅器：在峰值到来之前就把增益降下来，峰值处不硬削。

    跟 soft_clip 的区别：soft_clip 是「到顶了才折」，折的是波形，鼓点会变钝；
    这里先算目标增益（ceiling/峰值），做一个向前看 lookahead_ms 的滑动最小值，
    再按 release_ms 平滑回升，最后乘到波形上。主体电平不动，只有接近上限的
    那几毫秒被拉低，所以同响度下动态（crest）比 soft_clip 好看。
    """
    x = np.asarray(x, dtype="float32")
    if x.ndim == 1:
        x = x[:, None]
    n = x.shape[0]
    if n == 0:
        return x
    ceil = db_to_gain(float(ceiling_db))
    env = np.max(np.abs(x), axis=1).astype("float64")
    env = np.maximum(env, 1e-9)
    target = np.minimum(1.0, ceil / env)
    try:
        from scipy.ndimage import minimum_filter1d
        from scipy.signal import lfilter
        L = max(1, int(sr * float(lookahead_ms) / 1000.0))
        look = minimum_filter1d(target, size=L, origin=-(L // 2), mode="nearest")
        look = np.minimum(look, target)
        a = float(np.exp(-1.0 / max(1.0, sr * float(release_ms) / 1000.0)))
        rel = lfilter([1.0 - a], [1.0, -a], look)
        g = np.minimum(rel, look)
    except Exception:
        g = target
    return (x * g[:, None]).astype("float32")


def limiter_os(x, sr=SR, ceiling_db=-1.0, oversample=2, lookahead_ms=6.0,
               release_ms=90.0):
    """过采样域前瞻限幅：先升采样做同一套限幅，再抽取回原采样率。

    1× 限幅后再重采样时，限幅器削出的陡峭波形会在采样间冒头 2–3 dB，
    母带只能整体后退丢掉响度/动态。这里在 2× 域直接守住峰值，再降回 1×，
    真峰值只比设定上限高 ~0.2 dB，其余算法（lookahead/释放/浮点32 增益）
    与原 limiter 相同；异常或不支持维度时回退原 limiter。
    """
    x = np.asarray(x, dtype="float32")
    squeeze = x.ndim == 1
    if squeeze:
        x2 = x[:, None]
    elif x.ndim == 2:
        x2 = x
    else:
        return limiter(x, sr, ceiling_db=ceiling_db,
                       lookahead_ms=lookahead_ms, release_ms=release_ms)
    n = x2.shape[0]
    if n == 0:
        return x.copy()
    try:
        from scipy.ndimage import minimum_filter1d
        from scipy.signal import lfilter, resample_poly
        os_ = int(oversample)
        if os_ < 2:
            raise ValueError("oversample must be >= 2")
        up = resample_poly(x2, os_, 1, axis=0)
        up = np.asarray(up, dtype=np.float32)
        if not up.flags.writeable or not up.flags.c_contiguous:
            up = np.array(up, dtype=np.float32, order="C", copy=True)
        ceil = np.float32(db_to_gain(float(ceiling_db)))
        if up.shape[1] == 2:
            # 双声道逐样本 L∞：比 np.abs(up).max(axis=1) 快 6 倍且结果相同
            env = np.maximum(np.abs(up[:, 0]), np.abs(up[:, 1]))
        else:
            env = np.abs(up).max(axis=1)
        np.maximum(env, np.float32(1e-9), out=env)
        np.divide(ceil, env, out=env)
        np.minimum(env, np.float32(1.0), out=env)
        L = max(1, int(sr * os_ * float(lookahead_ms) / 1000.0))
        look = minimum_filter1d(env, size=L, origin=-(L // 2), mode="nearest")
        np.minimum(look, env, out=look)
        a = np.float32(np.exp(-1.0 / max(1.0, sr * os_ * float(release_ms) / 1000.0)))
        rel = lfilter(np.array([1.0 - float(a)], dtype=np.float32),
                      np.array([1.0, -float(a)], dtype=np.float32), look)
        g = np.minimum(rel, look)
        up *= g[:, None]
        y = resample_poly(up, 1, os_, axis=0)
        y = np.ascontiguousarray(y[:n], dtype=np.float32)
        return y[:, 0] if squeeze else y
    except Exception:
        return limiter(x, sr, ceiling_db=ceiling_db,
                       lookahead_ms=lookahead_ms, release_ms=release_ms)


def parallel_compress(x, sr=SR, thr=-26.0, ratio=6.0, wet=0.35, attack=3.0, release=90.0):
    try:
        from pedalboard import Compressor, Pedalboard
    except Exception:
        return x
    board = Pedalboard([Compressor(threshold_db=thr, ratio=ratio,
                                   attack_ms=attack, release_ms=release)])
    y = board(x.T, sr).T.astype("float32")
    return ((1.0 - wet) * x + wet * y).astype("float32")


def duck(data, env, depth_db):
    if env is None:
        return data
    depth = 1.0 - db_to_gain(-float(depth_db))
    gain = (1.0 - depth * env).astype("float32")
    return (data * gain[:, None]).astype("float32")


def kick_envelope(drums, sr=SR):
    """底鼓包络（低通 + 峰值保持 + 平滑），sidechain 用。"""
    from scipy.ndimage import maximum_filter1d, uniform_filter1d
    from scipy.signal import butter, sosfilt
    mono = np.asarray(drums, dtype="float32").mean(axis=1)
    sos = butter(4, min(120, sr * 0.4) / (sr / 2), btype="low", output="sos")
    low = sosfilt(sos, mono)
    env = np.abs(low)
    env = maximum_filter1d(env, size=max(1, int(sr * 0.008)))
    env = uniform_filter1d(env, size=max(1, int(sr * 0.09)))
    env = np.clip(env, 0.0, None)
    peak = float(env.max())
    if peak <= 0:
        return None
    return np.clip((env / peak) ** 0.6, 0.0, 1.0).astype("float32")


# ------------------------------------------------------------------ 空间

def reverb(x, sr=SR, wet=0.12, room=0.55, damping=0.5, width=0.9, predelay_ms=12):
    try:
        from pedalboard import Pedalboard, Reverb
    except Exception:
        return ensure_stereo(np.asarray(x, dtype="float32"))
    data = ensure_stereo(np.asarray(x, dtype="float32"))
    board = Pedalboard([Reverb(room_size=float(room), damping=float(damping),
                               wet_level=0.0, dry_level=1.0, width=float(width))])
    n = int(sr * predelay_ms / 1000.0)
    src = np.pad(data, ((n, 0), (0, 0)))[: data.shape[0]]
    wet_sig = board(src.T, sr).T.astype("float32")
    return ((1.0 - wet) * data + wet * wet_sig).astype("float32")


def delay(x, sr=SR, time_s=0.32, feedback=0.25, wet=0.15, pingpong=True):
    try:
        from pedalboard import Delay, Pedalboard
    except Exception:
        return x
    d = Pedalboard([Delay(delay_seconds=float(time_s), feedback=float(feedback), mix=1.0)])
    out = x.copy().astype("float32")
    src = ensure_stereo(x)
    wet_sig = d(src.T, sr).T.astype("float32")
    if not pingpong:
        wet_sig = wet_sig.mean(axis=1, keepdims=True).repeat(2, axis=1)
    return ((1.0 - wet) * out + wet * wet_sig).astype("float32")


def widen(x, amount=0.25, sr=SR):
    """把中间信息往两边推一点：摇滚吉他需要宽度。"""
    d = ensure_stereo(np.asarray(x, dtype="float32"))
    mid = (d[:, 0] + d[:, 1]) * 0.5
    side = (d[:, 0] - d[:, 1]) * (0.5 + amount)
    return np.stack([mid + side, mid - side], axis=1).astype("float32")


# ------------------------------------------------------------------ 乐器链

def guitar_amp(x, sr=SR, drive=14.0, tone=0.55, tight=True, cab=True,
               double_offset_ms=0.0, presence=0.5):
    """单声道 DI → 音箱模拟（前级失真 + 箱体低通 + 中频塑形）。

    为什么用 clean DI 再自己失真，而不是直接用 GM 的 distortion 音色：
    GM 的失真吉他样本已经「烧死」了，再叠加任何处理只会更糊；
    干净的 DI 进 tanh 前级，增益、箱体截止和临场感才可控。
    """
    try:
        from pedalboard import (Compressor, Distortion, Gain, HighpassFilter,
                                HighShelfFilter, LadderFilter, LowpassFilter,
                                Pedalboard, PeakFilter)
    except Exception:
        return x
    x = ensure_stereo(np.asarray(x, dtype="float32")) if np.asarray(x).ndim == 2 else np.asarray(x, dtype="float32")
    data = x if x.ndim == 2 else np.stack([x, x], axis=1)
    # 电子管前级：非对称饱和（多一点偶次谐波），比纯 tanh 更像「过载」而不是「失真」
    pre = _tube_pre(np.asarray(data, dtype="float32"), drive_db=drive)
    chain = []
    if tight:
        chain.append(HighpassFilter(cutoff_frequency_hz=95))
        chain.append(PeakFilter(cutoff_frequency_hz=420, gain_db=-3.5, q=0.9))
    chain.append(PeakFilter(cutoff_frequency_hz=700, gain_db=2.5 + 1.5 * presence, q=0.8))
    chain.append(Distortion(drive_db=max(4.0, drive * 0.35)))
    if cab:
        if not _cab_available():
            # 没有 IR 时的合成近似：几个共振 + 一刀低通
            chain += [
                PeakFilter(cutoff_frequency_hz=85, gain_db=3.2, q=0.8),
                PeakFilter(cutoff_frequency_hz=115, gain_db=2.2, q=1.2),
                PeakFilter(cutoff_frequency_hz=310, gain_db=-2.0, q=1.0),
                PeakFilter(cutoff_frequency_hz=2400, gain_db=2.0 + 2.0 * presence, q=1.0),
                LowpassFilter(cutoff_frequency_hz=4600 + 2400 * tone),
                HighShelfFilter(cutoff_frequency_hz=6500, gain_db=-2.2),
            ]
    chain.append(Compressor(threshold_db=-16.0, ratio=2.5, attack_ms=6.0, release_ms=90.0))
    chain.append(Gain(gain_db=-drive * 0.55))
    board = Pedalboard(chain)
    out = board(pre.T, sr).T.astype("float32")
    if cab and _cab_available():
        # 真箱体脉冲响应：4x12 的纸盆滚降、中频塌陷、麦克风位置染色都在里面
        cab_name = cab if isinstance(cab, str) else "cab_modern_uk.wav"
        out = cab_convolve(out, sr=sr, name=cab_name, mix=1.0)
        # 箱体之后补一点「话筒前移」的临场感。IR 本身是近场 4x12 的滚降，
        # 混在密集编曲里会显得闷（实测 2–5 kHz 比 300–800 Hz 低 4 dB、
        # 5–12 kHz 低 22 dB），所以在 IR 之后补一个 3 kHz 峰和 7 kHz 空气感。
        # 参考：REAPER 自带 amp_models 里 Marshall JCM800 的频谱重心 2331 Hz，
        # 我们的吉他原先只有 1.3–1.5 kHz，这就是「闷」的量化来源。
        try:
            air = Pedalboard([
                PeakFilter(cutoff_frequency_hz=3000, gain_db=1.0 + 2.0 * presence, q=0.9),
                HighShelfFilter(cutoff_frequency_hz=7000, gain_db=1.2 + 1.6 * presence),
            ])
            out = air(out.T, sr).T.astype("float32")
        except Exception:
            pass
    if double_offset_ms:
        n = int(sr * abs(double_offset_ms) / 1000.0)
        out = np.pad(out, ((n, 0), (0, 0)))[: data.shape[0]] if double_offset_ms > 0 else \
            np.pad(out, ((0, n), (0, 0)))[n:]
        out = saturate(out, drive_db=1.5, mix=0.35)
    return out


def _tube_pre(data, drive_db=12.0):
    """非对称 tanh：真空管过载的偶次谐波，比对称削波「暖」。

    先减去静态偏置产生的直流，避免整条波形被推离零点。
    """
    g = 10 ** (drive_db / 20.0)
    bias = 0.055
    x = np.asarray(data, dtype="float32") / max(1.0, np.max(np.abs(data)) + 1e-9)
    y = np.tanh((x + bias) * g) - np.tanh(bias * g)
    peak = np.max(np.abs(y)) + 1e-9
    return (y / peak).astype("float32")


def bass_chain(x, sr=SR, drive=3.0):
    try:
        from pedalboard import (Compressor, Gain, HighpassFilter, LowpassFilter,
                                LowShelfFilter, Pedalboard, PeakFilter)
    except Exception:
        return ensure_stereo(np.asarray(x, dtype="float32"))
    data = ensure_stereo(np.asarray(x, dtype="float32"))
    board = Pedalboard([
        HighpassFilter(cutoff_frequency_hz=38),
        # GM 指弹贝斯的能量堆在 120–300 Hz，缺 60–110 的厚度，靠低架补
        LowShelfFilter(cutoff_frequency_hz=110, gain_db=3.5),
        PeakFilter(cutoff_frequency_hz=70, gain_db=2.0, q=1.0),
        PeakFilter(cutoff_frequency_hz=300, gain_db=-2.5, q=1.1),
        Gain(gain_db=drive),
        Compressor(threshold_db=-20.0, ratio=4.0, attack_ms=4.0, release_ms=110.0),
        LowpassFilter(cutoff_frequency_hz=5200),
        Gain(gain_db=-drive * 0.7),
    ])
    out = board(data.T, sr).T.astype("float32")
    return saturate(out, drive_db=1.5, mix=0.4)


def drum_bus(x, sr=SR, punch=0.45, glue=True, room=0.10):
    """鼓总线：瞬时整形 → 并行压缩 → 饱和 → 轻房间。"""
    data = ensure_stereo(np.asarray(x, dtype="float32"))
    data = transient_shape(data, sr, attack=punch, sustain=-0.12)
    data = parallel_compress(data, sr, thr=-30.0, ratio=8.0, wet=0.42)
    if glue:
        try:
            from pedalboard import (Compressor, HighShelfFilter, LowShelfFilter,
                                    Limiter, Pedalboard, PeakFilter)
            board = Pedalboard([
                PeakFilter(cutoff_frequency_hz=55, gain_db=2.0, q=0.9),
                PeakFilter(cutoff_frequency_hz=320, gain_db=-2.5, q=1.0),
                PeakFilter(cutoff_frequency_hz=3600, gain_db=2.0, q=1.1),
                HighShelfFilter(cutoff_frequency_hz=6000, gain_db=4.0),
                Compressor(threshold_db=-18.0, ratio=3.0, attack_ms=18.0, release_ms=160.0),
                # 底鼓的尖峰把整体电平顶死，先压住，后面归一化才推得上去
                Limiter(threshold_db=-2.0, release_ms=60.0),
            ])
            data = board(data.T, sr).T.astype("float32")
        except Exception:
            pass
    data = saturate(data, drive_db=1.8, mix=0.35)
    if room > 0:
        data = reverb(data, sr, wet=room, room=0.35, damping=0.6, predelay_ms=8)
    return data.astype("float32")


def vocal_chain(x, sr=SR, presence=0.6, warmth=0.4, comp=3.4, deess=True):
    try:
        from pedalboard import (Compressor, Deesser, Gain, HighpassFilter,
                                HighShelfFilter, Pedalboard, PeakFilter)
    except Exception:
        from pedalboard import (Compressor, Gain, HighpassFilter, HighShelfFilter,
                                Pedalboard, PeakFilter)
        Deesser = None
    data = ensure_stereo(np.asarray(x, dtype="float32"))
    chain = [
        HighpassFilter(cutoff_frequency_hz=95),
        PeakFilter(cutoff_frequency_hz=340, gain_db=-2.5 * warmth, q=1.0),
        # 虚拟歌手声库在 2–6 kHz 偏暗（实测人声 2k–5k 比 300–800 低 10 dB），
        # 不补的话人声会闷在吉他和弦里，副歌顶不上去。
        PeakFilter(cutoff_frequency_hz=1800, gain_db=1.5 * presence, q=1.1),
        PeakFilter(cutoff_frequency_hz=3000, gain_db=4.5 * presence, q=0.8),
        HighShelfFilter(cutoff_frequency_hz=6500, gain_db=3.0 * presence),
        Compressor(threshold_db=-20.0, ratio=comp, attack_ms=6.0, release_ms=110.0),
    ]
    if deess and Deesser is not None:
        chain.insert(0, Deesser())
    board = Pedalboard(chain)
    out = board(data.T, sr).T.astype("float32")
    return saturate(out, drive_db=0.8, mix=0.25)


def master_bus(x, sr=SR, glue=0.35):
    """混音总线：极轻的胶水压缩 + 轻微倾斜 EQ，不做响度。"""
    try:
        from pedalboard import (Compressor, HighShelfFilter, LowShelfFilter,
                                Pedalboard, PeakFilter)
    except Exception:
        return ensure_stereo(x)
    data = ensure_stereo(np.asarray(x, dtype="float32"))
    chain = [
        # 摇滚混音的能量重心应该在 60–120 Hz（底鼓+贝斯）；实测 300–800 Hz
        # （吉他箱体的「盒子味」）比低频还响，所以在总线上把低频抬回来一点。
        PeakFilter(cutoff_frequency_hz=250, gain_db=-1.0, q=0.8),
        LowShelfFilter(cutoff_frequency_hz=110, gain_db=2.4),
        PeakFilter(cutoff_frequency_hz=75, gain_db=1.2, q=0.9),
        HighShelfFilter(cutoff_frequency_hz=8000, gain_db=0.8),
        Compressor(threshold_db=-12.0, ratio=1.0 + 2.0 * glue,
                   attack_ms=18.0, release_ms=180.0),
        Compressor(threshold_db=-8.0, ratio=1.15, attack_ms=40.0, release_ms=300.0),
    ]
    board = Pedalboard(chain)
    return board(data.T, sr).T.astype("float32")


# ------------------------------------------------------------------ reference

def reference_profile(path, sr=SR):
    """分析参考曲：响度、频段、crest、重心。用于 mix 的匹配。"""
    data, _ = load(path, sr)
    data = ensure_stereo(data)
    return {
        "file": str(path),
        "lufs": lufs(data, sr),
        "bands": band_energies(data, sr),
        "centroidHz": spectral_centroid(data, sr),
        "crest": crest_factor(data),
        "truePeak": true_peak(data, sr),
        "stereoCorr": stereo_correlation(data),
        "seconds": round(data.shape[0] / sr, 2),
    }


def match_reference(data, sr, profile, max_boost=6.0):
    """按参考曲的频段能量差做 6 段静态倾斜，并报告差异。

    只做「形状」匹配（相对差），不复制参考的绝对电平，
    因为绝对电平属于母带目标，不属于混音。
    """
    if not profile or not profile.get("bands"):
        return data, {}
    cur = band_energies(data, sr)
    if not cur:
        return data, {}
    import numpy as _np
    try:
        from pedalboard import (Gain, Pedalboard, PeakFilter)
    except Exception:
        return data, {}
    centers = [75, 200, 520, 1300, 3400, 8000]
    # 参考与当前各自去均值，只比「形状」
    ref = _np.array(profile["bands"], dtype="float64")
    ref = ref - ref.mean()
    ours = _np.array(cur, dtype="float64")
    ours = ours - ours.mean()
    delta = _np.clip(ref - ours, -max_boost, max_boost)
    chain = [PeakFilter(cutoff_frequency_hz=c, gain_db=float(g), q=0.8)
             for c, g in zip(centers, delta)]
    board = Pedalboard(chain)
    out = board(ensure_stereo(data).T, sr).T.astype("float32")
    return out, {"bandsOur": cur, "bandsRef": profile["bands"],
                 "appliedDb": [round(float(x), 2) for x in delta],
                 "targetLufs": profile.get("lufs")}
