#!/usr/bin/env python3
"""检查用到数据库的 ielts*/SKILL.md 里的建表语句（-- schema:begin 到 -- schema:end）是否一致，并能在 SQLite 里执行。"""
import re
import sqlite3
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
blocks = {}
# 用到学习记录数据库的 Skill（ielts-uninstall 不建表，不在此列）
DB_SKILLS = ["ielts", "ielts-writing", "ielts-reading", "ielts-speaking", "ielts-exam", "ielts-study"]
for skill in (root / name / "SKILL.md" for name in DB_SKILLS):
    text = skill.read_text(encoding="utf-8")
    m = re.search(r"^-- schema:begin\n.*?^-- schema:end$", text, re.S | re.M)
    if not m:
        print("缺少建表语句：%s" % skill.relative_to(root))
        sys.exit(1)
    blocks[str(skill.relative_to(root))] = m.group(0)

variants = set(blocks.values())
if len(variants) != 1:
    base = next(iter(blocks.values()))
    for name, block in blocks.items():
        print("%s %s" % ("一致" if block == base else "不一致", name))
    sys.exit(1)

sqlite3.connect(":memory:").executescript(variants.pop())
print("建表语句一致且可执行：%s" % "、".join(blocks))
