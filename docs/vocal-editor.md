# 虚拟歌手编辑器

对标 Synthesizer V Studio Basic 的工作区：**歌词 → 音素 → 演唱参数 → 真唱出来的声音**，全在插件里，导出干声回到 DAW 混音。

三个工具 + 一个页面：

| 入口 | 干什么 |
| --- | --- |
| `music_vocal_score` | 数据面：建谱、改音符、拆音素、改音素时长/力度、写参数、画曲线、套风格、retake、撤销 |
| `music_vocal_render` | 合成面：按谱面真的重新合成一遍，出 wav/flac + 可核查的测量报告 |
| `music_vocal_editor` | 拿编辑器地址，浏览器打开就是钢琴卷帘 |
| `GET /vocal/editor?project=…` | 页面本体（引擎直供，刷新即生效，不用重新构建插件面板） |

![编辑器](vocal-editor-shot.png)

## 为什么不走「再合成一次」那条路

原方案是把音符扔给肥鱼声音服务（SVS）重新唱。这条路有两个问题，现在绕开了：

1. **声音服务没起也能用**。编辑器吃的是**已经唱好的干声**（`music_vocals mode=import` 导进来的，或者 SVS 唱出来的），把它按 WORLD 参数拆开，再按你改的音素时值、音高线、气声、共振峰重新合成。声音服务离线时照样能编辑、能出片。
2. **参数必须真的能落到声音上**。SVS 只认谱面；这边 18 个参数每一个都对应到具体的 f0 / 频谱包络 / 非周期成分处理，改了多少、report 里就量出多少。

代价也要说清：这是**参数化重合成**，不是端到端神经声码器。它能把细节改到帧级、能确定性复现，但音色上限由源干声决定——要换音色仍然得靠 SVS / RVC 先唱一版，再进来调。

## 数据：`<工程>/vocal/score.json`

谱面是唯一真源，界面、工具、渲染全读它。时间单位是秒（工程时间轴），音高是 MIDI 号，曲线用 cents。

```json
{
  "revision": 12,
  "style": {"id": "power", "amount": 0.7, "blend": [{"id": "natural", "amount": 0.3}]},
  "params": {"breathiness": 0.55, "tension": 0.6},
  "notes": [{
    "id": "n0001", "start": 12.973, "dur": 0.181, "midi": 76,
    "lyric": "迅", "pinyin": "xun4", "tone": 4,
    "phonemes": [
      {"sym": "x",  "type": "initial", "dur": 0.045, "lock": false, "gain": 1.0},
      {"sym": "un", "type": "final",   "dur": 0.136, "lock": false, "gain": 1.0}
    ],
    "params": {"breathiness": 0.7},
    "seed": 0
  }],
  "curves": {"pitch": [{"t": 13.0, "v": -35}], "breathiness": [{"t": 13.0, "v": 0.8}]}
}
```

### 18 个演唱参数

| 参数 | 落到声音上的什么 | 默认 |
| --- | --- | --- |
| `breathiness` | 非周期成分（气声）权重 | 0.55 |
| `tension` | 2–5 kHz 提升 + 谱倾斜 + 起音陡度 | 0.5 |
| `dynamics` | 乐句内力度起伏深度 | 0.55 |
| `voicing` | 真声↔虚声：谐波倾斜 + 噪声混入 | 0.75 |
| `gender` | 共振峰整体平移（±4 半音） | 0.5 |
| `formant` | 同上，独立于 gender 的细调 | 0.5 |
| `vibratoDepth` / `vibratoRate` / `vibratoDelay` | 颤音深度（0–60 cents）/ 速率（3.5–8 Hz）/ 渐入延迟（0–0.45 s） | 0.5 / 0.5 / 0.4 |
| `scoop` | 起音从下方滑入的幅度 | 0.42 |
| `portamento` | 音与音之间的滑行时长 | 0.5 |
| `legato` | 连音程度（不换气、不起音头） | 0.5 |
| `consonant` | 声母 2–8 kHz 清晰度与时长 | 0.5 |
| `vowelOpen` / `vowelFront` | 开口度 / 前后（F1、F2 方向） | 0.5 |
| `attack` / `release` | 起音软硬 / 收尾衰减 | 0.5 |
| `humanize` | 音高与力度的微游移 | 0.5 |

取值都是 0..1（`pitch` 曲线除外，单位 cents）。**优先级**：

```
曲线 lane（最高，逐帧）> 音符级 params > 风格预设 > 全局 params > 默认值
```

所以「整首气声多一点」调全局，「这一句要收」画曲线，「这一个字要咬狠」写音符级覆盖，三者互不打架。

## 常用流程

### 1. 从已有干声建谱

