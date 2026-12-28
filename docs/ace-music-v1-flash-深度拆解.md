# ACE Music v1 Flash：深度技术 × 产品拆解

> **证据口径**：**已验证**＝本次直接读到的仓库源码/配置/文档；**官方**＝项目 README / RESULTS.md 自测（作者称每个数字均可复现，本报告未独立复跑）；**论文**＝arXiv:2612.40640v1 原文声称；**推断**＝作者判断；**未核实**＝未找到出处。论文：*ACE Music v1 Flash: Loop Is All You Need for SOTA Music Generation*（ACE Music Team，2026-12-24，cs.SD，CC BY 4.0）。

## 1. 一句话定位与核心创新

**ACE Music v1 Flash 是把 1.95B 循环 Transformer（Looped Transformer）作为"写歌语言模型"、配合 1.45B 流匹配 DiT 渲染器与 0.18B 卷积声码器，在本地消费级设备上边写 token 边流式出声的文本到整首歌模型**；它是 ACE Music v1 专为本地推理训练的版本（官方）。

三项核心创新（论文 §1）：
1. **Depth without size（不增大模型而加深计算）**：Qwen3.5-2B 的 24 层只保留 24 层权重、8/8/8 切为 prelude / recurrent / coda，中间 8 层循环 R 次；默认 R=2 时 1.95B 参数执行 32 层等效计算，1/2/3 pass 对应 24/32/40 层，且**同一份 checkpoint** 通过按深度分布训练支持三档（论文 §3.2）。
2. **Streaming without retraining（不为流式重训渲染器）**：只在整曲上训练的 flow-matching DiT，在推理期按 768 帧窗口（30.72 s）渲染重叠窗口，用"沿 ODE 流替换共享帧 + latent/波形接缝混合"衔接（论文 §3.4）。
3. **Quality without the wait**：DSpark 投机采样缩短首窗等待；WildSongBench（WSB）上歌曲质量与指令遵循超过 YuE2（论文 §4.2）；第三方盲听榜 Artificial Analysis vocal 榜上同路线的托管版 ACE Music v1 第 1（Elo 1158 / 2,802 票，2026-12-03；论文 §4.3）。

关键数字：模型总计约 4.90B 参数（LM 1.95B + 渲染器 1.45B + 两个文本编码器各 0.75B；另 DSpark 0.41B、解码器 0.18B；论文 Table 1，计入口径按 YuE2）；LLM 权重以 4-bit 可在 8 GB 笔记本 GPU 运行；官方宣称 RTX 5090 首音 4.4 s、M5 Max 首音 10.7 s，3 分 40 秒歌 55 s 完成（官方 README；对应 RESULTS 表实测为 M5 Max 4-bit 有 score：首音 10.7±1.4 s、整曲 55.4±16.4 s、RTF 0.252）。

## 2. 系统架构：计划 → 乐谱 → 音乐 token → 音频 latent → 波形

数据流（论文 Fig.2、§3；官方 HOW_IT_WORKS.md）：

| 级 | 组件 | 结构/参数量（论文 Table 1） | 输入 → 输出 |
|---|---|---|---|
| 1 | 循环语言模型 LM | 24 层（8 prelude + 8 recurrent 循环块 + 8 coda），宽 2048，3:1 线性/全注意力，1.95B（循环块 458M） | description + lyrics → Plan →（可选）ABC 曲谱 → 25 Hz 音乐 token |
| 2 | DSpark 草稿模型（可选） | 5 层，7-token 块，0.41B | 读 LM 内部状态，一次提议 ≤7 token，由 LM 并行验证 |
| 3 | DiT 渲染器 | 24 层宽 2048，3 个 Gated DeltaNet + 1 个双向全注意力/组，1.45B；两个 24 层因果文本编码器（宽 1024，各 0.75B） | 音乐 token + description + lyrics → 128 通道 εar-VAE2 声学 latent，25 帧/s，每 token 对齐 1 帧（patch size 1） |
| 4 | 波形解码器 | 卷积谱解码器 + inverse STFT，0.18B | latent → 48 kHz 立体声 |

- **token 率与词表**：25 token/s（每 40 ms 一码），音乐词表 32,768；音乐 token 与文本 token 不同体系，模型总词表 280,845（= Qwen3.5-2B 文本词表 + 32,768，embedding 输入输出共享；论文 App.B；本地 `acemusic/lm/contract.py` 中 `MUSIC_TOKEN_RATE_HZ=25`、`MUSIC_TOKEN_VOCAB=32_768`、`MAX_DURATION_SECONDS=600`，**已验证**）。Tokenizer 自训，遵循 YuE2 方法，编码乐谱未定的演唱细节（人声、编曲；论文 §3.1）。
- **三阶段输出与"每阶段只能产自己那类 token"**：单因果模型实现分解 `P(p,s,m|x)=P(p|x)P(s|x,p)∏P(m_n|x,p,s,m_<n)`（论文式 1）；解码时按当前阶段限制输出词表——plan 阶段只出文本 plan，score 阶段只出 ABC，music 阶段只出 32,768 音乐码，从而"无法从文本漂移到音乐 token 或反向"（官方 HOW_IT_WORKS.md；本地源码 `Head.restrict(allow=None, block=None)` 印证受限头，**已验证**）。各阶段采样独立：Plan（temp 1.0 / top-k 30 / top-p 0.90）、Score（0.7 / 30 / 0.90，重复惩罚 1.005，窗口 100）、Music（1.0 / 100 / 0.95，重复惩罚 1.2，窗口 50）（论文 App.C）。
- **DiT 采样**：flow matching，`x_t=(1−t)x0+tε`，回归速度 `ε−x0`；3 阶 Adams–Bashforth、15 个均匀区间（首区间中点步 2 次评估，其余 2/3 阶）→ **每窗 16 次模型评估**；无 CFG（guidance=1）；求解器状态 FP32（论文 §3.3）。文本条件经两个编码器输出前置为 `[description; lyrics; t; frames]`，仅通过 attention 注入，无 adaptive norm；每帧输入含噪 latent、上下文 latent、生成 mask `k`、每 5 帧的位置标记 `τ` 与音乐 token embedding（32,768×512）（论文 §3.3）。
- **训练数据**：起点为 ACE-Step 1.5 的录音池；先剔除 caption 与音频不符、歌词与唱词不符、音质/音乐性差者（SongBench、歌词准确率 reward model 等自动评分），再用评测反馈调采样权重（降热门风格、增冷门风格与语言）；**数据规模论文未披露（未核实）**。渲染器训练任务配比：音乐 token 渲染 81% / 纯文本 9% / repainting 10%，整曲训练、百万步（937,973 步 patch 2 后 62,027 步 patch 1）（论文 §3.3）。

## 3. Looped Transformer（论文核心）

