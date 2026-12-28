# 接 Synthesizer V 声库（MEDIUM5 那一批）

music 插件自己**不合成** Synthesizer V 的声库。`voice.nofs` 是 SynthV 的加密声库，
由 SynthV 引擎解密、按账号授权校验；插件这边既不能也不该绕过。能做的是把「编曲」和
「SynthV 唱」之间的来回搬运动作自动化：

```
music 工程 → .svp（music_tunefile export）
           → SynthV 2 打开、选声库、导出干声
           → 导回工程（music_vocals mode=import）→ tune / mix / master
```

## 声库放哪

SynthV Studio 2 的声库目录是固定的（官方文档写明不能改）：

```
C:\Users\<用户名>\AppData\Roaming\Dreamtonics\Synthesizer V Studio 2\databases\<声库名>\
```

每个声库目录里应该有 `voice.nofs`（STD 版）或 `voice*.nofs`（含多个音色版本），
外加 `profile.png`、`background.png`、`license.txt`。

v1 编辑器留下的 `Documents\Dreamtonics\Synthesizer V Studio\databases\` 也会被
`music_voicebanks` 一起扫，但 v1 的 `.svpk` 不能直接装进 v2 编辑器，这点是官方限制。

## 授权

- 声库本身需要 Dreamtonics 账号里的永久授权（v1 声库可在 v2 里用 v1 激活码激活）。
- 编辑器本身也要授权；未授权时 v2 顶部显示「功能受限 / 购买永久授权」，欢迎页会写
  「要继续创作歌声片段和演唱，您需要购买软件及一款或多款歌声的永久授权」。
- MEDIUM5 的老声库在 v2 里是**兼容版（Plus）**：能唱、能用大部分参数，但没有 v2 的
  Vocal Modes、也没有 Mouth Opening——这不是插件的问题，是厂商的兼容策略。
- 商用前看各自 `license.txt`：需要另外向 Photek / 五维介质取得商用授权。

## 插件这边怎么用

```text
music_voicebanks {}                       # 扫到几套 SynthV 声库、大小、是否需要授权
music_tunefile {project, fmt:"svp"}       # 导出 .svp，返回里会带 synthvBanks 与下一步提示
music_tunefile {project, fmt:"svp", params:"auto"}   # 连调教基线一起写（见下节）
music_vocals {project, mode:"import",
              source:"C:\\...\\vocal.wav",
              label:"苍穹"}                # 把 SynthV 导出的干声接回工程
```

导出后 `next` 字段会直接列出已装的声库名，省得再去翻目录。SynthV 里导出时选
**干声（dry / 无伴奏、无混响）**、采样率跟工程一致（默认 48 kHz），导回后
`music_tune` / `music_vocal_doctor` / `music_mix` 都能接着用。

## 导出的 .svp 里带什么：调教基线

`music_synthv action=render` 默认 `params:"auto"`，导出时除了音符还会写一版**调教基线**，
打开 Sharp 就能直接在这套曲线上改，不用从零手画：

| 参数 | 来源 | 说明 |
| --- | --- | --- |
| tension / loudness / breathiness / voicing | 工程 `sections` 的 role + energy | 每段开始/中点/结尾各一点（cubic），主歌收、副歌推、桥段松 |
| vibratoEnv | 每个音符的时长与所在段 | 长音给前 35% 渐入、85% 处略强、尾部收；中音、短音各有档位 |
| pitchDelta | 只在 `params:"none"` 时写 tune 报告 | auto 时**不写**：密采样音高会锁死 SynthV 自己的滑音与颤音，文件也重 |

- 工程没有 `sections`（没跑过 `music_arrange`）时只写颤音包络，不会瞎编段落。
- 工程里有虚拟歌手谱面 `vocal/score.json` 时，谱面曲线优先，段落基线只补空缺
  （source 会返回 `score+sections`）。
- 返回里的 `params` 就是实际写入的点数（如 `tension: 45, vibratoEnv: 868`），
  `paramSource` 说明用的是 sections 还是 score。
- 要干净的谱子（只想在 Sharp 里从头画曲线）：`music_synthv {..., params:"none"}`
  或 `music_tunefile {action:"export", params:"none"}`。

## 半自动渲染：music_synthv

```text
music_synthv {action:"status"}                        # 查编辑器、8 套声库、驱动脚本、VST3
music_synthv {action:"render", project:"caogao"}      # 导出 .svp → 拉起 Sharp → 尝试自动点「导出为文件」
music_synthv {action:"collect", project:"caogao"}     # 收 *_MixDown.wav，复制成 audio/vocal/vocal-synthv.wav
```

- `render` 成功时返回 `wav` 与时长；失败时返回 `needManual: true` 和具体该点哪里。
- 自动点击由 `scripts/synthv-drive.ps1` 完成：先试 UIA Invoke（不需要前台焦点），
  再退回鼠标点击；渲染面板的「目标文件夹 / 文件名」由导出时写进 `.svp` 的
  `renderConfig`，不用手填。
- 编辑器有自己的窗口并且会抢焦点；如果渲染那一下被别的全屏窗口挡住，脚本会
  明确告诉你「点不到渲染面板」，这时手动点一次 ↗ →「导出为文件」即可，
  然后 `action=collect`。

## 边界

- 插件不会解密 `voice.nofs`，也不会把它转成 RVC 模型；那既违反许可，也做不到。
- 「导回」只能拿到 SynthV 渲染结果，拿不到 SynthV 内部的音素级参数。
- Sharp 自己保存的 `.svp` 尾部带一个 NUL 字节，`music_tunefile action=import` 读之前会剥掉。
- 想完全自动化（插件直接调 SynthV 渲染）需要 SynthV 提供脚本/CLI 的渲染接口；
  目前没有可靠接口，所以流程停在「导出 → 手动渲染 → 导入」。
