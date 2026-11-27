"""作答引擎：题目归一化 → 题库命中 → LLM 生成 → 校验 → 回填题库。

设计要点（每一条都是为 submit_once 平台服务的）
1. 逐题而不是整卷：一份 55 题的表单出错时，不会因为一题 JSON 坏掉而全废。
2. 题库优先：同一道题在不同账号/不同学期的表单里会重复出现，
   命中直接复用（hits+1），既省钱又保证同一题答案永远一致。
3. 题型驱动 prompt：单选用"只回一个字母"，判断用"只回正确/错误"，
   比整卷一把梭的准确率高得多，也更容易自动校验。
4. 结构化输出 + 自校验：选择题答案必须落在实际选项范围内，
   越界/空值一律判失败重试，绝不让脏答案流进提交环节。
5. 可选多模型交叉：同一题问两个模型，答案不一致时标记 conflict，
   交给人工在题库页处理，而不是硬选一个。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import db
from .config import load_settings

LETTERS = "ABCDE"

KIND_SINGLE = "single"
KIND_MULTI = "multi"
KIND_BLANK = "blank"
KIND_JUDGE = "judge"
KIND_SHORT = "short"
KIND_ESSAY = "essay"

MULTI_MARKS = ("多选", "多项", "至少", "选出所有", "不止一个", "全部选")
ESSAY_MARKS = ("论述", "论析", "试述")
JUDGE_MARKS = ("判断",)

FENCE = "```"


def norm_text(s: str) -> str:
    """题干归一化：去掉题号、"一、单选题"这类小节标题、空白与括号差异。

    顺序很关键：先把各种括号统一成 ()，再去空白。
    反过来做的话 "( )" 会先被去空格成 "()"，再被逐字符替换成 "()()"，
    结果同一道题在不同表单里算不出同一个指纹 —— 题库就永远命不中。
    """
    s = (s or "").replace("\u3000", " ")
    # 括号统一，并把括号内的空白压掉
    s = re.sub(r"[（(]\s*[)）]", "()", s)
    s = re.sub(r"[（）【】\[\]〔〕]", "()", s)
    # 去小节标题：一、单选题 / 二．多选题 / 单选题 12.xxx（序号可省略）
    s = re.sub(r"^\s*[一二三四五六七八九十]*\s*[、.．]?\s*"
               r"(?:单项选择|多项选择|单项|多项|单选|多选|填空|判断|简答|论述|计算|分析|名词解释|辨析)"
               r"\s*题?\s*", "", s)
    # 去题号：1. / 12、/ (3) / （4）
    s = re.sub(r"^\s*\(?\s*\d+\s*\)?\s*[.、．:：]?\s*", "", s)
    s = re.sub(r"\s+", "", s)
    return s.strip()


SECTION_KINDS = (
    ("判断题", KIND_JUDGE), ("判断", KIND_JUDGE),
    ("多选题", KIND_MULTI), ("多项选择", KIND_MULTI), ("多选", KIND_MULTI),
    ("单选题", KIND_SINGLE), ("单项选择", KIND_SINGLE), ("单选", KIND_SINGLE),
    ("填空题", KIND_BLANK), ("填空", KIND_BLANK),
    ("论述题", KIND_ESSAY), ("论述", KIND_ESSAY),
    ("简答题", KIND_SHORT), ("简答", KIND_SHORT),
)


def section_kind(title: str) -> str | None:
    """从 "一、单选题 1. xxx" 这种小节标题里读题型。"""
    head = (title or "")[:16]
    for mark, kind in SECTION_KINDS:
        if mark in head:
            return kind
    return None
def classify_form(struct: list) -> list:
    """整卷分类：按顺序继承小节标题。返回与 struct 等长的 kind 列表。

    这是唯一正确的判法。平台的两处设计让单题视角必然出错：
    1. 小节标题（「四、判断题」）常常直接粘在第一题的 title 前面，后面的题完全不带标记；
       只看单题会把「2.全面建成社会主义现代化强国关键看科技自立自强。」判成填空题。
    2. 多选题小节里，第 2 题之后也不带「多选」字样，会被逐个判成单选 ——
       交上去就是残缺的多选答案。
    """
    kinds: list = [None] * len(struct)
    current: str | None = None

    for n, q in enumerate(struct):
        title = q.get("title") or ""
        opts = q.get("opts") or []
        own = section_kind(title)

        # 1) 这一题自己带小节标记 → 更新当前小节（粘在题目里的也算）
        if own:
            current = own
            # 但要用结构验证标题没骗人
            if own in (KIND_SINGLE, KIND_MULTI) and not opts:
                current = None
            elif own == KIND_BLANK and opts:
                current = None
            if current:
                kinds[n] = current
                continue

        # 2) 有选项：判断题两选项要认出来；其余跟随当前小节，否则按措辞
        if opts:
            if len(opts) == 2:
                labels = " ".join((q.get("desc") or "").split())
                if "正确" in labels and "错误" in labels:
                    kinds[n] = KIND_JUDGE
                    continue
            if current == KIND_MULTI or any(x in title for x in MULTI_MARKS):
                kinds[n] = KIND_MULTI
            else:
                kinds[n] = KIND_SINGLE
            continue

        # 3) 无选项：继承当前小节
        if current in (KIND_JUDGE, KIND_BLANK, KIND_SHORT, KIND_ESSAY, KIND_MULTI):
            kinds[n] = current
            continue

        kinds[n] = classify_q(q)

    return kinds


def classify_q(q: dict) -> str:
    """判题型。优先级：小节标题 > 选项结构 > 题干措辞 > 默认。

    小节标题最可靠：平台把「三、填空题」单独放在一题的 title 里，
    那题本身没有选项、只有一个输入框，光看结构会误判。
    """
    opts = q.get("opts") or []
    title = q.get("title") or ""
    desc = q.get("desc") or ""
    ntext = int(q.get("nText") or 0)

    # 1) 小节标题（最高优先，但要用结构做一致性校验）
    sk = section_kind(title)
    if sk:
        if sk in (KIND_SINGLE, KIND_MULTI) and not opts:
            sk = None                      # 说单选却没选项 → 标题不可信
        elif sk in (KIND_JUDGE,) and opts and len(opts) != 2:
            sk = None
        elif sk in (KIND_BLANK,) and opts:
            sk = None                      # 说填空却有选项 → 不可信
        if sk:
            return sk

    # 2) 选项结构
    if opts:
        if len(opts) == 2:
            labels = " ".join(desc.split())
            if "正确" in labels and "错误" in labels:
                return KIND_JUDGE
            if "对" in labels and "错" in labels and "不对" not in labels:
                return KIND_JUDGE
        if any(x in title for x in MULTI_MARKS):
            return KIND_MULTI
        return KIND_SINGLE

    if ntext <= 0:
        return KIND_SHORT

    # 3) 题干措辞
    if any(x in title for x in ESSAY_MARKS):
        return KIND_ESSAY

    # 开放式问句一律当主观题。
    # 这里踩过坑：平台有整份都是开放问答的表单（如「请写下你对本次实践教学的看法感想。」），
    # 题干短、又带括号，被"短题干=填空"的规则判成填空题，
    # 于是走单答案流程，9 个账号交上去一模一样。开放题必须走答案池。
    open_marks = ("谈谈", "看法", "感想", "体会", "如何理解", "为什么", "意义", "认识",
                  "有什么不一样", "是否矛盾", "你认", "你怎么看", "评论", "分享",
                  "说一", "讲一", "举例", "分析", "阐述", "论述", "怎么写")
    if any(x in title for x in open_marks):
        return KIND_SHORT
    # 带问号 / 疑问语气
    if title.rstrip().endswith(("?", "？")) or "？" in title:
        return KIND_SHORT
    # 长题干也是主观题
    if len(norm_text(title)) > 40:
        return KIND_SHORT
    # 剩下短的、带括号占位的才是填空
    if re.search(r"[（(]\s*[)）]", title):
        return KIND_BLANK
    return KIND_BLANK

def qhash_of(q: dict, kind: str) -> str:
    """题干 + 选项全文的指纹。选项进哈希，避免同题干不同选项串答案。"""
    parts = [kind, norm_text(q.get("title") or "")]
    opts = q.get("opts") or []
    if opts:
        desc = (q.get("desc") or "").strip()
        parts.append(f"{len(opts)}|{norm_text(desc)}")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:20]


OPT_MARKS = "ABCDE"
_SEP_MARK = re.compile(r"(?:^|[;；])\s*([A-E])\s*[.、．:：]?\s*")
_BARE_MARK = re.compile(r"(?<=[\u4e00-\u9fff)\]])\s*(?=([A-E])(?![A-Za-z]))")


def parse_options(desc: str) -> list:
    """把选项汇总文本拆成逐个选项。

    平台的写法很不统一，实测见过这几种：
        A.人才；B.资源；C.科技        （标准，分号分隔）
        A．第一阶段；B.第二个阶段      （全角句点）
        A坚持党的全面领导；B坚持…     （没有句点，只有字母+分号）
        A顶层设计B战略C守正          （连分隔符都没有）
    最初只按「；+字母+句点」切，遇到后两种会把整行当成一个选项，
    模型因此看不到选项正文、答案质量明显下降。
    """
    if not desc:
        return []
    s = desc.strip()

    marks = [m.group(1) for m in _SEP_MARK.finditer(s)]
    if len(marks) >= 2:
        parts = re.split(r"(?:^|[;；])\s*(?=[A-E]\s*[.、．:：]?\s*)", s)
        parts = [p for p in parts if p.strip()]
        if len(parts) == len(marks):
            out = [re.sub(r"^[A-E]\s*[.、．:：]?\s*", "", p).strip() for p in parts]
            if all(out):
                return out

    positions = []
    for mm in _BARE_MARK.finditer(s):
        positions.append((mm.start(), mm.group(1)))
    if not positions and s[:1] in OPT_MARKS:
        positions = [(0, s[0])]
    elif positions and s[:1] in OPT_MARKS and positions[0][0] > 0:
        positions.insert(0, (0, s[0]))
    if len(positions) < 2:
        body = re.sub(r"^[A-E]\s*[.、．:：]?\s*", "", s).strip()
        return [body] if body else []

    out = []
    for n, (pos, ch) in enumerate(positions):
        end = positions[n + 1][0] if n + 1 < len(positions) else len(s)
        seg = s[pos:end]
        seg = re.sub(r"^[A-E]\s*[.、．:：]?\s*", "", seg).strip().strip(";；,，")
        if seg:
            out.append(seg)
    return out


# ---------- 提示词 ----------
SYS = "你是一名熟悉习近平新时代中国特色社会主义思想概论课程的助教，只输出合法 JSON。"

P_SINGLE = """单选题。从选项里选出唯一正确答案，只回一个字母。

