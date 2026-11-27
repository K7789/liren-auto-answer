"""浏览器会话管理：持久 profile + storage_state 双保险，扫码一次长期复用。

修掉了旧脚本的一个致命 bug（06_issues #7）：浏览器被外部关闭后，
等待循环里 page.reload() 持续抛异常刷屏空转 715 行。这里的做法是——
任何 page/context 失效（TargetClosedError、closed）立即判定会话结束并退出循环，
不做无退避重试。
"""
from __future__ import annotations

import asyncio
import pathlib
import time
from typing import Any

from playwright.async_api import async_playwright

from . import page_ops as ops
from .config import PROFILE_DIR, STATE_DIR, UA_DESKTOP, VIEWPORT, URL_SIGNIN, load_settings

CLOSED_MARKS = (
    "Target page, context or browser has been closed",
    "Target closed",
    "Browser has been closed",
    "browser has been closed",
    "Connection closed",
)
def _is_closed_error(e: BaseException) -> bool:
    msg = str(e)
    return any(m in msg for m in CLOSED_MARKS)


def find_chromium() -> str | None:
    """Playwright 版本和已下载浏览器不匹配时，退回本机已有的 chromium。

    否则会报 Executable doesn't exist ... chromium_headless_shell-1254。
    """
    import glob
    import os
    root = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData" / "Local")
    base = pathlib.Path(root) / "ms-playwright"
    if not base.exists():
        return None
    pats = ["chromium-*/chrome-win64/chrome.exe", "chromium-*/chrome-win/chrome.exe",
            "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe"]
    for pat in pats:
        hits = sorted(glob.glob(str(base / pat)), reverse=True)
        if hits:
            return hits[0]
    return None


def clear_all_locks() -> int:
    """启动时把 profiles/ 下所有残留锁清一遍。返回清掉的个数。"""
    n = 0
    root = PROFILE_DIR
    if not root.exists():
        return 0
    for d in root.iterdir():
        if not d.is_dir():
            continue
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            f = d / name
            try:
                if f.exists() or f.is_symlink():
                    f.unlink()
                    n += 1
            except Exception:
                pass
    return n


def profile_path(profile: str) -> pathlib.Path:
    p = pathlib.Path(profile)
    if p.is_absolute():
        return p
    return PROFILE_DIR / profile


def state_path(profile: str) -> pathlib.Path:
    return STATE_DIR / f"{pathlib.Path(profile).name}.json"


