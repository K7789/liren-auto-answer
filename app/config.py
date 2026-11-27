"""全局配置：路径、平台常量、默认参数。"""
from __future__ import annotations

import json
import os
import pathlib

# 项目根（autosys/）
APP_DIR = pathlib.Path(__file__).resolve().parent
ROOT = APP_DIR.parent
# 旧项目根（可选）。桌面版独立运行时不依赖它：
# importer 优先读本目录的 answers/，找不到才回退到旧项目。
# 旧项目根（可选）。默认指向本目录 —— 独立运行时不需要它；
# 想导入旧项目的 answers/结构 时，用环境变量指过去：
#   set SKYLARK_LEGACY_ROOT=D:\old_project
LEGACY_ROOT = pathlib.Path(os.environ.get("SKYLARK_LEGACY_ROOT") or ROOT)

DATA_DIR = ROOT / "data"
PROFILE_DIR = ROOT / "profiles"
SHOT_DIR = ROOT / "shots"
ANSWERS_DIR = ROOT / "answers"          # 新答案库（从旧项目导入）
LOG_DIR = ROOT / "logs"
DB_PATH = DATA_DIR / "autosys.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
STATE_DIR = DATA_DIR / "states"          # storage_state 备份（可还原登录态）
LOCK_DIR = DATA_DIR / "locks"            # 账号级跨进程锁

