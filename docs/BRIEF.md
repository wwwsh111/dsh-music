# dsh-music Brief 提示契约（v1.0）

> 目标：像 ACE Music v1 Flash 的「先计划，再生成」——用户用一句自然语言描述想做的歌，
> 系统先把它收敛成一份**可校验、可修改、可追溯**的结构化 Brief（制作规格），再建工程、
> 写总谱 plan.yaml、写 ABC 乐谱、自动编曲。规则引擎只做**契约校验 + 字段提取**，不假装
> 语义理解：解析不出来的字段留空，由 `brief_validate` 从曲风包补默认值并在 `warnings`
> 里标明「这是系统猜的」。

实现：`engine/music_engine/brief.py`　例库：`engine/assets/examples/*.json`
接口：工具 `music_brief`（`action`/`op` 均可）· HTTP `POST /v1/brief`、`POST /v1/panel/brief`

---

## 1. 在管线里的位置

```
自然语言 / 结构化字段
        │  brief_parse（启发式）  brief_validate（校验 + 默认值）
        ▼
     Brief（契约 v1.0）
        │  brief_create
        ▼
  工程 project.json（+ lyrics/lyrics.json）
        │  music_plan  → plan.yaml（可读可改的总谱：段落/和弦/歌词/速度/调性）
        │  music_score → ABC 乐谱（先写谱：和弦 + 主旋律 + 歌词音节，覆盖自动和声/旋律）
        │  music_compose（或 brief_create compose=true）
        ▼
  midi/*.mid + analysis/vocal-align.json + report
        │  music_render / music_mix / music_master
        ▼
      音频成片
```

Brief 是**入口层**，不替代 plan 与 score：

| 层 | 职责 | 与 Brief 的关系 |
| --- | --- | --- |
| Brief（本文件） | 把需求收敛成结构化制作规格，创建工程 | 写入 `project["brief"]`；`modifiers` 写入 `project["modifiers"]`；`voice/vocalStyle/language` 写入 `project["vocal"]`；`lyrics` 写入 `lyrics/lyrics.json`；`structure` 决定 `project["sections"]`；`seed` 写入 `project["seed"]` |
| plan.yaml | 可读可改的总谱：逐段和弦/能量/歌词行 | Brief 建好工程后用 `music_plan action=get` 导出；`plan["brief"]` 就是 `project["modifiers"]` 的拼接 |
| ABC 乐谱 | 先写符号乐谱，再渲染：和弦 + 主旋律 + 歌词音节 | 在 Brief 工程上用 `music_score` 写/改；compose 时乐谱覆盖自动和声与旋律 |
| 自动编曲 compose | 按工程段落/调性/拍速/曲风包生成 MIDI | `brief_create(compose=true)` 创建后立即调用真实 `compose(base, seed=...)` |

**优先级**：结构化字段 > 自然语言文本 > 曲风包默认值。`brief_create(text=..., brief={...})`
时先解析 `text`，再用传入的 `brief` 字典覆盖同名键（`modifiers` 以传入为准，不合并文本里的）。

---

## 2. 契约字段表

