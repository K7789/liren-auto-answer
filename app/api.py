"""FastAPI 后端：账号管理、扫码建档、手动/自动执行、答案管理、日志流。"""
from __future__ import annotations

import asyncio
import json
import pathlib
import time

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import answer_gen, db, importer, runner, scheduler
from .browser import Session, clear_all_locks, login_flow, profile_path
from .config import (PROFILE_DIR, SHOT_DIR, SettingsError,
                     load_settings, save_settings)

# 正在等待扫码的会话：token -> {profile, shot, name, state}
PENDING: dict[str, dict] = {}

# 1x1 透明 PNG：二维码还没截到时先顶着，前端不会破图
BLANK_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080600000"
    "01f15c4890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082")

app = FastAPI(title="立人微教自动答题调度台", docs_url="/api/docs")


@app.on_event("startup")
async def _boot():
    """服务起来就自动接管所有账号，用户不需要再点启动。"""
    n = clear_all_locks()
    db.log_event("server_start", f"服务启动，清理锁 {n} 个")
    try:
        scheduler.start(2)
    except Exception as e:
        db.log_event("scheduler_autostart_failed", str(e), None, None, "error")

STATIC = pathlib.Path(__file__).parent / "static"
if STATIC.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# ---------------- 页面 ----------------
@app.get("/", response_class=HTMLResponse)
async def index():
    p = STATIC / "index.html"
    if not p.exists():
        return HTMLResponse("<h1>缺少 static/index.html</h1>", status_code=500)
    return HTMLResponse(p.read_text(encoding="utf-8"))


# 全局退出信号，SSE 等长连接看它决定何时收线
import asyncio as _asyncio
_STOP = _asyncio.Event()


# ---------------- 生命周期 ----------------
# run.py 启动时把 uvicorn.Server 挂到这里，停止接口靠它优雅收尾。
_SERVER = {"server": None}


def bind_server(server) -> None:
    _SERVER["server"] = server


@app.post("/api/shutdown")
async def shutdown():
    """优雅退出：让 uvicorn 自己走完关闭流程。

    强杀 python 会留下浏览器 profile 的 Singleton 锁，
    下次启动就会报 "Target page, context or browser has been closed" ——
    这是之前调度器集体失败的根因，所以能用优雅退出就不用强杀。
    """
    db.log_event("shutdown", "收到停止请求")
    _STOP.set()
    srv = _SERVER.get("server")
    # 立刻回包，清理放到后台做。
    # 之前是先 await scheduler.stop() 再返回，调用方要等 20 秒才拿到响应，
    # 被当成"优雅停止不可用"直接强杀了 —— 那就白做了。
    import asyncio as _a
    import threading

    async def _cleanup():
        try:
            from . import scheduler
            await _a.wait_for(scheduler.stop(), timeout=12)
        except Exception:
            pass
        if srv is not None:
            srv.should_exit = True
        else:
            import os
            import time as _t
            _t.sleep(0.5)
            os._exit(0)

    def _run():
        try:
            loop = _a.new_event_loop()
            loop.run_until_complete(_cleanup())
        except Exception:
            if srv is not None:
                srv.should_exit = True

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "msg": "正在退出"}


# ---------------- 概览 ----------------
@app.get("/api/overview")
async def overview():
    accs = []
    for a in db.accounts():
        st = db.account_form_status(a["id"])
        done = sum(1 for v in st.values() if v in ("submitted", "already"))
        keys = a.keys()
        accs.append({
            "id": a["id"], "name": a["name"], "profile": a["profile"],
            "status": a["status"],
            "last_login_at": a["last_login_at"], "last_scan_at": a["last_scan_at"],
            # 本项目经手过的
            "forms_done": done, "forms_touched": len(st),
            # 平台上的真实进度（巡检快照）
            "list_total": a["list_total"] if "list_total" in keys else 0,
            "list_completed": a["list_completed"] if "list_completed" in keys else 0,
            "list_todo": a["list_todo"] if "list_todo" in keys else 0,
            "list_synced_at": a["list_synced_at"] if "list_synced_at" in keys else None,
        })
    pending = []
    for f in db.forms():
        if not db.answer_variants(f["id"]):
            pending.append({"id": f["id"], "title": f["clean_title"] or f["title"],
                            "fields": f["field_count"]})
    s = load_settings()

    # 主观题池健康度：套数不够就有账号会拿到重复答案，必须让用户看见
    active = len([a for a in accs if a["status"] != "paused"])
    pools = db.q("""SELECT qhash, COUNT(*) c FROM answer_pool GROUP BY qhash""")
    thin = [dict(r) for r in pools if r["c"] < active]
    for t in thin[:20]:
        t["title"] = (db.qb_title(t["qhash"]) or db.title_from_forms(t["qhash"])
                      or t["qhash"][:12])[:80]
    pool_health = {
        "accounts_active": active,
        "questions": len(pools),
        "min_variants": min((r["c"] for r in pools), default=0),
        "target": answer_gen.subj_target(s),
        "thin_count": len(thin),
        "thin": thin[:20],
    }

    return {
        "stats": db.stats(),
        "pool_health": pool_health,
        "accounts": accs,
        "scheduler_running": scheduler.is_running(),
        "settings": s,
        "pending_answers": pending,
        "llm_ready": bool(s.get("llm_base") and s.get("llm_model")),
        "bank_stats": db.qb_stats(),
    }


