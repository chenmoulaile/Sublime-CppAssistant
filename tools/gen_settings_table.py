# -*- coding: utf-8 -*-
"""从 ca_settings_schema.SCHEMA 生成设置项 Markdown 表格行。

README 的设置表不再手写（手写会漏键：曾漏掉 libclang_args / clangd_working_dir /
clangd_extra_fallback_flags / fix_duplicate_parens）。用法：

    python tools/gen_settings_table.py            # 英文描述
    python tools/gen_settings_table.py --lang zh  # 中文描述

输出每行形如 ``| `key` | `default` | description |``，按 SCHEMA 顺序。
纯标准库、Python 3.3 语法。
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cppassistant_core import ca_settings_schema  # noqa: E402


def _fmt_default(value):
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)


def rows(lang="en"):
    out = []
    for key, meta in ca_settings_schema.SCHEMA.items():
        if meta.get("legacy"):
            continue
        desc = meta.get(lang) or meta.get("en") or u""
        desc = u" ".join(str(desc).split())
        out.append(u"| `%s` | `%s` | %s |" % (
            key, _fmt_default(meta.get("default")), desc))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--lang", choices=("en", "zh"), default="en")
    args = ap.parse_args(argv)
    for line in rows(args.lang):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
