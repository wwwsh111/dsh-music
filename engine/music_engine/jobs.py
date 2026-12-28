"""长任务：把人声合成、整曲分析、remix 这类几分钟的活放进后台线程。

之前这些接口是同步的：一个 HTTP 请求挂 15–70 分钟，插件端的 httpJson 超时
（15 分钟）先到，任务其实还在引擎里跑，用户只能猜。这里给一个极小的 job 表：

    POST   /v1/jobs   {type, params}  → {jobId}
    GET    /v1/jobs   → 最近的任务
    GET    /v1/jobs/<id> → 状态与结果
    DELETE /v1/jobs/<id> → 请求取消（正在跑的任务会跑完，但结果丢弃）

任务状态只在本进程里；完成后另写一份 JSON 到 ~/.dsh/music/jobs/，重启后还能看
到上次为什么失败。线程是 daemon，进程退出不会等任务。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

_RECORDS = {}
_LOCK = threading.Lock()
_MAX_KEEP = 60

SUBMITTABLE = {"compose", "render", "mix", "master", "export", "analyze",
               "vocals", "vocaldoctor", "vocalfinish", "tune", "yutiao",
               "remix", "design", "score", "plan", "refine", "qc", "brief"}


def _jobs_dir():
    d = Path.home() / ".dsh" / "music" / "jobs"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        return None
    return d


def _dump(rec):
    d = _jobs_dir()
    if d is None:
        return
    try:
        out = {k: v for k, v in rec.items() if k != "fn"}
        (d / f"{rec['id']}.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _prune():
    with _LOCK:
        done = [r for r in _RECORDS.values()
                if r["state"] in ("done", "error", "canceled")]
    done.sort(key=lambda r: r.get("finishedAt") or 0)
    for r in done[:max(0, len(done) - _MAX_KEEP)]:
        with _LOCK:
            _RECORDS.pop(r["id"], None)


def submit(kind, fn, params=None):
    """起一个后台任务。fn 是不带参数的 callable，结果写进 job。"""
    kind = str(kind or "").strip()
    if kind not in SUBMITTABLE:
        raise ValueError(f"不支持的后台任务类型：{kind or '（空）'}；可用：{', '.join(sorted(SUBMITTABLE))}")
    jid = uuid.uuid4().hex[:12]
    rec = {"id": jid, "type": kind, "state": "queued",
           "params": params if isinstance(params, dict) else {},
           "createdAt": time.time(), "startedAt": None, "finishedAt": None,
           "cancelRequested": False, "error": None, "result": None}
    with _LOCK:
        _RECORDS[jid] = rec
    _prune()

    def _run():
        with _LOCK:
            cur = _RECORDS.get(jid)
            if cur is None or cur["cancelRequested"]:
                if cur is not None:
                    cur["state"] = "canceled"
                    cur["finishedAt"] = time.time()
                return
            cur["state"] = "running"
            cur["startedAt"] = time.time()
        try:
            result = fn()
            with _LOCK:
                cur = _RECORDS.get(jid)
                if cur is None:
                    return
                if cur["cancelRequested"]:
                    cur["state"] = "canceled"
                else:
                    cur["state"] = "done"
                    cur["result"] = result
                cur["finishedAt"] = time.time()
                _dump(cur)
        except Exception as exc:  # 任务失败要能看见原文，而不是一个断掉的连接
            with _LOCK:
                cur = _RECORDS.get(jid)
                if cur is None:
                    return
                cur["state"] = "error"
                cur["error"] = f"{type(exc).__name__}: {exc}"
                cur["finishedAt"] = time.time()
                _dump(cur)

    t = threading.Thread(target=_run, name=f"music-job-{kind}-{jid}", daemon=True)
    t.start()
    return rec


def get(jid):
    with _LOCK:
        rec = _RECORDS.get(str(jid))
        if rec is None:
            return None
        return {k: v for k, v in rec.items() if k != "fn"}


def list_jobs(limit=20):
    with _LOCK:
        items = [{k: v for k, v in r.items() if k != "fn"} for r in _RECORDS.values()]
    items.sort(key=lambda r: r.get("createdAt") or 0, reverse=True)
    return items[:max(1, int(limit or 20))]


def cancel(jid):
    with _LOCK:
        rec = _RECORDS.get(str(jid))
        if rec is None:
            return None
        if rec["state"] in ("done", "error", "canceled"):
            return {k: v for k, v in rec.items() if k != "fn"}
        rec["cancelRequested"] = True
        if rec["state"] == "queued":
            rec["state"] = "canceled"
            rec["finishedAt"] = time.time()
        return {k: v for k, v in rec.items() if k != "fn"}
