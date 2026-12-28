# 成片质检（QC）

`engine/music_engine/qc.py` 给混音 / 母带成品做**有依据的客观体检**：重新读取落盘音频实测，
按工程阈值逐项判定，产出 `report/qc.json`，并通过 `tools/music_gate.py` 的 **S6** 阶段接入离线验收闸门。

> 测量不等于听感。QC 只能发现可量化的工程问题（响度没到目标、削波、直流、相位、频段失衡……），
> 不能替代人耳审听，也不给「好不好听」打分。

---

## 1. 职责与边界

| 做 | 不做 |
| --- | --- |
| 只读工程与音频；除 `write=True` 时写 `report/qc.json` 外不改任何工程文件 | 不修改音频、不自动重母带/重混 |
| 总是重新测量落盘音频（不信任 render/mix/master 报告里的自报数字） | 不做音源分离、修音、AI 母带 |
| 给出 `metrics`（实测数字）、`checks`（逐项判定）、`verdict` / `score` / `summary` | 不评「音乐性」「编曲好坏」 |
| 测不到就写 `None` 并提示「无法测量」，不编造数字 | 不虚构指标；静音/过短时响度类可为 `null` |
| 供 `music_qc` 接口与 `music_gate.py --stage S6` 共用同一份报告 | 不引入外网依赖（只用 numpy / scipy / soundfile / pyloudnorm） |

依赖：`numpy`、`scipy.signal.welch`（频段）、`soundfile`（读音频）、`pyloudnorm`（响度 / 响度范围，失败自动降级）。

---

## 2. 接口

```python
from music_engine.qc import qc, read_report

res = qc(project_path, file=None, target_lufs=None, true_peak=None, write=True)
rep = read_report(project_path)   # report/qc.json 不存在/不可解析 → None
```

* `project_path`：工程目录或 `project.json` 路径（用 `project.load_project` 读取，工程不存在抛 `ValueError`）。
* `file`：可选，指定被检音频；相对路径按工程目录解析，绝对路径照用；不存在抛 `ValueError("找不到音频文件: …")`。
* `target_lufs` / `true_peak`：可选，覆盖目标值（实参优先）。
* `write`：`True` 时写 `<工程>/report/qc.json`（UTF-8、`indent=2`、`ensure_ascii=False`、严格 JSON 无 NaN/Infinity）。
* 损坏/非音频文件：`ValueError("无法读取音频: …（原因）")`。

### 返回值

```jsonc
{
  "ok": true,
  "project": "<工程目录绝对路径>",
  "qc": {
    "file": "<被检音频绝对路径>",
    "role": "master" | "mix" | "other",
    "roleLabel": "母带" | "混音" | "其它音频",
    "metrics": { /* 见第 4 节 */ },
    "checks": [ { "id", "label", "value", "target", "level": "pass"|"warn"|"fail", "hint" } ],
    "issues": [ /* level != pass 的 checks */ ],
    "verdict": "pass" | "warn" | "fail",
    "score": 0,            // 100 - 15*FAIL - 5*WARN，下限 0
    "summary": "fail · 85 分 · LUFS -12.3（目标 -10.0）· 真峰值 -1.05 dBTP · 1 项待查：综合响度"
  },
  "report": "<工程目录>/report/qc.json",
  "summary": "<同 qc.summary>",
  "next": ["music_master", "music_gate"]   // 按 verdict / role 给出建议
}
```

`verdict = fail`（有任一 fail）> `warn`（否则有 warn）> `pass`。
`next` 规则：母带 fail → `["music_master", "music_gate"]`；混音 fail → `["music_mix", "music_master", "music_gate"]`；
其它 fail → `["music_gate"]`；母带非 fail → `["music_gate"]`；混音/其它非 fail → `["music_master", "music_gate"]`。

---

## 3. 成片定位与目标值来源

### 3.1 自动定位（`file` 省略时）

1. **母带**：`report/master-v1.json` 的 `master` 字段（相对路径按工程目录解析）→ 否则 `<工程>/audio/master/master-v1.wav`；
2. 否则 **混音**：`report/mix-v1.json` 的 `mix` 字段 → 否则 `<工程>/audio/mix/mix-v1.wav`；
3. 都没有 → `ValueError("找不到成片音频，请先运行 music_master 或 music_mix")`。

### 3.2 角色（`role`）