`brief_schema()` 返回的 `fields` 与此表一致。归一化后的 `brief` **固定包含全部 15 个契约字段**
（顺序如下）；`mood` 是输入别名，合并进 `modifiers` 后不再单独输出。

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `title` | string | 否 | 动态生成 | 歌名；缺省取 `theme` 前 16 字（去空白），没有主题则 `未命名-MMDD-HHMM` |
| `genre` | string enum | **是** | `citypop` | 15 个真实曲风 id：`acg` `cinematic` `citypop` `folk` `guofeng` `hiphop` `house` `kids` `lofi` `pop` `rnb` `rock` `synthwave` `trap` `vocalrock`；缺省/解析未命中 → `citypop` + warning |
| `bpm` | integer | 否 | 曲风包 bpm 区间中点（四舍五入） | 40–260；超出/非法报 error；解析文本时越界则夹取 + warning |
| `key` | string | 否 | 曲风包 `defaultKey`（或 `C`） | 如 `C` / `Am` / `F#m` / `Bb`；用 `util.parse_key` 校验；降号调保留 `Db/Eb/Gb/Ab/Bb` 拼写，其余按 `util.key_name` 标准形式（升号） |
| `meter` | string enum | 否 | `4/4` | `4/4` `3/4` `2/4` `6/8` `12/8` |
| `bars` | integer | 否 | 曲风默认 `structure` 的总小节；给了 `structure` 时 = 各段小节和 | 8–256；显式给 `bars` 且不给 `structure` 时，`create_project` 按曲风结构缩放到总小节数，Brief 再兜底校正确保 `sum(section.bars) == bars` |
| `modifiers` | string[] | 否 | `[]` | 情绪/风格修饰词，如 `["温暖","复古","夜晚"]`；写入 `project["modifiers"]`，被 `styles.make_profile` / `kit` 等按关键词读取（如「燃/热血/重/硬/冲」→ rock drive、「大合唱/开阔」→ anthem） |
| `mood` | string[] | 否 | `[]` | **输入别名**：字符串或数组，与 `modifiers` 合并去重（`modifiers` 在前），归一化后只保留 `modifiers` |
| `theme` | string | 否 | `""` | 主题/情绪/故事一句话（≤60 字） |
| `language` | string enum | 否 | `zh` | `zh` / `en` |
| `voice` | string enum | 否 | `feiyu` | 当前仅 `feiyu` |
| `vocalStyle` | string enum | 否 | `cute` | `cute` / `gentle` |
| `lyrics` | string | 否 | `""` | 整首歌词（可空行分段或 `[段名]` 标记）；创建时经 `lyrics.set_lyrics` 写入 `lyrics/lyrics.json` + `lyrics.txt` |
| `structure` | array&lt;object&gt; 或 null | 否 | `null` | `[{name, role, bars}]`；`role` 必须是 `intro/verse/prechorus/chorus/bridge/solo/outro` 之一（不认别名），`bars` 为正整数且总和 8–256；空数组 `[]` 视为未给（归一化为 `null`）；给定时 Brief 按它重建 `project["sections"]`（`id=role+序号`、`startBar` 累加、`chords` 按曲风包 `progressions[i % n]` 循环填充、`energy` 用 project.py 同款映射：intro .25 / verse .5 / prechorus .65 / chorus .9 / bridge .55 / solo .7 / outro .3 / 其它 .6）；同时显式给 `bars` 且不一致 → error |
| `notes` | string | 否 | `""` | 编曲/制作备注（自由文本，不参与规则解析） |
| `seed` | integer | 否 | `null` | 编曲随机种子；`brief_create(seed=...)` 参数优先于 `brief.seed` |

**未知键**：`brief_validate` 不报错，写入 `warnings`（`忽略未知字段：xxx`）并剔除。
`warnings` / `parseNotes` 是 `brief_parse` 的元信息，校验时静默忽略。

**校验失败（`ok=false`）的情况**：未知 `genre`（错误里给 `difflib` 最近 id 建议）、`bpm` 非法/非整数/越界、
无法识别的 `key`、不支持的 `meter`、`bars` 非法/越界、`structure` 非数组或元素不合法或总和超出 8–256
或与 `bars` 冲突（空数组 `[]` 视为未给，不报错）、`language`/`voice`/`vocalStyle` 不在枚举、
`modifiers`/`mood` 不是字符串或数组、或元素不是字符串（纯数字元素会转成字符串）、`seed` 非整数、
`title/theme/lyrics/notes` 非字符串。校验失败时 `brief` 仍返回按已有输入尽量归一化的结果。

**默认值 warning**：未给 `genre` → 默认 `citypop`；未给 `bpm` → 曲风包中点；未给 `key` → 曲风包
`defaultKey`；未给 `bars`（且无 `structure`）→ 曲风默认结构总小节数。这些都会在 `warnings` 里写明。

---

## 3. 自然语言 → 结构化字段映射

`brief_parse(text)` 是**规则启发式**，返回只含已解析字段的候选 brief，另附：
- `warnings: [str]`：默认曲风、相对速度推断、BPM/小节夹取、不支持的拍号等；
- `parseNotes: dict`：`genreHits`（命中的曲风候选）、`genreCandidates`（多曲风命中时）、
  `bpmSource`（`explicit`/`relative`）、`lyricsChars` 等调试信息。

解析前先拆出 `歌词：/词：/lyrics:` 之后的整段作为 `lyrics`；**歌词正文不参与**曲风、BPM、
调性、拍号、小节、情绪词、主题的解析（避免歌词里的「摇滚」「雨夜」污染 prompt 字段）。
其余字段都在剩余 prompt 文本上解析。

### 3.1 曲风别名表（大小写不敏感）