**布局与计算**（论文 §3.2，已验证于官方 HOW_IT_WORKS.md 与本地 `flash_loop.py`/`loop_config.py`）：
- `e=P(h)`；`z_j=R(D(z_{j−1},e)), j=1..R`；`h_out=C(z_R)`。三部分各 8 层，**只有中间 recurrent block 跑 R 次**，权重共享；每 4 层中 3 层为 gated linear attention（定长状态）、1 层为 full attention（渲染器中的具体实现为 Gated DeltaNet）。
- **1/2/3 passes = 24/32/40 层等效计算**，参数仍 1.953B（循环块 458M）——"想得更深而模型不变大"。第 1 个 pass 仅重复权重，收益小；真正起作用的是**输入写回**：每个 pass 前做输入注入 `D(z_{j−1},e)`，把 prelude 输出 `e` 混回上一 pass 状态。固定深度版用对角衰减：`D=α⊙z_{j−1}+δ⊙W_in e`，`δ=softplus(b_δ)`，`α=exp(−δ⊙exp(a))`，`W_in=2048×2048`（初值 I），`δ` 初值 1（论文式 3）；深度自适应版改用**正交注入**：先减去 `r=α⊙z_{j−1}` 在 `w=δ⊙W_in e` 方向上的投影再加回 `w`（FP32 逐位置，δ 初值 ½log5≈0.80），使新注入信息不被旧状态淹没（论文式 4）。
- **每 pass 独立状态**：各 loop 共享权重，但各有自己的 attention cache 与 gated recurrent state（论文 §3.2）；prelude/coda 只跑一次。推理时初始状态 `z0` 按绝对位置索引的固定表给出，保证缓存前缀与重算前缀从同一状态出发（论文 §3.2；本地 `flash_loop.py` 的 `PositionTap`/`Boundary` 实现，**已验证**）。运行期用环境变量 `ACEMUSIC_LOOP_DEPTH` 选 1/2/3，默认 2（本地 `loop_config.py`，**已验证**）。
- **3:1 注意力排布的目的**：3 层 gated linear attention（固定大小状态，不回头扫描全部历史）+ 每 4 层 1 层 full attention，使"几千 token 的歌曲续写成本低"（官方 HOW_IT_WORKS.md）；渲染器同构但全注意力为双向、三组 GDNet 按前/后/前扫描，让 600 s=15,000 帧的整曲在序列长度上线性代价获得双向信息（论文 §3.3）。
- **训练：固定深度 vs 深度自适应**：两者都从公开 Qwen3.5-2B base 初始化，加 32,768 音乐 token（总词表 280,845，tied embeddings；论文 App.B）。固定深度版每个样本 R=2、反传穿过两个 loop。深度自适应版每个 microbatch 按学到的类别分布 `q` 抽一个 `R∈{1,2,3}`（所有数据并行 worker 同深度），只在最后 loop 算 next-token loss、梯度穿过所有执行 loop；每次参数更新用 REINFORCE（reward `exp(−ℓ)`，ℓ 为 microbatch 交叉熵）+ 均值约束 `(E_q[R]−2)^2` + 熵奖励更新深度 logits（独立 Adam，lr 1e-3）；`q` 初始化 Poisson–lognormal（σ=0.5，截断到 3，校准均值 2、μ=0.0978），前 32 次更新固定；最终 checkpoint 的 `q=(0.1436,0.7051,0.1513)`、均值 2.008，约 15% 质量留在 1 loop 与 3 loop 上（论文 §3.2、App.B）。训练细节：Megatron-Core、packed 序列 ≤49,152 token、每首歌重置位置并隔离状态；LR 3e-4→3e-6、Adam β(0.9,0.95)、BF16；四阶段数据（生成歌 → 加源二遍 → 精选歌与录音 → 退火集），自适应版 global batch 256 packs（固定版 64 packs），同数据同顺序；自适应版训练 CE 仅高 0.002 nats（论文 App.B）。推理期调用方按请求选 R，`q` 只影响训练配比（论文 §3.2）。

**WSB 九项指标：1/2/3 pass（depth-adaptive）对比 Fixed-2**（官方 RESULTS.md，192 prompts，带 score，两候选）：

| 权重与 pass | SongBench mus | SongBench mean | SongEval mus | SongEval mean | PQ | MuLan | AllMusicCaps | Q3O | PER↓ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Fixed 2 | 5.5861 | 6.4519 | 4.2141 | 4.2773 | 8.1951 | 0.4721 | 0.4296 | 4.7621 | 0.0753 |
| Loop 1 | 5.6287 | 6.4633 | 4.1994 | 4.2560 | 8.2163 | 0.4652 | 0.4282 | 4.7868 | 0.0925 |
| Loop 2 | 5.6584 | 6.4840 | 4.2337 | 4.2859 | 8.2067 | 0.4712 | 0.4309 | 4.7409 | 0.0838 |
| Loop 3 | 5.6768 | 6.5085 | 4.2291 | 4.2881 | 8.2159 | 0.4703 | 0.4338 | 4.7562 | 0.0831 |

- Loop 3 在 SongBench 两列、SongEval mean、AllMusicCaps 最高；Loop 2 在 SongEval musicality 最高；Loop 1 在 PQ、Q3O 最高（官方 RESULTS.md）。对照论文 §4.4 Table 2（同 192 prompts，带 score，低 PER 者入选）：**固定深度**模型 R=1 崩（SongBench mean 5.974、PER 59.65%），R=3 掉 0.294 且 PER 翻倍到 15.60%；**深度自适应**模型 R=1/2/3 的 SongBench mean 为 6.463/6.484/6.509，PER 9.25/8.38/8.31，R=1 已追平固定版 R=2（但 PER 更高），更多 loop 主要降 PER（论文声称；与 RESULTS 表为不同测量批次，数字略有出入，按各自出处引用）。结论："固定 2-loop 学到的是静态两步计算，而学习深度分布让一个 checkpoint 可把深度当作按请求的 serving 选项。"

## 4. Streaming 推理：窗口重叠与首音/总时长权衡

- **窗口调度**（论文 §3.4；官方 HOW_IT_WORKS.md）：首窗 `W=768` latent 帧=**30.72 s**；之后每窗前进 `H=512` 帧、**回看 256 帧（10.24 s 重叠）**、新增 512 帧（20.48 s）。第 k 窗覆盖 `[kH, kH+W)`，只要 LM 写完该窗最后一个 token 就立刻渲染；每窗按"768 帧整曲"独立渲染（完整 description+lyrics、窗内音乐 token、上下文 latent 填训练静音 latent、所有帧标生成），末窗可更短。
- **为何重叠**：渲染器没有学到的续写模式；重叠让新窗"接着已经听到的音频"往下写而不是冷启动（官方 HOW_IT_WORKS.md；论文 §3.4 称利用 flow-matching 推理期 inpainting）。具体：重叠 256 帧中前 `L=240` 帧锁定为上一窗 latent `x̂`，后 `D=16` 帧重生成后再线性混合（`w_j=j/(D−1)`）；每步求解时刻 `t` 把锁定行覆写为 `x_{t,i}=(1−t)x̂_i+tε_i`（所有窗共用同曲 seed 的同一噪声，counter-based 生成器各后端一致），网络始终把锁定帧当"固定过去的自洽加噪版本"；窗只输出到距窗尾 256 帧前，最后 256 帧解码后暂存，下一窗到来后与旧音频在整段重叠 crossfade（`F` 个样本线性淡入淡出），消融了接缝。解码器按 128 帧（5.12 s）分块、重叠 32 帧，每样本只由一块写入；**首窗第一块 112 帧 = 4.48 s，解码完即可播放**。
- **首音延迟公式**（论文 §3.4）：写 plan + 可选 score + 768 个音乐 token + 一次 16-eval 渲染 + 一个解码 chunk 的时间。官方/论文给出的首音量级：RTX 5090 vLLM INT4 无 score **4.4±0.3 s**（有 score 7.0±1.0 s）；M5 Max MLX 4-bit 有 score **10.7±1.4 s**；论文称消费级 4-bit 无 score 时 RTX 3080 Ti 6.9 s、M5 Max 笔记本 6.1 s，生成约 3.6×/4.3× 实时（官方 RESULTS.md、论文 §4.5）。
- **流式的代价：首音 vs 总时长**（官方 RESULTS.md）：M5 Max 48 GB MLX 4-bit 带 score 流式下首音 10.7 s、整曲 **55.4±16.4 s**（歌长 220 s，RTF 0.252，122 tok/s）；**同一机器整曲一次出（whole song at once）：无首音、整曲只需 42.1±11.4 s（RTF 0.192，321 tok/s）——总耗时反而短约 24%，代价是等整首写完才听到声音**。即流式用额外重渲染（每窗 256 重叠帧被重算）换首音提前；在低显存机器上更明显：LM 渲窗时暂停、窗间恢复（论文 §3.4）。流式质量几乎无损：34 prompts/17 风格上窗式 vs 整曲 SongBench 配对差 0.014（95% CI [−0.027, 0.053]；论文 §4.5）。

