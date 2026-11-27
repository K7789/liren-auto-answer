"""页面操作原语：全部来自旧项目实战验证过的行为。

关键约束（不要改，改了就会失效）：
1. 移动端页面 —— 必须 has_touch=True，所有点击用 tap()，mouse click() 不触发请求。
2. 选项是 <input type=checkbox> + Vue 互斥，点击后要重新读取真实状态，不能依赖旧快照。
3. 提交后必弹 .new-modal，必须点叶子节点文本精确等于「确定」。
4. 二维码页面不能频繁 reload，每次 reload 生成新码，截图立刻作废。
5. 结果只信表单详情页的「N 数据」。
"""
from __future__ import annotations

import asyncio
import random
import re

from .config import LETTERS, URL_FORM, URL_FORM_NEW, URL_ME, URL_RECEIPTS

STATE_JS = """() => [...document.querySelectorAll('.field')].map((f,i)=>{
    const sel=[...f.querySelectorAll('.option-item')]
        .filter(o=>o.querySelector('input') && o.querySelector('input').checked)
        .map(o=>o.querySelector('.option-item-name') ? o.querySelector('.option-item-name').innerText.trim() : '');
    const inp=f.querySelector('input.field-value');
    return {i, sel, val: inp? inp.value : null,
            title:(f.querySelector('.field-title')?.innerText||'').trim(),
            desc:(f.querySelector('.field-description')?.innerText||'').trim(),
            opts:[...f.querySelectorAll('.option-item-name')].map(e=>e.innerText.trim()),
            nText:f.querySelectorAll('input.field-value').length};
  })"""

CLICK_OK_JS = """() => {
  const m = document.querySelector('.new-modal');
  if (!m) return 'no-modal';
  const leaves = [...m.querySelectorAll('*')].filter(
      e => e.children.length === 0 && e.textContent.trim() === '确定');
  if (leaves.length) { leaves[0].click(); return 'clicked'; }
  const btns = [...m.querySelectorAll('.btn, a, button, div')].filter(
      e => e.textContent.trim() === '确定');
  if (btns.length) { btns[0].click(); return 'clicked-btn'; }
  return 'not-found';
}"""

RECEIPT_JS = r"""() => {
  const out = [];
  document.querySelectorAll('a.receipt-item').forEach(a => {
    const gid = a.getAttribute('data-gid') || '';
    const href = a.getAttribute('href') || '';
    let fid = '';
    let m = gid.match(/Form\/(\d+)/) || href.match(/forms\/(\d+)/);
    if (m) fid = m[1];
    if (!fid) return;
    out.push({
      id: fid,
      completed: (a.className || '').includes('receipt-item-completed'),
      text: (a.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120)
    });
  });
  const seen = new Set(), uniq = [];
  out.forEach(o => { if (!seen.has(o.id)) { seen.add(o.id); uniq.push(o); } });
  return uniq;
}"""


def jitter(lo: float, hi: float) -> float:
    return random.uniform(lo, hi)


def flatten(text: str) -> str:
    """把答案压成单行。

    平台所有主观题都是单行 <input>，不是 textarea ——
    往里面填带 \n 的文本时，浏览器会把换行替换成空格，
    于是"填进去的"和"校验时读回来的"永远不相等，
    fill() 会重试 4 轮后判定失败（实测所有长论述题都卡在这）。
    所以写入前先压成单行，校验也用同样的规则。
    """
    if not text:
        return ""
    t = str(text).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    t = t.replace("\t", " ")
    t = re.sub(r"[ \u3000]{2,}", " ", t)
    return t.strip()


NET_ERRORS = ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION", "ERR_NETWORK", "ERR_TIMED_OUT",
              "ERR_NAME_NOT_RESOLVED", "net::ERR", "Timeout")


async def goto(page, url: str, wait: str = "domcontentloaded", tries: int = 3) -> bool:
    """带退避的导航。网络抖动时不抛异常，交给上层判空。

    旧项目里 page.goto 偶发 ERR_EMPTY_RESPONSE，一次失败就会把整份表单判死；
    这里重试 3 次（0.8s / 2s 退避），仍失败才上报 False。
    """
    last = None
    for k in range(tries):
        try:
            await page.goto(url, wait_until=wait)
            return True
        except Exception as e:
            last = e
            if k < tries - 1:
                await asyncio.sleep(0.8 * (k + 1) ** 2)
    raise last if last else RuntimeError("goto failed")