| 曲风 id | 触发词 |
| --- | --- |
| `citypop` | 城市流行、都市流行、都市、复古流行、citypop、city pop |
| `guofeng` | 国风、古风、民乐、戏腔、中国风、guofeng |
| `lofi` | lo-fi、lofi、lo fi、学习、助眠、白噪音、自习 |
| `rock` | 摇滚、rock、乐队 |
| `synthwave` | 合成器、赛博、复古未来、synthwave、synth wave、80年代、80 年代、八十年代、80s |
| `hiphop` | 说唱、嘻哈、rap、hiphop、hip-hop、hip hop、饶舌、boombap、boom bap |
| `folk` | 民谣、folk、木吉他、原声吉他、acoustic |
| `acg` | 动漫、acg、二次元、宅、anime、动画 |
| `cinematic` | 电影、史诗、配乐、cinematic、管弦、原声带、soundtrack、orchestral |
| `house` | house、舞曲、浩室、电子舞曲 |
| `kids` | kids、儿歌、童谣、儿童 |
| `rnb` | R&B、rnb、r & b、节奏布鲁斯、rhythm and blues |
| `trap` | trap、陷阱说唱 |
| `pop` | 抒情、流行、pop、华语、ballad、pop music |
| `vocalrock` | vocalrock、vocal rock、燃系、燃系摇滚、热血摇滚、燃摇滚 |

匹配规则：
- 英文/含空格的关键词按**词边界**匹配（`citypop` 里的 `pop` 不会命中 pop；`trap` 里的 `rap` 不会命中 hiphop）；
- 多个曲风同时命中时：**最长关键词优先**；长度并列时 **pop 优先**（如「流行摇滚」→ `pop`，
  「城市流行」→ `citypop`，因为 `城市流行` 4 字 > `流行` 2 字；「热血摇滚」→ `vocalrock`，4 字 > `摇滚` 2 字）；
- 仍未命中 → 用 `citypop` 并在 `warnings` 说明「未识别出曲风，已默认使用 citypop」。
- 解析命中多曲风时 `parseNotes.genreCandidates` 记录候选，但只有未命中才产 warning。

### 3.2 BPM

显式写法（任一命中，取最先匹配的写法）：
- `110 BPM` / `110bpm` / `110 拍/分钟`
- `bpm 110` / `bpm: 110`
- `速度110` / `速度 76` / `速度：96` / `速度是 100`
- `每分钟110拍`
- 小数四舍五入取整；低于 40 夹到 40、高于 260 夹到 260，并写 warning。

相对速度词（无显式数字时）：

| 文本 | 推断 BPM |
| --- | --- |
| 很慢 | 65 |
| 慢（不匹配「浪漫/傲慢」） | 75 |
| 偏慢 | 80 |
| 中速 / 中板 | 100 |
| 偏快 / 较快 | 120 |
| 快（不匹配「快乐/快活/轻快…」） | 130 |

相对推断一定写 warning：`未指定具体 BPM，已按「慢」推断为 75`。都没命中则解析结果不含 `bpm`，
由 `brief_validate` 用曲风包中点补默认并写 warning。

### 3.3 调性

按以下顺序尝试，命中即止；每步结果都过 `util.parse_key` 校验后归一化：

1. 中文升降号 + 字母：`升C` / `升C大调` / `升F小调` / `降B` / `降B大调` / `降E小调` → `C#` / `C#` / `F#m` / `Bb` / `Bb` / `Ebm`
2. 字母 + `大调/小调/调`：`C大调`→`C`、`A小调`→`Am`、`F#m调`→`F#m`、`Bb调`→`Bb`
3. 英文：`C major`→`C`、`A minor`→`Am`
4. 标签：`key: Am`、`key=F#m`、`调性：F#m`、`调号：Bb`
5. 独立的带小调/色彩后缀写法（区分大小写）：`Am`、`F#m`、`Bbmaj7`→`Bb`、`C#m7`→`C#m`、`G7`→`G`

**不会**把普通英文单词里的单个大写字母（如 `R&B` 的 `B`、`A song` 的 `A`）当调性。
无法解析或没出现 → 解析结果不含 `key`（不猜），由 validate 取曲风包 `defaultKey` 并 warning。

### 3.4 拍号、小节、语言、音色、演唱风格