## 5. DSpark 投机采样

- **机制**（论文 §3.4、Fig.6）：5 层 drafter 一次提议最多 7 个 token；循环目标 LM 按所选深度 R **单次前向并行验证**全部 7 个：保留一致前缀，第一个不一致处替换为 LM 自己采样的 token，若 7 个全一致则再多给 1 个 → 每次目标前向提交 1–8 个 token；论文称"结果与逐 token 采样同分布"（官方 HOW_IT_WORKS.md 同义）。
- **为何要独立 drafter**：固定深度模型 1-loop 输出做 2-loop 的草稿质量太差——192 条 score 条件续写上，1-loop draft 相对 2-loop 分布的期望接受度 `∑_v min{p1(v),p2(v)}`：plan 0.88、score 0.95、**music token 只有 0.61**（论文 §3.4）。所以 0.41B 的 DSpark 独立训练而非共享权重。
- **收益**（官方 HOW_IT_WORKS.md、论文 Table 3 / §4.5）：M5 Max + C++ 后端把音乐阶段从 **81 tok/s 提到 166 tok/s**（约 2.05×）。H100 带 score 单请求下（目标与 drafter 均 BF16，4 条 prompt 均值）：R=2 首音 **12.87→6.06 s**（−53%），音频秒/墙钟秒 6.17→9.96；R=1 首音 10.42→5.52 s（7.18→10.54）；R=3 首音 14.28→6.21 s（5.55→9.23）。有 drafter 后首音几乎不随深度增加，所以深档（质量更高）几乎不付首音代价。本地 `loop_config.py` 中的 `DraftCheckpoint` 会按请求深度重映射 drafter 的 target layer taps（逻辑层 16+8·depth），**已验证**。

## 6. 推理后端与部署形态

- **三套主后端**（官方 HOW_IT_WORKS.md）：Apple silicon → **MLX**；NVIDIA/AMD GPU → **vLLM + PyTorch**（LM 走 vLLM，DiT/解码器走 PyTorch）；其他（Vulkan/CPU）→ **llama.cpp + ggml（C++ 后端）**。本地 INSTALL.md 另列 `--lm-backend transformers` 便携基线（任意 Transformers 设备，较慢）、`nanovllm`（AMD Windows 捕获图 runtime，RX 9060 XT 上 4-bit 2.5 GiB；ROCm 下比同宽度 llama.cpp 快 1.2×），以及 Hygon DCU/MUSA 路径（**已验证**文档）。
- **量化与显存档位**（已验证 INSTALL.md）：4-bit/INT4 是主力（NVIDIA vLLM INT4、MLX 4-bit、C++ INT4、MUSA INT4）；另有 8-bit、16-bit、FP8、BF16。显存实测：Mac M5 Max 4-bit LM+drafter **7.9 GB**，DiT+解码器 **17 GB**（含 MLX buffer cache）；NVIDIA 10 GB 档 `ACEMUSIC_LOW_VRAM=1` + INT8 LM 同时驻留 4.2+4.2 GiB（RTX 3080）；**8 GB GPU 档 `--staged`：4.2 GiB、单 worker 交替（RTX 3080 模拟）**；M5 Max C++ 后端 F16/8-bit/4-bit 分别 6.6/4.9/4.3 GB + DiT/解码器 5.2 GB；约 13 GB 磁盘装下四个模型目录 + 推理环境。NVIDIA 自动按显存选精度与开关，Apple 自动选流式或"先整曲写完再渲染"。
- **进程架构**（官方 HOW_IT_WORKS.md Fig.3；AGENTS.md 表格，**已验证**）：所有入口（CLI、网页、桌面 app、HTTP API、MCP）→ **Rust 服务**（HTTP、队列、曲目状态、曲库、模型进程监管、下载，不持有模型）→ 经 JSON lines 驱动 **1 个 Python executor**（模型选项、推理阶段、音乐 token 时间线、流式窗口、计算检查点）→ 两个常驻 worker：**语言模型** worker 与 **DiT+音频解码器** worker；每个 worker 按硬件选后端。低显存时渲窗期间暂停 LM、窗间恢复；正常显存下 LM 写下一窗 token 与渲染器渲染当前窗并行。executor 协议规定消息与哪方写哪个文件（`docs/ENGINE_PROTOCOL.md`）。
- **桌面端/本地优先意义**（推断）：(1) 一个 `acemusic` 二进制同时是 CLI、本地 HTTP 服务（`127.0.0.1:23765`）、网页与 Tauri 2 桌面壳，模型常驻、`service start/stop` 像 ollama 一样显式管理，首启自动按 GPU 选配置并下载模型；(2) 4-bit + 8 GB 档 + 多后端让同一权重在 Mac/Win/Linux、NVIDIA/AMD/CPU 上都能跑（性能差异大，见 §8）；(3) 无 GPU 时可切到在线 ACE Music API（用户自备 key、按曲计费、先落盘订单再发送防重复下单）；(4) 生成队列一次一首，支持 `--concurrency 2–4` 同设置合批，但并发组合计 token 序列与单独生成不一致、不可复现（SKILL.md）。

## 7. 音乐质量与基准结果

**基准与指标含义**（论文 §4.1、官方 RESULTS.md）：
- **WildSongBench（WSB）**：192 条 prompt（94 中文、98 英文），只给 description+lyrics；每系统每 prompt 生成 2 首、按 YuE2 协议保留 PER 较低者评分；全系统不用 CFG。
- **ACE Song Bench（ASB）**：200 条 prompt＝应用内置示例 `examples.json`（本次实测：200 条、31 个语言桶含 40 条器乐；英文 50、中文 14、日/韩各 10；caption 长度 29–597、中位 349；歌词 243–3768、中位 1593，**已验证**）；160 首人声（30 语言）+40 首器乐；每 prompt 1 首不挑选；PER 只算 64 首中英文。
- **指标**：SongBench（音乐性 musicality 与各轴均值，波形打分、依赖声码器）、SongEval（整曲音乐性/多轴均值）、AudioBox Aesthetics **PQ**（制作质量：清晰度、混音）、MuQ-MuLan 与 **AllMusicCaps**（音频-描述嵌入相似度）、**Q3O**（Qwen3-Omni 裁判给指令遵循打分）、**PER↓**（唱词音素错误率，ASR 测）。配对 95% 区间对 prompt 重采样 10,000 次。

**关键数字**（官方 RESULTS.md；均为官方自测）：

