# -*- coding: utf-8 -*-
"""启动器：把 bat 里那些容易出错的事搬到 Python 里做。

bat 只负责两件事：找到 python、把控制权交过来。
找依赖、查端口、开浏览器、崩溃后停住给人看，全部在这里做 ——
因为 bat 出错了只会闪一下窗口，而这里能把原因打出来。
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
import webbrowser


HOST = "127.0.0.1"
PORT = 8790
URL = f"http://{HOST}:{PORT}"
ROOT = os.path.dirname(os.path.abspath(__file__))


def c(s: str) -> str:
    """颜色。只在真终端里用，重定向到文件时自动降级。"""
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return s
    return s


def say(msg: str) -> None:
    print(msg, flush=True)


def step(n: int, total: int, msg: str) -> None:
    say(f"[{n}/{total}] {msg}")


def fail(msg: str, hint: str = "") -> int:
    say("")
    say("  [X] " + msg)
    if hint:
        for line in hint.splitlines():
            say("      " + line)
    say("")
    return 1


# ---------------- 依赖 ----------------
REQUIRED = (("playwright", "playwright"), ("fastapi", "fastapi"),
            ("uvicorn", "uvicorn"))


def check_deps() -> list:
    missing = []
    for mod, pkg in REQUIRED:
        try:
            __import__(mod)
        except Exception:
            missing.append(pkg)
    return missing


def install_deps(pkgs: list) -> bool:
    mirrors = [
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        "https://mirrors.aliyun.com/pypi/simple",
        "https://pypi.org/simple",
    ]
    for m in mirrors:
        say(f"      尝试镜像 {m.split('/')[2]} ...")
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-i", m] + pkgs,
            cwd=ROOT)
        if r.returncode == 0:
            return True
    return False


def ensure_browser() -> None:
    """playwright 的 chromium 没装时，任何自动化都会失败，这里提前拦。"""
    try:
        sys.path.insert(0, ROOT)
        from app.browser import find_chromium
        exe = find_chromium()
    except Exception:
        exe = None
    if exe:
        say(f"      Chromium: {os.path.basename(os.path.dirname(os.path.dirname(exe)))}")
        return
    say("      Chromium 未安装，正在下载（约 130MB，只需一次）...")
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], cwd=ROOT)


# ---------------- 端口 ----------------
def port_busy() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.6)
        return s.connect_ex((HOST, PORT)) == 0


def our_server_running() -> bool:
    """端口被占时，判断是不是我们自己的服务。"""
    try:
        import urllib.request
        with urllib.request.urlopen(f"{URL}/api/overview", timeout=2) as r:
            body = r.read(400).decode("utf-8", "ignore")
        return "accounts" in body or "stats" in body
    except Exception:
        return False


# ---------------- 子命令 ----------------
def cmd_serve(args) -> int:
    total = 3
    step(1, total, f"Python {sys.version.split()[0]}  ({sys.executable})")

    missing = check_deps()
    if missing:
        step(2, total, "缺少依赖 " + ", ".join(missing) + "，正在安装...")
        if not install_deps(missing):
            return fail("依赖安装失败",
                        "检查网络，或手动执行：\n"
                        f"{sys.executable} -m pip install -r requirements.txt")
    else:
        step(2, total, "依赖就绪")

    ensure_browser()

    if port_busy():
        if our_server_running():
            say(f"[3/3] 服务已经在运行，直接打开 {URL}")
            webbrowser.open(URL)
            say("")
            say("  已有实例在跑，本次不重复启动。")
            say("  要重启请先在任务栏关掉那个窗口，或运行 停止.bat")
            return 0
        return fail(f"端口 {PORT} 被别的程序占用",
                    f"先关掉占用它的程序，或改 run.py 顶部的 PORT。\n"
                    f"查看是谁占用：netstat -ano | findstr {PORT}")

    step(3, total, f"启动服务 {URL}")
    if not args.no_browser:
        # 等端口真的起来再开浏览器，否则会看到"无法访问"
        def _open():
            for _ in range(60):
                if port_busy():
                    break
                time.sleep(0.5)
            webbrowser.open(URL)

        import threading
        threading.Thread(target=_open, daemon=True).start()

    import uvicorn
    from app.api import app as fastapi_app, bind_server

    config = uvicorn.Config(fastapi_app, host=HOST, port=PORT,
                            log_level="info", access_log=False,
                            # 网页开着时 SSE 长连接不会自己断，
                            # 不设超时的话优雅停止会永远卡在 "Waiting for connections to close"
                            timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    # 把自己交给 /api/shutdown，停止脚本才能优雅关掉
    bind_server(server)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    say("")
    say("  服务已停止。")
    return 0


def cmd_daemon(args) -> int:
    step(1, 2, f"Python {sys.version.split()[0]}")
    missing = check_deps()
    if missing:
        if not install_deps(missing):
            return fail("依赖安装失败")
    ensure_browser()

    from app import scheduler
    import asyncio
    step(2, 2, f"常驻调度器启动，每 {args.interval} 分钟一轮。Ctrl+C 结束")
    try:
        asyncio.run(scheduler.loop(args.interval))
    except KeyboardInterrupt:
        say("")
        say("  已停止。")
    return 0


def cmd_doctor(args) -> int:
    sys.argv = [sys.argv[0]]
    import runpy
    runpy.run_path(os.path.join(ROOT, "doctor.py"), run_name="__main__")
    return 0


def cmd_run(args) -> int:
    from app import scheduler
    import asyncio
    say(f"跑一轮全部账号，并发 {args.concurrency}")
    stats = asyncio.run(scheduler._cycle(args.concurrency))
    say(f"完成：{stats}")
    return 0




def cmd_import(args) -> int:
    from app import importer
    r = importer.import_all()
    say("导入完成：")
    for k, v in r.items():
        say(f"  {k}: {v}")
    return 0

def main() -> int:
    ap = argparse.ArgumentParser(prog="run", add_help=True)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("serve", help="启动工作台（默认）")
    p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("daemon", help="只跑常驻调度器")
    p.add_argument("interval", nargs="?", type=int, default=20, help="巡检间隔（分钟）")
    p.set_defaults(func=cmd_daemon)

    p = sub.add_parser("doctor", help="自检")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("import", help="导入旧项目数据")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("run", help="跑一轮就退出")
    p.add_argument("concurrency", nargs="?", type=int, default=2)
    p.set_defaults(func=cmd_run)

    args = ap.parse_args()
    if not getattr(args, "func", None):
        args = ap.parse_args(["serve"])
    try:
        return args.func(args)
    except ModuleNotFoundError as e:
        return fail(f"缺少模块：{e.name}", "先运行 自检.bat 看看缺什么")
    except Exception as e:
        import traceback
        say("")
        say("  [X] 启动过程中出错：")
        say("      " + str(e)[:300])
        say("")
        say("  详细信息：")
        for line in traceback.format_exc().splitlines()[-8:]:
            say("      " + line)
        return 1


if __name__ == "__main__":
    sys.exit(main())