```js
music_vocal_score({ project: 'vocaledit-demo', op: 'build' })
// → 读 analysis/vocal-align.json（没有就读 midi/vocal.mid）生成音符，歌词自动拆声母韵母
music_vocal_score({ project: 'vocaledit-demo', op: 'status' })
```

`build` 默认**合并**：二次执行会按「起点 ±20 ms 且音高相同」匹配回旧音符，保留你手改过的参数、音素时长和锁，不会把你调了一晚上的东西冲掉。`force: true` 才是全量重建。

### 2. 调音素（专业版的护城河）

```js
// 把第 3、4 个音的声母压短一点，咬字更利落
music_vocal_score({ project: 'x', op: 'phoneme', ids: ['n0003','n0004'],
                    action: 'reshape', ratio: 0.15 })
// 锁住某个音素的时长，后面怎么重算都不动它
music_vocal_score({ project: 'x', op: 'phoneme', ids: ['n0003'], action: 'lock', index: 0 })
// 这个音的某个音素单独加响
music_vocal_score({ project: 'x', op: 'phoneme', ids: ['n0003'], action: 'gain', index: 1, gain: 1.3 })
```

### 3. 写参数与曲线

```js
music_vocal_score({ project: 'x', op: 'param', ids: ['n0001'], params: { tension: 0.8, breathiness: 0.3 } })
music_vocal_score({ project: 'x', op: 'curve', lane: 'pitch', action: 'add', t: 13.02, v: -60 })
music_vocal_score({ project: 'x', op: 'curve', lane: 'breathiness', action: 'add', t: 13.5, v: 0.9 })
```

曲线是逐帧叠加在参数上的，适合做「一句话里气声从 0.2 爬到 0.9」这种渐变。

### 4. 唱出来

```js
music_vocal_render({ project: 'x', mode: 'both', preview: true })   // 先听第一句
music_vocal_render({ project: 'x', mode: 'both', format: 'wav', bitDepth: 24 })
```

输出：

- `audio/vocal/vocal-edit-dry-<tag>.wav` —— 纯人声，进 DAW 自己挂混响
- `audio/vocal/vocal-edit-mix-<tag>.wav` —— 过了真实感链（EQ / 光电压缩 / 板式混响 / 加倍），直接听
- `report/vocal-edit-<tag>.json` —— 每个音唱出的音高与目标偏差（cents）、起音误差（ms）、非周期度、LUFS、峰值、被重映射的音素数量、耗时

报告里的音高统计只认真能测的音：气声/噪声段（有声帧占比 <35% 或非周期度 >0.92）和
偏差超过 6 个半音的短音（harvest 的整八度错）不算数，逐音标 `pitchValid: false` +
`pitchReason`，汇总里分别计 `unmeasurable` 与 `octaveSuspect`。短音（<0.30 s）的测量窗
也收到音身 35%~70%，避开起音滑音。宁可少一个数字，不报一个假数字。

### 5. 在界面里改

```js
music_vocal_editor({ project: 'vocaledit-demo' })
// → { url: "http://127.0.0.1:18990/vocal/editor?project=vocaledit-demo" }
```

页面里：钢琴卷帘拖音符、双击改歌词，下方音素条拖声母韵母边界，曲线区选 lane 画线，右侧检查器调参数，2D 表情板（X=张力，Y=气声），空格播放，Ctrl+Z 撤销，Del 删除。改完点渲染，音频直接回到页面里播放。

## 风格（Vocal Mode）

内置四套，和 `music_tune` 共用同一套映射：`natural` / `ballad` / `power` / `cute`。`amount` 是强度（0 = 全默认，1 = 全风格），`blend` 可以按比例混两个风格。

```js
music_vocal_score({ project: 'x', op: 'style', id: 'power', amount: 0.65,
                    blend: [{ id: 'natural', amount: 0.35 }] })
music_vocal_score({ project: 'x', op: 'style', id: 'ballad', amount: 0.8, save: 'soft-a' })  // 存成自己的预设
```

## 撤销与并发

- 每次写操作 `revision` 自增，旧版本落成 `vocal/score.rev-<n>.json`（保留最近 10 份）
- `op: 'undo'` 回退一步，界面里 Ctrl+Z 走的就是它
- 写盘是原子的（tmp + replace），渲染只读，边渲边改不会写出半份谱面

## 和别的环节怎么接

- **混音**：`music_mix` 挑人声的顺序是 `vocal-edit-mix-*`（编辑器渲染的成品）→
  `vocal-tuned-*`（调教成品）→ `vocal-*-v1`（原始 SVS）。所以编辑并渲染之后直接混音，
  用的就是你调好的那一版；已经过真实感链的成品不会再套第二遍 `vocal_chain`。
