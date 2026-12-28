"""把工程交给 Synthesizer V 渲染干声（Sharp / Studio 2 Pro 同一条线）。

为什么是「半自动」：
官方脚本手册只提供音符/分组/参数/轨道/播放/对话框，没有渲染或导出音频；
官方论坛也确认 rendering can only be triggered via the GUI。声库 voice.nofs 是
厂商私有加密格式，本引擎不读、不解密（license.txt 禁止反向工程）。

所以这里做的是：导出 .svp（渲染面板的目录/文件名已填好）→ 拉起编辑器 →
用 scripts/synthv-drive.ps1 尽力点开渲染面板并点「导出为文件」→ 轮询 WAV。
点不到就返回 needManual，让调用方提示用户手动点一下，再跑 import。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import tunefile, voicebanks

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "scripts" / "synthv-drive.ps1"

APP_CANDIDATES = [
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Synthesizer V Sharp" / "synthv-sharp.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Synthesizer V Studio 2 Pro" / "synthv-studio.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Synthesizer V Studio Pro" / "synthv-studio.exe",
]


def find_app() -> Path | None:
    for p in APP_CANDIDATES:
        if p.is_file():
            return p
    return None


def is_running() -> bool:
    # Sharp 的界面进程叫 svs0.dat（不是 synthv-sharp.exe，那个只是启动器）
    for image in ("synthv-sharp.exe", "svs0.dat", "synthv-studio.exe"):
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout or ""
        except Exception:
            continue
        if image.lower() in out.lower():
            return True
    return False


def banks() -> list[dict]:
    try:
        report = voicebanks.scan()
    except Exception:
        return []
    return [b for b in report.get("found", []) if b.get("kind") == "synthv-voicebank"]


def status() -> dict:
    app = find_app()
    found = banks()
    return {
        "ok": True,
        "app": str(app) if app else None,
        "appFound": bool(app),
        "running": is_running(),
        "banks": [b.get("name") for b in found],
        "bankCount": len(found),
        "driver": str(DRIVER),
        "driverReady": DRIVER.is_file(),
        "vst3": _vst3(),
        "note": "渲染只能由编辑器 GUI 触发；本插件负责导出 .svp、填好渲染面板、等 WAV。"
                "点按钮靠 scripts/synthv-drive.ps1，点不到会提示手动点一次。",
    }


def _vst3() -> list[str]:
    root = Path(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files")) / "VST3"
    if not root.is_dir():
        return []
    try:
        return [p.name for p in root.glob("*ynth*V*.vst3")]
    except OSError:
        return []


def _wav_info(path: Path) -> dict:
    try:
        import soundfile as sf
        info = sf.info(str(path))
        return {"seconds": round(float(info.duration), 2), "sampleRate": info.samplerate,
                "channels": info.channels}
    except Exception:
        return {}


def render(project_path, out_dir=None, timeout=240, auto_click=True, app=None,
           params="auto") -> dict:
    base = Path(project_path)
    if not (base / "project.json").is_file():
        base = base.parent
    out = Path(out_dir) if out_dir else (base / "export" / "synthv")
    out.mkdir(parents=True, exist_ok=True)
    svp = out / f"{base.name}.svp"

    exported = tunefile.export_svp(
        base, out=svp,
        destination=str(out).rstrip("\\/") + os.sep,
        filename=base.name,
        render=True,
        params=params,
    )
    tuning = {
        "params": exported.get("params"),
        "paramSource": exported.get("paramSource"),
    }
    tuning = {k: v for k, v in tuning.items() if v}

    found_app = Path(app) if app else find_app()
    if not auto_click:
        return {
            "ok": True, "svp": str(svp), "wav": None, "autoClicked": False, **tuning,
            "next": f"在 Synthesizer V 里打开 {svp.name}，调教曲线已经写进去了（直接改），"
                    f"渲染面板已填好，点「导出为文件」；"
                    f"然后跑 music_vocals mode=import source=<WAV>。",
        }
    if not DRIVER.is_file():
        return {"ok": False, "svp": str(svp), **tuning, "error": f"缺少驱动脚本：{DRIVER}"}
    if not found_app:
        return {"ok": False, "svp": str(svp), **tuning,
                "error": "没找到 Synthesizer V 安装目录"}

    cmd = [
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(DRIVER),
        "-Svp", str(svp), "-OutDir", str(out),
        "-App", str(found_app), "-TimeoutSec", str(int(timeout)),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=timeout + 120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "svp": str(svp),
                "error": f"驱动脚本超过 {timeout + 120} 秒没返回", "needManual": True}

    # 不能传 text=True：Windows 默认按 GBK 解码，PowerShell 输出的 UTF-8 中文会抛
    # UnicodeDecodeError，结果 stdout 变 None，看起来像「驱动脚本无输出」。
    out_text = (proc.stdout or b"").decode("utf-8", "replace")
    err_text = (proc.stderr or b"").decode("utf-8", "replace")

    payload = None
    for line in reversed(out_text.lstrip("\ufeff").strip().splitlines()):
        line = line.strip()
        start = line.find("{")
        if start < 0:
            continue
        try:
            payload = json.loads(line[start:])
            break
        except ValueError:
            continue
    if payload is None:
        detail = (err_text or out_text).strip()[:400]
        payload = {
            "ok": False,
            "error": detail or f"驱动脚本无输出（rc={proc.returncode}）",
            "needManual": True,
        }

    result = {
        "ok": bool(payload.get("ok")),
        "svp": str(svp),
        "outDir": str(out),
        "autoClicked": bool(payload.get("ok")),
        "wav": payload.get("wav"),
        "needManual": bool(payload.get("needManual")),
        **tuning,
    }
    if payload.get("error"):
        result["error"] = payload["error"]
    if result["wav"]:
        result["audio"] = _wav_info(Path(result["wav"]))
        result["next"] = ("把 WAV 导回工程：music_vocals mode=import source=<wav> label=<声库名>，"
                          "再跑 music_tune / music_vocal_finish。")
    elif result["needManual"]:
        result["next"] = ("请在那个窗口里点右侧 ↗ 打开渲染面板 → 点「导出为文件」，"
                          f"文件会落在 {out}；然后再跑 music_synthv action=collect 收结果。")
    return result


def collect(project_path, out_dir=None) -> dict:
    """不驱动 GUI，只看输出目录里有没有新 WAV，并把它登记回工程。"""
    base = Path(project_path)
    if not (base / "project.json").is_file():
        base = base.parent
    out = Path(out_dir) if out_dir else (base / "export" / "synthv")
    if not out.is_dir():
        return {"ok": False, "error": f"没有这个目录：{out}"}
    wavs = sorted(out.glob("*_MixDown.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not wavs:
        return {"ok": False, "error": f"{out} 里还没有 *_MixDown.wav"}
    wav = wavs[0]
    dest_dir = base / "audio" / "vocal"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "vocal-synthv.wav"
    if wav.resolve() != dest.resolve():
        shutil.copy2(wav, dest)
    info = _wav_info(dest)
    return {"ok": True, "wav": str(dest), "from": str(wav), "audio": info,
            "next": "music_vocals mode=import source=<wav>（或直接 music_tune）接着做语调教/调教。"}
