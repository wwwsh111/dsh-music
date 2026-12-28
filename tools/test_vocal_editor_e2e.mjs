// 虚拟歌手编辑器的真界面验收：用 Edge 的 DevTools 协议真的拖音符、拖音素分界、点曲线，
// 再从引擎那边核对谱面（vocal/score.json）是不是真改了，最后撤销复原。
//
// 用法（引擎要在跑，Edge 要在默认路径）：
//   node tools/test_vocal_editor_e2e.mjs                       # 默认取 MUSIC_PROJECT 或第一个工程
//   MUSIC_PROJECT=zuo MUSIC_PORT=18990 node tools/test_vocal_editor_e2e.mjs
//
// 依赖：Node 20+（内置 fetch / WebSocket）、本机 Edge、引擎 /v1/vocal/* 可用。
// 页面上的 window.__vocalTest 只有当地址带 ?test=1 时才挂出来，正常使用不暴露。
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const PORT = Number(process.env.MUSIC_PORT || 18990)
const PROJECT = process.env.MUSIC_PROJECT || ''
const EDGE = process.env.MUSIC_EDGE || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'
const CDP_PORT = Number(process.env.MUSIC_CDP_PORT || 9333)
const TOKEN = fs.readFileSync(path.join(os.homedir(), '.dsh', 'music', 'token'), 'utf8').trim()
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function call(method, url, body) {
  const r = await fetch(`http://127.0.0.1:${PORT}${url}`, {
    method,
    headers: { authorization: 'Bearer ' + TOKEN, 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  })
  const j = await r.json()
  if (!r.ok) throw new Error(`${url} ${r.status}: ${j.error || JSON.stringify(j).slice(0, 200)}`)
  return j
}
const score = async (proj) => (await call('GET', `/v1/vocal/score?project=${encodeURIComponent(proj)}`)).score
const op = (proj, payload) => call('POST', '/v1/vocal/score', { project: proj, ...payload })
const noteIn = async (proj, id) => (await score(proj)).notes.find((n) => n.id === id)

async function pickProject() {
  if (PROJECT) return PROJECT
  const list = await call('GET', '/v1/projects')
  const arr = list.projects || list.items || []
  const withScore = arr.find((p) => {
    const name = typeof p === 'string' ? p : (p.name || p.project)
    return fs.existsSync(path.join(os.homedir(), 'Music', 'dsh-music', name, 'vocal', 'score.json'))
  })
  const name = withScore && (typeof withScore === 'string' ? withScore : (withScore.name || withScore.project))
  if (!name) throw new Error('没找到带 vocal/score.json 的工程，先跑 music_vocal_score op=build')
  return name
}

const proj = await pickProject()
const URL_PAGE = `http://127.0.0.1:${PORT}/vocal/editor?project=${encodeURIComponent(proj)}&test=1`
const profile = path.join(os.tmpdir(), 'edge-cdp-vocal')
const proc = spawn(EDGE, [
  `--remote-debugging-port=${CDP_PORT}`, '--headless=new', '--disable-gpu', '--no-first-run',
  '--hide-scrollbars', `--user-data-dir=${profile}`, '--window-size=1600,1000', URL_PAGE,
], { stdio: 'ignore' })

let ws
let code = 1
try {
  let target = null
  for (let i = 0; i < 60; i++) {
    await sleep(300)
    try {
      const list = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`)).json()
      target = list.find((t) => t.type === 'page' && t.url.includes('/vocal/editor'))
      if (target) break
    } catch {}
  }
  if (!target) throw new Error('没找到编辑器页面（Edge 起不来？）')

  ws = new WebSocket(target.webSocketDebuggerUrl)
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej })
  let id = 0
  const pending = new Map()
  const errors = []
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data)
    if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
      errors.push(msg.params.args.map((a) => a.value || a.description).join(' ').slice(0, 240))
    }
    if (msg.method === 'Runtime.exceptionThrown') {
      const d = msg.params.exceptionDetails
      errors.push('EXC ' + String((d.exception && d.exception.description) || d.text).slice(0, 240))
    }
    if (msg.id && pending.has(msg.id)) {
      const { res, rej } = pending.get(msg.id)
      pending.delete(msg.id)
      msg.error ? rej(new Error(JSON.stringify(msg.error))) : res(msg.result)
    }
  }
  const send = (m, p = {}) => new Promise((res, rej) => {
    const mid = ++id
    pending.set(mid, { res, rej })
    ws.send(JSON.stringify({ id: mid, method: m, params: p }))
  })
  const evalJs = async (expr) => {
    const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true })
    if (r.exceptionDetails) {
      const d = r.exceptionDetails
      throw new Error('eval: ' + String((d.exception && (d.exception.description || d.exception.value)) || d.text)
        + ` (line ${d.lineNumber}, col ${d.columnNumber})`)
    }
    return r.result.value
  }
  const mouse = (type, x, y) => send('Input.dispatchMouseEvent', {
    type, x, y, button: 'left', buttons: type === 'mouseReleased' ? 0 : 1, clickCount: 1,
  })
  const drag = async (x0, y0, dx, dy, steps = 8) => {
    await mouse('mouseMoved', x0, y0)
    await sleep(100)
    await mouse('mousePressed', x0, y0)
    await sleep(100)
    for (let i = 1; i <= steps; i++) {
      await mouse('mouseMoved', x0 + (dx * i) / steps, y0 + (dy * i) / steps)
      await sleep(30)
    }
    await mouse('mouseReleased', x0 + dx, y0 + dy)
    await sleep(900)
  }

  await send('Runtime.enable')
  await send('Page.enable')
  await sleep(3500)
  if (!(await evalJs('!!window.__vocalTest'))) throw new Error('测试钩子没挂上（地址要带 ?test=1）')

  // 挑一个「当前视图里看得见、而且够宽」的音符块，再挑一个至少两个音素的
  const pick = JSON.parse(await evalJs(`(function(){
    var t=window.__vocalTest, ns=t.S.score.notes, a=null, b=null;
    var r=document.getElementById("roll").getBoundingClientRect();
    var ph=document.getElementById("phon").getBoundingClientRect();
    ns.forEach(function(n){
      var w = n.dur*t.S.view.pps, x = t.X(n.start);
      if(!a && w >= 12 && x > 70 && x + w < r.width - 40) a=n;
      if(!b && (n.phonemes||[]).length >= 2 && x > 70 && x + w < r.width - 40) b=n;
    });
    if(!a) throw new Error("视图里没有够宽的音符块");
    if(!b) throw new Error("没有两个音素以上的音");
    var out={note:a.id, phonNote:b.id, rowH:t.geo.rowH};
    var L=t.phLayout(b), b0=L.blocks[0];
    out.noteXY=[r.left+t.X(a.start)+Math.min(8,a.dur*t.S.view.pps*0.5), r.top+t.Ymidi(a.midi)+t.geo.rowH*0.5];
    out.phXY=[ph.left+b0.x+b0.w, ph.top+ph.height*0.5];
    out.phW=L.w;
    return JSON.stringify(out);
  })()`))

  const res = {}
  const nb = await noteIn(proj, pick.note)
  await drag(pick.noteXY[0], pick.noteXY[1], 72, -pick.rowH * 2)
  const na = await noteIn(proj, pick.note)
  res.drag = { note: pick.note, dStart: +(na.start - nb.start).toFixed(3), dMidi: na.midi - nb.midi }

  // 拖完音符之后版面变了，音素条坐标要重新算（别用拖动前的）
  const phPick = JSON.parse(await evalJs(`(function(){
    var t=window.__vocalTest, ns=t.S.score.notes, b=null;
    var r=document.getElementById("roll").getBoundingClientRect();
    var ph=document.getElementById("phon").getBoundingClientRect();
    ns.forEach(function(n){
      var w = n.dur*t.S.view.pps, x = t.X(n.start);
      if(b || (n.phonemes||[]).length < 2 || x < 70 || x + w > r.width - 40) return;
      if(n.id === ${JSON.stringify(pick.note)}) return;
      b = n;
    });
    if(!b) throw new Error("视图里没有带两个音素、且能拖的音符");
    var L=t.phLayout(b), b0=L.blocks[0];
    return JSON.stringify({note:b.id, xy:[ph.left+b0.x+b0.w, ph.top+ph.height*0.5], w:L.w});
  })()`))

  const pb = await noteIn(proj, phPick.note)
  await drag(phPick.xy[0], phPick.xy[1], phPick.w * 0.25, 0)
  const pa = await noteIn(proj, phPick.note)
  const ratio = (n) => +(n.phonemes[0].dur / n.dur).toFixed(3)
  const sum = (n) => +n.phonemes.reduce((s, p) => s + p.dur, 0).toFixed(4)
  res.phoneme = {
    note: phPick.note, before: ratio(pb), after: ratio(pa),
    sumOk: Math.abs(sum(pa) - +pa.dur.toFixed(4)) < 2e-3,
  }

  const g3 = JSON.parse(await evalJs(`(function(){
    var r=document.getElementById("curve").getBoundingClientRect();
    return JSON.stringify({x:r.left+240, y:r.top+90});
  })()`))
  const cvBefore = ((await score(proj)).curves || {}).pitch || []
  await mouse('mouseMoved', g3.x, g3.y)
  await sleep(80)
  await mouse('mousePressed', g3.x, g3.y)
  await sleep(80)
  await mouse('mouseReleased', g3.x, g3.y)
  await sleep(900)
  const cvAfter = ((await score(proj)).curves || {}).pitch || []
  res.curve = { before: cvBefore.length, after: cvAfter.length }

  // 撤销三次复原（拖音符 / 拖音素 / 加点各一步）
  for (let i = 0; i < 3; i++) await op(proj, { op: 'undo' })
  const n1 = await noteIn(proj, pick.note)
  const n2 = await noteIn(proj, phPick.note)
  const cvFinal = ((await score(proj)).curves || {}).pitch || []
  res.undo = {
    note: n1.start === nb.start && n1.midi === nb.midi,
    phoneme: Math.abs(ratio(n2) - ratio(pb)) < 0.01,
    curve: cvFinal.length === cvBefore.length,
  }
  res.consoleOk = errors.length === 0

  const pass = res.drag.dStart > 0.4 && res.drag.dMidi >= 1 && res.phoneme.sumOk
    && Math.abs(res.phoneme.after - res.phoneme.before) > 0.05
    && res.curve.after > res.curve.before
    && res.undo.note && res.undo.phoneme && res.undo.curve && res.consoleOk

  console.log(JSON.stringify({ project: proj, ...res }, null, 1))
  if (errors.length) console.log('[console 错误]', errors.slice(0, 4))
  console.log(pass ? 'UI E2E PASS' : 'UI E2E FAIL')
  code = pass ? 0 : 1
} catch (e) {
  console.error('ERROR', e.message || e)
  code = 2
} finally {
  try { ws && ws.close() } catch {}
  proc.kill()
  process.exit(code)
}