async def is_logged_in(page) -> bool:
    """URL 离开 sign_in 且 /dashboard/me 首行能读到姓名。"""
    try:
        await goto(page, URL_ME)
        await asyncio.sleep(1.6)
    except Exception:
        return False
    if "/sign_in" in page.url:
        return False
    try:
        txt = await page.inner_text("body")
    except Exception:
        return False
    lines = [l.strip() for l in txt.split("\n") if l.strip()]
    if not lines:
        return False
    first = lines[0]
    # 登录页文案特征直接判否
    if "扫描二维码" in txt or "扫码" in txt or "登录" == first:
        return False
    return len(first) <= 20


# 姓名后面紧跟的就是这些「页面结构词」。用它们确认第一行是姓名而不是别的东西。
_ME_STRUCT = {"个人资料", "微主页", "提醒", "通讯录", "完善个人资料", "流程",
              "加入组织", "管理工作台", "消息", "工作台", "我的", "首页",
              "未读", "已读", "全部", "课程", "作业", "设置", "退出",
              # 站名和登录页文案也不能当姓名（未登录时这些是页面上唯一的文本）
              "立人微教", "用微信扫描二维码以登录", "扫描二维码", "登录"}


async def whoami(page) -> str:
    """读当前登录者的姓名。

    平台 /dashboard/me 的结构是：第一行姓名，第二行「个人资料」，再下面是
    「微主页/提醒/通讯录/…」，消息区里还会出现「消息 8 未读」这种带数字的行。

    之前的实现直接取 lines[0]，某次拿到的是「未读」——
    因为在列表没渲染完的空档里，第一行恰好是消息区的「未读」标签。
    结果把一个真实账号建档成了叫「未读」的幽灵账号。

    现在的做法：取第一个「不像结构词、长度合理、不含数字」的行，
    并优先要求它的下一行是「个人资料」（这是本页面最稳的特征）。
    """
    await goto(page, URL_ME)
    await asyncio.sleep(1.8)
    try:
        txt = await page.inner_text("body")
    except Exception:
        return ""
    lines = [l.strip() for l in txt.split("\n") if l.strip()]
    if not lines:
        return ""

    # 不在个人页（比如未登录停在登录页）→ 直接返回空，
    # 否则会把站名、登录文案当成姓名建出幽灵账号
    if "/sign_in" in (page.url or ""):
        return ""
    if not any(l in _ME_STRUCT for l in lines[:8]):
        return ""

    # 首选：后面紧跟「个人资料」的那一行
    for i, ln in enumerate(lines[:-1]):
        if lines[i + 1] == "个人资料" and _looks_like_name(ln):
            return ln

    # 次选：任何像姓名的行
    for ln in lines[:12]:
        if _looks_like_name(ln):
            return ln
    return lines[0]


def _looks_like_name(s: str) -> bool:
    if not s or s in _ME_STRUCT:
        return False
    if len(s) > 20 or len(s) < 1:
        return False
    # 姓名里不会出现数字和明显的界面词
    if any(ch.isdigit() for ch in s):
        return False
    if "未读" in s or "消息" in s:
        return False
    return True


async def data_count(page, fid: str, tries: int = 4) -> int:
    """表单详情页文本里的「N 数据」。唯一可信的成功判据。"""
    for _ in range(tries):
        try:
            await goto(page, URL_FORM.format(ns=25, fid=fid))
            await asyncio.sleep(1.7)
            body = await page.inner_text("body")
            m = re.search(r"(\d+)\s*数据", body)
            if m:
                return int(m.group(1))
        except Exception:
            pass
        await asyncio.sleep(1.2)
    return -1


