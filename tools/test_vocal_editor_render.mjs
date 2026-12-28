// 点界面上的「预览」按钮，走完 UI→渲染→播放→报告卡 的链路，并截图存档。
// 用法：node tools/test_vocal_editor_render.mjs [工程名]
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const PORT = Number(process.env.MUSIC_PORT || 18990)
const PROJECT = process.argv[2] || process.env.MUSIC_PROJECT || 'vocaledit-demo'
const EDGE = process.env.MUSIC_EDGE || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'
const CDP_PORT = Number(process.env.MUSIC_CDP_PORT || 9334)
const OUT = process.env.MUSIC_SHOT || path.join(process.cwd(), 'docs', 'vocal-editor-report.png')
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const URL_PAGE = `http://127.0.0.1:${PORT}/vocal/editor?project=${encodeURIComponent(PROJECT)}&test=1`
const profile = path.join(os.tmpdir(), 'edge-cdp-render')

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
  if (!target) throw new Error('没找到编辑器页面')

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
    if (r.exceptionDetails) throw new Error('eval: ' + String(r.exceptionDetails.text))
    return r.result.value
  }

  await send('Runtime.enable')
  await send('Page.enable')
  await sleep(3500)

  // 真点「预览」按钮（不是直接打接口）
  const btn = JSON.parse(await evalJs(`(function(){
    var b=document.getElementById("btnPreview").getBoundingClientRect();
    return JSON.stringify({x:b.left+b.width/2, y:b.top+b.height/2});
  })()`))
  console.log('[按钮]', JSON.stringify(btn))
  await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: btn.x, y: btn.y, button: 'left', buttons: 1, clickCount: 1 })
  await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: btn.x, y: btn.y, button: 'left', buttons: 0, clickCount: 1 })

  // 等报告卡出现（预览只渲第一句，几秒）
  let shown = false
  for (let i = 0; i < 120; i++) {
    await sleep(500)
    shown = await evalJs(`document.getElementById("reportCard").classList.contains("show")`)
    if (shown) break
  }
  const report = await evalJs(`document.getElementById("reportCard").innerText`)
  // 播放器是 new Audio()，不在 DOM 里，只能从页面状态读
  const audioSrc = await evalJs(`(function(){
    var s=window.__vocalTest && window.__vocalTest.S;
    return (s && s.audio && s.audio.src) || (s && s.audioFile) || "";
  })()`)
  // 真去把这个 URL 拿一遍，确认有字节（不然"能播"只是嘴上说）
  let audioBytes = 0
  try {
    const r = await fetch(audioSrc)
    audioBytes = Number(r.headers.get('content-length') || 0)
    if (!audioBytes) audioBytes = (await r.arrayBuffer()).byteLength
    console.log('[音频 HTTP]', r.status, audioBytes + ' B')
  } catch (e) {
    console.log('[音频 HTTP] 取不到:', e.message)
  }
  console.log('[报告卡]\n' + String(report).slice(0, 700))
  console.log('[音频]', String(audioSrc).slice(0, 160))

  const shot = await send('Page.captureScreenshot', { format: 'png' })
  fs.writeFileSync(OUT, Buffer.from(shot.data, 'base64'))
  console.log('[截图]', OUT, fs.statSync(OUT).size + ' B')
  console.log('[console 错误]', errors.length ? errors.slice(0, 3) : '无')

  const ok = shown && /pitchCents/.test(String(report)) && /vocal-edit/.test(String(audioSrc))
    && audioBytes > 10000 && errors.length === 0
  console.log(ok ? 'UI RENDER PASS' : 'UI RENDER FAIL')
  code = ok ? 0 : 1
} catch (e) {
  console.error('ERROR', e.message || e)
  code = 2
} finally {
  try { ws && ws.close() } catch {}
  proc.kill()
  process.exit(code)
}
