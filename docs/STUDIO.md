# Studio 四步制作台（studio.html）

`engine/music_engine/studio.html` 是 dsh-music 的单文件工作台，由本地引擎 `GET /studio` 直接供应：纯 HTML + CSS + 原生 JS，**零外链、零 CDN、零构建依赖**，断网可用、刷新即生效。本文件记录它的设计方向、四步流程、所调用的接口、状态与已知限制。

---

## 一、北极星与设计方向

**北极星：制作台，而不是仪表盘。**

音乐制作人打开页面时面对的是「一张还没做完的唱片」，不是一堆图表。页面把这一张制作单（Take）作为唯一主角：

- **暖炭黑 / 墨色底**（`#14110e` 一系）加 CSS 生成的细颗粒噪点与纸纹；文字是纸感米白（`#f2e9d8`）与暖灰。没有渐变紫、没有霓虹渐变、没有卡片阴影乱飞。
- **单一信号橙 / 琥珀**（`#f08a3d`）只给「当前步骤、主按钮、进行中的灯」；通过 / 警告 / 失败用低饱和绿 / 琥珀 / 红，只出现在状态徽章、质检行与 toast。
- **字体层级**：衬线大标题（Georgia / Noto Serif SC / Songti SC / SimSun 本地栈）只用于曲名与步骤大标题；中文正文用 Microsoft YaHei / PingFang SC；数字、路径、标签、步骤编号用 ui-monospace / Consolas。
- **记忆点**：右侧一张**纸感「制作单 TAKE SHEET」**——顶部一小条斜纹胶带、虚线账本行、盖章感的「通过」徽章；它同时是实时状态面板（参数摘要、流程勾、质检分数环、常驻试听条）。它把「录音棚里的纸质制作单」和「屏幕上的质检数据」放在同一张纸上。
- **克制动效**：步骤切换淡入、纸卡入场、灯点呼吸（仅忙碌时）、质检分数环 CSS 过渡与数字滚动、按钮按压反馈；全部遵循 `prefers-reduced-motion`。

桌面 1440 宽布局：左侧固定 216px 窄栏（品牌标 + 01–04 步骤导航 + 当前工程迷你卡与「新建工程」）/ 中间主区（通栏工具栏 → 大标题区 → 当前步骤内容）/ 右侧 312px 制作单。移动端 390 宽：导航变为顶部横向滚动条，制作单落到内容下方，无横向溢出。

---

## 二、如何打开

- 让 DSH 调用 `music_studio` 工具，它返回四步制作台的 URL；打开即可。
- 或手动访问：`http://127.0.0.1:<引擎端口>/studio`（默认端口 `17890`，以实际启动端口为准）。
- 可带工程参数：`/studio?project=<工程 id 或工程绝对路径>`；省略时引擎打开最近工程或空白状态。
- 步骤 hash：`#step-1` … `#step-4` 可直接定位到对应步骤；切步骤时地址栏 hash 会同步，但不触发刷新。

页面上的「+ 新建」/左侧栏底部「+ 新建工程」都跳到 01 构思；左上角工程下拉由 `state.projects` 填充，切换即重新拉取 `state` 并刷新整个工作台。

无工程时各步骤给出空状态说明与「去 01 构思 →」按钮，不显示不可用的控件。

---

## 三、四步流程与交互

### 通用

- **引擎连接状态**：右上角圆点 +「引擎在线 / 离线 / 连接中」。首次 `POST /v1/panel/state` 成功即在线。
- **忙碌态**：任意异步动作进入 `withBusy`——主按钮变 loading 文案（带小转圈）、全页按钮禁用防重复点击、右上灯点呼吸、顶部进度细条（若耗时超过阈值）；顶部 toast 用页面内消息，不依赖 `alert`。`/refine` 与出片管线另显示**已用秒数计时器**（`setInterval`，结束后清理）。
- **失败处理**：每个异步动作独立 `try/catch`；业务错误显示 `{ok:false,error}` 原文（解析到表单旁的错误卡或结果卡），输入框内容保留；网络断开会回到离线态并提供「重试连接」。
- **XSS 安全**：全站 DOM 用 `h()` / `textContent` 构建，用户或后端字符串不进入任何 HTML 解析路径；页面内不存在 `innerHTML` 与 `eval`。
- 工具栏旁边不引任何浏览器存储：不写 `localStorage` / `sessionStorage` / cookie。