async def load_more_receipts(page, max_click: int = 25, settle: int = 3) -> int:
    """把消息列表滚到底，点完所有「加载更多」。返回实际点击次数。

    这里有个真实的竞态：页面刚打开时列表还在渲染，「加载更多」按钮尚未出现，
    旧逻辑一看到 count==0 就 return，结果只拿到首屏那几条
    （实测有账号只抓到 10 条，实际有 36 条），
    于是把这个账号剩下的作业全判成"已完成"跳过 —— 静默漏做，最难发现。

    现在的做法：连续 settle 次都没找到按钮才认为真的到底了；
    每点一次就重新计数，点了之后必须等列表真的变长才继续。
    """
    clicks = 0
    empty_rounds = 0
    last_count = -1
    for _ in range(max_click + settle * 2):
        try:
            n_items = await page.evaluate(
                "() => document.querySelectorAll('a.receipt-item').length")
        except Exception:
            n_items = 0

        more = page.locator("text=加载更多")
        cnt = await more.count()
        if cnt == 0:
            # 连续几轮都没有按钮，且条目数不再变化，才算真的到底
            empty_rounds += 1
            if empty_rounds >= settle and n_items == last_count:
                return clicks
            last_count = n_items
            await asyncio.sleep(0.8)
            continue

        empty_rounds = 0
        try:
            await more.first.scroll_into_view_if_needed()
            await more.first.tap()
            clicks += 1
        except Exception:
            # 点不动就再等一轮，别直接放弃
            await asyncio.sleep(0.8)
            continue
        # 等列表真的变长（最多 4 秒），没变长也不要紧，下一轮继续
        for _ in range(8):
            await asyncio.sleep(0.5)
            try:
                now = await page.evaluate(
                    "() => document.querySelectorAll('a.receipt-item').length")
            except Exception:
                now = n_items
            if now > n_items:
                break
        last_count = -1
    return clicks


async def list_receipts(page, load_all: bool = True) -> list[dict]:
    """消息（回执）列表 → [{id, completed, text}]。入口必须走这里，回执才会变已读。"""
    await goto(page, URL_RECEIPTS)
    # 等首屏真的渲染出来再开始数，否则会数到 0 条
    for _ in range(20):
        await asyncio.sleep(0.5)
        try:
            n = await page.evaluate(
                "() => document.querySelectorAll('a.receipt-item').length")
        except Exception:
            n = 0
        if n > 0:
            break
    await asyncio.sleep(0.8)
    if load_all:
        await load_more_receipts(page)
    try:
        return await page.evaluate(RECEIPT_JS)
    except Exception:
        return []


async def open_form_from_receipts(page, fid: str) -> str:
    """从消息列表点开某表单（保证回执已读），再进填写页。

    返回 OK / NOT_IN_LIST / NO_FIELDS / ALREADY
    """
    await goto(page, URL_RECEIPTS)
    await asyncio.sleep(2.2)
    sel = f'a.receipt-item[data-gid="gid://skylark/Form/{fid}"]'
    alt = f'a[href="/namespaces/25/forms/{fid}"]'
    link = page.locator(sel)
    if await link.count() == 0:
        # 兼容另一种 DOM（直接用 href）
        link = page.locator(alt)
    if await link.count() == 0:
        await load_more_receipts(page, 8)
        link = page.locator(sel)
        if await link.count() == 0:
            link = page.locator(alt)
        if await link.count() == 0:
            return "NOT_IN_LIST"
    try:
        await link.first.scroll_into_view_if_needed()
        await asyncio.sleep(jitter(0.2, 0.5))
        await link.first.tap()
    except Exception:
        return "NOT_IN_LIST"
    try:
        await page.wait_for_load_state("domcontentloaded")
    except Exception:
        pass
    await asyncio.sleep(2.0)

    # 详情页：底部「再填一份 / 去填写」
    if await page.locator(".field").count() == 0:
        btn = page.locator("footer a.btn-primary")
        if await btn.count() > 0:
            try:
                await btn.first.tap()
                await page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(2.0)
            except Exception:
                pass

    for _ in range(8):
        if await page.locator(".field").count() > 0:
            return "OK"
        await asyncio.sleep(1.0)
        if "/responses" in page.url and not page.url.endswith("/new"):
            return "ALREADY"
    return "NO_FIELDS"


async def open_new_direct(page, fid: str) -> str:
    """直接开填写页（更快，但回执不会变已读；使用前确保需求允许）。"""
    await goto(page, URL_FORM_NEW.format(ns=25, fid=fid))
    for _ in range(10):
        await asyncio.sleep(1.0)
        if await page.locator(".field").count() > 0:
            return "OK"
        if "/responses" in page.url and not page.url.endswith("/new"):
            return "ALREADY"
        btn = page.locator("footer a.btn-primary")
        if await btn.count() > 0:
            try:
                await btn.first.tap()
                await asyncio.sleep(1.2)
            except Exception:
                pass
    return "NO_FIELDS"