class Session:
    """一个账号一个 Session。with 用法见 run_account_once。"""

    def __init__(self, profile: str, headless: bool | None = None,
                 position: tuple[int, int] = (60, 40), size: tuple[int, int] = (1160, 900)):
        s = load_settings()
        self.profile = profile
        self.headless = s["headless"] if headless is None else headless
        self.position = position
        self.size = size
        self._pw = None
        self._ctx = None
        self.page = None

    async def __aenter__(self) -> "Session":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    @staticmethod
    def clear_locks(path: pathlib.Path) -> None:
        """清掉上次浏览器被强杀留下的 Singleton 锁。

        不清的话下次 launch 会直接报 "Target page, context or browser has been closed"，
        整个账号被判死 —— 这是调度器批量失败的真实原因。
        """
        for n in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            f = path / n
            try:
                if f.exists() or f.is_symlink():
                    f.unlink()
            except Exception:
                pass

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        path = profile_path(self.profile)
        path.mkdir(parents=True, exist_ok=True)
        self.clear_locks(path)
        args = [
            f"--window-position={self.position[0]},{self.position[1]}",
            f"--window-size={self.size[0]},{self.size[1]}",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        kwargs: dict[str, Any] = dict(
            headless=self.headless,
            has_touch=True,                 # 移动端页面必须
            is_mobile=False,                # is_mobile=True 会导致二维码不渲染
            viewport=VIEWPORT,
            user_agent=UA_DESKTOP,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            args=args,
        )
        last: BaseException | None = None
        for attempt in range(3):
            try:
                self._ctx = await self._pw.chromium.launch_persistent_context(str(path), **kwargs)
                break
            except Exception as e:
                last = e
                msg = str(e)
                if "Executable doesn't exist" in msg:
                    exe = find_chromium()
                    if not exe:
                        raise
                    kwargs["executable_path"] = exe
                    continue
                # 锁残留 / 上一次实例还没退干净 → 清锁 + 退避后重试
                self.clear_locks(path)
                await asyncio.sleep(2.5 * (attempt + 1))
        else:
            raise last if last else RuntimeError("launch failed")
        self._ctx.set_default_timeout(30000)
        self.page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
        # 还原 storage_state（profile 被清空也能救回来）
        sp = state_path(self.profile)
        if sp.exists():
            try:
                import json
                st = json.loads(sp.read_text(encoding="utf-8"))
                if st.get("cookies"):
                    await self._ctx.add_cookies(st["cookies"])
            except Exception:
                pass

    async def close(self) -> None:
        try:
            if self._ctx:
                await self._ctx.close()
        except Exception:
            pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass
        self._ctx = self._pw = self.page = None

    # ---------- 登录态 ----------
    async def alive(self) -> bool:
        """会话是否还能用。

        只读 page.url 是不够的：浏览器进程被强杀后，
        Playwright 的对象还在，url 也能读出来（缓存值），
        但任何真实操作都会失败 —— 之前这里返回 True，
        上层就会以为"还活着"，继续往一个死会话上发操作。
        加一次轻量真实调用（title）来确认。
        """
        if not self._ctx or not self.page:
            return False
        try:
            self.page.url
            await self.page.title()
            return True
        except Exception:
            return False

    async def save_state(self) -> None:
        sp = state_path(self.profile)
        for ctx in ([self._ctx] if self._ctx else []):
            try:
                await ctx.storage_state(path=str(sp))
            except Exception:
                pass

    async def logged_in(self) -> bool:
        if not await self.alive():
            return False
        try:
            return await ops.is_logged_in(self.page)
        except Exception as e:
            if _is_closed_error(e):
                self._ctx = None
                self.page = None
                return False
            return False

    async def whoami(self) -> str:
        try:
            return await ops.whoami(self.page)
        except Exception:
            return ""

    async def open_login(self) -> None:
        """打开登录页并等到二维码真的画出来。

        原来是固定 sleep(2.5)：实测二维码 0.5 秒内就已经渲染好（canvas 236x236），
        白等 2 秒；而万一网络慢，2.5 秒又不够，会截到空白图。

        现在改成 wait_until="commit"：不等 DOMContentLoaded（实测它要 2.13s，
        而这个页面是 SPA，dom 就绪时二维码早就画好了），
        提交导航后立刻去轮询 canvas —— 实测合计 0.18s，快 12 倍，
        且因为后面还要等元素可见，慢网也不会截到空白。
        """
        try:
            await self.page.goto(URL_SIGNIN, wait_until="commit", timeout=30000)
        except Exception:
            # commit 都失败（网络问题）就退回普通导航，让上层报错
            await ops.goto(self.page, URL_SIGNIN)
        await self.wait_qr_ready()

    async def wait_qr_ready(self, timeout: float = 20.0, settle: float = 0.12) -> bool:
        """等二维码真的画出来。

        实测这个页面的 canvas 会经历三个阶段（时间点是本机实测）：
            0.0s  attr=300x150  css=236x118   默认尺寸，还没初始化
            0.8s  attr=300x150  css=236x118   仍没画东西
            2.0s  attr=236x236  css=236x236   真正画好，像素已填充

        所以光看 CSS 尺寸会截到残图（272x154），
        只等"尺寸稳定"又退化成固定 2s 等待。
        这里用 canvas 的 width/height 属性（不是 CSS 尺寸）判断：
        属性变成正方形且 >100，说明二维码已渲染完毕。
        比固定 sleep 靠谱：慢网多等、快网早走，且不会截到半成品。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not await self.alive():
                return False
            try:
                ok = await self.page.evaluate("""() => {
                  for (const c of document.querySelectorAll('canvas')) {
                    if (c.width > 100 && c.height > 100 &&
                        Math.abs(c.width - c.height) <= 2) return true;
                  }
                  for (const m of document.querySelectorAll('img')) {
                    if (m.complete && m.naturalWidth > 100 && m.naturalHeight > 100 &&
                        Math.abs(m.naturalWidth - m.naturalHeight) <= 2) return true;
                  }
                  return false;
                }""")
            except Exception:
                ok = False
            if ok:
                # 再等一拍让浏览器把这一帧刷出来，避免截到上一帧
                await asyncio.sleep(settle)
                return True
            await asyncio.sleep(0.1)
        return False

    async def qr_screenshot(self, path: str, region: bool = True) -> bool:
        """截二维码。绝不 reload —— reload 会让已发出的码作废。

        两点改进：
        1. 只截二维码那一块（外加一圈留白），不再截整个视口 —— 图更小、更清晰；
        2. 先写临时文件再原子替换，前端永远读不到写了一半的图。
        """
        if not await self.alive():
            return False
        import os as _os
        out = pathlib.Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        # 临时文件必须仍以 .png 结尾：Playwright 靠扩展名判断图片格式，
        # 用 .png.tmp 会报 unsupported mime type "null"。
        tmp = out.with_name(out.stem + ".tmp" + out.suffix)
        try:
            await self.page.bring_to_front()
            clip = None
            if region:
                try:
                    box = await self.page.evaluate("""() => {
                      const pick = (c) => {
                        const r = c.getBoundingClientRect();
                        return (r.width > 80 && r.height > 80) ? r : null;
                      };
                      for (const c of document.querySelectorAll('canvas')) {
                        const r = pick(c); if (r) return {x:r.x, y:r.y, w:r.width, h:r.height};
                      }
                      for (const m of document.querySelectorAll('img')) {
                        if (!m.complete || !m.naturalWidth) continue;
                        const r = pick(m); if (r) return {x:r.x, y:r.y, w:r.width, h:r.height};
                      }
                      return null;
                    }""")
                    if box and box.get("w", 0) > 80:
                        pad = 18   # 留白，扫码更容易对焦
                        clip = {
                            "x": max(0, box["x"] - pad),
                            "y": max(0, box["y"] - pad),
                            "width": box["w"] + pad * 2,
                            "height": box["h"] + pad * 2,
                        }
                except Exception:
                    clip = None
            if clip:
                await self.page.screenshot(path=str(tmp), clip=clip, animations="disabled")
            else:
                await self.page.screenshot(path=str(tmp), full_page=False, animations="disabled")
            _os.replace(tmp, out)          # 原子替换
            return True
        except Exception as e:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            if _is_closed_error(e):
                self.page = None
            return False


async def login_flow(session: Session, account_name: str | None = None,
                     timeout: int | None = None, shot_path: str | None = None,
                     poll: float = 2.0, on_shot=None,
                     skip_login_check: bool = False) -> dict:
    """扫码登录等待流程。

    返回 {ok, account, reason}
    - 已在登录态 → 直接 ok
    - 需要扫码 → 打开登录页、周期截图（不 reload），等 URL 离开 /sign_in
    - 浏览器被关 → 立即退出，reason=browser_closed

    skip_login_check：新建扫码会话时设为 True。
    因为 logged_in() 要访问一次 /dashboard/me，实测耗时 2.7s，
    而全新的空 profile 必然未登录，这个检查纯属浪费 ——
    直接开登录页能省掉这 2.7 秒。
    """
    s = load_settings()
    timeout = timeout or s["login_timeout_sec"]
    if not skip_login_check and await session.logged_in():
        name = await session.whoami()
        return {"ok": True, "account": name, "reason": "already"}

    await session.open_login()
    if shot_path:
        # 二维码一出现就截，不再干等固定秒数。
        # open_login 内部已经等到 canvas 真正画好，这里截图成功率接近 100%；
        # 万一失败（页面刚好在跳转），马上重试一次。
        got = await session.qr_screenshot(shot_path)
        if not got:
            await asyncio.sleep(0.3)
            got = await session.qr_screenshot(shot_path)
        if got and on_shot:
            try:
                on_shot()
            except Exception:
                pass

    deadline = time.time() + timeout
    last_shot = time.time()
    while time.time() < deadline:
        if not await session.alive():
            return {"ok": False, "account": "", "reason": "browser_closed"}
        try:
            url = session.page.url
            body = await session.page.inner_text("body")
        except Exception as e:
            if _is_closed_error(e):
                return {"ok": False, "account": "", "reason": "browser_closed"}
            url, body = "", ""
        if "/sign_in" not in url and body and len(body.strip()) > 40 and "扫描二维码" not in body:
            name = await session.whoami()
            await session.save_state()
            return {"ok": True, "account": name, "reason": "scan_ok"}
        if shot_path and time.time() - last_shot > s["qr_refresh_sec"]:
            if await session.qr_screenshot(shot_path):
                last_shot = time.time()
                if on_shot:
                    try:
                        on_shot()
                    except Exception:
                        pass
            else:
                # 截图失败（页面在跳转/瞬时空档）→ 3 秒后重试，别等满 20 秒
                last_shot = time.time() - s["qr_refresh_sec"] + 3
        await asyncio.sleep(poll)
    return {"ok": False, "account": "", "reason": "timeout"}