### 01 构思 · Brief

把一句话想法变成可编辑的工程参数，是「新歌」的唯一入口。

1. 自然语言 textarea（占位示例「想写一首夏日海边的复古 Citypop，110 BPM，C 大调，温暖怀旧，带点城市夜晚的霓虹感…」）；`Ctrl/Cmd + Enter` 也可触发解析。
2. 「用个例子」chips：页面启动时 `POST /v1/panel/brief {op:"examples"}` 拉取 8 个示例并渲染成胶囊；点击填充 textarea 并记录当前示例，不自动创建。
3. **主按钮「解析成结构与参数」** → `POST /v1/panel/brief {op:"parse", text}`。成功后下方展开「结构化参数」表单：标题、曲风下拉（来自 `state.genres`，显示「名称 · id」）、BPM 数字、调性（带 `datalist` 的 `state.keys` 建议）、拍号下拉（`state.meters`）、小节数、修饰/情绪 chips（回车或逗号添加、可删）、嗓音风格 `cute / gentle`、主题句、题材与语言（若有）。解析返回的 `warnings` 显示在表单上方；`bars` 为空时默认填 16，用户可改。表单字段变更会即时标记「已修改」。
4. **次按钮「创建工程并开始编曲」** → `{op:"validate", brief}` 本地+引擎预检；不通过时在表单旁列出 `errors` 并保留全部输入；通过后 `{op:"create", brief, compose:false}` **只创建工程**（不让长时间编曲卡在创建请求里），成功后：
   - 若用户勾选「创建后直接编曲」（默认勾选），接着调用 `POST /v1/panel/act {project, op:"compose"}` 在页内显示忙碌与耗时；
   - 无论是否立即编曲，都会刷新 state、更新 URL 的 `project` 参数，并给出「去 02 规划」「继续 03 编曲」等后续入口（不强制跳步）。
5. 备选「或者：跳过描述，直接创建空工程」：曲风 / BPM / 调性 / 拍号 / 小节数五个字段 + **「+ 直接创建空工程」** → `POST /v1/panel/quick {op:"new", genre, bpm, key, meter, bars, voice?, name?}`。
6. 若当前已有选中工程，主区顶部显示「当前工程已就绪」提示条与「去 02 规划 / 继续 03 编曲」快捷入口。

### 02 规划 · Plan / Score

先定骨架再编曲；两块并排（移动端上下堆叠）的等宽代码编辑区。

- 顶部**优先级条**：`1 总谱 plan.yaml → 2 ABC 乐谱 → 3 自动编曲`，并把同一说明写进两块编辑区下方的小字。
- **左：总谱 plan.yaml**
  - 「读取 / 生成总谱」→ `POST /v1/panel/plan {project, op:"get"}`，把 `yaml` 填入 textarea，徽章显示「已载入 / 来源（generated｜工程 plan.yaml｜自定义） / 未保存（脏标记）」，结果卡显示文件路径与下一步提示。
  - 「保存并重编」→ `{op:"apply", yaml, compose:true}`（可带一个「本次编曲种子（留空沿用）」数字输入）；成功后显示 `composed` / `warnings` / 错误原文，并重新拉取 `plan`。
  - 「恢复自动和声」→ 二次确认后 `{op:"reset"}`，并刷新总谱。
- **右：ABC 乐谱**
  - 「查看当前乐谱」→ `POST /v1/panel/score {project, op:"get"}`；徽章显示「自动模式 · 参考谱」或「手动谱生效中」。
  - 「按谱编曲」→ `{op:"apply", text, compose:true}`；显示 `warnings` 与失败原因。
  - 「退回自动编曲」→ 二次确认后 `{op:"clear"}`。
- 进入 02 或切换工程时只做 `score op=status` 探测模式，不会自动覆盖用户正在编辑的文本；只有显式点按钮才拉取 / 写回。脏标记提醒未保存的修改。

### 03 编曲 · Arrange