题干：{q}
{opts}

输出：{{"answer":"C"}}"""

P_MULTI = """多选题。选出所有正确选项（可能 2-5 个），把字母连写。

题干：{q}
{opts}

输出：{{"answer":"ABD"}}"""

P_JUDGE = """判断题。只回「正确」或「错误」。

题干：{q}

输出：{{"answer":"正确"}}"""

P_BLANK = """填空题。按空的数量给答案，多个空用中文分号「；」分隔，只给要填的词，不要复述题干。

题干：{q}

输出：{{"answer":"科技"}}"""

P_SHORT = """简答题。写 150~250 字，分点说清楚，语句自然像学生作答，不要用「首先其次最后」这种套路开头，不要出现「作为AI」「以上」。

题干：{q}

输出：{{"answer":"..."}}"""

P_ESSAY = """论述题。写 350~500 字，要有观点、有论据、有现实结合，段落之间逻辑递进。不要写成教科书目录，不要出现「综上所述」「总而言之」。

题干：{q}

输出：{{"answer":"..."}}"""

PROMPTS = {
    KIND_SINGLE: P_SINGLE,
    KIND_MULTI: P_MULTI,
    KIND_JUDGE: P_JUDGE,
    KIND_BLANK: P_BLANK,
    KIND_SHORT: P_SHORT,
    KIND_ESSAY: P_ESSAY,
}

# 需要多样性的题型：自由发挥，多个账号交一样会露馅
SUBJECTIVE = (KIND_SHORT, KIND_ESSAY)


class LLMError(RuntimeError):
    pass


def _post_json(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise LLMError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise LLMError(f"连接失败: {e.reason}") from e


def chat(messages: list, s: dict, model: str | None = None,
         temperature: float = 0.3, max_tokens: int = 2048) -> str:
    base = (s.get("llm_base") or "").rstrip("/")
    key = s.get("llm_key") or ""
    model = model or s.get("llm_model") or ""
    if not base or not model:
        raise LLMError("LLM 未配置：需要 llm_base 和 llm_model")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    headers = {}
    if key:
        headers["Authorization"] = "Bearer " + key
    data = _post_json(url, {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }, headers, int(s.get("llm_timeout_sec") or 120))
    try:
        return data["choices"][0]["message"]["content"]
    except Exception as e:
        raise LLMError(f"响应格式异常: {str(data)[:200]}") from e


def _json_answer(raw: str) -> str:
    """从模型输出里抠出 answer。容忍 JSON 围栏和多余解释。"""
    s = (raw or "").strip()
    if s.startswith("\u0060"):
        s = re.sub(r"^\u0060{1,3}[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*\u0060{1,3}$", "", s).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict) and "answer" in obj:
            return str(obj["answer"]).strip()
    except Exception:
        pass
    m = re.search(r'"answer"\s*:\s*"((?:[^"\\]|\\.)*)"', s, re.S)
    if m:
        return m.group(1).replace('\\"', '"').replace("\\n", "\n").strip()
    if len(s) > 40:
        return s
    raise LLMError("模型没有给出可解析的 answer")


def validate(kind: str, answer: str, nopt: int) -> tuple:
    """返回 (是否合法, 规范化答案)。脏答案绝不进提交环节。"""
    a = (answer or "").strip()
    if not a:
        return False, ""
    if kind in (KIND_SINGLE, KIND_MULTI):
        raw_letters = [ch for ch in a.upper() if ch in LETTERS]
        if not raw_letters:
            return False, ""
        out_of_range = [ch for ch in raw_letters if LETTERS.index(ch) >= nopt]
        if out_of_range:
            return False, ""
        letters = "".join(sorted(set(raw_letters), key=lambda c: LETTERS.index(c)))
        if kind == KIND_SINGLE:
            return (True, letters) if len(letters) == 1 else (False, "")
        return (True, letters) if len(letters) >= 2 else (False, "")
    if kind == KIND_JUDGE:
        neg = ("不正确", "不对", "错误", "错", "否", "F", "False", "×", "✗")
        pos = ("正确", "对", "是", "T", "True", "√", "✓")
        for w in neg:
            if a == w:
                return True, "错误"
        if any(w in a for w in ("不正确", "错误", "不对")):
            return True, "错误"
        for w in pos:
            if a == w:
                return True, "正确"
        if a.startswith("正确") or a.startswith("对"):
            return True, "正确"
        return False, ""
    if kind == KIND_BLANK:
        return (True, a) if len(a) <= 200 else (False, "")
    return (True, a) if len(a) >= 30 else (False, "")


def solve_one(q: dict, kind: str, s: dict, model: str | None = None,
              temperature_boost: float = 0.0) -> dict:
    opts = q.get("opts") or []
    opt_lines = q.get("_opt_body") or parse_options(q.get("desc") or "")
    listing = ""
    if kind in (KIND_SINGLE, KIND_MULTI, KIND_JUDGE):
        if opt_lines:
            listing = "\n".join(f"{LETTERS[i]}. {t}"
                                for i, t in enumerate(opt_lines[:len(opts) or len(opt_lines)]))
        elif opts:
            listing = ("（选项正文未提供，共 " + str(len(opts)) + " 个选项： "
                       + "/".join(opts) + "）\n请依据该题所属课程的通行标准答案作答。")
    tmpl = PROMPTS.get(kind, P_SHORT)
    prompt = tmpl.format(q=(q.get("title") or "").strip(), opts=listing)
    prompt += q.get("_extra") or ""

    if kind in (KIND_SINGLE, KIND_MULTI, KIND_JUDGE, KIND_BLANK):
        temp = 0.2
    else:
        temp = min(1.0, 0.65 + temperature_boost)
    raw = chat([
        {"role": "system", "content": SYS},
        {"role": "user", "content": prompt},
    ], s, model=model, temperature=temp,
       max_tokens=2048 if kind in (KIND_SHORT, KIND_ESSAY) else 32)
    ok, clean = validate(kind, _json_answer(raw), len(opts))
    return {"ok": ok, "answer": clean, "raw": raw[:400]}


def _solve_with_retry(q2: dict, kind: str, s: dict, model: str | None,
                      fid: str, i, retries: int) -> dict:
    """带重试的单题求解，供线程池调用。返回值总是 dict，不抛异常。"""
    last = ""
    for attempt in range(retries + 1):
        try:
            r = solve_one(q2, kind, s, model=model)
            if r["ok"]:
                return {"ok": True, "answer": r["answer"]}
            last = "校验未通过: " + (r.get("raw") or "")[:120]
        except Exception as e:
            last = str(e)[:200]
        if attempt < retries:
            db.log_event("llm_retry", f"{fid}#{i} 第{attempt+1}次: {last}"[:200])
    return {"ok": False, "why": last}


def pool_fill(qhash: str, kind: str, q: dict, s: dict, want: int,
              model: str | None = None) -> dict:
    """把一道主观题的答案池补到 want 条，每条都过相似度校验。

    最多试 want*4 次，每次换写法角度，并要求模型避开已有答案的开头。
    相似度超阈值或完全重复的一律丢弃重来 ——
    少几条不同的答案，也好过多一条雷同的。
    """
    from . import diversity as dv

    existing = [r["text"] for r in db.pool_list(qhash)]
    added = skipped = failed = 0
    attempts = 0
    max_attempts = max(want * 4, 8)
    last_err = ""
    # 连续硬失败（网络/限流/服务端错误）计数：达到阈值就提前放弃，
    # 别把 44 次重试全砸在一个已经挂掉的服务上。
    hard_streak = 0
    hard_limit = 3

    while len(existing) < want and attempts < max_attempts:
        attempts += 1
        angle, opening_hint = dv.pick_angle(qhash + str(attempts) + str(len(existing)),
                                            tried=len(existing))
        hint = dv.avoid_hint(existing)
        extra = (
            "\n\n写作要求：\n"
            f"1. {angle}\n"
            f"2. {opening_hint}\n"
            "3. 不要用套话开头，不要写「首先其次最后」这种模板结构\n"
        )
        if hint:
            extra += "4. " + hint.replace("\n", "\n   ") + "\n"

        q2 = dict(q)
        q2["_extra"] = extra
        try:
            r = solve_one(q2, kind, s, model=model, temperature_boost=0.35)
        except Exception as e:
            last_err = str(e)[:150]
            failed += 1
            hard_streak += 1
            if hard_streak >= hard_limit:
                db.log_event("llm_give_up",
                             f"{qhash[:8]} 连续 {hard_streak} 次失败，停止重试: {last_err}"[:200],
                             None, None, "warn")
                break
            # 指数退避：0.5s / 1s / 2s...
            # 没有退避的话，500/429 会在 0.6 秒内被打 44 次，只会让服务更糟。
            # pool_fill 是在线程池里跑的同步函数，这里用 time.sleep
            time.sleep(min(8.0, 0.5 * (2 ** (hard_streak - 1))))
            continue

        if not r["ok"]:
            last_err = "校验未通过"
            failed += 1
            continue

        text = r["answer"]
        dup, sim, _ = dv.too_similar(text, existing)
        if dup:
            skipped += 1
            db.log_event("diversity_reject",
                         f"{qhash[:8]} 相似度{sim:.2f} 已丢弃重生成"[:200])
            continue

        fp = dv.fingerprint(text)
        if db.pool_add(qhash, kind, text, fp, angle, source="llm", model=model or ""):
            existing.append(text)
            added += 1
            hard_streak = 0
        else:
            skipped += 1

    return {"added": added, "skipped": skipped, "failed": failed,
            "attempts": attempts, "total": len(existing),
            "reached": len(existing) >= want, "last_err": last_err}


def subj_target(s: dict) -> int:
    """每道主观题要准备几套答案。

    套数少于账号数就一定有人撞车 —— 9 个账号只有 6 套，必然 3 对重复。
    所以默认跟随账号数（再留一点余量），手动设置了就尊重手动值。
    """
    manual = int(s.get("subjective_variants") or 0)
    if manual > 0:
        return manual
    n = db.one("SELECT COUNT(*) c FROM accounts WHERE status!='paused'")
    n = (n["c"] if n else 0) or 1
    return min(20, max(2, n + 2))


def generate_form(fid: str, struct: list, name: str = "",
                  use_bank: bool = True, model: str | None = None,
                  on_progress=None) -> dict:
    """逐题生成。客观题进题库复用，主观题进答案池（一题多套）。"""
    s = load_settings()
    model = model or s.get("llm_model") or ""
    total = len(struct)
    jid = db.gen_job_start(fid, total, model)

    choice = {}
    reused = generated = failed = 0
    problems = []
    mapping = []
    subjective = []
    var_note = {}
    kinds = classify_form(struct)

    try:
        pending = []
        for n, q in enumerate(struct):
            i = q.get("i")
            kind = kinds[n]
            nopt = len(q.get("opts") or [])
            if not q.get("opts") and int(q.get("nText") or 0) == 0:
                continue

            qh = qhash_of(q, kind)
            mapping.append((i, qh, kind))
            opt_body = parse_options(q.get("desc") or "")

            # 主观题走答案池，不走"一题一答案"的回放
            if kind in SUBJECTIVE:
                subjective.append((i, kind, qh, q))
                continue

            ans = None
            if use_bank:
                row = db.qb_get(qh)
                if row and row["answer"]:
                    ok, clean = validate(kind, row["answer"], nopt)
                    if ok:
                        ans = clean
                        db.qb_hit(qh)
                        reused += 1

            if ans is not None:
                choice[str(i)] = ans
                continue

            q2 = dict(q)
            if opt_body:
                q2["_opt_body"] = opt_body
            pending.append((i, kind, qh, q2, opt_body))

        # 主观题：补答案池
        want = subj_target(s)
        for (i, kind, qh, q) in subjective:
            try:
                rep = pool_fill(qh, kind, q, s, want, model=model)
                var_note[str(i)] = rep
                generated += rep["added"]
                if not rep["reached"] and db.pool_count(qh) < 2:
                    failed += 1
                    problems.append({"i": i, "kind": kind,
                                     "why": "答案池不足 2 套：" + (rep.get("last_err") or "")})
            except Exception as e:
                failed += 1
                problems.append({"i": i, "kind": kind, "why": str(e)[:150]})

        # 客观题：并发
        if pending:
            retries = int(s.get("llm_retries") or 2)
            workers = max(1, min(int(s.get("llm_concurrency") or 5), 10))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(_solve_with_retry, q2, kind, s, model, fid, i, retries):
                        (i, kind, qh, q2, opt_body)
                    for (i, kind, qh, q2, opt_body) in pending
                }
                for fut in as_completed(futures):
                    i, kind, qh, q2, opt_body = futures[fut]
                    try:
                        r = fut.result()
                    except Exception as e:
                        r = {"ok": False, "why": str(e)[:200]}
                    if not r["ok"]:
                        failed += 1
                        problems.append({"i": i, "kind": kind, "why": r.get("why", "")})
                        continue
                    ans = r["answer"]
                    generated += 1
                    db.qb_upsert(qh, kind, norm_text(q2.get("title") or ""),
                                 q2.get("title") or "",
                                 opt_body or q2.get("opts") or [],
                                 ans, source="llm", confidence=0.8, model=model)
                    if kind in (KIND_SINGLE, KIND_MULTI):
                        choice[str(i)] = ans
                    if on_progress:
                        on_progress(i, kind, True)

        variant = "auto"
        # 主观题的 text 留空：由 runner 按账号从池里分配，
        # 这样同一份表单对不同账号会给出不同的主观题答案。
        if choice:
            db.put_answer(fid, variant, name, choice, {},
                          source="llm" if generated else "bank")
        db.set_form_questions(fid, mapping)

        status = "done" if failed == 0 else ("partial" if choice else "failed")
        db.gen_job_finish(jid, status, reused, generated, failed,
                          json.dumps(problems[:10], ensure_ascii=False))
        db.log_event("answer_generated",
                     f"{fid} 共{total}题 复用{reused} 生成{generated} 失败{failed}",
                     None, fid, "info" if failed == 0 else "warn")
        return {"form_id": fid, "variant": variant, "choice": choice, "text": {},
                "total": total, "reused": reused, "generated": generated,
                "failed": failed, "problems": problems[:20], "model": model,
                "subjective": [{"i": i, "qhash": qh, "pool": db.pool_count(qh)}
                               for (i, kind, qh, q) in subjective],
                "variant_note": var_note}
    except Exception as e:
        db.gen_job_finish(jid, "failed", reused, generated, failed, str(e)[:300])
        db.log_event("gen_error", f"{fid}: {e}"[:300], None, fid, "error")
        raise


def generate(fid: str, struct: list, name: str = "") -> dict:
    r = generate_form(fid, struct, name)
    return {**r, "missing": [p["i"] for p in r["problems"]]}


def test_connection(s: dict | None = None) -> dict:
    s = s or load_settings()
    try:
        out = chat([{"role": "user", "content": "只回一个词：OK"}], s,
                   temperature=0, max_tokens=16)
        return {"ok": True, "model": s.get("llm_model"), "reply": out.strip()[:50]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}