* `master`：路径等于母带报告指向的文件或 `audio/master/master-v1.wav`；
* `mix`：路径等于混音报告指向的文件或 `audio/mix/mix-v1.wav`；
* `other`：其余显式传入的文件（外部音频、坏样本等）。

### 3.3 目标值

| 项 | `target_lufs` 实参 | 母带 | 混音 | 其它 |
| --- | --- | --- | --- | --- |
| 响度目标 | 实参 | `report/master-v1.json.targetLufs` → 工程 `mix.targets.lufs` → `-9.0` | 工程 `mix.targets.lufs` → `-9.0` | 无目标（`metrics.targetLufs = 实测 lufsIntegrated`，只报信息不判 fail） |
| 真峰值上限 | 实参 | `report/master-v1.json.truePeakCeiling` → `-1.0` | 工程 `mix.targets.truePeak` → `-1.0` | 工程 `mix.targets.truePeak` → `-1.0` |

`metrics.targetTruePeak` 始终记录实际使用的上限；`metrics.targetLufs` 在 other 角色下记录实测值。

---

## 4. 指标口径（`metrics`）

音频用 `soundfile.read(..., dtype="float32", always_2d=True)` 读入，采样率取文件实际 `sr`。
非有限样本（NaN/Inf）先计数 `nonFiniteSamples`，替换为 0 后再算其它指标，保证报告仍是严格 JSON。

| 字段 | 口径 |
| --- | --- |
| `durationSec` | 样本数 / sr |
| `sampleRate` / `channels` | 文件实际采样率、声道数 |
| `peakDb` | 采样峰值 `20·log10(max|x|)` dBFS，底噪下限 -120 |
| `truePeakDb` | `dsp.true_peak`（4× 过采样逐声道）dBTP；静音/下限钳到 -120 |
| `lufsIntegrated` | `dsp.lufs`（ITU-R BS.1770 / EBU R128 综合响度）；静音或过短无法测 → `null` |
| `loudnessRangeLU` | EBU R128 响度范围（3 s 短时窗 10–95 分位差）；优先 `pyloudnorm.Meter.loudness_range`（`loudnessRangeMethod="pyloudnorm"`），失败回退 3 s RMS 窗（`"rms-window"`，1 s 步进、-70 dB 门限），静音为 `null` |
| `rmsDb` | 全样本 RMS 的 dBFS |
| `crestDb` | `peakDb - rmsDb`（波峰因数 dB，下限 0） |
| `clipCount` / `clipRatio` | `|sample| >= 0.999` 的样本数 / 总样本数 |
| `nonFiniteSamples` | NaN / ±Inf 样本数 |
| `dcOffset` / `dcOffsetPct` | 全声道样本均值绝对值（线性 0..1）/ 同值 ×100（百分比）。判定用线性值；`dcOffsetPct = 8.0` 表示平均直流偏置 0.08 |
| `silenceRatio` | `dsp.silence_stats(clean, sr, floor_db=-60)`：50 ms 分块、块峰值 < -60 dBFS 记为静音，静音块占比 |
| `longestSilenceSec` | 同上口径的最长连续静音秒数 |
| `stereoCorrelation` | 双声道 L/R 相关系数（`dsp.stereo_correlation`），单声道为 `null` |
| `sideToMidDb` | `10·log10(mean(side²)/mean(mid²))`，`mid=(L+R)/2`、`side=(L-R)/2`（约 -6 dB 相当于 Side 为 Mid 一半）；单声道 `null`，纯静音 `null`（或仅 Side 有能量时 120） |
| `lrBalanceDb` | 左声道 RMS dB − 右声道 RMS dB（正值=左侧更响）；单声道 0 |
| `spectralCentroidHz` | `dsp.spectral_centroid` 频谱质心（Hz）；静音/过短 `null` |
| `bandsDb` | 六频段绝对能量 dB：`sub`(<60 Hz)、`bass`(60–250)、`lowmid`(250–500)、`mid`(500–2000)、`high`(2000–6000)、`air`(>6000)。用 scipy Welch PSD（`npseg=min(8192, n)`）对单声道混合信号积分 |
| `bandShareDb` | 各频段能量 / 六段总能量 的 dB 比值（≤ 0，用于平衡判定与文档展示） |
| `targetLufs` / `targetTruePeak` | 实际采用的目标值（见 3.3） |

频段边界为左闭右开，`air` 到 Nyquist；全部频段覆盖 0–Nyquist。

---

## 5. 检查项与阈值（`checks`，共 16 条）