- **拍号**：`3/4拍`、`6/8`、`4/4` 等（分子 1–2 位、分母 1 位，且必须在 `4/4,3/4,2/4,6/8,12/8` 内）；
  中文 `三拍子`→`3/4`、`四拍子`→`4/4`、`二拍子`→`2/4`、`六拍子`→`6/8`、`十二拍子`→`12/8`，
  `华尔兹/waltz`→`3/4`。命中不在枚举内的 `7/8拍` 会 warning「不支持的拍号」并忽略（不填）。
  注意 `80/90年代` 这类写法不会被误认成拍号。
- **小节**：`32小节`、`16 bars`、`16 小节`、`小节数: 32`、`bars: 16`；夹到 8–256 并 warning。
  「每小节 4 拍」不会被误认（必须数字在小节前，或`小节/bars` 后带冒号）。
- **语言**：含 `英文歌词/英文/英语/English` → `en`；整段没有中文字符但有拉丁字母（纯英文 prompt）
  → `en`；否则 `zh`。永远输出 `language`（默认 `zh`），不会省略。
- **voice**：目前固定 `feiyu`（总会输出）。
- **vocalStyle**：文本含 `温柔/抒情/治愈/轻`（或英文 gentle/soft/tender）→ `gentle`，否则 `cute`（总会输出）。

### 3.5 情绪/氛围词 → modifiers

按**词表固定顺序**输出（与出现位置无关），去重；命中规则（正则）：

`温暖`(温暖/温馨/暖意/暖心/warm)、`治愈`(治愈/疗愈/healing)、`复古`(复古/retro)、`怀旧`(怀旧/回忆/怀念/nostalg)、
`浪漫`、`甜蜜`、`清新`(清新/清爽/清澈/fresh)、`轻快`(轻快/欢快/upbeat)、`安静`(安静/宁静/静谧/quiet/calm)、
`慵懒`(慵懒/懒散/松弛/laid-back/lazy)、`自由`(自由/自在)、`青春`(青春/少年/校园/操场/学生时代/年轻)、
`励志`(励志/加油/打气/梦想/追梦/奋斗/拼搏/inspiring)、`热血`、`燃`、`热情`(热情/热烈)、
`悲伤`(悲伤/伤感/难过/忧伤/伤心/sad)、`失恋`(失恋/分手)、`孤独`(孤独/孤单/寂寞/lonely)、
`思念`(思念/想念/牵挂/想家)、`毕业`、`冬日`(冬日/冬天/冬季/寒冬/初雪/下雪/雪夜)、`圣诞`、
`夏`(夏天/夏日/夏季/盛夏/初夏/夏夜/夏)、`雨`、`海`(海边/大海/海浪/海风/海岸/海滩/看海/海面/海水/海)、
`夜晚`(夜晚/深夜/午夜/夜景/夜色/夜空/雨夜/月夜/月色/月光/月亮/夜行/夏夜/冬夜/夜里/今晚/昨夜/星夜/彻夜/熬夜/夜，排除夜店/夜市/夜宵)、
`城市`(城市/都市/街道/街头)、`霓虹`(霓虹/neon)、`夜店`(夜店/酒吧/派对/club)、`舞池`(舞池/跳舞/蹦迪/disco/舞蹈)、
`赛博`(赛博/cyber)、`迷幻`(迷幻/梦幻/朦胧/psychedelic/dreamy)、`星空`(星空/繁星/银河/星辰)、
`黄昏`(黄昏/傍晚/夕阳/日落/晚霞)、`清晨`(清晨/早晨/黎明/日出)。

文本没命中任何情绪词时，解析结果不含 `modifiers`（validate 归一化为 `[]`）。

### 3.6 title / theme / lyrics

- **title**：优先 `《…》`；其次 `歌名/名字/曲名/标题` + `叫/是/为/：` 或 `名叫/叫做/名为`；
  英文 `title: ...`。标题尾部粘连的 `110bpm`、`速度…`、`32小节` 等规格词会被切掉。
- **theme**：优先 `主题：…` / `主题是…`（排除「主题曲」），其次 `关于…`，再次 `讲述/讲的是/描写/描绘/表达…`，
  捕获到下一个逗号/句号/分号/问号/叹号/换行为止；去掉开头「请帮我写一首…」和结尾「的歌/的歌曲/的民谣/的儿歌…」。
  都没有则回退到整段 prompt 的第一句（压空白、去开头「写一首/来一首…」），最多 60 字。
- **lyrics**：匹配 `歌词：`/`歌词:`/`词：`（排除「作词：/填词：/写词：」）/`lyrics:`，其后的**整段文本**即
  `lyrics`（保留换行与 `[段名]`）；prompt 其它字段只从它之前的文本解析。

