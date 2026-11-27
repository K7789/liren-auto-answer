# -*- coding: utf-8 -*-
"""自检：环境、依赖、浏览器、数据库、账号登录态、答案覆盖率。

用法：py -3.12 doctor.py
"""
from __future__ import annotations

import asyncio
import json
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

OK = "  [OK]   "
BAD = "  [!!]   "


def line(ok: bool, msg: str) -> None:
    print((OK if ok else BAD) + msg)


def check_env() -> None:
    print("== 环境 ==")
    line(sys.version_info >= (3, 9), f"Python {sys.version.split()[0]}")
    for mod in ("playwright", "fastapi", "uvicorn"):
        try:
            __import__(mod)
            line(True, f"依赖 {mod}")
        except Exception as e:
            line(False, f"依赖 {mod} 缺失: {e}")

    from app.browser import find_chromium
    exe = find_chromium()
    line(bool(exe), f"Chromium: {exe or '未找到，请跑 playwright install chromium'}")


def check_db() -> None:
    print("\n== 数据库 ==")
    from app import db
    s = db.stats()
    line(s["accounts"] > 0, f"账号 {s['accounts']} 个")
    line(s["forms"] > 0, f"表单 {s['forms']} 份")
    line(s["answers"] > 0, f"答案 {s['answers']} 份")

    missing = []
    for f in db.forms():
        if not db.answer_variants(f["id"]):
            missing.append((f["id"], f["clean_title"][:50]))
    line(not missing, f"缺答案的表单 {len(missing)} 份")
    for fid, t in missing[:15]:
        print(f"           - {fid} {t}")


async def check_logins() -> None:
    print("\n== 登录态 ==")
    from app import db
    from app.browser import Session
    for a in db.accounts():
        try:
            sess = Session(a["profile"], headless=True)
            await sess.start()
            try:
                ok = await sess.logged_in()
                who = await sess.whoami() if ok else ""
                line(ok, f"{a['name']:<6} {'登录有效' if ok else '需要重新扫码'} {who}")
            finally:
                await sess.close()
        except Exception as e:
            line(False, f"{a['name']:<6} 启动失败: {str(e)[:90]}")


def check_llm() -> None:
    print("\n== 大模型 ==")
    from app import answer_gen, db
    from app.config import load_settings
    s = load_settings()
    from app.config import ANSWERS_DIR
    s2 = dict(s)
    s2["config_dir"] = str(ANSWERS_DIR)
    if not (s.get("llm_base") and s.get("llm_model")):
        line(False, "未配置（到网页「大模型设置」填 llm_base / llm_model / llm_key）")
        st = db.qb_stats()
        print(f"           题库现有 {st['total']} 题，已覆盖的表单不需要模型也能刷")
        return
    r = answer_gen.test_connection(s)
    line(r["ok"], f"{s['llm_model']} @ {s['llm_base']} " + (str(r.get("reply", ""))[:30] if r["ok"] else str(r.get("error", ""))[:120]))


def main() -> None:
    check_env()
    check_db()
    check_llm()
    if "--no-login" not in sys.argv:
        asyncio.run(check_logins())
    else:
        print("\n== 登录态 == (跳过)")
    print("\n自检结束。")


if __name__ == "__main__":
    main()