阈值集中在 `qc.py` 的 `THRESHOLDS` 常量；**改常量必须同步本表与 `tools/music_gate.py` 的行说明**。

| # | id | 判定 | pass | warn | fail | 备注 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `finite` | 非有限样本数 | `== 0` | — | `> 0` | NaN/Inf 直接 fail |
| 2 | `duration` | 时长 | `> 0 s` 且有限 | — | 0 / 非有限 | |
| 3 | `loudness` | `|LUFS − targetLufs|` | `≤ 0.8 LU` | `≤ 1.5 LU` | `> 1.5 LU` | 仅 master / mix（或显式 `target_lufs`）；other 只报信息记 pass；有目标但测不出（静音）记 fail |
| 4 | `truePeak` | 真峰值 dBTP | master：`≤ 上限 + 0.05` | master：`≤ 上限 + 0.5` | master：`> 上限 + 0.5` | mix/other 只判 pass/warn：未显式给 `true_peak` 时 pass 线 **-0.1 dBTP**；显式给 `true_peak` 时 pass 线 `上限 + 0.05`；超线仅 warn |
| 5 | `clipping` | `clipCount` | `0` | `1–10` | `> 10` | |
| 6 | `dcOffset` | `|dc|`（线性） | `≤ 0.005` | `≤ 0.02` | `> 0.02` | 对应 `dcOffsetPct` 0.5% / 2% |
| 7 | `silence` | `silenceRatio` | `≤ 5%` | `≤ 15%` | `> 15%` | -60 dBFS / 50 ms 块 |
| 8 | `stereo` | 双声道 `stereoCorrelation` | `0.05 ≤ corr ≤ 0.98` | `< 0.05` 或 `> 0.98` | `< -0.2` | 单声道记 pass「单声道」；过短无法测 warn |
| 9 | `crest` | `crestDb` | master `6.5–18`；mix/other `5–22` | master `< 6.5` 或 `> 18`；mix/other `< 5` 或 `> 22` | master `< 5` 或 `> 22`；mix/other `< 4` 或 `> 26` | 低于下限=压扁，高于上限=动态过大/异常尖峰 |
| 10 | `loudnessRange` | `loudnessRangeLU` | `1.0–18 LU` | `< 1.0` 或 `> 18` 或无法测 | — | 动态过平 / 过宽只告警 |
| 11 | `lrBalance` | `|lrBalanceDb|` | `≤ 1.5 dB` | `≤ 3.0 dB` | `> 3.0 dB` | |
| 12 | `spectralCentroid` | 质心 Hz | `200–5500 Hz` | 范围外或无法测 | — | 只告警 |
| 13 | `bandLow` | `sub+bass` 占总能量（能量相加） | `≥ -35 dB` | `< -35 dB` | — | 「低频偏薄」（约 < 0.03% 总能量） |
| 14 | `bandHigh` | `air(>6k)` 占比 | `≥ -20 dB` | `< -20 dB` | — | 「高频暗淡」（约 < 1% 总能量） |
| 15 | `bandMid` | `lowmid+mid` 占比 | `≤ -1.5 dB` | `> -1.5 dB` | — | 「中频淤积（mud）」（约 > 70.8% 总能量） |
| 16 | `peakDb` | 采样峰值 | `≤ -0.1 dBFS` | `> -0.1 且 ≤ 0` | `> 0` | 顶满 warn，过 0 dBFS fail |

**评分**：`score = max(0, 100 − 15×fail 数 − 5×warn 数)`；`verdict = fail`（有 fail）否则 `warn`（有 warn）否则 `pass`。
**summary**：`"{verdict} · {score} 分 · LUFS {lufs 或 —}（目标 {target 或 无目标}）· 真峰值 {tp} dBTP"`，若有 issues 追加 `" · N 项待查：{前 3 个 label}"`。

---

## 6. 报告 `report/qc.json`

`write=True` 时写入，字段固定：

```jsonc
{
  "generatedAt": "2026-12-28T21:02:17+0800", // ISO 时间（本地时区偏移）
  "version": "1.0",                           // QC_VERSION
  "file": "<被检音频绝对路径>",
  "role": "master", "roleLabel": "母带",
  "metrics": { /* 第 4 节 */ },
  "checks": [ /* 第 5 节 16 条 */ ],
  "issues": [ /* checks 中 level != pass */ ],
  "verdict": "pass|warn|fail",
  "score": 100,
  "summary": "…"
}
```