- 顶部条显示当前曲风、小节数、当前种子、已写入轨道 chips（无轨道时提示尚未编曲）。
- **随机种子**输入（回填工程当前 `seed`）+「换一个随机种子」「用工程种子」；留空则沿用工程种子。
- **版本数 PASSES** 分段选择 `1 版 / 3 版 / 5 版`（默认 3）；**侧重 FOCUS** 分段 `平衡 / 人声 / 律动 / 分层`（映射 `balanced | vocal | groove | layers`）。
- **主按钮「多版本择优编曲」** → `POST /v1/panel/refine {project, passes, seed?, focus}`（`passes` 取 1–5，实际引擎支持 1–8）。同步等待，期间按钮 loading + 已用秒数计时。完成后：
  - 结果卡标题显示胜出 `pass / seed / score`，并标注「已写回工程」；展示各 pass 小表（pass、seed、score、fails、warns；胜出行高亮，失败行标红并附错误摘要）；
  - 若返回 `standard`，展示编曲体检摘要（`arrangement.ok`、`issues`、歌词检查、版本等）；
  - 若返回 `next`，作为下一步建议 chips 显示；刷新 state，更新制作单；
  - 页面内 toast「多版本择优完成」。
- **次按钮「单次编曲」** → `POST /v1/panel/act {project, op:"compose", seed?}`，结果卡显示耗时与返回的 `metrics` / 结果摘要。
- 编曲写回后，04 的旧渲染会被标记为「来自旧编排」并给出提示（不删文件，仅提醒重做）。

### 04 成片与质检 · Deliver & QC

- **出片管线**横向四节点：`渲染分轨 → 混音 → 母带 → 质检`。每个节点下方写引擎产物名（`render-v1` / `mix-v1` / `master-v1` / `通过 · 100 分`）与状态点。
- **「一键出片」**：依次 `act render → act mix → act master → qc`，每步更新节点状态与运行文案（例如「正在混音…」）、显示已用秒数；某步失败则停下、保留已完成结果，并在管线下方显示可重试的错误条。单步按钮「渲染分轨」「混音」「母带」「重新质检」也可单独跑；母带完成会自动调用 `POST /v1/panel/qc {project, targetLufs?, truePeak?}`。
- 如果工程已有 `renders.master` 或 `renders.mix`，进入 04 时自动跑一次质检（不阻塞其他操作），避免空着质检区。
- **质检报告面板**：
  - 顶行：大号环形分数（0–100，颜色随 verdict：pass 绿 / warn 琥珀 / fail 红）+ 报告标题（`质检报告 · master-v1.wav`）+ 角色徽章（如「母带」）+ verdict 徽章（通过 / 注意 / 未通过）+ 报告路径（`report/qc.json`）+ `summary` 一句话。
  - 指标 chips：`DURATION`、`LUFS`、`TRUE PEAK`、`CREST`、`LRA`、`STEREO`、`CLIP`（由 `qc.metrics` 格式化；缺失字段自动省略）。
  - 逐项检查：默认列出全部 checks（`全部 N` / `需关注 M` 两个筛选分段，`warn` + `fail` 计入需关注）。每行：状态点、`label`、`value`（实测）、`target`（目标）、右侧状态文字（通过 / 注意 / 未通过）、以及仅非 pass 行才出现的 `hint`。窄屏自动改为两行堆叠。
  - 失败 / 警告时顶部徽章与制作单上的分数环同步变色；制作单上的分数环是同一份 `qc.score`。
- **试听与下载**：母带、混音、各分轨（`state.project.tracks[].id`）与点击轨（`audio/render-v1/click.wav`，实际存在才显示；404 时整行收起）。统一播放器条包含播放/暂停、进度条（可拖动 seek）、时间、下载按钮（`<a download>`，指向同一 `/v1/panel/audio` 地址）；同一时刻只播放一条。母带优先 `.wav`，失败回退 `.mp3`。制作单底部常驻一条「母带/混音」迷你播放器。所有音频请求带 `&ts=Date.now()` 防缓存。

---

## 四、调用的接口清单

全部同源 `POST` JSON（除音频 `GET`）；`project` 参数使用 `state.project.project`（绝对路径）或工程 id。

