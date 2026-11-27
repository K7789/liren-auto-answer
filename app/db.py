"""SQLite 存储层：账号、表单、答案、提交记录、任务队列、日志。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Iterable

from .config import DB_PATH

_LOCK = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT UNIQUE NOT NULL,          -- 平台 /dashboard/me 首行姓名
    profile       TEXT NOT NULL,                 -- 浏览器 profile 目录名
    status        TEXT NOT NULL DEFAULT 'active',-- active | paused | expired
    note          TEXT DEFAULT '',
    created_at    REAL NOT NULL,
    last_login_at REAL,
    last_scan_at  REAL,
    -- 每次巡检记录平台清单快照。
    -- 之前界面的「进度 5/5」统计的是"本项目提交过几个"，不是"平台上做完几个"，
    -- 用户看到 5/5 会误以为只做了 5 份，而实际清单有 37 条。
    list_total     INTEGER DEFAULT 0,
    list_completed INTEGER DEFAULT 0,
    list_todo      INTEGER DEFAULT 0,
    list_synced_at REAL
);

CREATE TABLE IF NOT EXISTS forms (
    id           TEXT PRIMARY KEY,               -- 平台 form id
    title        TEXT NOT NULL DEFAULT '',
    clean_title  TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'unknown',-- practice | homework | notice | unknown
    field_count  INTEGER,
    struct_json  TEXT,                           -- 题目结构：[{i,title,opts,nText}]
    struct_hash  TEXT,
    updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS answers (
    form_id   TEXT NOT NULL,
    variant   TEXT NOT NULL DEFAULT 'base',
    name      TEXT DEFAULT '',
    choice    TEXT NOT NULL DEFAULT '{}',        -- {"0":"C","10":"ABC"}
    text      TEXT NOT NULL DEFAULT '{}',        -- {"23":"科技"}
    source    TEXT DEFAULT 'import',             -- import | llm | manual
    updated_at REAL NOT NULL,
    PRIMARY KEY (form_id, variant)
);

CREATE TABLE IF NOT EXISTS submissions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    form_id    TEXT NOT NULL,
    status     TEXT NOT NULL,       -- submitted | already | failed | fill_failed | struct_mismatch | not_found | skipped
    count      INTEGER,
    detail     TEXT DEFAULT '',
    variant    TEXT DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sub_account ON submissions(account_id, created_at DESC);

CREATE TABLE IF NOT EXISTS tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    form_id    TEXT,
    kind       TEXT NOT NULL,        -- login | scan | run_form | mark_read
    status     TEXT NOT NULL DEFAULT 'pending', -- pending | running | done | failed
    detail     TEXT DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- ============ 主观题答案池 ============
-- 客观题只有唯一正确答案，一题一条就够。
-- 简答/论述是自由发挥，必须一题多条、按账号分配，否则 9 个人交一模一样。
CREATE TABLE IF NOT EXISTS answer_pool (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    qhash      TEXT NOT NULL,
    kind       TEXT NOT NULL,          -- short | essay
    text       TEXT NOT NULL,
    fp         TEXT NOT NULL,          -- 归一化指纹，防完全相同
    angle      TEXT DEFAULT '',        -- 生成时用的写法角度
    source     TEXT DEFAULT 'llm',     -- llm | manual | import | seed
    model      TEXT DEFAULT '',
    used_by    INTEGER DEFAULT 0,      -- 被分配过几次
    assignees  TEXT DEFAULT '',        -- 已分配给哪些账号（逗号分隔）
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pool ON answer_pool(qhash, fp);
CREATE INDEX IF NOT EXISTS idx_pool_q ON answer_pool(qhash);

-- ============ 题库：一道题一条，跨表单/跨账号复用 ============
CREATE TABLE IF NOT EXISTS question_bank (
    qhash      TEXT PRIMARY KEY,           -- 归一化题干+选项数 的 sha256
    kind       TEXT NOT NULL DEFAULT 'single',  -- single|multi|blank|judge|short|essay
    stem       TEXT NOT NULL DEFAULT '',   -- 归一化题干（去题号去空白）
    raw_title  TEXT DEFAULT '',            -- 原始题干（人工核对用）
    options    TEXT DEFAULT '[]',          -- JSON: 选项全文数组
    answer     TEXT NOT NULL DEFAULT '',   -- 单行答案：C / ABD / 科技 / 正确 / 长文本
    source     TEXT DEFAULT 'llm',         -- llm | manual | import
    confidence REAL DEFAULT 0.0,
    model      TEXT DEFAULT '',
    hits       INTEGER DEFAULT 0,          -- 被复用次数（越高越可信）
    verified   INTEGER DEFAULT 0,          -- 人工确认过
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qb_kind ON question_bank(kind);

-- 表单 ↔ 题目 的对应关系（生成时回填，供题库复用与审计）
CREATE TABLE IF NOT EXISTS form_questions (
    form_id  TEXT NOT NULL,
    idx      INTEGER NOT NULL,             -- 题号 i
    qhash    TEXT NOT NULL,
    kind     TEXT NOT NULL DEFAULT 'single',
    PRIMARY KEY (form_id, idx)
);

-- 生成任务：记录每次批量生成的结果，便于断点续跑
CREATE TABLE IF NOT EXISTS gen_jobs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',  -- pending|running|done|failed|partial
    total      INTEGER DEFAULT 0,
    reused     INTEGER DEFAULT 0,          -- 题库命中数
    generated  INTEGER DEFAULT 0,          -- 新生成数
    failed     INTEGER DEFAULT 0,
    model      TEXT DEFAULT '',
    detail     TEXT DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER,
    form_id    TEXT,
    level      TEXT NOT NULL DEFAULT 'info',
    event      TEXT NOT NULL,
    detail     TEXT DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_time ON events(created_at DESC);
"""