- **调教**：`music_tune` 读的是原始干声/修补干声，不看编辑器产物。顺序建议
  「先调教整首的风格 → 再进编辑器抠细节 → 渲染 → 混音」；如果反着来，调教会覆盖
  `vocal-tuned-*`，但混音仍然优先用 `vocal-edit-mix-*`，等于白跑一次。
- **回归检查**：`music_vocal_doctor` 读的是 `audio/vocal/` 里的干声；编辑器渲染出的
  `vocal-edit-dry-*` 可以再喂给它做哑音/重叠检查。

## 与 Synthesizer V Studio Basic 的逐项对照

| Synthesizer V 功能 | 这里 | 说明 |
| --- | --- | --- |
| 钢琴卷帘增删拖拽 / 量化 | ✅ | 界面 + `music_vocal_score op=set/add/remove` |
| 逐音符填词、自动拼音/注音拆分 | ✅ | 中文 402 个合法音节全覆盖（有单测）；英/日按元音簇与罗马字，见下 |
| MIDI 导入成音符 | ✅ | 没有 alignment 时读 `midi/vocal.mid` |
| 音素时值 / 力度 / 分界 / 锁 | ✅ | 界面音素条 + `op=phoneme` |
| 音高曲线手绘 | ✅ | `pitch` lane，单位 cents |
| 颤音速率 / 深度 / 延迟 | ✅ | 可被音符级覆盖，逐帧曲线可再叠 |
| 气声 / 张力 / 力度 / 真假声 / 共振峰 | ✅ | 全部落到 f0 / 包络 / 非周期成分 |
| 口型开口度 | ✅ | `vowelOpen` / `vowelFront` |
| 参数自动化曲线 | ✅ | 19 条 lane，可 add/set/remove/smooth/scale |
| Vocal Mode 风格 + 强度 + 局部覆盖 | ✅ | 内置 4 套 + 用户预设 + blend |
| 导出 WAV/FLAC、分轨、位深 | ✅ | 16/24/32 bit、48 kHz（可改） |
| 撤销/重做、自动保存、工程格式 | ✅ | revision + rev 快照 + JSON 工程 |
| 实时预览（<100 ms） | ⚠️ | 当前是「预览模式」：只渲第一句，秒级 |
| 神经声码器端到端合成 | ❌ | 参数化重合成，音色上限由源干声决定 |
| 声库安装 / 授权 / 多声库 blend | ❌ | `music_voicebanks` 只做识别，不改声库 |
| VST3 / AU / ARA2 | ❌ | 走「导出干声回 DAW」的路 |
| 多语言 / 跨语言带口音 | ⚠️ | 中文完整；英/日音素拆分是启发式，不做口音控制 |
| 声库训练 / 声音克隆 | ❌ | 不在本次范围 |

## 已知限制

- **源干声决定音色**。换音色 = 先用 SVS / RVC 唱一版，再进来编辑。
- **音素时长重映射有边界**：单个音素拉伸超过 ±60% 会听出颗粒感（WORLD 帧级重采样的固有代价），极端改动建议重唱这一句。
- **不处理重叠音**：同一条主唱轨里两个音时间重叠时，以先起音的那个为准。
- `preview` 模式只渲第一句，不能用来验收整首。

## 自测（三个脚本，都能复跑）

改完人声相关代码，按这个顺序跑；三个都绿才算没退化。

```bash
# 1) 谱面层：音素拆分、编辑 op、撤销、落盘  —— 138 项
<venv>/python.exe tools/test_vocalscore.py

# 2) 渲染层：参数真的改变输出、确定性、格式/采样率  —— 约 60 s
<venv>/python.exe tools/test_vocalrender.py

# 3) 界面层：真开一个 headless Edge，用鼠标拖音符/拖音素分界/点曲线，再从接口核对
node tools/test_vocal_editor_e2e.mjs      # 拖拽 + 撤销，PASS 打印 dStart/dMidi/比例

# 4) 界面层：真点「预览」按钮，验报告卡出真数字、音频 URL 真能取到字节
node tools/test_vocal_editor_render.mjs   # 顺带截图到 docs/vocal-editor-report.png
```

`tools/test_vocal_editor_e2e.mjs` 和 `test_vocal_editor_render.mjs` 认这些环境变量：
`MUSIC_PROJECT`（默认挑第一个有 `vocal/score.json` 的工程）、`MUSIC_PORT`（默认 18990）、
`MUSIC_CDP_PORT`（默认 933x）、`MUSIC_EDGE`（默认 Edge 的默认安装路径）。
它们会真的开无头浏览器、真的发鼠标事件，所以本机必须装了 Edge 或 Chrome。

页面带 `?test=1` 时才把 `window.__vocalTest` 挂出来（画布几何、音符坐标、音素分块），
测试脚本靠它算像素坐标；正常打开页面不会有这个对象。