| 场景 | 方法与路径 | 请求体 | 用到的返回字段 |
| --- | --- | --- | --- |
| 初始 / 刷新 / 切换工程 | `POST /v1/panel/state` | `{project?}` | `ok, genres[{id,name,bpm}], voices, keys, meters, projects[{id,title,genre,tempo,path}], project{project,id,title,genre,tempo,key,meter,bars,seed,vocal{enabled,voice,hasLyrics},tracks[],renders{current,mix,master}}`、`note` |
| 示例库 | `POST /v1/panel/brief` | `{op:"examples"}` | `examples[{id,title,description,genre,bpm,key,tags,text}]` |
| 解析想法 | `POST /v1/panel/brief` | `{op:"parse", text}` | `brief{title?,genre,bpm,key,meter,bars,modifiers[],theme?,language,voice,vocalStyle,lyrics?}`、`warnings[]` |
| 校验 | `POST /v1/panel/brief` | `{op:"validate", brief}` | `ok, brief, errors[], warnings[]`（业务校验失败时 HTTP 200 + `ok:false`，错误文案在 `errors`） |
| 创建工程 | `POST /v1/panel/brief` | `{op:"create", brief, compose:false}` | `project`（工程路径字符串）、`brief`、`composed`、`note`、`next` |
| 创建后立即编曲（勾选时） | `POST /v1/panel/act` | `{project, op:"compose", seed?}` | `result{...}`、`project`（快照对象）、`metrics?` |
| 快速新建空工程 | `POST /v1/panel/quick` | `{op:"new", genre, bpm, key, meter, bars, voice?, name?}` | state 全量（含 `created`、`note`） |
| 总谱读取 | `POST /v1/panel/plan` | `{project, op:"get"}` | `yaml, file, source, hint` |
| 总谱保存并重编 | `POST /v1/panel/plan` | `{project, op:"apply", yaml, compose:true, seed?}` | `ok, composed?, errors?, warnings?` |
| 恢复自动和声 | `POST /v1/panel/plan` | `{project, op:"reset"}` | `ok, ...` |
| 乐谱状态探测 | `POST /v1/panel/score` | `{project, op:"status"}` | `mode`（`auto` / `abc`） |
| 乐谱读取 | `POST /v1/panel/score` | `{project, op:"get"}` | `abc, mode, source, file, hint, notes` |
| 按谱编曲 | `POST /v1/panel/score` | `{project, op:"apply", text, compose:true}` | `ok, composed?, warnings?, errors?` |
| 退回自动编曲 | `POST /v1/panel/score` | `{project, op:"clear"}` | `ok, ...` |
| 多版本择优 | `POST /v1/panel/refine` | `{project, passes:1..5, seed?, focus:"balanced"|"vocal"|"groove"|"layers"}` | `refine{passes[{pass,seed,score,fails,warns,ok?,error?,metrics}], winner{pass,seed,score}, passesCount, focus, elapsedSec}`、`standard?`、`next?` |
| 渲染 / 混音 / 母带 / 单次编曲 | `POST /v1/panel/act` | `{project, op:"render"|"mix"|"master"|"compose", seed?, click?}` | `result`（对象或摘要）、`project`（快照对象）、`metrics?`；随后再拉一次 `state` 获取最新的 `renders` 与轨道 |
| 质检 | `POST /v1/panel/qc` | `{project, targetLufs?, truePeak?}` | `qc{file, role, roleLabel, verdict, score, summary, metrics, checks[{id,label,value,target,level,hint}]}`、`report`、`next` |
| 试听 / 下载 | `GET /v1/panel/audio` | `?project=<id 或路径>&file=<工程内相对路径>&ts=<ms>` | 音频字节（支持 Range）；工程内文件：母带 `audio/master/<name>.wav|.mp3`、混音 `audio/mix/<name>.wav`、分轨 `audio/render-v1/<tid>.wav`、点击轨 `audio/render-v1/click.wav` |

说明：页面不会调用 `/v1/panel/bus`、`/v1/panel/library`、`/v1/panel/state` 的写方法；面板外的 MCP 工具（`music_plan` 等）与本页面无关。页面不使用 `brief op=schema / getExample`（示例列表已含 `text`，点击直接填入）。