---

## 4. 例库（`engine/assets/examples/*.json`）

每个 JSON：`{"id","title","description","tags":[...],"text":"60–160 字中文自然语言提示","brief":{...}}`。
`brief` 都通过 `brief_validate`；`text` 用 `brief_parse` 能得到与 `brief` 一致的 genre/bpm/key/meter/bars/
modifiers/theme/language/voice/vocalStyle（`brief.notes` 是例库补充的制作备注，不来自解析）。

| id | 标题 | 曲风 | BPM | 调 | 拍号 | 小节 | 主题 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `citypop-summer` | 夏日海边的城市流行 | citypop | 110 | C | 4/4 | 32 | 夏日海边兜风（复古/温暖/清音吉他+电钢） |
| `guofeng-moonlit` | 月夜思念·戏腔古风 | guofeng | 76 | Am | 4/4 | 32 | 月夜思念（戏腔/古筝/笛子/弦乐） |
| `lofi-rainy-study` | 雨夜自习 Lo-Fi | lofi | 78 | C | 4/4 | 24 | 雨夜自习（助眠/慵懒/黑胶底噪） |
| `rock-youth` | 青春和毕业·热血摇滚 | rock | 132 | E | 4/4 | 48 | 青春和毕业（双吉他失真/大合唱） |
| `synthwave-neon` | 霓虹夜行 Synthwave | synthwave | 100 | F#m | 4/4 | 40 | 霓虹夜行（80 年代/复古未来/午夜城市） |
| `hiphop-city` | 夜晚街道·城市说唱 | hiphop | 90 | Am | 4/4 | 32 | 夜晚的街道和没说完的梦想（Boom Bap） |
| `folk-woodguitar` | 自由和远方·木吉他民谣 | folk | 82 | G | 3/4 | 24 | 自由和远方（木吉他弹唱/口琴） |
| `kids-bunny` | 小兔子找朋友·儿歌 | kids | 108 | C | 4/4 | 16 | 小兔子找朋友（木琴/口哨/拍手） |

例库函数：
- `brief_examples()` → 摘要列表 `[{id,title,description,genre,bpm,key,tags,text}]`（按文件名排序）
- `brief_example(id)` → 完整 JSON 对象（`{id,title,description,tags,text,brief}`）；id 不存在 raise `ValueError`

---

## 5. 用法

### 5.1 工具 `music_brief` / HTTP `POST /v1/brief`

`action`（或 `op`）取值：`schema`（默认）、`parse`、`validate`、`create`、`examples`、`getExample`/`example`。

```jsonc
// 看契约与例库 id
{"action": "schema"}
// 只解析，不建工程：返回 {ok, brief, warnings, text}
{"action": "parse", "text": "城市流行 110bpm C大调 4/4 32小节 轻快 主题：雨夜便利店"}
// 校验（接受 brief 对象或 text）；ok=false 时 errors 给原因，不抛异常
{"action": "validate", "text": "写一首民谣，速度 70，A小调，16小节"}
{"action": "validate", "brief": {"genre": "citipop", "bpm": 999}}
// 列例库 / 取单条示例
{"action": "examples"}
{"action": "getExample", "id": "citypop-summer"}
// 按文本建工程（可附带 brief 覆盖键），compose=true 立即编曲
{"action": "create", "text": "写一首雨夜学习助眠的 lo-fi，速度 78，C大调，24小节", "name": "lofi-night", "compose": false, "seed": 7}
{"action": "create", "brief": {"genre": "pop", "bpm": 112, "key": "C", "bars": 32, "modifiers": ["温暖", "复古"], "structure": [{"role": "intro", "bars": 4}, {"role": "verse", "bars": 8}, {"role": "chorus", "bars": 12}, {"role": "outro", "bars": 8}]}, "compose": true}
```

`create` 成功返回：

```json
{
  "ok": true,
  "project": "<MUSIC_ROOT>/<slug>",
  "brief": { "...": "归一化后的 15 个契约字段" },
  "composed": true,
  "compose": {"ok": true, "written": {"drums": 358, "bass": 96}, "vocalNotes": 0, "harmonyNotes": 0, "durationSec": 73.85, "standard": {}, "score": {}},
  "note": "已创建：雨夜自习（lofi · 78 BPM · C）",
  "next": ["用 music_plan action=get 查看/微调总谱与歌词", "用 music_score 写/改 ABC 乐谱，用 music_render 渲染试听"],
  "warnings": []
}
```

