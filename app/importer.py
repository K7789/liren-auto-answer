"""把旧项目的 40 份 answers/*.json、表单清单、账号与已抓取结构导入新系统。"""
from __future__ import annotations

import json
import re

from . import db
from .config import ANSWERS_DIR, LEGACY_ROOT
from .runner import classify, clean_title, struct_hash

NAME_RE = re.compile(r"^(\d+)(?:_([a-zA-Z0-9]+))?$")


def import_answers() -> dict:
    """优先读本目录 answers/（桌面版自带），没有才回退到旧项目。"""
    src = ANSWERS_DIR
    if not src.exists() or not any(src.glob("*.json")):
        src = LEGACY_ROOT / "answers"
    if not src.exists():
        return {"imported": 0, "error": "没找到答案目录"}
    n = 0
    for p in sorted(src.glob("*.json")):
        m = NAME_RE.match(p.stem)
        if not m:
            continue
        fid, variant = m.group(1), (m.group(2) or "base")
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        db.put_answer(fid, variant, d.get("name", ""),
                      d.get("choice", {}) or {}, d.get("text", {}) or {}, source="import")
        n += 1
    db.log_event("import_answers", str(n) + " 份")
    return {"imported": n, "dir": str(src)}


def import_forms_from_manifest() -> dict:
    p = LEGACY_ROOT / "AI_LOG_EXPORT" / "data" / "forms.json"
    if not p.exists():
        return {"imported": 0}
    arr = json.loads(p.read_text(encoding="utf-8"))
    n = 0
    for f in arr:
        fid = str(f.get("id"))
        title = f.get("title") or ""
        db.upsert_form(fid, title, f.get("clean_title") or clean_title(title),
                       classify(title, f.get("field_count")), f.get("field_count"))
        n += 1
    db.log_event("import_forms", str(n) + " 份")
    return {"imported": n}


def import_accounts() -> dict:
    p = LEGACY_ROOT / "AI_LOG_EXPORT" / "data" / "accounts.json"
    if not p.exists():
        return {"imported": 0}
    arr = json.loads(p.read_text(encoding="utf-8"))
    n = 0
    for a in arr:
        name = a.get("account")
        prof = a.get("primary_profile") or ("browser_profile_" + str(name))
        prof_path = LEGACY_ROOT / prof
        if not prof_path.exists():
            prof_path = LEGACY_ROOT / "browser_profile"
            prof_path.mkdir(parents=True, exist_ok=True)
        db.upsert_account(name, str(prof_path.resolve()), note=a.get("note", ""))
        n += 1
    db.log_event("import_accounts", str(n) + " 个")
    return {"imported": n, "profiles_dir": str(LEGACY_ROOT)}


def import_structs() -> dict:
    n = 0
    for d in ("struct", "struct2", "struct_new"):
        base = LEGACY_ROOT / d
        if not base.exists():
            continue
        for p in base.glob("*.json"):
            fid = p.stem
            try:
                struct = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(struct, list) or not struct:
                continue
            row = db.get_form(fid)
            title = (row["title"] if row else "") or (struct[0].get("title") or "")
            db.upsert_form(fid, title, clean_title(title), classify(title, len(struct)),
                           len(struct), struct, struct_hash(struct))
            n += 1
    db.log_event("import_structs", str(n) + " 份")
    return {"imported": n}


def import_all() -> dict:
    return {
        "forms": import_forms_from_manifest(),
        "accounts": import_accounts(),
        "structs": import_structs(),
        "answers": import_answers(),
    }