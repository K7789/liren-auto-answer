# -*- coding: utf-8 -*-
"""停止服务：只关属于本项目的进程，不误伤别的 Python 程序。

注意 wmic 在 Win11 部分版本已被移除，这里优先用 PowerShell 的 CIM 接口，
拿不到再退回 tasklist 的窗口标题匹配。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = 8790
MARKERS = ("main.py", "run.py", "uvicorn")


def _ps(script: str) -> str:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=25)
        return r.stdout or ""
    except Exception:
        return ""


def list_python_processes() -> list:
    """返回 [(pid, cmdline), ...]，用 PowerShell CIM 拿。"""
    out = _ps(
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    if not out.strip():
        return []
    try:
        data = json.loads(out)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    rows = []
    for d in data:
        try:
            rows.append((int(d.get("ProcessId")), d.get("CommandLine") or ""))
        except Exception:
            continue
    return rows


def pids_of_project() -> list:
    me = os.getpid()
    found = []
    for pid, cmd in list_python_processes():
        if pid == me:
            continue
        low = cmd.lower()
        if not any(m in low for m in MARKERS):
            continue
        # 只要本项目的：命令行里出现本目录，或裸的 run.py（main.py 是旧入口，保留识别）
        if ROOT.lower() in low or "main.py" in low or "run.py" in low:
            found.append(pid)
    return found


def port_owner() -> int | None:
    """谁在监听 8790（比命令行更可靠，能兜住改过名字的情况）。"""
    out = _ps(
        f"(Get-NetTCPConnection -LocalPort {PORT} -State Listen "
        f"-ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess")
    out = out.strip()
    try:
        pid = int(out)
        return pid or None
    except Exception:
        return None


def kill(pid: int, hard: bool) -> None:
    args = ["taskkill", "/PID", str(pid)]
    if hard:
        args.append("/F")
    try:
        subprocess.run(args, capture_output=True, timeout=10)
    except Exception:
        pass


def alive(pid: int) -> bool:
    out = _ps(f"if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{ 'yes' }}")
    return "yes" in out


def main() -> int:
    print("[1/3] 查找本项目的服务进程…")
    targets = set(pids_of_project())

    owner = port_owner()
    if owner and owner not in targets:
        # 端口被占但不在我们名单里：确认一下它是不是本项目的
        for pid, cmd in list_python_processes():
            if pid == owner and any(m in cmd.lower() for m in MARKERS):
                targets.add(pid)
                break
        else:
            print(f"      [!] 端口 {PORT} 被 PID {owner} 占用，但它不像本项目的进程，不处理。")
            print(f"          确认是谁：netstat -ano | findstr {PORT}")
            return 0

    if not targets:
        print("      没有找到正在运行的服务（可能已经关了）")
        return 0

    print("      找到: " + ", ".join(str(p) for p in sorted(targets)))

    print("[2/3] 关闭中…")
    # 先走 HTTP 优雅退出：uvicorn 会关掉调度器、等浏览器 context 收尾，
    # 不会留下 profile 锁。Windows 下控制台进程不吃 taskkill 的软信号，
    # 所以"优雅"这条只能靠接口。
    graceful = False
    try:
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/shutdown", method="POST")
        urllib.request.urlopen(req, timeout=6).read()
        graceful = True
        print("      已发送优雅停止请求")
    except Exception as e:
        print(f"      优雅停止不可用（{str(e)[:60]}），改用结束进程")

    if graceful:
        for _ in range(20):
            time.sleep(0.5)
            if not any(alive(p) for p in targets):
                break

    left = [p for p in targets if alive(p)]
    if left:
        print(f"      还有 {len(left)} 个没退出，强制结束…")
        for p in left:
            kill(p, hard=True)
        time.sleep(2)
        left = [p for p in targets if alive(p)]

    print("[3/3] 检查结果…")
    if left:
        print(f"      [X] 还有 {len(left)} 个没关掉: {left}")
        print("          可以手动在任务管理器结束 python.exe")
        return 1
    if port_owner():
        print(f"      [!] 进程已关，但端口 {PORT} 还被占着，稍等几秒再试")
        return 1
    print("      已全部关闭，端口已释放。")
    return 0


if __name__ == "__main__":
    sys.exit(main())