async def read_struct(page) -> list[dict]:
    try:
        return await page.evaluate(STATE_JS)
    except Exception:
        return []


async def _read_state(page, i: int) -> dict:
    js = """(k) => {
        const f = document.querySelectorAll('.field')[k];
        if (!f) return {sel:[], val:null};
        const sel = [...f.querySelectorAll('.option-item')]
          .filter(o => o.querySelector('input') && o.querySelector('input').checked)
          .map(o => o.querySelector('.option-item-name') ? o.querySelector('.option-item-name').innerText.trim() : '');
        const inp = f.querySelector('input.field-value');
        return {sel, val: inp ? inp.value : null};
    }"""
    return await page.evaluate(js, i)


async def fill(page, ans: dict, jit=(0.06, 0.22), rounds: int = 4) -> list[int]:
    """按答案填表。每点一次都重读真实状态（对抗草稿恢复 + 单选互斥）。

    返回仍未填对的题号列表，空表示全部一致。
    """
    choice = ans.get("choice") or {}
    text = ans.get("text") or {}
    bad: list[int] = []

    for _round in range(rounds):
        struct = await read_struct(page)
        for s in struct:
            i = s["i"]
            c = choice.get(str(i))
            t = text.get(str(i))
            # 这一题既没有选项也没有输入框（纯展示的课堂活动说明），跳过
            if not s.get("opts") and int(s.get("nText") or 0) == 0:
                continue
            if c is not None:
                nopt = len(s["opts"])
                # 答案字母数可能超过实际选项数 → 剔除越界
                want = {ch for ch in str(c).upper() if ch in LETTERS[:nopt]}
                have = {x for x in s["sel"] if x}
                if want == have:
                    continue
                items = page.locator(".field").nth(i).locator(".option-item")
                for ch in LETTERS[:nopt]:
                    cur = await _read_state(page, i)
                    have = {x for x in cur["sel"] if x}
                    if cur["val"] is not None:
                        break
                    need = (ch in want) != (ch in have)
                    if not need:
                        continue
                    try:
                        await items.nth(LETTERS.index(ch)).tap()
                    except Exception:
                        await items.nth(LETTERS.index(ch)).click(force=True)
                    await asyncio.sleep(jitter(*jit))
            elif t is not None:
                cur_val = flatten(s["val"] or "")
                if cur_val == flatten(str(t)):
                    continue
                inp = page.locator(".field").nth(i).locator("input.field-value")
                if await inp.count():
                    try:
                        await inp.first.tap()
                    except Exception:
                        pass
                    await inp.first.fill(flatten(str(t)))
                    await asyncio.sleep(jitter(*jit))

        await asyncio.sleep(1.6)  # 等 Vue 落盘
        bad = []
        for s in await read_struct(page):
            i = s["i"]
            c = choice.get(str(i))
            t = text.get(str(i))
            if not s.get("opts") and int(s.get("nText") or 0) == 0:
                continue
            if c is not None:
                nopt = len(s["opts"])
                want = {ch for ch in str(c).upper() if ch in LETTERS[:nopt]}
                if {x for x in s["sel"] if x} != want:
                    bad.append(i)
            elif t is not None:
                # 用 flatten 后的值比，否则含换行的答案永远"填不上"
                if flatten(s["val"] or "") != flatten(str(t)):
                    bad.append(i)
        if not bad:
            return []
    return bad


async def submit(page, retries: int = 2) -> list[int]:
    """点提交 → 点「确定」→ 返回 POST 状态码列表。"""
    posts: list[int] = []

    def handler(resp):
        try:
            if resp.request.method == "POST":
                posts.append(resp.status)
        except Exception:
            pass

    page.on("response", handler)
    try:
        for attempt in range(retries + 1):
            sb = page.locator("footer .btn-primary").first
            if await sb.count() == 0:
                return posts
            try:
                await sb.scroll_into_view_if_needed()
                await asyncio.sleep(0.4)
                await sb.tap()
            except Exception:
                try:
                    await sb.click(force=True)
                except Exception:
                    return posts
            await asyncio.sleep(2.2)
            await page.evaluate(CLICK_OK_JS)
            await asyncio.sleep(3.2)
            if posts:
                return posts
            r = await page.evaluate(CLICK_OK_JS)
            if r == "no-modal":
                await asyncio.sleep(1.2)
        return posts
    finally:
        try:
            page.remove_listener("response", handler)
        except Exception:
            pass