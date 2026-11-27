"""单个账号的一次完整体检：登录 → 清点消息 → 逐份填答提交 → 回查落库。

替代旧的 run_batch.py / run_via_list.py / start_multi.py 三份重复脚本，
把它们各自验证过的正确行为合并为一个状态机。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import re
import time
from typing import Any, Callable

from . import db
from . import page_ops as ops
from .browser import Session, login_flow
from .config import LOCK_DIR, SHOT_DIR, load_settings

# ---------- 表单归类 ----------
PRACTICE_MARKS = ("习题", "练习题")
NOTICE_MARKS = ("公布", "通知")
HOMEWORK_MARKS = ("课堂作业", "作业", "辨析", "讨论", "实践教学", "感想", "心得",
                  "分享", "调查", "理想", "评论")


def classify(title: str, field_count: int | None) -> str:
    """表单归类。题量是更硬的信号：<=8 题基本都是开放作业。"""
    t = title or ""
    if any(m in t for m in NOTICE_MARKS) and not any(m in t for m in HOMEWORK_MARKS):
        return "notice"
    if any(m in t for m in PRACTICE_MARKS) and (field_count is None or field_count > 8):
        return "practice"
    if any(m in t for m in HOMEWORK_MARKS):
        return "homework"
    if field_count is not None:
        return "homework" if field_count <= 8 else "practice"
    return "unknown"


def clean_title(title: str) -> str:
    t = (title or "").strip()
    t = re.sub(r"^\s*戴钢书\s*\d{4}\s*\d{2}-\d{2}\s*周[一二三四五六日]\s*", "", t)
    return t[:120]


def struct_hash(struct: list[dict]) -> str:
    payload = json.dumps(
        [{"t": s.get("title", ""), "o": s.get("opts", []), "n": s.get("nText", 0)}
         for s in struct], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
def assemble_answer(fid: str, seed: str) -> dict | None:
    """把「客观题答案」和「主观题池分配」拼成这个账号要用的完整答案。

    这是解决雷同的关键：同一份表单，账号 A 和账号 B 拿到的主观题文本不同。
    客观题仍然共用（本来就只有唯一正确答案）。
    """
    import json as _json
    from . import answer_gen as ag
    from . import db as _db

    base = _db.get_answer(fid)          # 任一变体，取客观题部分
    if not base:
        return None

    choice = dict(base.get("choice") or {})
    text = dict(base.get("text") or {})

    # 表单结构决定哪些题是主观题
    row = _db.get_form(fid)
    if not row or not row["struct_json"]:
        return {"form_id": fid, "variant": base["variant"], "name": base.get("name", ""),
                "choice": choice, "text": text, "pool_used": 0}

    struct = _json.loads(row["struct_json"])
    kinds = ag.classify_form(struct)

    # 先确保 form_questions 里有这份表单的映射。
    # 走 assemble_answer 的表单可能从没跑过 generate_form（比如只有主观题的作业），
    # 那样 form_questions 就没有记录，池子里的答案会被当成"孤儿" —— 
    # 之前清理孤儿时就这样误删了 15 道正在用的题。
    existing = {r["idx"]: r["qhash"] for r in _db.get_form_questions(fid)}
    need_map = []
    for n, q in enumerate(struct):
        need_map.append((q.get("i"), ag.qhash_of(q, kinds[n]), kinds[n]))
    if {i for i, _, _ in need_map} != set(existing) or \
       any(existing.get(i) != qh for i, qh, _ in need_map):
        _db.set_form_questions(fid, need_map)

    pool_used = 0
    missing_subj = []
    for n, q in enumerate(struct):
        if kinds[n] not in ag.SUBJECTIVE:
            continue
        i = q.get("i")
        qh = ag.qhash_of(q, kinds[n])
        got = _db.pool_assign(qh, seed)
        if got:
            text[str(i)] = got["text"]
            pool_used += 1
        else:
            # 池子是空的 —— 绝不能退回存量答案。
            # 那些存量文本所有账号共用，交上去就是明晃晃的雷同；
            # 宁可这份表单暂时不交，等池子补上再刷。
            missing_subj.append({"i": i, "qhash": qh, "kind": kinds[n],
                                 "title": (q.get("title") or "")[:60]})

    return {"form_id": fid, "variant": base["variant"], "name": base.get("name", ""),
            "choice": choice, "text": text, "pool_used": pool_used,
            "missing_subj": missing_subj}


# ---------- 单表单处理 ----------
async def process_form(session: Session, fid: str, ans: dict | None,
                       account_id: int, shots: bool = True,
                       from_list: bool = True, seed: str = "") -> dict:
    page = session.page

    # 1) 已交就跳过（唯一可信判据）
    c0 = await ops.data_count(page, fid)
    if c0 > 0:
        return {"form_id": fid, "status": "already", "count": c0}

    # 2) 打开填写页
    st = await (ops.open_form_from_receipts(page, fid) if from_list
                else ops.open_new_direct(page, fid))
    if st == "ALREADY":
        return {"form_id": fid, "status": "already", "count": await ops.data_count(page, fid)}
    if st != "OK":
        return {"form_id": fid, "status": "not_found", "detail": st}

    await asyncio.sleep(1.5)
    struct = await ops.read_struct(page)
    if not struct:
        return {"form_id": fid, "status": "not_found", "detail": "no_fields"}

    title = struct[0].get("title", "") if struct else ""
    kind = classify(title, len(struct))
    db.upsert_form(fid, title, clean_title(title), kind, len(struct), struct, struct_hash(struct))

    # 3) 没有答案：能自动生成就当场生成，生成不了才放弃
    if not ans:
        s = load_settings()
        has_llm = bool(s.get("llm_base") and s.get("llm_model"))
        if s.get("auto_answer_new") and has_llm:
            from . import answer_gen
            try:
                gen = answer_gen.generate_form(fid, struct, clean_title(title),
                                               use_bank=bool(s.get("llm_use_bank", True)))
                # 关键：generate_form 生成的主观题 text 是空的（主观题走答案池分配），
                # 直接 db.get_answer 拿到的 ans 会缺主观题，导致 fill 阶段主观题填不上。
                # 必须改走 assemble_answer，它才会从池子里按账号分配主观题。
                if gen:
                    ans = assemble_answer(fid, seed if seed else str(account_id))
                    if ans is None:
                        ans = db.get_answer(fid, gen["variant"])
            except Exception as e:
                db.log_event("answer_gen_error", f"{fid}: {e}", account_id, fid, "error")
                ans = None
        if not ans:
            # 把结构存下来，界面上可以一键生成，下次巡检就能用
            db.upsert_form(fid, title, clean_title(title), kind, len(struct), struct, struct_hash(struct))
            return {"form_id": fid, "status": "no_answer",
                    "detail": f"fields={len(struct)} 缺答案"}

    # 3.5) 主观题池空 → 拒绝，不交雷同答案
    miss = ans.get("missing_subj") or []
    if miss:
        names = "、".join(f"题{m['i']}" for m in miss[:5])
        return {"form_id": fid, "status": "pool_empty",
                "detail": f"{names} 的答案池还是空的，补上再刷"}

    # 4) 结构校验：答案题号必须落在题目范围内
    n = len(struct)
    max_choice = max([int(k) for k in ans.get("choice", {})] or [-1])
    max_text = max([int(k) for k in ans.get("text", {})] or [-1])
    if max(max_choice, max_text) >= n:
        return {"form_id": fid, "status": "struct_mismatch",
                "detail": f"ans_max={max(max_choice, max_text)} fields={n}"}

    # 5) 填
    bad = await ops.fill(page, ans)
    if bad:
        if shots:
            try:
                await page.screenshot(path=str(SHOT_DIR / f"{fid}_fillfail.png"), full_page=True)
            except Exception:
                pass
        return {"form_id": fid, "status": "fill_failed", "detail": f"bad={bad[:12]}"}

    if shots:
        try:
            await page.screenshot(path=str(SHOT_DIR / f"{fid}_filled.png"), full_page=True)
        except Exception:
            pass

    # 6) 提交 + 确定
    posts = await ops.submit(page)

    # 7) 回查（不信“点了提交”）
    c1 = await ops.data_count(page, fid)
    ok = c1 > 0
    return {
        "form_id": fid,
        "status": "submitted" if ok else "failed",
        "count": c1,
        "detail": f"posts={posts[-3:]}",
    }


# ---------- 账号级互斥 ----------
# 同一个账号绝不能同时跑两遍：
# 调度器正在跑 A 时，用户又点「立即刷」A，两个浏览器会同时看到「数据=0」，
# 同时填表提交 —— 平台是 submit_once，第二次必失败，还可能污染第一次的数据。
# 这里用「进程级 asyncio 锁 + 文件锁」双保险：
# asyncio 锁管同进程内的并发，文件锁管多进程（手动巡检 vs 常驻调度器）。
_ACCOUNT_LOCKS: dict = {}
_ACCOUNT_LOCKS_GUARD = None


def _lock_for(key: str):
    global _ACCOUNT_LOCKS_GUARD
    import asyncio as _a
    if _ACCOUNT_LOCKS_GUARD is None:
        _ACCOUNT_LOCKS_GUARD = _a.Lock()
    return _ACCOUNT_LOCKS.setdefault(key, _a.Lock())


class FileLock:
    """基于独占创建文件的跨进程锁。拿不到就返回 False，不阻塞。"""

    def __init__(self, path: pathlib.Path):
        self.path = path
        self.fd = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # O_CREAT|O_EXCL 保证只有一个进程能建成功
            self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self.fd, str(os.getpid()).encode())
            return True
        except FileExistsError:
            # 锁文件可能是上次崩溃留下的僵尸，超过 30 分钟就当无效
            try:
                age = time.time() - self.path.stat().st_mtime
                if age > 1800:
                    self.path.unlink(missing_ok=True)
                    return self.acquire()
            except Exception:
                pass
            return False
        except Exception:
            return False

    def release(self) -> None:
        try:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            self.path.unlink(missing_ok=True)
        except Exception:
            pass


# ---------- 账号一轮 ----------
async def run_account_once(account: dict, log: Callable[[str, str], None] | None = None,
                           max_forms: int | None = None, do_login: bool = True,
                           from_list: bool = True, progress: Callable | None = None) -> dict:
    """account: {id, name, profile}。返回汇总 dict。

    同账号重入会被拒绝：返回 {"skipped": "busy"}，不会重复开浏览器。
    """
    s = load_settings()
    acc_key = str(account.get("id") or account.get("name"))

    # 进程内锁
    lk = _lock_for(acc_key)
    if lk.locked():
        db.log_event("account_busy", f"{account.get('name')} 已在运行，跳过", account.get("id"))
        return {"account": account.get("name"), "skipped": "busy", "items": []}

    async with lk:
        # 跨进程锁
        fl = FileLock(LOCK_DIR / f"account_{acc_key}.lock")
        if not fl.acquire():
            db.log_event("account_busy", f"{account.get('name')} 已被其他进程占用，跳过",
                         account.get("id"))
            return {"account": account.get("name"), "skipped": "busy_other_process",
                    "items": []}
        try:
            return await _run_account_inner(account, log, max_forms, do_login,
                                            from_list, progress, s)
        finally:
            fl.release()


async def _run_account_inner(account: dict, log, max_forms, do_login,
                             from_list, progress, s) -> dict:
    max_forms = max_forms or s["max_forms_per_run"]

    def emit(event: str, detail: str = "", level: str = "info"):
        db.log_event(event, detail, account.get("id"), None, level)
        if log:
            log(event, detail)

    acc_id = account["id"]
    profile = account["profile"]
    name = account["name"]
    result: dict[str, Any] = {"account": name, "items": [], "login": None}

    session = Session(profile, headless=s["headless"])
    try:
        await session.start()
    except Exception as e:
        emit("session_start_failed", str(e)[:300], "error")
        result["error"] = str(e)[:300]
        return result

    try:
        if do_login:
            shot = str(SHOT_DIR / f"login_{pathlib.Path(profile).name}.png")
            lr = await login_flow(session, name, shot_path=shot)
            result["login"] = lr
            emit("login" + ("_ok" if lr["ok"] else "_fail"), json.dumps(lr, ensure_ascii=False),
                 "info" if lr["ok"] else "error")
            if not lr["ok"]:
                db.ex("UPDATE accounts SET status='expired' WHERE id=?", (acc_id,))
                return result
        else:
            if not await session.logged_in():
                emit("not_logged_in", "需要扫码", "error")
                return result

        me = await session.whoami()
        if me and account.get("name") and me != account["name"]:
            emit("account_mismatch", f"期望 {name} 实际 {me}", "warn")
            name = me
            result["account"] = me
        await session.save_state()
        db.ex("UPDATE accounts SET last_login_at=?, last_scan_at=?, status='active' WHERE id=?",
              (time.time(), time.time(), acc_id))

        # 1) 清点消息列表
        receipts = await ops.list_receipts(session.page)
        emit("inventory", f"共 {len(receipts)} 条，未完成 {sum(1 for r in receipts if not r['completed'])}")

        for r in receipts:
            fid = r["id"]
            db.upsert_form(fid, r["text"], clean_title(r["text"]),
                           classify(r["text"], None), None)

        todo = [r for r in receipts if not r["completed"]]
        # 记下平台真实进度，界面按这个显示，而不是"本项目提交过几个"
        db.update_list_snapshot(acc_id, len(receipts),
                                sum(1 for r in receipts if r["completed"]), len(todo))
        emit("todo", f"{len(todo)} 份待处理（清单 {len(receipts)} 条）")

        # 2) 逐份处理（已完成的不碰，省时间也降风险）
        done = 0
        for r in todo:
            if done >= max_forms:
                emit("run_capped", f"本轮上限 {max_forms}")
                break
            fid = r["id"]
            ans = assemble_answer(fid, name) if s["rotate_variants"] else db.get_answer(fid)
            if not ans:
                emit("no_answer", f"表单 {fid} 缺答案：{r['text'][:40]}", "warn")
                result["items"].append({"form_id": fid, "status": "no_answer",
                                        "title": r["text"][:80]})
                continue
            try:
                one = await process_form(session, fid, ans, acc_id, from_list=from_list, seed=name)
            except Exception as e:
                one = {"form_id": fid, "status": "failed", "detail": str(e)[:300]}
            one["title"] = r["text"][:80]
            one["variant"] = ans.get("variant", "")
            if ans.get("pool_used"):
                one["pool_used"] = ans["pool_used"]
            result["items"].append(one)
            db.record_submission(acc_id, fid, one["status"], one.get("count"),
                                 one.get("detail", ""), ans.get("variant", ""))
            emit(one["status"], json.dumps(one, ensure_ascii=False),
                 "info" if one["status"] in ("submitted", "already") else "warn")
            if progress:
                progress(one)
            done += 1
            await asyncio.sleep(1.2)

        db.ex("UPDATE accounts SET last_scan_at=? WHERE id=?", (time.time(), acc_id))
        emit("run_finished", f"处理 {done} 份")
        return result
    finally:
        await session.save_state()
        await session.close()


# ---------- 只登录（扫码建档） ----------
async def login_only(profile: str, headless: bool = False) -> dict:
    s = load_settings()
    sess = Session(profile, headless=headless)
    await sess.start()
    try:
        shot = str(SHOT_DIR / f"login_{pathlib.Path(profile).name}.png")
        lr = await login_flow(sess, None, shot_path=shot)
        if not lr["ok"]:
            return lr
        name = lr["account"]
        acc_id = db.upsert_account(name, profile)
        db.log_event("login_ok", json.dumps(lr, ensure_ascii=False), acc_id)
        return {**lr, "account_id": acc_id}
    finally:
        await sess.save_state()
        await sess.close()