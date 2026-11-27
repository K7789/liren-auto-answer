
# -*- coding: utf-8 -*-
"""把数据库里的答案导出成 answers/*.json（与旧项目同构，便于人工校对/迁移）。"""
from __future__ import annotations

import json
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from app import db
from app.config import ANSWERS_DIR


def main() -> None:
    ANSWERS_DIR.mkdir(parents=True, exist_ok=True)
    n = 0
    for f in db.forms():
        for v in db.answer_variants(f["id"]):
            a = db.get_answer(f["id"], v)
            suffix = "" if v == "base" else "_" + v
            p = ANSWERS_DIR / (f["id"] + suffix + ".json")
            p.write_text(json.dumps({"name": a["name"], "choice": a["choice"], "text": a["text"]},
                                    ensure_ascii=False, indent=1), encoding="utf-8")
            n += 1
    print("exported", n, "->", ANSWERS_DIR)


if __name__ == "__main__":
    main()