# ---------------- 账号 ----------------
@app.post("/api/accounts")
async def add_account(payload: dict):
    name = (payload.get("name") or "").strip()
    profile = (payload.get("profile") or "").strip()
    if not name:
        raise HTTPException(400, "请填学生姓名")
    if len(name) > 20:
        raise HTTPException(400, "姓名太长了（最多 20 字）")
    # 姓名会变成目录名，必须挡住路径分隔符和空名
    if any(c in name for c in '\\/:*?"<>|'):
        raise HTTPException(400, "姓名不能包含 \\ / : * ? \" < > |")
    if not profile:
        safe = "".join(c for c in name if c.isalnum() or c in "_-") or "account"
        profile = str(PROFILE_DIR / f"browser_profile_{safe}")
    aid = db.upsert_account(name, profile, payload.get("note", ""))
    db.log_event("account_added", f"{name} -> {profile}", aid)
    return {"ok": True, "id": aid}


@app.post("/api/accounts/{aid}/status")
async def set_status(aid: int, payload: dict):
    st = payload.get("status")
    if st not in ("active", "paused", "expired"):
        raise HTTPException(400, "状态只能是 active / paused / expired")
    if not db.one("SELECT id FROM accounts WHERE id=?", (aid,)):
        raise HTTPException(404, "账号不存在")
    db.ex("UPDATE accounts SET status=? WHERE id=?", (st, aid))
    return {"ok": True}


@app.delete("/api/accounts/{aid}")
async def del_account(aid: int):
    db.ex("DELETE FROM accounts WHERE id=?", (aid,))
    return {"ok": True}


@app.post("/api/accounts/scan_new")
async def scan_new(background: BackgroundTasks):
    """开一个新身份：弹浏览器出二维码 → 扫完自动建档 → 自动开始刷。

    这是"扫码一个账号永久托管"的入口。
    """
    import time as _t
    import uuid
    token = uuid.uuid4().hex[:12]
    tmp_name = f"_new_{int(_t.time())}_{token[:4]}"
    path = profile_path(tmp_name)
    path.mkdir(parents=True, exist_ok=True)
    shot = SHOT_DIR / f"login_{tmp_name}.png"
    PENDING[token] = {"profile": str(path), "shot": str(shot), "name": "",
                      "state": "starting", "version": 0}
    db.log_event("scan_new", f"新扫码会话 {tmp_name}")

    async def _do():
        sess = Session(str(path), headless=False)
        try:
            await sess.start()

        except Exception as e:
            PENDING[token]["state"] = "error"
            PENDING[token]["name"] = str(e)[:200]
            return
        try:
            PENDING[token]["state"] = "waiting_qr"

            def _bump():
                PENDING[token]["version"] = PENDING[token].get("version", 0) + 1

            # 新会话的 profile 是空的，必然未登录，跳过那次 2.7s 的登录检查
            lr = await login_flow(sess, None, shot_path=str(shot), on_shot=_bump,
                                  skip_login_check=True)

            if not lr["ok"]:
                PENDING[token]["state"] = "failed"
                PENDING[token]["name"] = lr["reason"]
                db.log_event("scan_new_failed", lr["reason"], None, None, "warn")
                return
            name = lr["account"] or "未命名账号"
            PENDING[token]["name"] = name
            PENDING[token]["state"] = "logged_in"
            db.log_event("scan_new_ok", name)
        finally:
            await sess.save_state()
            await sess.close()

        # 关掉浏览器后再改目录名，Windows 下才不会被占用
        final = path
        safe = "".join(c for c in name if c.isalnum() or c in "_-") or "account"
        target = PROFILE_DIR / f"browser_profile_{safe}"
        for k in range(2, 50):
            if not target.exists():
                break
            target = PROFILE_DIR / f"browser_profile_{safe}_{k}"
        try:
            path.rename(target)
            final = target
        except Exception:
            pass

        aid = db.upsert_account(name, str(final))
        PENDING[token]["state"] = "added"
        PENDING[token]["account_id"] = aid

        # 建完立刻跑一轮，用户不用再点
        try:
            await runner.run_account_once(
                {"id": aid, "name": name, "profile": str(final)}, do_login=False)
        except Exception as e:
            db.log_event("first_run_error", str(e)[:200], aid, None, "error")
        PENDING[token]["state"] = "done"

    background.add_task(_do)
    return {"ok": True, "token": token, "profile": str(path)}