| 系统 | SongBench mean | SongEval mean | PQ | MuLan | AllMusicCaps | Q3O | PER↓ |
|---|---:|---:|---:|---:|---:|---:|---:|
| Flash（Mac MLX 4-bit，无 score） | **6.582** | 4.291 | 8.205 | 0.449 | **0.433** | **4.791** | 0.0949 |
| Flash，with score（Mac） | 6.517 | 4.273 | 8.218 | 0.452 | 0.431 | 4.729 | **0.0812** |
| YuE2，with score（用其默认 VAE 复测） | 6.494 | 4.235 | **8.285** | **0.496** | 0.419 | 4.682 | 0.0830 |
| Suno v6（YuE2 论文表转载，非本次实测） | 6.556 | 4.309 | 8.130 | 0.492 | 0.431 | 4.626 | 0.0758 |
| Suno v5（同上） | 6.872 | 4.358 | 8.170 | 0.543 | 0.435 | 4.591 | 0.0810 |
| Mureka 9（同上） | 6.938 | 4.411 | 8.023 | 0.439 | 0.410 | 4.637 | 0.1169 |

- **有/无 ABC score**：WSB 上 Flash 无 score 的 SongBench mean 6.582 / PER 0.0949；带 score 为 6.517 / **0.0812**（PER 改善约 0.014，质量略降；官方 RESULTS.md）。ASB 上无 score 6.782 / PER 0.0907，带 score 6.700 / PER 0.0993（官方表；方向与 WSB 不一致，照录）。论文总结："先写谱"提高歌词准确率（PER 显著）但自动质量分略有代价；Flash 带 score 与 YuE2 的 PER 差异不显著（论文 §4.2）。服务端 with score 在 4 个循环/深度配置（F2、L1–L3）取每指标最佳：SongBench mean 6.5085（L3）、PER 0.0753（F2）、Q3O 4.7868（L1）、PQ 8.2163（L1）。
- **Best-of-8**（YuE2 论文 App.A.3 规则）：Flash with score SongBench mean **6.744±0.028**、YuE2 **6.744±0.020**（打平）；Flash 胜 SongEval mean 4.353±0.019 vs 4.298±0.015、Q3O 4.778±0.041 vs 4.699±0.047、AllMusicCaps 0.429±0.010 vs 0.409±0.010；YuE2 胜 PQ 8.294±0.011 vs 8.208±0.017、MuLan 0.502±0.008 vs 0.469±0.008（官方 RESULTS.md）。
- **ASB（200 prompts，不挑选）**：Flash 6.782 / 4.181 / 8.112 / 0.402 / 0.428 / PER 0.0907；YuE2 6.632 / 4.115 / 8.191 / 0.398 / 0.400 / 0.0932；ACE-Step 1.5 XL 5.899 / 3.513 / 7.924 / 0.358 / 0.383 / 0.1213；Flash 带 score 6.700 / 4.166 / 8.143 / 0.408 / 0.424 / 0.0993（官方 RESULTS.md）。
- **综合指数**（按 YuE2 App.A.4：quality=2/3 z(SongBench)+1/3 z(SongEval)；alignment=z(MuLan)、z(AllMusicCaps)、z(Q3O) 均值；以 YuE2 论文表 15 系统+Flash+YuE2 映射到 10–90）：Flash quality 80.26 / alignment **86.30** / overall **83.28**；Mureka 9 90.00/77.88/83.94；Suno v6 80.00/85.07/82.54；YuE2 77.28/85.10/81.19；Suno v6 Wild 80.42；ACE-Step 1.5 66.89；HeartMuLa 58.26；LeVo 2 55.80（官方 RESULTS.md）。
- **"全球最强开源"的证据口径与局限**：(1) "最强开源"成立于**作者自选口径**——WSB/ASB 自动指标、Flash 每个指标取 8 个实测配方（MLX 4-bit、H100 vLLM、有/无 score、F2/L1/L2/L3）中最好的一个，**没有任何单一配置同时达到全部最佳值**（论文 §5 自认）；(2) 综合指数最高的是闭源 Mureka 9（83.94 vs 83.28，首音 16 s vs 6.06 s）；(3) AA vocal 榜首是**同路线托管版 ACE Music v1**，不是 Flash 权重本身（论文 §4.3）；(4) 论文自列盲区：SongBench 对声码器极敏感（YuE2 legacy 解码器相对默认使 SongBench 升 0.22，大于 Flash–YuE2 差距）；SongBench 等评分器曾用于筛选 Flash 训练数据（评测器复用）；Mureka 9 自动分最高（6.938）却在盲听排第 6（Elo 1060±16 vs Suno v6 1144±16）；Q3O 为单一未校准裁判；PER 会被转音/和声/伴奏泄漏干扰、可能超 100%；Flash 自身未做盲听研究；质量与延迟来自不同 run；两套 loop 配方各只训一次且同时改了多个因素；缺少 untied 等参数/等层数基线（论文 §5）。

## 8. 速度与成本表（官方 RESULTS.md 实测；每机 10 prompts，标 4 首的跑 4 首，一次一首，流式，模型已加载）

| 机器 · 后端/精度 | Score | 首音 s | 整曲 s | 歌长 s | RTF↓ | tok/s |
|---|---|---:|---:|---:|---:|---:|
| Apple M5 Max 48GB · MLX 4-bit（流式） | 有 | 10.7±1.4 | 55.4±16.4 | 220 | 0.252±0.022 | 122 |
| Apple M5 Max 48GB · MLX 4-bit（整曲一次出） | 有 | — | **42.1±11.4** | 220 | 0.192±0.007 | 321 |
| RTX 5090 32GB · vLLM INT4 | 无 | **4.4±0.3** | 24.1±5.6 | 188 | 0.127±0.010 | 212 |
| RTX 5090 32GB · vLLM INT4 | 有 | 7.0±1.0 | 26.2±5.3 | 173 | 0.150±0.013 | 196 |
| RTX 4090 24GB · vLLM INT4 | 无 / 有 | 5.9±0.5 / 9.2±1.4 | 35.9±8.0 / 38.2±10.5 | 202 / 189 | 0.177 / 0.201 | 151 / 145 |
| RTX 3080 Ti 12GB · vLLM INT4 | 无 / 有 | 6.9±0.7 / 18.6±0.6 | 52.1±8.9 / 67.9±8.0 | 185 / 202 | 0.280 / 0.335 | 98 / 99 |
| RTX 5060 Laptop 8GB（Win）· vLLM INT4 低显存 | 无 / 有 | 12.0±1.5 / **31.5±5.4** | 103.2±21.8 / 121.7±22.7 | 182 / 181 | 0.564 / 0.668 | 49 / 49 |
| RTX 2080 Ti 11GB · C++ CUDA INT4 | 无 / 有 | 9.4±1.0 / 22.7±2.8 | 87.6±11.1 / 107.5±17.6 | 186 / 200 | 0.469 / 0.535 | 77 / 77 |
| A100 40GB · vLLM INT4 | 无 / 有 | 6.9±0.5 / 17.3±2.1 | 39.3±8.0 / 47.9±7.8 | 198 / 191 | 0.198 / 0.251 | 138 / 138 |
| H20 · vLLM INT4 | 有 | 5.9±0.7 | 22.7±4.8 | 184 | 0.123±0.009 | 324 |
| A800 80GB · vLLM INT4 | 有 | 8.0±1.2 | 33.2±5.8 | 192 | 0.172±0.012 | 167 |
| RX 9070 XT 16GB（Linux）· vLLM INT4 ROCm | 有 | 29.1±3.7 | 109.3±25.8 | 204 | 0.532±0.056 | 62 |
| MTT S5000 80GB · vLLM INT4 MUSA（FP8 DiT MLP+FP16 解码） | 有 | 5.8±0.9 | 21.4±2.5 | 207 | 0.104±0.004 | 293 |