### 对后端契约的依赖与观察（页面已做的兼容）

1. **state 传未知工程**：引擎返回 HTTP 200 + `{ok:false,error:"工程不存在: …"}` 而不是回退到默认工程。页面把 HTTP 2xx/4xx 的 `ok:false` 视为「引擎在线、本次业务失败」：首次加载时自动再请求一次不带 `project` 的 state 回退到默认列表，并提示「未找到工程「…」，已打开默认工程。」；只有网络错误 / 5xx 才进入离线态。
2. **brief parse 的 `meter / bars / title` 可能为 null**：页面表单给 `meter` 取 `state.meters[0]`、`bars` 默认填 16，保证「解析 → 创建」不被空必填项卡住；`title` 留空时交给引擎起名。
3. **score get 在自动模式下也会返回 `hint`**（文案是面向手动谱的「这份是旧谱（用户已 apply）…」）：页面只在 `mode === "abc"` 时展示引擎 hint，自动模式下不展示，避免误导。
4. **refine 的 score 可以超过 100**（实测 112.73）：页面按原值显示，不做截断；只有 QC 的 `score` 按 0–100 夹取用于分数环。
5. **`act` 返回的 `project` 是快照对象**（不是路径）：页面只把 `state` 的 `project` 视为最新事实，`act` 完成后一律重新拉取 `state`。
6. **点击轨**：`audio/render-v1/click.wav` 只有带 `click` 渲染时才存在；音频元素 404 时整行收起（控制台会出现一条 404 网络记录，这是可选文件探测的预期现象）。`.wav` 不存在时母带 / 混音 / 总谱以外的播放器会尝试同名 `.mp3` 再判定失败。

---

## 五、状态与音效

- **状态来源**：单一全局 `S`（state 快照、qc、refine、plan/score 脏标记、步骤、忙碌、管线进度、播放器列表等）。任何写操作之后统一 `refreshState()` 并以服务端返回为准；`S.mediaEpoch` 在重新编曲 / 重新渲染后递增，用于让播放器失效并显示「来自旧编排」提示。
- **忙碌互斥**：`S.busy` 为真时所有主按钮禁用（`withBusy` 统一收口，`finally` 必然复位）；出片管线运行期间 `S.pipeline.running` 防止与单步按钮并发；同一时刻只允许一个 toast 组（最多 4 条）与一个播放器发声。
- **进度反馈**：不是靠假进度条——`/refine` 与出片管线用真实已用秒数（`0:07`）配合阶段文案（「正在让第 2 / 3 版完整编曲并体检…」）；步骤切换用 CSS 淡入与纸卡入场；质检分数环用 `stroke-dashoffset` 过渡 + `requestAnimationFrame` 数字滚动（约 0.7s）；`prefers-reduced-motion` 下全部关闭。
- **音效**：页面**不合成任何界面音效**（没有 WebAudio / 提示音），避免与试听互相干扰、也避免自动播放策略问题。所有「声音」来自用户点击后的真实 `<audio>` 试听；toast、徽章、分数环是视觉反馈。

---

## 六、离线、体积与安全

- **离线**：页面内 `http://` / `https://` 出现次数为 0；没有外部 `<script src>`、`@import`、外链字体、外链图片；`<link rel="icon" href="data:,">` 仅用于压掉 favicon 请求。字体全部使用系统本地栈。
- **体积**：单文件约 **180.7 KB**（180,697 字节，CSS 约 40KB + HTML 骨架约 30KB + JS 约 92KB + 中文文案）。比建议的 150KB 略大，主要是内联中文界面文案、帮助文本与 CSS；因为无外部请求，首次加载就是一次同源读盘，实际无网络成本。
- **安全**：无 `innerHTML`、无 `eval`、无 `new Function`、无 `document.write`；所有动态内容经 `h()`（`textContent`）或 `esc()` 写入；URL 参数只读 `project` 与 `#step-N`，且经 `URLSearchParams` / 正则校验；写回服务端的文本仅作为 JSON 字符串发送。
- **可访问性**：原生 `button` / `label` / `select` / `input`；步骤按钮 `aria-current="step"`；分段选择 `aria-pressed`；错误用 `role="alert"` / 结果卡 `role="status"`；`:focus-visible` 有 2px 琥珀描边；播放器有 `aria-label`；对比度以米白 / 暖灰对炭黑为主，弱文字仅用于辅助说明。键盘：`Tab` 顺序按 工具栏 → 步骤导航 → 主区 → 制作单；01 的 textarea 支持 `Ctrl/Cmd+Enter` 解析，快速新建输入框回车即创建，chips 输入框回车 / 逗号添加。