@app.get("/api/scan_new/{token}")
async def scan_new_status(token: str):
    st = PENDING.get(token)
    if not st:
        raise HTTPException(404, "会话不存在或已结束")
    shot = pathlib.Path(st["shot"])
    has = shot.exists()
    return {"state": st["state"], "name": st["name"],
            "account_id": st.get("account_id"),
            "has_shot": has,
            # 前端靠 version 判断要不要换图：有变化才重新拉，
            # 避免每 4 秒盲目刷新整张图（哪怕内容没变）
            "version": st.get("version", 0) if has else 0,
            "mtime": shot.stat().st_mtime_ns if has else 0}


@app.get("/api/scan_new/{token}/shot")
async def scan_new_shot(token: str, v: int | None = None):
    """返回二维码图。带 v 参数时，版本没变直接 304，省流量也避免闪烁。"""
    st = PENDING.get(token)
    if not st:
        raise HTTPException(404, "会话不存在")
    p = pathlib.Path(st["shot"])
    if not p.exists():
        from fastapi.responses import Response
        return Response(content=BLANK_PNG, media_type="image/png",
                        headers={"Cache-Control": "no-store"})
    from fastapi.responses import Response as _Resp
    ver = st.get("version", 0)
    if v is not None and v == ver:
        # 版本没变：304 让浏览器直接用缓存，不重新下载
        return _Resp(status_code=304, headers={"Cache-Control": "no-store"})
    return FileResponse(str(p), headers={"Cache-Control": "no-store",
                                         "X-Shot-Version": str(ver)})


@app.post("/api/scan_new/{token}/cancel")
async def scan_new_cancel(token: str):
    st = PENDING.get(token)
    if st:
        st["state"] = "cancelled"
    return {"ok": True}