- **有/无 score 的差异**：score 阶段是一次额外自回归文本生成。表中 S5000/H20/A800/M5 Max/RX 9070 XT 是带 score 跑的，去掉 score 阶段耗时后的对照为：S5000 首音 2.9 s/RTF 0.095（score 2.98 s）；H20 4.4 s/0.116（1.44 s）；A800 5.3 s/0.159（2.71 s）；M5 Max 6.1 s/0.232（4.57 s）；RX 9070 XT 14.1 s/0.464（14.95 s）（官方 RESULTS.md）。有/无 score 对首音影响远大于对整曲影响（如 RTX 3080 Ti：首音 6.9→18.6 s，整曲 52.1→67.9 s；RTX 5060 8GB：12.0→31.5 s，103.2→121.7 s）。
- **视频宣称 4.4 s / 8.7 s / 8 GB 对应档位**：**4.4 s**＝RTX 5090 32GB vLLM INT4、**无 score** 的首音（4.4±0.3 s；有 score 为 7.0±1.0 s，官方 README 也写"First audio after 4.4 s on an RTX 5090"）；**8 GB**＝RTX 5060 Laptop 8 GB Windows、vLLM INT4 低显存模式（`--staged` 同类机制；无 score 首音 12.0 s、整曲 103.2 s、RTF 0.564；有 score 首音 31.5 s、RTF 0.668）；**8.7 s 在当前 RESULTS.md / README / 论文中查无对应（未核实）**——最接近的是同档 RTX 5090 带 score 的 7.0±1.0 s 或 RTX 4090 带 score 的 9.2±1.4 s，推测为发布视频采用早期版本/不同设置时的实测，引用时应以当前表为准。另：摘要"~7 s on consumer hardware"对应 RTX 3080 Ti 6.9 s 与 M5 Max 笔记本 6.1 s（无 score，4-bit）；"10.7 s on M5 Max"对应 MLX 4-bit 有 score 首音。
- **成本视角（推断）**：Flash 无外部 API 费用，成本=本地算力与约 13 GB 模型下载；若无合适 GPU 走在线 API 则按曲计费（价格在 acemusic.ai，未核实）。RTX 5060 8GB 档虽能跑，但 RTF 0.668（约 1.5× 实时）且带 score 首音 31.5 s，与 RTX 5090 的 4.4 s 差 7 倍——"8 GB 能跑"与"8 GB 体验好"是两件事。

## 9. 可控性与创作工作流（产品长处）