def conn() -> sqlite3.Connection:
    global _conn
    with _LOCK:
        if _conn is None:
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.executescript(SCHEMA)
            _migrate(_conn)
            _conn.commit()
        return _conn


def _migrate(c: sqlite3.Connection) -> None:
    """给老库补新字段。SQLite 没有 ADD COLUMN IF NOT EXISTS，只能先查再加。"""
    want = {
        "accounts": [("list_total", "INTEGER DEFAULT 0"),
                     ("list_completed", "INTEGER DEFAULT 0"),
                     ("list_todo", "INTEGER DEFAULT 0"),
                     ("list_synced_at", "REAL")],
    }
    for table, cols in want.items():
        try:
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
        except Exception:
            continue
        for name, decl in cols:
            if name not in have:
                try:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                except Exception:
                    pass


def q(sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
    with _LOCK:
        return conn().execute(sql, tuple(args)).fetchall()


def ex(sql: str, args: Iterable = ()) -> int:
    with _LOCK:
        c = conn().execute(sql, tuple(args))
        conn().commit()
        return c.lastrowid or c.rowcount


def one(sql: str, args: Iterable = ()) -> sqlite3.Row | None:
    rows = q(sql, args)
    return rows[0] if rows else None


# ---------- events ----------
def log_event(event: str, detail: str = "", account_id: int | None = None,
              form_id: str | None = None, level: str = "info") -> None:
    ex("INSERT INTO events(account_id, form_id, level, event, detail, created_at) VALUES(?,?,?,?,?,?)",
       (account_id, form_id, level, event, detail, time.time()))


# ---------- accounts ----------
def upsert_account(name: str, profile: str, note: str = "") -> int:
    row = one("SELECT id FROM accounts WHERE name=?", (name,))
    if row:
        ex("UPDATE accounts SET profile=?, last_login_at=? WHERE id=?", (profile, time.time(), row["id"]))
        return int(row["id"])
    return ex("INSERT INTO accounts(name, profile, status, note, created_at, last_login_at) VALUES(?,?,?,?,?,?)",
              (name, profile, "active", note, time.time(), time.time()))


def accounts() -> list[sqlite3.Row]:
    return q("SELECT * FROM accounts ORDER BY id")


# ---------- forms ----------
def upsert_form(fid: str, title: str, clean_title: str, kind: str,
                field_count: int | None, struct: Any | None = None,
                struct_hash: str | None = None) -> None:
    ex("""INSERT INTO forms(id,title,clean_title,kind,field_count,struct_json,struct_hash,updated_at)
          VALUES(?,?,?,?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET
            title=excluded.title, clean_title=excluded.clean_title,
            kind=excluded.kind,
            field_count=COALESCE(excluded.field_count, forms.field_count),
            struct_json=COALESCE(excluded.struct_json, forms.struct_json),
            struct_hash=COALESCE(excluded.struct_hash, forms.struct_hash),
            updated_at=excluded.updated_at""",
       (fid, title, clean_title, kind, field_count,
        json.dumps(struct, ensure_ascii=False) if struct is not None else None,
        struct_hash, time.time()))


def get_form(fid: str) -> sqlite3.Row | None:
    return one("SELECT * FROM forms WHERE id=?", (fid,))


def forms() -> list[sqlite3.Row]:
    return q("SELECT * FROM forms ORDER BY id")


# ---------- answers ----------
def put_answer(fid: str, variant: str, name: str, choice: dict, text: dict, source: str = "import") -> None:
    ex("""INSERT INTO answers(form_id,variant,name,choice,text,source,updated_at)
          VALUES(?,?,?,?,?,?,?)
          ON CONFLICT(form_id,variant) DO UPDATE SET
            name=excluded.name, choice=excluded.choice, text=excluded.text,
            source=excluded.source, updated_at=excluded.updated_at""",
       (fid, variant, name, json.dumps(choice, ensure_ascii=False),
        json.dumps(text, ensure_ascii=False), source, time.time()))


def answer_variants(fid: str) -> list[str]:
    return [r["variant"] for r in q("SELECT variant FROM answers WHERE form_id=? ORDER BY variant", (fid,))]


def get_answer(fid: str, variant: str | None = None) -> dict | None:
    if variant:
        row = one("SELECT * FROM answers WHERE form_id=? AND variant=?", (fid, variant))
    else:
        row = one("SELECT * FROM answers WHERE form_id=? ORDER BY (variant='base') DESC, variant LIMIT 1", (fid,))
    if not row:
        return None
    return {
        "form_id": fid,
        "variant": row["variant"],
        "name": row["name"] or "",
        "choice": json.loads(row["choice"] or "{}"),
        "text": json.loads(row["text"] or "{}"),
        "source": row["source"],
    }


def pick_answer(fid: str, seed: str) -> dict | None:
    """按账号名做确定性轮换，降低多账号同文风险。

    用 sha256 而不是内置 hash()：Python 对 str 的 hash 每个进程都加盐，
    用它会导致每次启动分到的变体都不一样（同一个人两次跑可能交不同文本）。
    """
    import hashlib
    vs = answer_variants(fid)
    if not vs:
        return None
    vs.sort()
    h = hashlib.sha256((fid + "|" + (seed or "")).encode("utf-8")).hexdigest()
    idx = int(h[:8], 16) % len(vs)
    return get_answer(fid, vs[idx])


# ---------- submissions ----------
def record_submission(account_id: int, fid: str, status: str, count: int | None,
                      detail: str = "", variant: str = "") -> None:
    ex("""INSERT INTO submissions(account_id,form_id,status,count,detail,variant,created_at)
          VALUES(?,?,?,?,?,?,?)""",
       (account_id, fid, status, count, detail, variant, time.time()))


def account_form_status(account_id: int) -> dict[str, str]:
    rows = q("""SELECT form_id, status FROM submissions
                WHERE account_id=? ORDER BY created_at ASC""", (account_id,))
    out: dict[str, str] = {}
    for r in rows:
        out[r["form_id"]] = r["status"]
    return out


def stats() -> dict:
    rows = q("""SELECT status, COUNT(*) c FROM submissions GROUP BY status""")
    per = {r["status"]: r["c"] for r in rows}
    today = q("""SELECT COUNT(*) c FROM submissions
                 WHERE status='submitted' AND created_at > ?""",
              (time.time() - 86400,))
    return {
        "by_status": per,
        "submitted_24h": today[0]["c"] if today else 0,
        "accounts": len(q("SELECT id FROM accounts")),
        "forms": len(q("SELECT id FROM forms")),
        "answers": len(q("SELECT form_id FROM answers")),
    }

# ==================== 题库 ====================
def qb_upsert(qhash: str, kind: str, stem: str, raw_title: str,
              options: list, answer: str, source: str = "llm",
              confidence: float = 0.0, model: str = "") -> None:
    now = time.time()
    ex("""INSERT INTO question_bank(qhash,kind,stem,raw_title,options,answer,source,
                                    confidence,model,hits,verified,created_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?,?,0,0,?,?)
          ON CONFLICT(qhash) DO UPDATE SET
            answer=excluded.answer, source=excluded.source,
            confidence=excluded.confidence, model=excluded.model,
            updated_at=excluded.updated_at""",
       (qhash, kind, stem, raw_title, json.dumps(options, ensure_ascii=False),
        answer, source, confidence, model, now, now))


def qb_get(qhash: str) -> dict | None:
    r = one("SELECT * FROM question_bank WHERE qhash=?", (qhash,))
    if not r:
        return None
    d = dict(r)
    d["options"] = json.loads(d["options"] or "[]")
    return d


def qb_hit(qhash: str) -> None:
    ex("UPDATE question_bank SET hits=hits+1 WHERE qhash=?", (qhash,))


def qb_search(kw: str = "", kind: str = "", limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM question_bank WHERE 1=1"
    args: list = []
    if kw:
        sql += " AND (stem LIKE ? OR raw_title LIKE ?)"
        args += [f"%{kw}%", f"%{kw}%"]
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY hits DESC, updated_at DESC LIMIT ?"
    args.append(limit)
    out = []
    for r in q(sql, args):
        d = dict(r)
        d["options"] = json.loads(d["options"] or "[]")
        out.append(d)
    return out


def qb_stats() -> dict:
    rows = q("SELECT kind, COUNT(*) c FROM question_bank GROUP BY kind")
    total = one("SELECT COUNT(*) c FROM question_bank")
    src = q("SELECT source, COUNT(*) c FROM question_bank GROUP BY source")
    return {
        "total": total["c"] if total else 0,
        "by_kind": {r["kind"]: r["c"] for r in rows},
        "by_source": {r["source"]: r["c"] for r in src},
    }


def qb_set_verified(qhash: str, answer: str | None = None) -> None:
    if answer is not None:
        ex("UPDATE question_bank SET answer=?, verified=1, source='manual', updated_at=? WHERE qhash=?",
           (answer, time.time(), qhash))
    else:
        ex("UPDATE question_bank SET verified=1 WHERE qhash=?", (qhash,))


def qb_delete(qhash: str) -> None:
    ex("DELETE FROM question_bank WHERE qhash=?", (qhash,))


# ==================== form_questions ====================
def set_form_questions(fid: str, items: list[tuple]) -> None:
    """items: [(idx, qhash, kind), ...]"""
    ex("DELETE FROM form_questions WHERE form_id=?", (fid,))
    for idx, qhash, kind in items:
        ex("INSERT OR REPLACE INTO form_questions(form_id,idx,qhash,kind) VALUES(?,?,?,?)",
           (fid, idx, qhash, kind))


def get_form_questions(fid: str) -> list:
    return q("SELECT * FROM form_questions WHERE form_id=? ORDER BY idx", (fid,))


# ==================== gen_jobs ====================
def gen_job_start(fid: str, total: int, model: str) -> int:
    now = time.time()
    return ex("""INSERT INTO gen_jobs(form_id,status,total,model,created_at,updated_at)
                 VALUES(?,?,?,?,?,?)""", (fid, "running", total, model, now, now))


def gen_job_finish(jid: int, status: str, reused: int, generated: int, failed: int,
                   detail: str = "") -> None:
    ex("""UPDATE gen_jobs SET status=?, reused=?, generated=?, failed=?, detail=?, updated_at=?
          WHERE id=?""", (status, reused, generated, failed, detail[:500], time.time(), jid))


def gen_jobs(limit: int = 30) -> list:
    return q("SELECT * FROM gen_jobs ORDER BY id DESC LIMIT ?", (limit,))

# ==================== 主观题答案池 ====================
def pool_list(qhash: str) -> list:
    return [dict(r) for r in q("SELECT * FROM answer_pool WHERE qhash=? ORDER BY id", (qhash,))]


def pool_add(qhash: str, kind: str, text: str, fp: str, angle: str = "",
             source: str = "llm", model: str = "") -> bool:
    """加入答案池。指纹重复会被唯一索引挡掉，返回 False。"""
    try:
        ex("""INSERT INTO answer_pool(qhash,kind,text,fp,angle,source,model,
                                     used_by,assignees,created_at)
              VALUES(?,?,?,?,?,?,?,0,'',?)""",
           (qhash, kind, text, fp, angle, source, model, time.time()))
        return True
    except Exception:
        return False


def pool_count(qhash: str) -> int:
    r = one("SELECT COUNT(*) c FROM answer_pool WHERE qhash=?", (qhash,))
    return r["c"] if r else 0


def pool_assign(qhash: str, seed: str) -> dict | None:
    """给某个账号挑一条答案。

    目标是「不同账号尽量拿不同套」。算法：
    1. 先看这个账号是不是已经分过某套 —— 有就沿用（同一个人多次刷同一题答案一致，
       不会出现"这次这样下次那样"的诡异情况）。
    2. 否则在「还没分出去的套」里，挑使用次数最少的。
       这里必须按 assignees 判断，不能只看 used_by ——
       used_by 是累计次数，重置或迁移后会失真。
    3. 全部套都分完了才允许复用，并且挑用得最少的。
    """
    import hashlib
    rows = pool_list(qhash)
    if not rows:
        return None

    # 1) 已经分给过这个账号的，直接沿用
    for r in rows:
        if seed in [x for x in (r["assignees"] or "").split(",") if x]:
            ex("UPDATE answer_pool SET used_by=used_by+1 WHERE id=?", (r["id"],))
            return {"id": r["id"], "text": r["text"], "angle": r["angle"],
                    "fp": r["fp"], "source": r["source"], "reused_for_seed": True}

    # 2) 没分出去的套优先
    free = [r for r in rows if not (r["assignees"] or "").strip()]
    h = int(hashlib.sha256((qhash + "|" + seed).encode()).hexdigest()[:8], 16)
    if free:
        free.sort(key=lambda r: (h + r["id"] * 37) % 1000)
        pick = free[0]
    else:
        # 3) 都分完了，挑分得最少的（按 assignees 人数）
        rows.sort(key=lambda r: (len([x for x in (r["assignees"] or "").split(",") if x]),
                                 (h + r["id"] * 37) % 1000))
        pick = rows[0]
    assignees = [x for x in (pick["assignees"] or "").split(",") if x]
    if seed not in assignees:
        assignees.append(seed)
    ex("UPDATE answer_pool SET used_by=used_by+1, assignees=? WHERE id=?",
       (",".join(assignees), pick["id"]))
    return {"id": pick["id"], "text": pick["text"], "angle": pick["angle"],
            "fp": pick["fp"], "source": pick["source"]}


def pool_stats() -> dict:
    rows = q("""SELECT qhash, COUNT(*) c FROM answer_pool GROUP BY qhash""")
    total = one("SELECT COUNT(*) c FROM answer_pool")
    multi = sum(1 for r in rows if r["c"] >= 2)
    return {
        "questions": len(rows),
        "answers": total["c"] if total else 0,
        "with_variants": multi,
        "avg_per_question": round((total["c"] / len(rows)), 2) if rows else 0,
    }
def update_list_snapshot(account_id: int, total: int, completed: int, todo: int) -> None:
    """记录这次巡检看到的清单情况。"""
    ex("""UPDATE accounts SET list_total=?, list_completed=?, list_todo=?,
          list_synced_at=? WHERE id=?""",
       (total, completed, todo, time.time(), account_id))

# ==================== 数据保留 ====================
def prune(retention_days: int = 30, keep_events: int = 5000) -> dict:
    """清理历史数据，防止长期运行把库撑爆。

    实测按 3257 条/天的速度，events 一年就是 119 万行，
    而界面只显示最近 200 条 —— 老数据纯占空间。
    这里只删「确实没用」的：
      · events 超过保留期且超出最近 N 条
      · submissions 里同账号同表单的旧失败记录（只留最后 3 次，便于排查）
      · gen_jobs 已完成的旧任务
    绝不删：answers / question_bank / answer_pool / forms / accounts
    """
    import time as _t
    cutoff = _t.time() - retention_days * 86400
    out = {}

    # events：留最近 keep_events 条，其余超过保留期的删掉
    row = one("SELECT COUNT(*) c FROM events WHERE created_at < ?", (cutoff,))
    old = row["c"] if row else 0
    n_del = max(0, old - keep_events)
    if n_del:
        # 同样用 total_changes 差值来核对，别信 ex() 的返回值
        with _LOCK:
            before = conn().total_changes
            conn().execute("""DELETE FROM events WHERE id IN (
                                SELECT id FROM events WHERE created_at < ?
                                ORDER BY id ASC LIMIT ?)""", (cutoff, n_del))
            conn().commit()
            out["events_deleted"] = conn().total_changes - before
    else:
        out["events_deleted"] = 0

    # submissions：同账号同表单只保留最近 3 次，避免失败重试把表刷爆
    # 注意：ex() 返回的是 lastrowid 而不是受影响行数，
    # 直接用它当"删除数"会得到毫无意义的巨大数字（实测报 2166）。
    # 用 connection.total_changes 的差值才准。
    def _delete_count(sql: str, args=()) -> int:
        with _LOCK:
            before = conn().total_changes
            conn().execute(sql, args)
            conn().commit()
            return conn().total_changes - before

    out["submissions_deleted"] = _delete_count("""DELETE FROM submissions WHERE id NOT IN (
                     SELECT id FROM (
                       SELECT id, ROW_NUMBER() OVER (
                         PARTITION BY account_id, form_id ORDER BY id DESC) rn
                       FROM submissions
                     ) WHERE rn <= 3)""")

    # gen_jobs：已完成且超过保留期的
    out["gen_jobs_deleted"] = _delete_count("""DELETE FROM gen_jobs
                    WHERE status IN ('done','failed','partial')
                    AND updated_at < ?""", (cutoff,))

    # 回收空间
    try:
        conn().execute("PRAGMA incremental_vacuum")
        conn().commit()
    except Exception:
        pass
    return out


def db_size_mb() -> float:
    try:
        return DB_PATH.stat().st_size / 1024 / 1024
    except Exception:
        return 0.0

def qb_title(qhash: str) -> str:
    """从题库取题干（客观题走这里）。"""
    r = one("SELECT raw_title, stem FROM question_bank WHERE qhash=?", (qhash,))
    if not r:
        return ""
    return (r["raw_title"] or r["stem"] or "").strip()


def title_from_forms(qhash: str) -> str:
    """从 form_questions + forms.struct_json 反查题干（主观题走这里）。

    主观题不进 question_bank，只能靠「哪份表单的哪一题算出了这个指纹」来找。
    每道题都要解一遍 JSON，所以结果缓存在进程内存里。
    """
    global _TITLE_CACHE
    try:
        _TITLE_CACHE
    except NameError:
        _TITLE_CACHE = {}
    if qhash in _TITLE_CACHE:
        return _TITLE_CACHE[qhash]

    hit = q("SELECT form_id, idx FROM form_questions WHERE qhash=? LIMIT 1", (qhash,))
    if not hit:
        return ""
    fid, idx = hit[0]["form_id"], hit[0]["idx"]
    row = one("SELECT struct_json FROM forms WHERE id=?", (fid,))
    if not row or not row["struct_json"]:
        return ""
    try:
        import json as _j
        struct = _j.loads(row["struct_json"])
        for q_ in struct:
            if str(q_.get("i")) == str(idx):
                t = (q_.get("title") or "").strip()
                _TITLE_CACHE[qhash] = t
                return t
    except Exception:
        pass
    return ""