for _d in (DATA_DIR, PROFILE_DIR, SHOT_DIR, ANSWERS_DIR, LOG_DIR, STATE_DIR, LOCK_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---- 平台 ----
BASE = "https://skylarkly.com"
NS = 25
URL_SIGNIN = f"{BASE}/admin/sign_in?_ns_id={NS}"
URL_RECEIPTS = f"{BASE}/namespaces/{NS}/receipts"
URL_ME = f"{BASE}/namespaces/{NS}/dashboard/me"
URL_FORM = BASE + "/namespaces/{ns}/forms/{fid}"
URL_FORM_NEW = BASE + "/namespaces/{ns}/forms/{fid}/responses/new"

# 移动端页面必须带触屏，否则 tap() 无效
VIEWPORT = {"width": 1100, "height": 860}
UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LETTERS = "ABCDE"

DEFAULTS = {
    # 每个账号多久巡检一次（分钟）
    "scan_interval_min": 30,
    # 单次巡检最多处理几份表单
    "max_forms_per_run": 12,
    # 后台运行是否无头（扫码登录一定是有头）
    "headless": True,
    # 操作间隔抖动（秒），避免机器人节奏
    "jitter_min": 0.06,
    "jitter_max": 0.22,
    # 提交后回查次数
    "verify_tries": 4,
    # 是否自动给新表单生成答案（需要配置 LLM）
    "auto_answer_new": True,
    # LLM（OpenAI 兼容：DeepSeek / 通义 / 智谱 / 本地 vLLM / Ollama 均可）
    "llm_base": "",
    "llm_key": "",
    "llm_model": "",
    "llm_timeout_sec": 120,
    # 每题最多重试几次（模型偶尔吐坏 JSON）
    "llm_retries": 2,
    # 并发生成几道题。1 = 串行（限流严格时用），5 大约快 4 倍
    "llm_concurrency": 5,
    # 每道主观题准备几套不同的答案。
    # 关键：套数必须 >= 账号数，否则必然有两个人拿到同一套。
    # 填 0 表示自动跟随账号数（推荐）。
    "subjective_variants": 0,
    # 相似度阈值：超过就当作雷同丢弃重生成
    "diversity_threshold": 0.55,
    # 是否优先用题库复用（省钱且答案一致，强烈建议开）
    "llm_use_bank": True,
    # 生成时跳过人工已确认过的题（verified=1）
    "llm_respect_verified": True,
    # 同一份表单跨账号复用同一套答案文本的风险控制：轮换变体
    "rotate_variants": True,
    # 登录二维码截图刷新间隔（秒）
    "qr_refresh_sec": 20,
    # 扫码等待上限（秒）
    "login_timeout_sec": 600,
    # 数据保留：events 超过这个天数且超出最近 5000 条就清掉
    "retention_days": 30,
}


# 每项设置的类型与取值范围。之前完全没校验，前端传什么就存什么，
# 结果 "scan_interval_min": "abc" 被写进配置文件，调度器 int() 直接崩，
# 而且崩在后台任务里不会有任何提示 —— 服务看起来在跑，其实什么都没做。
SPEC = {
    "scan_interval_min": (int, 2, 1440),
    "max_forms_per_run": (int, 1, 200),
    "headless": (bool, None, None),
    "jitter_min": (float, 0.0, 5.0),
    "jitter_max": (float, 0.0, 5.0),
    "verify_tries": (int, 1, 10),
    "auto_answer_new": (bool, None, None),
    "llm_base": (str, None, None),
    "llm_key": (str, None, None),
    "llm_model": (str, None, None),
    "llm_timeout_sec": (int, 10, 600),
    "llm_retries": (int, 0, 5),
    "llm_concurrency": (int, 1, 10),
    "subjective_variants": (int, 2, 20),
    "diversity_threshold": (float, 0.3, 0.95),
    "llm_use_bank": (bool, None, None),
    "llm_respect_verified": (bool, None, None),
    "rotate_variants": (bool, None, None),
    "qr_refresh_sec": (int, 5, 300),
    "login_timeout_sec": (int, 60, 7200),
    "retention_days": (int, 1, 3650),
}


class SettingsError(ValueError):
    pass


def coerce(key: str, value):
    """把一个来路不明的值变成该字段应该有的类型，不合法就抛 SettingsError。"""
    spec = SPEC.get(key)
    if not spec:
        raise SettingsError(f"未知配置项 {key}")
    typ, lo, hi = spec
    if typ is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("1", "true", "yes", "on", "开启"):
                return True
            if v in ("0", "false", "no", "off", "关闭"):
                return False
        raise SettingsError(f"{key} 需要一个开关值（true/false）")
    if typ is int:
        if isinstance(value, bool):
            raise SettingsError(f"{key} 需要整数")
        try:
            v = int(str(value).strip())
        except (TypeError, ValueError):
            raise SettingsError(f"{key} 需要整数，收到 {value!r}")
    elif typ is float:
        try:
            v = float(str(value).strip())
        except (TypeError, ValueError):
            raise SettingsError(f"{key} 需要数字，收到 {value!r}")
    else:
        v = "" if value is None else str(value).strip()
        if key == "llm_base" and v:
            if not (v.startswith("http://") or v.startswith("https://")):
                raise SettingsError("接口地址必须以 http:// 或 https:// 开头")
            v = v.rstrip("/")
        return v
    if lo is not None and v < lo:
        raise SettingsError(f"{key} 不能小于 {lo}，收到 {v}")
    if hi is not None and v > hi:
        raise SettingsError(f"{key} 不能大于 {hi}，收到 {v}")
    return v


def load_settings() -> dict:
    s = dict(DEFAULTS)
    if SETTINGS_PATH.exists():
        try:
            raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        # 逐项校验：文件被改坏了也不会把整个服务带崩
        for k, v in raw.items():
            if k not in DEFAULTS:
                continue
            try:
                s[k] = coerce(k, v)
            except SettingsError:
                pass
    # 抖动的上下界兜一下
    if s["jitter_min"] > s["jitter_max"]:
        s["jitter_min"], s["jitter_max"] = 0.06, 0.22
    return s


def save_settings(patch: dict) -> dict:
    s = load_settings()
    errors = {}
    for k, v in patch.items():
        if k not in DEFAULTS:
            continue
        try:
            s[k] = coerce(k, v)
        except SettingsError as e:
            errors[k] = str(e)
    if errors:
        raise SettingsError("; ".join(errors.values()))
    SETTINGS_PATH.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
    return s