* 编码 UTF-8、`indent=2`、`ensure_ascii=False`；经过 `jdump` 清洗，不允许 NaN/Infinity 出现在 JSON 中（测不到写 `null`）。
* `read_report(project_path)` 读 `report/qc.json`，不存在或无法解析返回 `None`。
* 报告不含随机/时间敏感判定：同一音频重复 `qc()` 的 metrics/checks/verdict/score 一致（仅 `generatedAt` 变化）。

---

## 7. 与 `music_gate.py`（S6 闸门）的关系

`tools/music_gate.py` 的 `check()` 在 **S6**（母带/混音相关行）末尾调用 `qc_rows(proj)`，只读 `<proj>/report/qc.json`，不重新分析音频、不触发体检。

| 情况 | S6 输出 | 退出码 |
| --- | --- | --- |
| `report/qc.json` 缺失 | 一行 `S6 成片质检 缺 report/qc.json 必须存在 —`，hint `运行 music_qc 或 music_master 自动体检`；不输出其余质检行，不崩 | 不受影响 |
| `report/qc.json` 损坏/非对象 | 一行 `S6 成片质检 report/qc.json 格式不对 必须存在 —`，同一 hint | 不受影响 |
| 报告存在 | 1 行存在性 + 「质检结论」+ 6 行分项（共 8 行） | 见下 |

报告存在时输出行：

| 行（item） | 取值来源 | verdict 映射 |
| --- | --- | --- |
| `成片质检` | `report/qc.json（{roleLabel}）` | 固定 PASS（OK） |
| `质检结论` | `{verdict} · {score} 分`，hint = `summary`（截断 200 字） | `pass→PASS`、`warn→WARN`、`fail→FAIL`、其他→`—` |
| `质检响度` | `checks[loudness]` 的 value / target / hint | pass→PASS / warn→WARN / fail→FAIL |
| `质检真峰值` | `checks[truePeak]` | 同上 |
| `质检削波/峰值` | `clipping` + `peakDb` 合并 | 取两项中最差（FAIL > WARN > PASS） |
| `质检立体声/动态` | `stereo` + `crest` + `loudnessRange` 合并 | 取最差 |
| `质检底噪/频段/平衡` | `dcOffset`、`silence`、`lrBalance`、`spectralCentroid`、`bandLow`、`bandHigh`、`bandMid` 合并 | 取最差 |
| `质检数值/时长` | `finite` + `duration` 合并 | 取最差 |

* 报告里缺某个 check 时该行输出 `—`（NA），hint「qc.json 里没有这项检查，重跑 music_qc」。
* **退出码**：`main()` 原有逻辑是「有任何 FAIL 行 → 1」。因此 `qc.verdict == "fail"` → 「质检结论」FAIL → 闸门退出码 1；`warn` / `pass` → 不影响退出码。`next` 取第一个 FAIL 行的 hint，当质检是首个 FAIL 时会指向重母带/复检建议。
* `--json` 输出结构、`--stage S6`、`--all`、`--root` 等原 CLI 行为不变；既有测试 `tools/test_standards.py` 仍全过（27 项）。
* 接入方式：`music_master` 完成后可自动调用 `qc(proj)` 写报告（由主线程接线）；`music_qc` 工具只是 `qc()` 的薄封装。

**闭环顺序**：`music_master`（或 `music_mix`）→ `qc()` 写 `report/qc.json` → `music_gate --stage S6`（或全量 `music_gate`）从报告中读取结论并影响退出码。

---

## 8. 局限与已知现状

