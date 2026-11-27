"""常驻调度器：扫码一次 → 每 N 分钟轮询全部账号 → 有新作业就自动做完。

设计要点
- 单进程 asyncio，一个账号一个串行 worker，账号之间并发度可调（默认 2），
  避免同时开一堆 Chromium 把内存吃干、也避免同 IP 高频请求。
- 落盘优先：每份结果立刻写 SQLite，进程被杀不丢进度。
- 幂等：每轮都从「N 数据」重新判定，已交的永远跳过。
- 失效自愈：账号登录态过期 → 标 expired 并等待重新扫码，不空转。
"""
from __future__ import annotations

import asyncio
import json
import time
import traceback

from . import db
from . import runner
from .config import load_settings

_loop_task: asyncio.Task | None = None
_cycle_task: asyncio.Task | None = None
_stop = asyncio.Event()


def is_running() -> bool:
    if _loop_task is None:
        return False
    if _loop_task.done():
        # task 已经结束（异常或 stop），清掉引用，允许重新 start
        try:
            _loop_task.exception()
        except BaseException:
            pass
        return False
    return True


def _log(msg: str) -> None:
    print(f"[sched {time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def _run_account_safe(acc: dict, sem: asyncio.Semaphore) -> dict:
    async with sem:
        try:
            return await runner.run_account_once(
                {"id": acc["id"], "name": acc["name"], "profile": acc["profile"]},
                log=lambda e, d: _log(f"  {acc['name']} {e} {d}"),
            )
        except Exception as e:
            db.log_event("account_run_error", f"{acc['name']}: {e}", acc["id"], None, "error")
            _log("  %s ERROR %s\n%s" % (acc["name"], e, traceback.format_exc()[:800]))
            return {"account": acc["name"], "error": str(e)}


_LAST_PRUNE = [0.0]


async def _maybe_prune() -> None:
    """每 24 小时清一次历史数据。

    events 按实测速率约 3257 条/天，不清理的话库会无限膨胀，
    而界面只需要最近 200 条。这里做成节流的，不影响每轮耗时。
    """
    import time as _t
    now = _t.time()
    if now - _LAST_PRUNE[0] < 86400:
        return
    _LAST_PRUNE[0] = now
    try:
        days = int(load_settings().get("retention_days") or 30)
        r = db.prune(days)
        _log(f"数据清理: {r}")
        db.log_event("prune", str(r))
    except Exception as e:
        _log(f"数据清理失败: {e}")


async def _cycle(concurrency: int = 2) -> dict:
    s = load_settings()
    rows = [r for r in db.accounts() if r["status"] != "paused"]
    if not rows:
        _log("没有账号，等待扫码建档")
        return {"accounts": 0}
    sem = asyncio.Semaphore(max(1, concurrency))
    t0 = time.time()
    results = await asyncio.gather(*[_run_account_safe(dict(r), sem) for r in rows])
    stats = {"accounts": len(rows), "elapsed": round(time.time() - t0, 1),
             "submitted": sum(1 for r in results for i in r.get("items", [])
                              if i.get("status") == "submitted"),
             "failed": sum(1 for r in results for i in r.get("items", [])
                           if i.get("status") in ("failed", "fill_failed"))}
    db.log_event("cycle_done", json.dumps(stats, ensure_ascii=False))
    _log(f"一轮完成 {stats}")
    await _maybe_prune()
    return stats


async def loop(concurrency: int = 2) -> None:
    _stop.clear()
    _log("调度器启动")
    db.log_event("scheduler_start", f"并发 {concurrency}")
    err_streak = 0
    global _cycle_task
    while not _stop.is_set():
        try:
            # 把这一轮包成可取消的 task：stop() 时能立刻打断，
            # 而不是等 9 个账号的浏览器全跑完（实测要 20 秒）
            _cycle_task = asyncio.ensure_future(_cycle(concurrency))
            try:
                await _cycle_task
            except asyncio.CancelledError:
                _log("本轮已中断")
                _cycle_task = None
                break
            finally:
                _cycle_task = None
            err_streak = 0
        except asyncio.CancelledError:
            break
        except BaseException as e:
            # 必须兜住 BaseException：单个账号的浏览器崩溃不该让整个常驻任务消失
            err_streak += 1
            db.log_event("cycle_error", f"{type(e).__name__}: {e}"[:400], None, None, "error")
            _log(f"cycle error #{err_streak} {type(e).__name__}: {e}")
            if err_streak >= 5:
                _log("连续失败过多，休息 10 分钟")
                try:
                    await asyncio.wait_for(_stop.wait(), timeout=600)
                except asyncio.TimeoutError:
                    pass
                err_streak = 0
        interval = max(2, int(load_settings()["scan_interval_min"])) * 60
        _log(f"下一轮 {interval}s 后")
        try:
            await asyncio.wait_for(_stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
    _log("调度器停止")


def start(concurrency: int = 2) -> bool:
    global _loop_task
    if is_running():
        return False

    async def _wrap():
        await loop(concurrency)

    try:
        loop_ = asyncio.get_running_loop()
    except RuntimeError:
        return False
    _loop_task = loop_.create_task(_wrap())
    return True


async def stop() -> None:
    """停止调度器。

    先取消正在跑的这一轮，再等循环退出 —— 两者加起来通常 1~3 秒。
    之前只置标志位，正在跑的 cycle 会一直做完（9 个账号约 20 秒），
    Web 接口那边就会卡住等它。
    """
    _stop.set()
    global _loop_task, _cycle_task

    # 1) 打断当前这一轮
    if _cycle_task and not _cycle_task.done():
        _cycle_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(_cycle_task), timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass

    # 2) 等主循环退出（它看到 _stop 就会走）
    if _loop_task:
        try:
            await asyncio.wait_for(asyncio.shield(_loop_task), timeout=8)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            _loop_task.cancel()
            try:
                await _loop_task
            except Exception:
                pass
        except Exception:
            pass
        _loop_task = None