`compose` 字段是压缩摘要（`written` 只保留每轨音符数）；`compose=false` 时 `composed=false`、`compose=null`。
`compose=true` 若编曲抛异常：工程保留在磁盘，错误以 `ValueError` 向上抛出（不吞异常）。
校验失败：`ValueError("Brief 校验失败：…")`；未知 op：`ValueError("不认识的 brief op：…")`；
`parse` 空文本 / `getExample` 缺 id / 找不到示例 / 未知 op 都 raise `ValueError`。

### 5.2 Python API

```python
from music_engine import brief as B

schema = B.brief_schema()
parsed = B.brief_parse("写一首古风戏腔，速度 76，A小调，三拍子，16小节，要温柔治愈")
valid = B.brief_validate(parsed)          # dict 或 str 都行
assert valid["ok"]
res = B.brief_create(brief=valid["brief"], name="guofeng-demo", seed=42, compose=False)
res2 = B.brief_create(text="写一首民谣，速度 100，C大调，歌词：\n[verse]\n雨落在便利店的窗\n灯光把夜色拉长", compose=True)
ex = B.brief_example("citypop-summer")
```

### 5.3 建工程时具体写了什么

`brief_create` 调 `project.create_project(name=name or brief.title, genre=…, bpm=…, key=…, bars=…, meter=…)` 后：

1. **sections**：brief 带 `structure` → 按它重建（`id=role+序号`，`startBar` 累加，`chords` 循环曲风包
   `progressions`，`energy` 同 project.py 映射）；否则检查 `sum(section.bars)` 是否等于 `brief.bars`，
   不等时调整末段/向前借小节并重算 `startBar` 与 `chords`，保证显式 `bars` 生效。
2. `project["modifiers"] = brief["modifiers"]`
3. `project["vocal"]["voice"] / ["style"] / ["language"]` ← `voice` / `vocalStyle` / `language`
4. `project["seed"]` ← 参数 `seed`（优先）或 `brief["seed"]`
5. `project["brief"] = {"version": "1.0", ...归一化 brief, "sourceText": text or ""}`
6. `lyrics` 非空 → `lyrics.set_lyrics(base, lyrics, bpm=…, meter=…)` 写 `lyrics/lyrics.json` 与
   `lyrics/lyrics.txt`；写回 `lyrics.json` 的 `language`；歌词校验 warnings 合并进返回 `warnings`；
   写入抛异常记 `歌词写入失败：…` warning（不静默失败）。
   `note` 里的标题取工程实际标题（`name` 参数优先于 `brief.title`）；返回的 `warnings` 是解析 warning + 校验 warning + 歌词 warning 去重后的合并列表。
7. `save_project(base, project)`；`compose=true` 再调 `compose.compose(base, seed=生效seed)`。

---

## 6. 已知限制

- **规则启发式，不是语义理解**：只识别第 3 节列出的别名/句式；未覆盖的说法会落入默认值并提示 warning。
  不解析 `structure`、`notes`、`seed`（这些只能通过结构化 brief 传入）；不识别「A 段/B 段」自然语言段落表。
- 曲风缺省是 `citypop`；「都市」同时是 citypop 别名和 `城市` modifier 的触发词，会让 `modifiers` 带上 `城市`。
- 情绪词表按固定词表顺序输出；同义词归并到表中 token（如「月夜」→`夜晚`、「梦想」→`励志`）。
- 降号调在 Brief 中保留 `Bb/Eb/Ab/Db/Gb` 拼写，但工程 `project["key"]` 仍按 `util.parse_key` 存 `tonic`（升号等音，如 `Bb`→`A#`），与现有引擎一致。
- `bars` 与 `structure` 同时给出且不一致时直接报 error（不猜以谁为准）；`structure` 的 role 必须是 7 个 canonical 名，不接受别名/中文段名（可先经 `roles.canon_role` 自行归一）。
- `create_project` 自身的缩放规则对任意 `bars` 可能留下非 4 倍数末段；Brief 只兜底保证 `sum(section.bars) == bars`。
- `voice` 枚举目前只有 `feiyu`；`vocalStyle` 只有 `cute/gentle`（引擎现有值）。
- `brief_create(compose=true)` 只跑编曲（MIDI/人声对齐），**不自动渲染音频**；渲染仍用 `music_render`。
- 不修改 `project.json` 的 `title` 之外字段（`title` 由 `create_project` 按 `name or brief.title` 设定）。