1. **测量 ≠ 听感**：阈值只能挡住客观硬伤；混音平衡、律动、音色、编曲创意仍需人耳审听，不能因 `verdict=pass` 就当作艺术验收。
2. **响度范围**：`pyloudnorm.Meter.loudness_range` 对短于 ~3 s 的音频会抛错并回退 RMS 窗；`loudnessRangeMethod` 会写明来源（`pyloudnorm` / `rms-window` / `none`）。静音时 LRA 为 `null` 并记 warn。
3. **频段/质心/立体声**由 numpy/scipy 估计（Welch PSD、全曲相关度）；不是感知响度或心理声学模型，频段阈值基于经验（-35 dB / -20 dB / -1.5 dB）。
4. **`crest` 与 `truePeak`**：crest 用采样峰值，不反映采样间峰值；真峰值用 4× 过采样近似，非认证级 True Peak 表。
5. **混音目标**：`music_mix` 后的综合响度通常比 `project.mix.targets.lufs` 低约 3 dB（母带余量）。按本规范 mix 角色以 `project.mix.targets.lufs` 为目标判定，未母带的混音可能因此 loudness fail，属既定口径（hint 已说明）；最终以母带结论为准。
6. **真实母带当前未达 target（重要，待主线程处理）**：`master.py` 的响度增益上限为 6 dB 且有真峰值上限约束（未达目标时其报告会写 `lufsTargetMissed`）。实测 12 小节 citypop 110 BPM 工程：目标 `-10.0 LUFS`，`lufsOut ≈ -12.3 ~ -12.6 LUFS`（`lufsTargetMissed ≈ 2.3–2.6`，真峰值 -1.05 dBTP，波峰因数 ≈ 11.8–12 dB，超出 -10 LUFS / -1 dBTP 的 ~9 dB PLR 预算）。QC 按规范如实判 `loudness = fail` → `verdict = fail`、`score = 85`，闸门 S6 退出码 1。这是对母带实际结果的忠实反映，不是 QC 误报。主线程若修复母带限幅/目标策略，重新 `music_master` + `music_qc` 后该 fail 即应消失。
7. **other 角色**没有响度目标（`loudness` 只报实测、恒 pass），因此外部坏样本不会因响度被判 fail；其响度相关告警由 crest/LRA 等项承担。
8. **未做**：真峰值认证、频谱图/时频可视化、多文件对比、自动修复、对 mp3 直接测量（默认测 wav；mp3 可显式传 `file`，由 soundfile 决定能否解码）。

---

## 9. 测试与验证

测试脚本：`test_qc.py`（开发目录中，含真实管线与闸门集成测试；运行产物写到临时目录 `qc-root` 与 `qc-samples`）。

```bash
PYTHONUTF8=1 PYTHONIOENCODING=utf-8 \
  python test_qc.py
```

覆盖内容（断言数随场景变化，最近一次运行 144 项 PASS，约 34 s）：

* **A 真实管线**：`create_project("qc-e2e", citypop, 110, bars=12)` → `compose` → `render` → `mix` → `master`，确认产物（6 条分轨、`mix-v1.wav`、`master-v1.wav/.mp3`、报告）均落盘。
* **B 契约**：返回结构/字段、16 条 checks、issues 与 score/verdict 一致性、summary 格式、`report/qc.json` 落盘且严格 JSON、`write=False` 不写盘、`read_report`、`project.json` 入参、相对 `file`、`target_lufs`/`true_peak` 覆盖；独立用 soundfile+pyloudnorm 复核 LUFS/峰值/时长（±0.05 LU / ±0.02 dB / ±0.005 s）；与 `master-v1.json` 的 `lufsOut` / `truePeakOut` / `lufsTargetMissed` 互证。
* **C 角色**：显式 `audio/mix/mix-v1.wav` → mix（目标取工程 `mix.targets`）；临时移走母带 wav+报告后自动定位到混音。
* **D 坏样本**（用 numpy/soundfile 构造 FLOAT wav 传入 `file=`）：
  * 削波 `clip.wav` → `clipping fail`（256640 个 / 66.8% ≥ 0.999）、`peakDb warn 0.00 dBFS`、verdict fail；
  * 静音 `silence.wav` → `silence fail 100%`，响度类为 `null`（不编造），报告仍为严格 JSON；
  * 直流偏置 `dc.wav`（+0.08）→ 仅 `dcOffset fail`（8.000%），verdict fail / 85 分；
  * 仅越警线 `warn.wav`（+0.01）→ 仅 `dcOffset warn`（1.000%），verdict warn / 95 分。
* **E 异常**：无成片工程 → `ValueError("找不到成片音频，请先运行 music_master 或 music_mix")`；`file` 相对/绝对不存在 → `ValueError("找不到音频文件: …")`；损坏音频 → `ValueError("无法读取音频: …")`。
* **F 闸门 S6**：pass（用实测响度作目标的控制组）/ warn / fail 三种报告的 8 行映射与退出码（0 / 0 / 1）；缺报告与损坏报告 → NA 行 + 精确 hint 且不崩；`--stage S6` 文本/`--json`、全量 `--json`、`--all --root <测试根> --json` 兼容。
* **回归**：`tools/test_standards.py` 仍 `ALL PASS (27 项)`。