- **Plan 文件（`acemusic plan` → 编辑 → `--plan`）**：`acemusic run` 在生成音乐前先写 plan（description、tempo、key、metre、length、language 及模型自己对描述的改写）；`acemusic plan "warm R&B, female vocal" --lyrics-file words.txt --seed 42 -o song.plan.yaml` 只写 plan（仍留一个无音频曲库条目），YAML 是每行 `field: value`：`bpm`、`caption`、`duration`、`keyscale`（如 `B♭ minor`）、`language`（如 `en`）、`timesignature`（每小节拍数如 `4`）；删一行由模型自选，`#` 为注释，同时给 `--duration` 时以命令行优先；改完用 `acemusic run … --plan song.plan.yaml` 复现；`--plan-caption` 只换 plan 描述，`--plan-caption-prompt` 让 score/music 阶段也读新描述；`acemusic plan --from ID` 导出已生成歌曲的 plan（已验证 CLI.md）。**文字是建议、设置是硬约束**：`--duration`（≤600 s）、`--seed`、`--abc`、`--score` 直接写进 plan，tempo/key/metre 同时写进 score 头，其后所有阶段服从 plan（官方 PROMPTING.md）。另注意长描述会挤占 DiT 的 512-token 文本输入中的 tempo/key/length（CLI.md，已验证）——这是"结构化字段优先"的实证理由。
- **ABC 曲谱**：`--abc` 先写旋律+和声的 ABC 文本谱再写音乐，存音频时同名 `.abc` 一并保存；`--score-format abc|midi|musicxml` 与 `--score-output` 选格式（MIDI/MusicXML 需自装 `abc2midi`/`abc2xml`）；`--score melody.abc --duration 120` 可让模型跟随手写谱；ABC 是纯文本，可读、可编辑、可被 SheetSage2 从录音转写（人声+器乐双声部+和弦名），编辑后回传即可"保旋律换风格"（官方 PROMPTING.md、COVER.md、CLI.md）。**未找到 `--score-mode` 选项（已验证 CLI.md/源码无此名）**；对应能力由 `--abc`、`--score FILE`、`--score-format`、`--melody-only` 承担。
- **Retake**：`acemusic retake ID --at 30 [--seed 43] [-o variation.flac]` 保留该点之前、剩余用新 seed 重写，作为新歌保存（原曲保留）；切点向下取整到 80 ms（一个音乐 token），`--at 5` 实切 4.96 s；`--lyrics-file`/`--description` 只改被重写部分的文本（已验证 CLI.md、PROMPTING.md）。
- **Replace**：`acemusic replace ID --from 28.5 --to 33 [--lyrics-file changed.txt]` 只重写该区间；`--from 46 --to 46 --length 8` 插入 8 s，`--from 30 --to 46 --length 0` 删 16 s；时间取整 80 ms，接缝两侧最多 0.64 s 会重渲染以混合，其余音频与原曲逐样本一致；`--next-line` 控制"续读下一句歌词"以避免改词后漏词；段落不能从 0 开始；改词或描述会丢弃旧 score（已验证 CLI.md）。RTX 3090 上 90 s 歌替换 15 s 耗时 5.2 s（官方 CLI.md）。
- **Remix**：`acemusic remix ID "Liquid drum and bass, …" --bpm 174` 保留歌词与 score（旋律+和弦），其余按描述重写，描述逐词生效（要写明鼓/贝斯/主奏及"不要什么"）；`--bpm` 重定速度且旋律取最接近的节拍（74 BPM 的歌可变成 174 BPM、旋律按 87 BPM 唱而非超两倍速），时长随速度变；`--speed 0.5–2`；`--melody-only` 丢和弦让模型重配和声（偏离更大）；`--lyrics-file` 换词（已验证 CLI.md）。RTX 3090 上 60 s 歌 remix 14–22 s。
- **Cover**：`acemusic run "Jazz trio, …" --cover original.mp3` 通过曲谱保留原歌旋律与和弦，其余（风格、乐器、人声、歌词）按描述重造；cover 取原曲长度，未给歌词时用原歌词；原曲先由 SheetSage2 转录为 ABC（外部 ~2.7 GB、CC BY-NC 4.0；自己生成的歌回溯转录 30/31 小节一致；用转录谱翻唱后再转录保留 30/31 小节人声音高与全部和弦——错误会带入 cover）；`--melody-only` 仅保旋律；`--score song.abc` 可直接跟随手写/粘贴的 ABC（官方 COVER.md、PROMPTING.md）。
- **Voice / Style 参考**：`--voice ID` 取另一首歌人声片段（最多 20 s；先分轨+识别歌词；LM 与 DiT 从该片继续，故新歌由相似人声演唱且在歌开始前切掉该片段，不做变声；需歌词，不能与 `--score`/`--cover` 同用，成品无 score，是"相似"非复制且随 seed 变）；`--style ID` 取全混音最响 20 s，`--style-as slot|turn|both` 决定注入 LLM 提示的方式；用了任一参考的歌曲整曲渲染、不流式（已验证 CLI.md）。
- **Seed 可复现条件**：同一 seed 只在**同权重、同后端、同精度、同并发**下复现；并发组合计序列不同于单独运行；近乎满意的 prompt 应先换几个 seed 再改 prompt（PROMPTING.md、SKILL.md）。
- **Spin（边听边改"配料"）**：网页端不断写新歌；配料含流派/乐器强度、Vibe（暗-亮、静-燃）、Voice（女/男/合唱/器乐 + 语言、音高、音色）、Speed 50–200 BPM、Key（大/小/24 调）、Rhythm（steady/four on the floor/swing/syncopated/half-time/waltz/6/8）、Tags（Mine 上限 300）、Lyrics（主题或副歌首句；由写好的中英文句子拼接、**非 LLM 生成**，句子会轮回复现）、Music（库内歌：Low 仅风格 Inspired by / Middle 留词换曲 Loose cover / High 保旋律+歌词 Cover）。改配料**不动正在播放的歌**，下一首立即按新 mix 写，并提前写"再下一首"；Cover 需曲谱，无谱则 SheetSage2 转写或降为 loose cover；Spin 曲目通常 50–150 MB（已验证 APP.md）。
- **Artwork / Music videos / 多轨编辑器 / Studio**：Artwork 用本地 stable-diffusion.cpp 与 39 个图像模型（README/APP；SKILL 另称 `picture --list` 约 60 个，口径不一致），默认 FLUX.2 klein 4B（5.3 GB、4 步、Apache-2.0，H100 上 1024² 5.4 s），歌词不入 prompt（模型会把字画错）；Music videos 有 41 个由歌曲自身声音驱动的主题（含"真实数据"主题：音符球、token 如数字点亮、latent 三主方向路径、自相似、相空间、Terminal），也可用本地/在线视频模型生成 5 s 片段；多轨编辑器按 CapCut/剪映键位，支持 21 种效果、6 种蒙版、9 种混合、关键帧、片段/复合片段/转场/字幕/代码绘制片段（确定性 `draw(canvas, at)`，可读 `at.sound` 的 level/bass/mid/high/beat），多 agent 以 `--by` 署名、`--base` revision 乐观锁并发编辑、冲突时拒绝并回显现状；Studio 支持分轨（htdemucs 等 8 种）、转 MIDI（rosvot/muscriptor/dettato）、换声/克隆（soulx-svc/seed-vc，需音色授权）、歌词转写（qwen3-asr）、新词重唱 Sing（soulx-svs+rosvot，中文与 oh/la，输出 `vocals-sung`）（已验证 APP.md、SKILL.md、AGENTS.md）。
- **Prompt 契约**（PROMPTING.md + 本地 `acemusic/lm/contract.py`，已验证）：LM 输入精确为
  ```
  # Caption
  {your description}

  # Lyric
  {lyrics，每行去首尾空白}
  ```
  description 必填，description+lyrics 合计 **≤4,096 字符**（源码：超限截断；strict 调用方直接报错拒丢歌词）；歌词为空或只有 `[Intro]`、`[Guitar Solo]` 等标签 → 规范化为 `[Instrumental]`（纯器乐）。描述写法：具体流派/风格（honky tonk、synthwave、metalcore、bossa nova 或融合）、人声（性别/音区/唱法，器乐就写 instrumental 并留空歌词）、主奏乐器、情绪与能量变化、制作质感、速度；示例描述 30–600 字符（本次实测 29–597、中位 349）；写"听到的声音"而非引用艺人；避免"slow, high-energy"这类矛盾；英文描述+母语歌词最稳；描述可任意语言但训练 caption 多为英文。歌词：section 标签清单 `[Intro]`、`[Verse 1]`、`[Verse 2]`、`[Pre-Chorus]`、`[Chorus]`、`[Post-Chorus]`、`[Bridge]`、`[Breakdown]`、`[Instrumental Break]`、`[Guitar Solo]`、`[Interlude]`、`[Final Chorus]`、`[Outro]`；**破折号后的安排注记**（如 `[Chorus - Full Band, Stacked Harmonies]`、`[Verse 1 - Whispered Female Vocal, Piano Only]`）是训练歌词的标注方式，也是逐段控制鼓何时进、谁唱、solo 放哪的最直接手段；只写标签不写词=器乐段；重复主歌编号、副歌每次写全（模型只唱写出来的词）；一行一乐句、同段行长大致相近、超长句会被"赶着唱"；括号写和声 `(Aaaah-ah-ah)`、拟声写出 `Whoo-ee!`；不要非标签的舞台指示、编号、emoji；语言由模型从歌词检测写入 plan（约 30 种）。不给 `--duration` 时歌词量与段数决定时长（≥30 s；3 分钟流行歌约 2 主歌+预副歌+2–3 副歌+桥）。采样可按 plan/score/music 分阶段覆盖（API `sampling`），默认即评测设置；降低 music temperature 更稳更重复，升高更多样也更多错。
- **Examples**：内置 200 条（`acemusic examples`，可按 `--language`/`--style` 过滤，`run --example 042`）；用户自存 `acemusic prompt save "description" --lyrics-file … --name …`，`examples --mine` 列出、`run --example m1a2b3c` 引用、`prompt rm` 删除；这些示例同时是 ASB 的 200 条 benchmark prompt（官方 README/PROMPTING/SKILL）。

## 10. 工程与验收哲学（AGENTS.md 等）

- **单一真相源**：文档/索引从代码生成——改 CLI 选项后必须运行 `python src/tools/write_cli_reference.py` 从 parser 重写 `skills/acemusic/references/cli.md`，测试在二者不一致时失败；官网由 README、docs、skill 生成（"edit the guides, never a copy"；`APP.md` 每个 `##` 一页、首段即摘要）；图像模型目录由 `families.json` 经 `write_catalog.py` 生成，`test_picture_catalog.py` 在任一模型缺"当前文件/设置/引擎"记录时失败（已验证 AGENTS.md）。
- **数字必须实测并写清在哪测**："Speed and memory figures in the documentation are measured; say where and how"；RESULTS 每个数字可复现（REPRODUCE.md 给 prompts、seeds、scorers）；"后端改动必须对照参考实现用数字验证（如相同输入下 latent 或音频相对 MLX/PyTorch 输出的 SNR），并且**新歌要有人听过才说它对**（a new song is listened to before it is called right）"；图像模型只有"设置抄自引擎官方页 + 有人亲眼看过成品图"才上架，`check_models.py draw` 与 `accept` 需在 GPU 机跑（已验证 AGENTS.md）。
- **测试套件分层**：`cargo build --locked` + `python -m unittest discover -s src/tests -t src`（无需模型）；Rust CLI：clippy `-D warnings` + `compatibility.py`（本地 HTTP fixture）；服务：`cargo test` + `service.py` + `http_parity.py` 与 `src/tests/cli/golden/` 录制回复逐字比对，不同即失败；可选真实模型验收 `real_service.py`；桌面包另跑 clippy/tests；付费 API 用 `fake_song_api.py` 替身、在线视频用 `ACEMUSIC_ONLINE_VIDEO` 替身，测试不触网不花钱（已验证）。
- **下载与镜像管理**：所有下载统一走 `fetch.rs`/`mirrors.rs` 的 `fetch_file` 或 `Hub`（禁止各自造客户端）；官方源+镜像（HF/ModelScope/hf-mirror、GitHub gh-proxy/ghproxy、PyPI 阿里/清华），低于 256 KB/s 或中断时换源续传，逐文件校验和、应用更新验签；私有仓库 token 只发往对应官方 hub；测试用本地 HTTP fixture、不下载任何东西（已验证）。
- **钱与密钥安全**：在线下单"先把订单写入歌曲文件夹再发送，重启绝不重复下单"；在线歌曲每首计费，先问用户、不重试下单、`resume` 取回已下单；`--paid` 才允许付费在线视频片段；`keys.json` 永不回显/记录/外发，测试用替身；故障报告 `logs.rs` 展示前抹去名字、目录与密钥且程序不主动外发；编辑器本地 AI 助手"never decides about money: the person is asked"（已验证）。
- **并发与状态**：项目文件只由服务写，按 revision 打补丁；多 agent 读 `show` 取 revision 作 `--base`，冲突拒绝并回显现状；`look` 取帧共享；executor 保存可恢复 token cursor 与计算检查点（暂停/续跑）；`RepeatGuard` 扣住同一 token 的连续长串不送 DiT，过长则停阶段重试，防退化循环（已验证 stages.py）。