---

## 七、验证

### 端到端自动化

脚本：`test_studio_ui.py`（Windows + MSYS bash；以独立 `MUSIC_ROOT`、随机空闲端口启动 `python -m music_engine.server`，不占用默认端口）。

```bash
cd <测试脚本目录>
MUSIC_ROOT='<临时目录>/studio-root' MUSIC_TOKEN=testtok \
PYTHONUTF8=1 PYTHONIOENCODING=utf-8 \
python test_studio_ui.py
```

覆盖内容（与页面实际调用一致的真实主路径）：

1. `GET /studio` 200、`Content-Type: text/html; charset=utf-8`、关键标题文案、零 `http(s)://`、无外链 script/link、无 `@import`、无 `eval(`、无 `innerHTML`、不依赖浏览器存储。
2. `POST /v1/panel/state` 首屏字段（genres / voices / keys / meters / projects / project）。
3. `brief op=examples`（8 条）、`op=schema`。
4. `brief op=parse`（「想写一首夏日海边的复古 Citypop，110 BPM，C 大调，温暖怀旧」→ genre=citypop、bpm=110、key=C、modifiers 数组、warnings=[]）。
5. `brief op=validate` 非法 BPM 返回 `errors`。
6. `brief op=create {compose:false, bars:16}` → 工程路径；`state` 选中；bars / tempo / tracks / renders 结构。
7. `plan get`、`plan apply` 非法 YAML 返回 `ok:false`；`score get / status`。
8. `refine passes=2 focus=balanced` → 2 个 pass、winner 在 passes 中、standard 结构、耗时。
9. `act render → act mix → act master → qc` 真实出片（实测约 2.4s + 3.0s + 7.6s + 1.2s）；校验 `renders`、`qc.verdict/score/summary/checks`（16 条，每条 id/label/value/target/level/hint 齐全）、`report/qc.json` 落盘。
10. `GET /v1/panel/audio`：母带 RIFF、Range 206、混音 RIFF、6/6 分轨、缺失文件 404 JSON、点击轨探针。
11. 二次 state 与错误契约（未知工程、未知工程 refine、空文本 parse）。

最近一次运行结果：**STUDIO UI TEST OK（失败 0 项）**，退出码 0。完整日志见 `.tmp/ace/test/studio_ui_test.out`，服务器日志见 `.tmp/ace/test/studio_ui.log`。

### 真实浏览器截图与人工目检

用 `oil_ui_shoot` 对运行中的演示引擎（测试工程 `studio`：citypop 110 BPM / C / 16 小节，含母带与 QC 报告）截图。截图存于 `.tmp/ace/studio_evidence/`：

| 文件 | 视口 | 内容 |
| --- | --- | --- |
| `desktop_1440_step1.png` | 1440×900 | 01 构思（已选中工程、示例 chips、快速新建） |
| `desktop_1440_step2_full.png` | 1440×全页 | 02 规划（点击读取总谱 / 查看乐谱后的双编辑器与结果卡） |
| `desktop_1440_step3.png` | 1440×900 | 03 编曲（种子、版本数、侧重、主次按钮） |
| `desktop_1440_step4.png` | 1440×900 | 04 成片（质检运行中状态） |
| `desktop_1440_step4_full.png` | 1440×全页 | 04 成片（质检完成：100 分通过、16 项检查、母带/混音/分轨试听） |
| `mobile_390_step1.png` | 390×844 全页 | 移动端 01（导航横向滚动、表单单列、制作单落底） |
| `mobile_390_step2_full.png` | 390×844 全页 | 移动端 02（双编辑器上下堆叠） |
| `mobile_390_step4_full.png` | 390×844 全页 | 移动端 04（质检行两行堆叠、播放器列表） |