@app.post("/api/accounts/{aid}/login")
async def account_login(aid: int, background: BackgroundTasks):
    row = db.one("SELECT * FROM accounts WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "账号不存在")
    profile = row["profile"]

    async def _do():
        r = await runner.login_only(profile, headless=False)
        if r.get("ok"):
            db.ex("UPDATE accounts SET status='active', last_login_at=? WHERE id=?",
                  (time.time(), aid))
            db.log_event("login_ok", json.dumps(r, ensure_ascii=False), aid)

    background.add_task(_do)
    return {"ok": True, "msg": "已打开浏览器窗口，请在 10 分钟内扫码", "profile": profile}


@app.get("/api/login_shot/{aid}")
async def login_shot(aid: int):
    row = db.one("SELECT profile FROM accounts WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "账号不存在")
    name = pathlib.Path(row["profile"]).name
    p = SHOT_DIR / ("login_" + name + ".png")
    if not p.exists():
        raise HTTPException(404, "还没有截图，先点「扫码登录」")
    return FileResponse(str(p), headers={"Cache-Control": "no-store"})


@app.post("/api/scan/{aid}")
async def scan_account(aid: int):
    row = db.one("SELECT * FROM accounts WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "账号不存在")
    r = await runner.run_account_once(
        {"id": row["id"], "name": row["name"], "profile": row["profile"]},
        do_login=False)
    if r.get("skipped"):
        # 账号正在被跑（调度器或另一个窗口）—— 如实告诉用户，别显示"巡检完成"
        raise HTTPException(409, f"{row['name']} 正在处理中，请稍后再试")
    return {"ok": True, "result": r}


@app.post("/api/run_all")
async def run_all(payload: dict | None = None):
    payload = payload or {}
    concurrency = int(payload.get("concurrency", 2))
    stats = await scheduler._cycle(concurrency)
    return {"ok": True, "stats": stats}


@app.post("/api/scheduler/start")
async def sched_start(payload: dict | None = None):
    payload = payload or {}
    started = scheduler.start(int(payload.get("concurrency", 2)))
    return {"ok": started, "running": scheduler.is_running(),
            "msg": "已启动" if started else "已在运行"}


@app.post("/api/scheduler/stop")
async def sched_stop():
    await scheduler.stop()
    return {"ok": True, "running": scheduler.is_running()}


# ---------------- 设置 ----------------
@app.get("/api/settings")
async def get_settings():
    return load_settings()


@app.post("/api/settings")
async def set_settings(payload: dict):
    try:
        return save_settings(payload)
    except SettingsError as e:
        raise HTTPException(400, str(e))


# ---------------- 表单 / 答案 ----------------
@app.get("/api/forms")
async def forms():
    out = []
    for f in db.forms():
        vs = db.answer_variants(f["id"])
        out.append({"id": f["id"], "title": f["title"], "clean_title": f["clean_title"],
                    "kind": f["kind"], "field_count": f["field_count"],
                    "answers": vs, "has_struct": bool(f["struct_json"])})
    return out


@app.get("/api/answers/{fid}")
async def get_answer(fid: str, variant: str | None = None):
    a = db.get_answer(fid, variant)
    if not a:
        raise HTTPException(404, "没有这份答案")
    return a


@app.post("/api/answers/{fid}")
async def put_answer(fid: str, payload: dict):
    variant = payload.get("variant") or "base"
    db.put_answer(fid, variant, payload.get("name", ""),
                  payload.get("choice", {}), payload.get("text", {}),
                  source="manual")
    return {"ok": True}


@app.post("/api/generate/{fid}")
async def gen_answer(fid: str, use_bank: bool = True):
    row = db.get_form(fid)
    if not row or not row["struct_json"]:
        raise HTTPException(400, "缺题目结构：先跑一次让系统访问该表单")
    struct = json.loads(row["struct_json"])
    r = answer_gen.generate_form(fid, struct, row["title"], use_bank=use_bank)
    return {"ok": True, "result": r}


@app.post("/api/generate_batch")
async def gen_batch(payload: dict | None = None):
    """批量生成缺答案的表单。一次一份，失败继续下一份。"""
    payload = payload or {}
    only_missing = payload.get("only_missing", True)
    fids = payload.get("form_ids")
    if not fids:
        fids = [f["id"] for f in db.forms()
                if not only_missing or not db.answer_variants(f["id"])]
    results = []
    for fid in fids:
        row = db.get_form(fid)
        if not row or not row["struct_json"]:
            results.append({"form_id": fid, "status": "no_struct"})
            continue
        try:
            struct = json.loads(row["struct_json"])
            r = answer_gen.generate_form(fid, struct, row["title"] or "")
            results.append({"form_id": fid, "status": "ok",
                            "reused": r["reused"], "generated": r["generated"],
                            "failed": r["failed"], "total": r["total"]})
        except Exception as e:
            results.append({"form_id": fid, "status": "error", "detail": str(e)[:200]})
    return {"ok": True, "results": results,
            "done": sum(1 for r in results if r["status"] == "ok")}


@app.post("/api/llm/test")
async def llm_test(payload: dict | None = None):
    """连通性自检：不保存设置也能先试一次。"""
    s = load_settings()
    if payload:
        for k in ("llm_base", "llm_model", "llm_key"):
            if k in payload:
                s[k] = payload[k]
    return answer_gen.test_connection(s)


# ---------------- 题库 ----------------
@app.get("/api/bank")
async def bank(kw: str = "", kind: str = "", limit: int = 200):
    limit = max(1, min(limit, 1000))
    items = db.qb_search(kw, kind, limit)
    return {"stats": db.qb_stats(), "items": items}


@app.post("/api/bank/{qhash}")
async def bank_edit(qhash: str, payload: dict):
    if not db.qb_get(qhash):
        raise HTTPException(404, "题库里没有这道题")
    ans = payload.get("answer")
    if ans is not None:
        ans = str(ans).strip()
        row = db.qb_get(qhash)
        ok, clean = answer_gen.validate(row["kind"], ans, len(row.get("options") or []))
        if not ok:
            raise HTTPException(400, f"这个答案不符合{row['kind']}题的格式要求")
        ans = clean
    db.qb_set_verified(qhash, ans)
    db.log_event("bank_verified", f"{qhash} -> {(ans or '')[:40]}")
    return {"ok": True, "answer": ans}


@app.delete("/api/bank/{qhash}")
async def bank_del(qhash: str):
    if not db.qb_get(qhash):
        raise HTTPException(404, "题库里没有这道题")
    db.qb_delete(qhash)
    return {"ok": True}


@app.get("/api/llm/models")
async def llm_models():
    """拉取该接口可用的模型列表，省得用户手打模型名打错。"""
    s = load_settings()
    base = (s.get("llm_base") or "").rstrip("/")
    if not base:
        raise HTTPException(400, "先填接口地址")
    url = base + "/models"
    import urllib.request as _u
    req = _u.Request(url)
    if s.get("llm_key"):
        req.add_header("Authorization", "Bearer " + s["llm_key"])
    try:
        with _u.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
        ids = [m.get("id") for m in data.get("data", []) if m.get("id")]
        return {"ok": True, "models": sorted(ids)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "models": []}


@app.post("/api/llm/try")
async def llm_try(payload: dict):
    """拿一道真题试答，看效果再决定要不要批量生成。"""
    s = load_settings()
    for k in ("llm_base", "llm_model", "llm_key"):
        if k in payload:
            s[k] = payload[k]
    q = payload.get("question")
    if q:
        item = {"i": 0, "title": q, "desc": payload.get("desc", ""),
                "opts": payload.get("opts") or [], "nText": 1}
        kind = payload.get("kind") or answer_gen.classify_q(item)
    else:
        # 没给题就随机抽一道题库里已有的单例题
        rows = db.qb_search(kind="single", limit=5)
        if not rows:
            raise HTTPException(400, "题库里没有可用的样例题")
        row = rows[0]
        item = {"i": 0, "title": row["stem"], "desc": "",
                "opts": row["options"] or [], "nText": 0}
        kind = "single"
    import time as _t
    t0 = _t.time()
    try:
        r = answer_gen.solve_one(item, kind, s)
        return {"ok": r["ok"], "answer": r["answer"], "kind": kind,
                "elapsed": round(_t.time() - t0, 2), "raw": r.get("raw", "")[:300]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300], "elapsed": round(_t.time() - t0, 2)}


@app.get("/api/usage")
async def usage():
    """大模型用量：谁在花时间、花了多少。"""
    jobs = [dict(r) for r in db.gen_jobs(200)]
    total_reused = sum(j.get("reused") or 0 for j in jobs)
    total_gen = sum(j.get("generated") or 0 for j in jobs)
    total_fail = sum(j.get("failed") or 0 for j in jobs)
    retries = db.one("SELECT COUNT(*) c FROM events WHERE event='llm_retry'")
    fails = db.one("SELECT COUNT(*) c FROM events WHERE event IN ('llm_failed','answer_gen_error')")
    return {
        "jobs": len(jobs),
        "questions_reused": total_reused,
        "questions_generated": total_gen,
        "questions_failed": total_fail,
        "cache_hit_rate": round(total_reused / max(1, total_reused + total_gen) * 100, 1),
        "retries": retries["c"] if retries else 0,
        "hard_failures": fails["c"] if fails else 0,
        "recent": jobs[:8],
    }


@app.get("/api/export/{kind}")
async def export(kind: str):
    """把数据导成 JSON，方便备份或搬到别的机器。"""
    if kind == "answers":
        rows = [db.get_answer(f["id"], v) for f in db.forms() for v in db.answer_variants(f["id"])]
        data = {"kind": "answers", "count": len(rows), "items": rows}
    elif kind == "bank":
        data = {"kind": "bank", "stats": db.qb_stats(), "items": db.qb_search(limit=1000)}
    elif kind == "submissions":
        rows = db.q("""SELECT s.*, a.name AS account_name FROM submissions s
                       LEFT JOIN accounts a ON a.id=s.account_id
                       ORDER BY s.id DESC LIMIT 5000""")
        data = {"kind": "submissions", "count": len(rows), "items": [dict(r) for r in rows]}
    else:
        raise HTTPException(400, "只能导出 answers / bank / submissions")
    from fastapi.responses import Response
    body = json.dumps(data, ensure_ascii=False, indent=1)
    return Response(content=body, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{kind}.json"'})


# ---------------- 主观题答案池 ----------------
@app.get("/api/pool")
async def pool(qhash: str = "", kw: str = "", weak: bool = False, limit: int = 200):
    """主观题答案池：一题多套，按账号分配。"""
    limit = max(1, min(limit, 1000))
    if qhash:
        items = db.pool_list(qhash)
        return {"qhash": qhash, "items": items, "count": len(items),
                "stats": db.pool_stats()}
    # 列出题目 + 每题的套数。
    # 题干有两个来源：
    #   1. question_bank.raw_title —— 客观题在这
    #   2. form_questions + forms.struct_json —— 主观题只在这（主观题不进 question_bank）
    # 之前只查第 1 个来源，主观题的标题永远是空的，界面上是一行空白。
    rows = db.q("""SELECT p.qhash AS qhash, MIN(p.kind) AS kind, COUNT(*) AS c
                   FROM answer_pool p
                   GROUP BY p.qhash
                   ORDER BY c ASC""")
    out = []
    for r in rows:
        d = dict(r)
        title = db.qb_title(d["qhash"]) or db.title_from_forms(d["qhash"]) or d["qhash"][:12]
        if kw and kw not in title:
            continue
        d["title"] = title[:110]
        out.append(d)
    if weak:
        out = [x for x in out if x["c"] < 3]
    return {"items": out[:limit], "stats": db.pool_stats(),
            "threshold": load_settings().get("diversity_threshold")}


@app.post("/api/pool/{qhash}/add")
async def pool_add_one(qhash: str, payload: dict):
    """手工给某道题加一条答案（会做重复与相似度校验）。"""
    # 必须验证这道题确实存在，否则会往池子里塞孤儿数据
    known = db.one("SELECT 1 AS x FROM form_questions WHERE qhash=? LIMIT 1", (qhash,)) \
        or db.one("SELECT 1 AS x FROM question_bank WHERE qhash=? LIMIT 1", (qhash,)) \
        or db.one("SELECT 1 AS x FROM answer_pool WHERE qhash=? LIMIT 1", (qhash,))
    if not known:
        raise HTTPException(404, "没有这道题：qhash 不属于任何已知表单")
    text = (payload.get("text") or "").strip()
    if len(text) < 30:
        raise HTTPException(400, "答案太短（至少 30 字）")
    from . import diversity as dv
    existing = [r["text"] for r in db.pool_list(qhash)]
    dup, sim, _ = dv.too_similar(text, existing)
    if dup:
        raise HTTPException(400, f"与已有答案过于相似（{sim:.0%}），换一种写法")
    kind = payload.get("kind") or (existing[0]["kind"] if False else "short")
    row = db.one("SELECT kind FROM answer_pool WHERE qhash=? LIMIT 1", (qhash,))
    if row:
        kind = row["kind"]
    ok = db.pool_add(qhash, kind, text, dv.fingerprint(text),
                     angle="人工", source="manual")
    if not ok:
        raise HTTPException(400, "这条答案已经在池子里了")
    db.log_event("pool_add", f"{qhash[:8]} 人工新增一条")
    return {"ok": True, "count": db.pool_count(qhash)}


@app.delete("/api/pool/item/{pid}")
async def pool_del_item(pid: int):
    row = db.one("SELECT id FROM answer_pool WHERE id=?", (pid,))
    if not row:
        raise HTTPException(404, "答案池里没有这一条")
    db.ex("DELETE FROM answer_pool WHERE id=?", (pid,))
    return {"ok": True}


@app.get("/api/pool/{qhash}/check")
async def pool_check(qhash: str):
    """看看这道题的答案池内部有没有雷同（两两比一遍）。"""
    from . import diversity as dv
    rows = db.pool_list(qhash)
    pairs = []
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            s = dv.similarity(rows[i]["text"], rows[j]["text"])
            if s >= dv.current_threshold():
                pairs.append({"a": rows[i]["id"], "b": rows[j]["id"],
                              "sim": round(s, 3)})
    return {"count": len(rows), "conflicts": pairs,
            "threshold": dv.current_threshold(),
            "ok": not pairs}


@app.post("/api/pool/fill")
async def pool_fill_api(payload: dict | None = None):
    """给答案池不足的题补答案。"""
    payload = payload or {}
    want = int(payload.get("want") or load_settings().get("subjective_variants") or 6)
    fids = payload.get("form_ids")
    results = []
    seen = set()
    for f in db.forms():
        if fids and f["id"] not in fids:
            continue
        if not f["struct_json"]:
            continue
        struct = json.loads(f["struct_json"])
        kinds = answer_gen.classify_form(struct)
        for n, q in enumerate(struct):
            if kinds[n] not in answer_gen.SUBJECTIVE:
                continue
            qh = answer_gen.qhash_of(q, kinds[n])
            if qh in seen:
                continue
            seen.add(qh)
            if db.pool_count(qh) >= want:
                continue
            try:
                rep = answer_gen.pool_fill(qh, kinds[n], q,
                                           load_settings(), want)
                results.append({"qhash": qh, "form": f["id"], "i": q["i"], **rep})
            except Exception as e:
                results.append({"qhash": qh, "form": f["id"], "i": q["i"],
                                "error": str(e)[:150]})
    return {"ok": True, "filled": len(results),
            "added": sum(r.get("added", 0) for r in results),
            "results": results[:50], "stats": db.pool_stats()}


@app.post("/api/pool/rebalance")
async def pool_rebalance(payload: dict | None = None):
    """按当前账号数把每道主观题补到足够套数。

    账号数增长后（比如从 9 个变 20 个），原来的 11 套就不够了 ——
    20 个人分 11 套，必然有 9 对重复。这个接口一键补齐。
    """
    payload = payload or {}
    s = load_settings()
    target = int(payload.get("target") or answer_gen.subj_target(s))
    only_thin = payload.get("only_thin", True)

    pools = db.q("""SELECT qhash, MIN(kind) kind, COUNT(*) c FROM answer_pool
                    GROUP BY qhash""")
    todo = [dict(r) for r in pools if (r["c"] < target or not only_thin)]

    filled = 0
    added = 0
    errors = []
    for p in todo[:200]:
        qh, kind = p["qhash"], p["kind"]
        # 反查题目结构
        hit = db.q("SELECT form_id, idx FROM form_questions WHERE qhash=? LIMIT 1", (qh,))
        if not hit:
            continue
        fid, idx = hit[0]["form_id"], hit[0]["idx"]
        frow = db.one("SELECT struct_json FROM forms WHERE id=?", (fid,))
        if not frow or not frow["struct_json"]:
            continue
        try:
            struct = json.loads(frow["struct_json"])
        except Exception:
            continue
        q = next((x for x in struct if str(x.get("i")) == str(idx)), None)
        if not q:
            continue
        try:
            rep = answer_gen.pool_fill(qh, kind, q, s, target)
            filled += 1
            added += rep.get("added", 0)
        except Exception as e:
            errors.append({"qhash": qh[:12], "error": str(e)[:120]})

    db.log_event("pool_rebalance", f"目标 {target} 套，补了 {filled} 题 / {added} 条")
    return {"ok": True, "target": target, "questions": len(todo),
            "filled": filled, "added": added, "errors": errors[:5],
            "stats": db.pool_stats()}


@app.post("/api/pool/cleanup")
async def pool_cleanup():
    """清掉没人引用的答案池条目。

    form_questions 每次重新生成会被整表替换，但 answer_pool 只增不减，
    题目指纹一变（题干/选项改了一个字）旧答案就永远留在池子里 ——
    实测积了 15 个孤儿 qhash / 155 套答案，白占空间也让统计失真。
    """
    # 判定标准只有一个：form_questions 里没有引用。
    # 之前还要求"也不在 question_bank 里"，把 15 道正在用的主观题误判成孤儿删掉了 ——
    # 主观题本来就不进 question_bank（那里只存客观题），这个条件是错的。
    orphans = db.q("""SELECT p.qhash, COUNT(*) c FROM answer_pool p
                      WHERE p.qhash NOT IN (SELECT qhash FROM form_questions)
                      GROUP BY p.qhash""")
    total = 0
    for o in orphans:
        total += o["c"]
        db.ex("DELETE FROM answer_pool WHERE qhash=?", (o["qhash"],))
    db.log_event("pool_cleanup", f"清理 {len(orphans)} 个孤儿 qhash / {total} 套答案")
    return {"ok": True, "removed_qhash": len(orphans), "removed_answers": total,
            "stats": db.pool_stats()}


@app.post("/api/maintenance/prune")
async def do_prune(payload: dict | None = None):
    """手动清理历史数据。不传 retention_days 就用设置里的值。"""
    payload = payload or {}
    days = int(payload.get("retention_days") or load_settings().get("retention_days") or 30)
    before = db.db_size_mb()
    r = db.prune(days)
    after = db.db_size_mb()
    db.log_event("prune_manual", f"保留 {days} 天: {r}")
    return {"ok": True, "result": r, "size_before_mb": round(before, 2),
            "size_after_mb": round(after, 2)}


@app.get("/api/maintenance/stats")
async def maintenance_stats():
    return {
        "db_size_mb": round(db.db_size_mb(), 2),
        "rows": {t: db.one(f"SELECT COUNT(*) c FROM {t}")["c"]
                 for t in ("events", "submissions", "gen_jobs", "answers",
                           "question_bank", "answer_pool", "form_questions",
                           "forms", "accounts")},
        "retention_days": load_settings().get("retention_days"),
    }


@app.get("/api/gen_jobs")
async def gen_jobs():
    return [dict(r) for r in db.gen_jobs()]


@app.post("/api/import")
async def do_import():
    return {"ok": True, "result": importer.import_all()}


# ---------------- 事件 / 日志 ----------------
@app.get("/api/events")
async def events(limit: int = 200, after_id: int = 0):
    limit = max(1, min(limit, 1000))
    if after_id:
        rows = db.q("SELECT * FROM events WHERE id>? ORDER BY id DESC LIMIT ?", (after_id, limit))
    else:
        rows = db.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


@app.get("/api/submissions")
async def submissions(limit: int = 300, latest_only: bool = False):
    """提交记录。

    latest_only=true 时每个「账号×表单」只留最后一条 ——
    同一份表单可能因为失败重试多次（实测有 18 次 fill_failed 的），
    全列出来会把真正有用的结果淹没。
    """
    limit = max(1, min(limit, 2000))
    if latest_only:
        rows = db.q("""SELECT s.*, a.name AS account_name FROM submissions s
                       LEFT JOIN accounts a ON a.id=s.account_id
                       WHERE s.id IN (
                         SELECT MAX(id) FROM submissions GROUP BY account_id, form_id
                       )
                       ORDER BY s.id DESC LIMIT ?""", (limit,))
    else:
        rows = db.q("""SELECT s.*, a.name AS account_name FROM submissions s
                       LEFT JOIN accounts a ON a.id=s.account_id
                       ORDER BY s.id DESC LIMIT ?""", (limit,))
    return [dict(r) for r in rows]


@app.get("/api/submissions/attempts")
async def submission_attempts(account_id: int, form_id: str):
    """某账号某表单的全部尝试历史，排查失败原因用。"""
    rows = db.q("""SELECT * FROM submissions WHERE account_id=? AND form_id=?
                   ORDER BY id DESC""", (account_id, form_id))
    return [dict(r) for r in rows]


@app.get("/api/stream")
async def stream(request: Request):
    async def gen():
        last = 0
        while True:
            # 服务要退出时主动收线，否则会拖住 shutdown
            if _STOP.is_set() or await request.is_disconnected():
                break
            rows = db.q("SELECT * FROM events WHERE id>? ORDER BY id ASC LIMIT 50", (last,))
            for r in rows:
                last = r["id"]
                yield "data: " + json.dumps(dict(r), ensure_ascii=False) + "\n\n"
            yield ": ping\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/shots/{name}")
async def shot(name: str):
    p = SHOT_DIR / name
    if not p.exists() or p.suffix != ".png":
        raise HTTPException(404, "没有这张图")
    return FileResponse(str(p), headers={"Cache-Control": "no-store"})