"""点击轨（metronome）：给练唱、对拍、录真乐器用。

DAW 里这是最基础的一条轨，这里单独生成一个 wav，不改工程里的 MIDI，
也不进混音——它只是「参照」，混进成品会毁掉歌曲。
"""

from pathlib import Path

import numpy as np

from . import dsp
from .project import beats_per_bar, load_project


def make_click(sr=48000, bpm=120.0, beats_per_bar=4.0, bars=4, count_in_bars=0,
               accent_hz=1600.0, beat_hz=1000.0, gain_db=-12.0):
    """生成一段点击：第 1 拍高音（重拍），其余拍低音。

    count_in_bars 是前置空拍小节数（整首从第 1 小节开始前先数几小节），
    返回 (data, seconds, beats)，data 为 float32 立体声 (n, 2)。
    """
    bpm = max(20.0, float(bpm or 120.0))
    bpb = max(1.0, float(beats_per_bar or 4.0))
    total_bars = max(1, int(bars)) + max(0, int(count_in_bars))
    sec_per_beat = 60.0 / bpm
    seconds = total_bars * bpb * sec_per_beat
    n = max(1, int(round(seconds * sr)))
    out = np.zeros((n, 2), dtype="float32")
    amp = float(10.0 ** (float(gain_db) / 20.0))
    dur = min(0.035, sec_per_beat * 0.5)
    m = max(8, int(round(dur * sr)))
    t = np.arange(m, dtype="float64") / sr
    env = np.exp(-t * (90.0 if m > 0 else 1.0))
    for b in range(total_bars * int(round(bpb))):
        bar = b // int(round(bpb))
        beat = b % int(round(bpb))
        f = accent_hz if beat == 0 else beat_hz
        # 前置数拍用更闷的音色，进正片前能听出「这里开始」
        if bar < int(count_in_bars):
            f *= 0.75
        pos = int(round((b * sec_per_beat) * sr))
        if pos >= n:
            break
        end = min(n, pos + m)
        tone = np.sin(2 * np.pi * f * t[:end - pos]) * env[:end - pos] * amp
        out[pos:end, 0] += tone
        out[pos:end, 1] += tone
    return out, round(seconds, 3), total_bars * int(round(bpb))


def write(project_path, sr=48000, count_in_bars=1, gain_db=-12.0):
    """写 <project>/audio/render-v1/click.wav，返回路径与参数。"""
    project = load_project(project_path)
    base = Path(project_path)
    if base.is_file():
        base = base.parent
    bars = sum(int(s.get("bars", 0)) for s in project.get("sections") or [])
    bpb = beats_per_bar(project)
    data, seconds, beats = make_click(
        sr=int(sr or project.get("sampleRate") or 48000),
        bpm=float(project.get("tempo") or 120.0),
        beats_per_bar=bpb,
        bars=bars or 4,
        count_in_bars=max(0, int(count_in_bars if count_in_bars is not None else 1)),
        gain_db=gain_db,
    )
    out = base / "audio" / "render-v1"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "click.wav"
    dsp.save(path, data, int(sr), subtype="PCM_24")
    return {"ok": True, "file": str(path), "seconds": seconds,
            "beats": beats, "meter": project.get("meter") or "4/4",
            "beatsPerBar": bpb, "bpm": project.get("tempo"),
            "countInBars": max(0, int(count_in_bars if count_in_bars is not None else 1))}