## 11. 局限与不适用

- **论文自认局限**（§5）：① **长时漂移**：实际整曲中后段出现声场变窄、频谱平衡漂移、律动偏移；可能来自自回归误差累积，也可能来自渲染器（2 首录音测试中一首只在"生成 token"渲染时后段丢高频→归 token；另一首用真实录音提取的 token 渲染也丢→归渲染器），发生率未测；整曲级自动分反映不出这种劣化。② **token 仍串行**：整曲并行生成（如多轨 MIDI 事件或 25 Hz 网格并行）是未解问题，且未必保得住 AR 对重复、和声、歌词落点的控制。③ **自动评分≠听众**：见 §7（声码器敏感、评测器复用、Mureka 9 盲听反转、Q3O 单裁判、PER 可超 100% 等）。④ **证据范围**：每个指标取 8 配方最佳而非单一配置；无 Flash 自身盲听；质量与延迟分次测；loop 配方各只训一次且多因素混杂；无 untied 等参数/等层数基线。
- **开源性不是无条件的**：源码 Apache-2.0，但 Flash 权重是自定义 *ACE Music v1 Flash Community License Agreement*（非 OSI 开源；具体商用条款未核实）；附加的 MS2 latent encoder、LM audio tokenizer、Hissyfilter 在 HF 页注明"仅限研究、学习与个人使用"；SheetSage2/MERT 为 CC BY-NC 4.0（非商用）；其他可选模型各有其许可证。企业商用前必须逐项审阅。
- **硬件与体验落差**：4-bit 8 GB 可跑，但官方表显示 8 GB 档（RTX 5060 Laptop）整曲 103–122 s、RTF 0.56–0.67、带 score 首音 31.5 s，与 RTX 5090 的 4.4 s/RTF 0.127 差一个量级；Mac 上 DiT+解码器常驻约 17 GB；13 GB 模型 + Python/C++ 工具链/Rust 构建环境是使用门槛。长描述挤占 DiT 512-token 文本输入也是实际限制。
- **哪些不可照搬**：核心质量来自 1.95B 循环 LM + 1.45B DiT + 2×0.75B 文本编码器（4.90B 参数）、约百万步训练、ACE-Step 1.5 精编语料与自动评分筛选、专用 tokenizer/VAE、4-bit/INT4 与多后端工程——纯规则音乐引擎无法复刻"从文本直接生成带人声整曲"的质量与泛化。**可照搬的是机制与产品工程**：先谱后声的分层、可读中间产物、窗口重叠与接缝处理、草稿-校验、深度换计算、局部编辑原语、契约校验、验收 gate 与单一真相源。

## 12. 面向 dsh-music 插件的可迁移设计点子

以下每条按「ACE 机制 → 本质原理 → 本地无大模型/规则/DAW 风格插件落地」组织；★ 为最推荐 5 条。