目检发现并已修正的可读性问题（第一轮 → 第二轮）：

1. 左侧步骤 02 副标题在 216px 窄栏里被省略号截断（「Plan / Score · 总谱与…」）→ 改为「Plan · 总谱与乐谱」，完整显示。
2. 制作单与 03 基线条里的「人声 · feiyu · 已填词」与标签「人声」重复，且在 03 条里把「词」挤到第二行 → 值改为「feiyu · 已填词」，单行放下。
3. 移动端 390 宽英雄区参数「City Pop / 都市流行」被 ellipsis 截断为「City Pop…」→ 移动端 `.hm-v` 允许两行完整显示。
4. 点击轨 `click.wav` 不存在时虽然播放器已隐藏，但列表仍残留一条点不开的「CLICK click.wav + 下载」→ 改为整行收起，并去掉对点击轨多余的 `.mp3` 回退（每个页面少一次 404 请求）。
5. 去掉 `html:focus-within{scroll-behavior:smooth}`（JS 里需要平滑滚动处仍显式 `behavior:'smooth'`），消除了自动化点击第一步时因页面平滑滚动导致的命中点偏移提示；修正后 02 的「读取总谱 → 查看乐谱」连续点击无警告、结果卡均正确出现。

已知的截图观感限制：`fullPage` 截图会把 `position: sticky` 的侧栏与制作单截在滚动停留的位置（`desktop_1440_step2_full.png` 左侧栏出现在页面中部），这是整页截图的拼接现象，不是视口内的真实布局；视口截图（`desktop_1440_step1/3/4.png`、`mobile_390_step1.png`）中布局正常。

---

## 八、已知限制

- **没有波形绘制 / 频谱图 / 钢琴卷帘**：试听是标准 `<audio>` 播放条（播放、进度、时间、下载），不会可视化波形；编曲细节仍要借助 `music_vocal_editor` 或导出的 MIDI/DAW 工程。
- **移动端只保证浏览、切步与基础操作可用**（390px 实测无横向溢出、按钮可点、代码框内横向滚动）；两栏代码编辑器在窄屏上下堆叠，长时间编辑总谱 / ABC 仍建议桌面端。
- **没有撤销栈**：plan / score 编辑器的「恢复自动和声」「退回自动编曲」需二次点击确认；保存失败时保留编辑器内文本。
- **制作单的质检环**只在 04 质检后填充（或进入 04 自动质检后），其它步骤里若尚未质检则显示「待质检」；不会在后台轮询引擎。
- **多标签页并发**：页面不持有服务端锁；若同时在两个标签页改同一工程，后保存者覆盖，刷新即可看到最新状态。
- **依赖引擎单线程同步等待**：`/v1/panel/refine`、`/act` 在极长工程（如 128 小节 × 5 版）上可能耗时较久，页面显示已用秒数但不支持中途取消（引擎暂未提供取消接口）。
- **字体**：完全依赖系统本地字体，不同机器上衬线标题的字形略有差异（Georgia / 宋体 / Noto Serif SC 回退）。
- **`/studio` 需要引擎路由在位**：本页只调用 `server.py` 中已实现的 `/v1/panel/*` 与 `/v1/panel/audio`；不修改 `server.py`、`index.js`、`compose.py`、`panel.py` 等任何引擎模块。

---

## 九、源文件与重建

开发用临时源（不入库，仅便于二次修改）：`studio_src/`（在插件开发目录中）

- `01_head.html`（`<head>` + 全部 CSS）
- `02_body.html`（语义化 HTML 骨架，含播放器 `<template>` 与 `#keyList` datalist）
- `03_app.js`（全部逻辑，IIFE，无依赖）
- `build_studio.py`（把三段拼成单文件，并在结束 `</style>` 前补少量布局补丁；同时写出 `studio.html` 到插件目录、`.tmp/ace/studio.html` 与供 `node --check` 的 `app_check.js`）

交付物只有一份：`engine/music_engine/studio.html`。修改后运行 `build_studio.py`，引擎每次请求 `/studio` 都从磁盘读文件，刷新浏览器即生效，无需重启。