1. ★ **Staged plan → symbolic score → render（先写谱再渲染）**：ACE 让 LM 依次产 Plan（YAML 字段）→ 可选 ABC 旋律+和弦 → 音乐 token，且改 plan/ABC 后后续阶段全程跟随（PROMPTING/COVER.md）。本质：把"意图/结构"与"渲染"解耦，中间层是可读、可改、可版本化的声明式数据。dsh-music：任何编曲/生成命令先落 `plan.yaml`（bpm/key/meter/bars/sections/instrumentation/seed）与 `score.abc`（或内部音符 JSON ⇄ ABC 导出），`render --plan --score` 是纯确定性步骤；音频只是谱的投影，改谱不动渲染器。
2. ★ **Retake / Replace / Remix / Cover 四原语 + 段级重写**：ACE 用 80 ms token 网格做 retake（保前缀、新 seed 重写后缀）、replace（区间重写/插入/删除，接缝 ≤0.64 s 重渲混合，其余逐样本保留）、remix（保词+谱换风格）、cover（保旋律+和弦换其余）（CLI.md / COVER.md）。本质：编辑=在持久化中间表示上做局部差异，而非重新生成整件。dsh-music：为每件作品存 `{谱, 分轨谱, seed, 引擎版本, 编排计划}`，提供同四原语；只重算受影响小节并重拼母带；每次编辑作为新 revision 保留原稿。
3. ★ **Prompt 契约校验器 + 结构化字段覆盖文字**：ACE 硬规定 `# Caption / # Lyric`、≤4096 字符、空歌词→`[Instrumental]`、标签白名单、副歌写全、行长可唱；`--duration/--seed/--abc/--score` 写进 plan 覆盖描述里的建议（PROMPTING.md、contract.py）。本质：把"提示词"变成可验证 schema，显式参数优先于自然语言。dsh-music：`lyric-lint`/`brief-lint`（规范化行、标签合法性、段落-时长估算、超限报错不静默截断、矛盾词检测）；DAW 参数（bpm/调/拍号/时长/seed）一律结构化字段 > 描述文本 > 默认值，并在结果中回报"实际 bpm/时长"。
4. ★ **1/2/3-pass 同权重循环精修 → 多轮 critique-refine**：ACE 用同一循环块跑 1–3 遍、每遍把原 prelude 输出 `e` 加回输入，默认 2 遍；固定 2 遍的模型 1 遍就崩，深度自适应训练才能三档可用（论文 §3.2/§4.4）。本质：用"同一变换重复施加 + 约束写回"换质量，深度是成本旋钮；但每档都必须被验证。dsh-music：`arrange → lint(平行五八度/音域/节奏冲突) → revise` 固定循环，暴露 `--refine 1|2|3`（默认 2）；每轮保留各自审计日志与原始约束（"输入写回"=每轮都重新注入不可违背的硬约束，防多轮漂移）；测试矩阵覆盖 1/2/3 档。
5. ★ **Window + overlap 分段渲染与接缝工程**：ACE 每 30.72 s 窗回看 10.24 s，重叠前 240 帧锁定、末 16 帧重生成混合，波形重叠 crossfade，解码分块每样本只写一次（论文 §3.4）。本质：长序列用滑动窗口+锁定历史+短混合消除接缝，且提供"首音优先（流式）"与"总时长优先（整曲）"两模式。dsh-music：长曲按小节块渲染（如 8 小节/块、重叠 1 小节），块边界锁定已定稿前缀、只重算尾部短区并交叉淡化；记录 segment 边界与锁定区；同时提供 `--stream`（先出前奏）与 `--whole`（一次算完更快）并展示预计首音/总时长。
6. **DSpark 草稿-校验（draft-verify）批处理**：5 层 drafter 一次提 ≤7 token，主模型单次前向并行验证、接受一致前缀、首个冲突处由主模型覆盖、全对再 +1（论文 §3.4）。本质：廉价提案+权威一次性校验，结果与逐步生成同分布。dsh-music：确定性规则草稿器（模板化和弦/节奏）一次铺多小节，校验器一次性核对，只回退首个冲突小节及其后；或渲染缓存层：先按上次结果生成候选，再整批校验哈希/约束，未变段落直接复用。
7. **独立校验器而非同源"自产自检"**：DSpark 要独立训练，因为 1-loop 当 2-loop 草稿的 music 接受度仅 0.61（plan 0.88、score 0.95）（论文 §3.4）。本质：生成器与验证器共享偏差会让校验失效。dsh-music：乐理检查、混音/响度检查、可唱性检查必须是独立于生成规则的 validator，不能拿"生成模板"同时当"正确答案"。
8. **Word is suggestion, setting is override 的 Plan 编辑流**：ACE 的 `plan` 文件可只导出、手改、删行让模型自选、`--plan-caption-prompt` 选择是否把改后的描述传播给下游（CLI.md）。本质：中间计划既可是人写的约束也可是模型建议，字段级可覆盖、可传播控制。dsh-music：所有生成入口都输出"可存档、可手改、可回放"的计划文件；每个字段标注来源（用户/模板/默认）与传播范围；结果页展示最终生效的 plan。
9. **Seed 可复现上下文 + 先换 seed 再改 prompt**：ACE 同一 seed 只保证同权重/后端/精度/并发可复现；建议"prompt 接近时多试 seed 而非重写"；WSB 也用"多候选择优"协议（PROMPTING.md / 论文 §4.1）。本质：把随机性当成可管理的采样维度，记录完整复现环境。dsh-music：作品元数据存 `seed + engine_version + 参数快照`，提供"再来一版（同 prompt 新 seed）"与 A/B 试听；回归测试固定 seed。
10. **Examples 库=范本+回归基准**：200 条内置示例按语言/风格可筛、可作为 `--example` 起手，用户可 `prompt save` 收藏，同时这 200 条就是 ASB 基准（实测：200 条、31 语言桶、含 40 器乐、caption 中位 349 字符）。本质：一份资产同时服务新手范本、可复用模板与可复现评测。dsh-music：内置风格/工程模板库 + 用户收藏（命名、可复用、可删除）+ 用同一批模板跑回归快照，避免"示例"和"测试"两套漂移。
11. **验收 Gate 与"单一真相源"工程**：ACE 的 CLI 参考由 parser 生成（不一致测试失败）、录制 golden 回复逐字比对、后端改动要 SNR 数值对齐、"新歌有人听过才算对"、视觉资产需有人看过、文档性能数字注明实测环境（AGENTS.md）。本质：可执行机制（生成式文档、golden 快照、数值容差、人工听感 gate）替代口头约定。dsh-music：工具/CLI 帮助从 schema 生成并测试；对 MIDI/渲染结果做 golden 快照与数值阈值（响度/峰值/时长/音高误差）；把"人工试听通过"写入交付 gate；性能数字须带机器/参数/测量脚本。
12. **下载/密钥/付费/审计的工程护栏**：ACE 所有下载走统一 `fetch/Hub` + 镜像回退 + 校验和；付费 API 订单先落盘再发送防重复下单，未 `--paid` 拒绝；密钥只进 `keys.json` 不回显不外发；日志脱敏（AGENTS.md / INSTALL.md）。本质：把不可逆/花钱/泄密操作变成带幂等、审批与脱敏的可审计流程。dsh-music：模型/音源/素材下载集中管理带校验；任何付费调用前显式确认并带幂等键；凭证不落日志、不发给其它域；错误报告自动脱敏。
13. **RepeatGuard / 可恢复检查点**：ACE 的 `RepeatGuard` 拦住同一 token 的连续长串不让进 DiT、过长即终止该阶段重试；executor 保存 token cursor、latent、音频等计算检查点，支持暂停/续跑（stages.py、session.py、pipeline.py）。本质：生成循环要有退化检测与可恢复状态。dsh-music：生成/排版循环加"重复小节/死循环/零进展"守卫并报错重试；长渲染任务保存阶段检查点支持暂停续跑、只作废受影响段。
14. **多 agent/多人并发编辑的乐观锁与署名审计**：ACE 项目按 revision 打补丁，多 agent 以 `--by` 署名、`--base` 提交，冲突拒绝并回显现状；`changes --since N` 查谁改了什么；`look` 共享抽帧（SKILL.md / AGENTS.md）。本质：共享作品=版本化不可变状态+差异补丁+冲突可见。dsh-music：每个工程带 revision，任何变更以 `(base_revision, patch, author)` 提交，冲突不覆盖而回显当前状态；时间线/混音台变更留署名历史。
15. **反馈闭环调采样权重**：ACE 用评测反馈重调训练数据采样权重（降过代表的热门风格、增冷门风格与语言）（论文 §3.1）。本质：数据分布按结果反馈迭代。dsh-music：轻量版——按用户"保留/重写/跳过"行为调整模板与默认风格的推荐权重（本地统计、可关闭、不把内容外发）。
16. **首音/总时长双模式与"低显存降级阶梯"**：ACE 流式 55.4 s vs 整曲一次 42.1 s（M5 Max）的权衡，以及 `--staged`（8 GB 单 worker 交替）、`LOW_VRAM` INT8、`--bits 4|8|16` 多档精度（RESULTS.md / INSTALL.md）。本质：给用户明确的"延迟-质量-显存"三轴档位而非单一默认。dsh-music：渲染/合成同样暴露 `--stream|--whole`、`--quality low|std|high` 与并发上限，并在 UI 预估耗时与内存。

**最推荐落到 dsh-music 的 5 条**：① Plan→Score→Render 三段落盘（第 1 条）；② 四原语段级重写（第 2 条）；③ Prompt/Lyrics 契约校验器 + 结构化字段覆盖（第 3 条）；④ 1/2/3 档 critique-refine 循环 + 独立校验器（第 4、7 条）；⑤ 窗口重叠接缝工程 + 首音/总时长双模式（第 5 条）。

---

**主要出处**：论文 arXiv:2612.40640v1（§1–§6、App.A–C）；官方仓库 `ACE-Music/ACE-Music-V1-Flash` 的 `README.md`、`docs/HOW_IT_WORKS.md`、`docs/RESULTS.md`、`docs/PROMPTING.md`、`docs/COVER.md`、`docs/CLI.md`、`docs/APP.md`、`docs/INSTALL.md`、`docs/AGENTS.md`、`skills/acemusic/SKILL.md`；本地源码 `acemusic/lm/contract.py`、`loop_config.py`、`flash_loop.py`、`stages.py` 与 `acemusic/data/examples.json`（后四项为本次实测读取，统计数字由本报告计算）。