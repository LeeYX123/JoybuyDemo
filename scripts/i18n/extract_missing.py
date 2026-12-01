#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""商家端漏词提取：扫描 folio 源码里的中文字面量，与 locale-en.js 词表比对。

用途：产出「需要补翻」的清单，供人工/LLM 翻译后回填 PHRASES。
运行： python var/merchant_i18n_20261201/extract_missing.py
输出： missing_phrases.csv / missing_phrases.md（同目录）
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FOLIO = ROOT / "merchant-web" / "src" / "folio"
LOCALE = FOLIO / "locale-en.js"
OUT = ROOT / "var" / "i18n_out"  # 输出放 var/（已 gitignore），脚本本身入库

CJK = re.compile(r"[\u4e00-\u9fff]")
# 代码噪音特征：出现即判为非文案
NOISE = (
    "=>", "function", "return ", "===", "!==", "&&", "||", "document.", "window.",
    "querySelector", "innerHTML", "localStorage", "JSON.", "=> {", "addEventListener",
    "class=", "style=", "<div", "<span", "<button", "</",
)
# 纯文案允许的字符集（中文/英数/常见中英标点/空格/占位符）
ALLOWED = re.compile(r"^[\u4e00-\u9fff\u3000-\u303fA-Za-z0-9\s\.,:;!?%()（）【】「」《》·\-—…'\"/+&×*#]+$")


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"(?m)^\s*//.*$", " ", text)
    text = re.sub(r"\s+//[^\n'\"`]*$", " ", text, flags=re.M)
    return text


def strip_template_exprs(text: str) -> str:
    """去掉 ${...} 表达式，只留模板里的静态文案片段。"""
    out = []
    depth = 0
    i = 0
    while i < len(text):
        if text.startswith("${", i):
            depth = 1
            i += 2
            while i < len(text) and depth:
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                i += 1
            out.append(" ")
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def candidates(path: Path) -> set[str]:
    raw = path.read_text(encoding="utf-8", errors="ignore")
    raw = strip_comments(raw)
    found: set[str] = set()

    # '...' 与 "..."（跳过模板串）
    for m in re.finditer(r"'([^'\\\n]|\\.)*'|\"([^\"\\\n]|\\.)*\"", raw):
        value = m.group(0)[1:-1]
        if CJK.search(value):
            found.add(value)

    # `...` 模板串：先剥表达式
    for m in re.finditer(r"`([^`\\]|\\.)*`", raw):
        value = strip_template_exprs(m.group(0)[1:-1])
        if CJK.search(value):
            found.add(value)

    cleaned: set[str] = set()
    for value in found:
        value = value.replace("\\n", " ").replace("\\t", " ")
        # 2026-12-01 修正：HTML 里的文案（如 `<b>处理过程</b>`）原先被 NOISE 里的
        # "</" 整体丢弃，导致整类"标签内文案"漏扫（实测 340 条）。这里先按标签切分，
        # 只保留标签之间的纯文本段，再做原先的过滤。
        segments = re.split(r"<[^>]*>", value)
        for seg in segments:
            seg = re.sub(r"\s+", " ", seg).strip(" \u3000·|—-:/")
            if len(seg) < 2 or not CJK.search(seg):
                continue
            if any(token in seg for token in NOISE):
                continue
            if not ALLOWED.match(seg):
                continue
            cleaned.add(seg)
    return cleaned


def existing_phrases() -> set[str]:
    text = LOCALE.read_text(encoding="utf-8")
    start = text.index("export const PHRASES")
    end = text.index("export const EN_TO_ZH")
    block = text[start:end]
    keys: set[str] = set()
    # 注意：既有词表存在「一行写两个条目」的写法，逐行 re.match 只认第一个，
    # 会把第二个键误判成缺译。这里改为全文扫描，任意位置出现「key: '...'」都算已覆盖。
    for m in re.finditer(r"(?:'([^'\n]+)'|([^\s:,{}\[\]'\"][^:,\n]*?))\s*:\s*'", block):
        key = (m.group(1) or m.group(2) or "").strip()
        if key and not key.startswith("//"):
            keys.add(key)
    cat_start = text.index("export const CATEGORIES")
    cat_end = start
    for line in text[cat_start:cat_end].splitlines():
        line = line.strip()
        m = re.match(r"([^:]+?):\s*'", line)
        if m and not line.startswith("//"):
            keys.add(m.group(1).strip())
    return keys


def main() -> None:
    files = sorted(p for p in FOLIO.glob("*.js") if p.name != "locale-en.js")
    html = ROOT / "merchant-web" / "index.html"
    if html.exists():
        files.append(html)

    all_cands: dict[str, set[str]] = {}
    for path in files:
        for value in candidates(path):
            all_cands.setdefault(value, set()).add(path.name)

    known = existing_phrases()
    missing = {k: v for k, v in all_cands.items() if k not in known}
    covered = {k: v for k, v in all_cands.items() if k in known}

    OUT.mkdir(parents=True, exist_ok=True)

    # 用真实 i18n 引擎再过一遍：区分「词表未覆盖」与「PATTERNS 已能翻」，
    # 否则报告会把 第1周 / 近 累计 笔 这类变量片段误报成缺译。
    import json
    import subprocess

    pattern_hit: list[str] = []
    helper = Path(__file__).resolve().parent / "check_patterns.mjs"
    if helper.exists() and missing:
        cand_file = OUT / "candidates.json"
        cand_file.write_text(json.dumps(sorted(missing), ensure_ascii=False), encoding="utf-8")
        try:
            subprocess.run(
                ["node", str(helper), str(cand_file)], check=True, capture_output=True, text=True
            )
            pattern_hit = json.loads(
                (OUT / "candidates_pattern_hit.json").read_text(encoding="utf-8")
            )
        except Exception as exc:  # node 缺失或脚本异常时退回纯 Python 口径
            print(f"[warn] pattern check skipped: {exc}")
    hit_set = set(pattern_hit)
    real_missing = {k: v for k, v in missing.items() if k not in hit_set}

    rows = sorted(missing.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    with io.open(OUT / "missing_phrases.csv", "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["中文原文", "出现文件数", "出现文件", "英文译文(待填)"])
        for value, where in rows:
            writer.writerow([value, len(where), ";".join(sorted(where)), ""])

    lines = [
        "# 商家端漏词清单（自动提取）",
        "",
        f"- 扫描文件：{', '.join(p.name for p in files)}",
        f"- 源码中出现的去重中文字面量：**{len(all_cands)}**",
        f"- 已覆盖（词表/品类表已有）：**{len(covered)}**",
        f"- 词表未收录：**{len(missing)}**，其中：",
        f"  - **PATTERNS 已能翻译：{len(pattern_hit)}**（源文本是变量片段，如 `第1周`、`近 累计 笔`，不是缺译）",
        f"  - **真正未翻译：{len(real_missing)}**（多为演示数据与代码碎片，需人工判断是否翻）",
        "",
        "## 一、真正未翻译（需人工判断）",
        "",
        "| # | 中文原文 | 出现次数 | 文件 |",
        "|---|----------|----------|------|",
    ]
    idx = 0
    for value, where in rows:
        if value in hit_set:
            continue
        idx += 1
        lines.append(f"| {idx} | {value} | {len(where)} | {', '.join(sorted(where))} |")
    lines += [
        "",
        "## 二、PATTERNS 已覆盖（无需补词表）",
        "",
        "| # | 中文原文 | 出现次数 | 文件 |",
        "|---|----------|----------|------|",
    ]
    idx = 0
    for value, where in rows:
        if value not in hit_set:
            continue
        idx += 1
        lines.append(f"| {idx} | {value} | {len(where)} | {', '.join(sorted(where))} |")

    (OUT / "missing_phrases.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(
        f"candidates={len(all_cands)} covered={len(covered)} missing={len(missing)} "
        f"pattern_covered={len(pattern_hit)} real_missing={len(real_missing)}"
    )
    print(f"written: {OUT / 'missing_phrases.md'}")


if __name__ == "__main__":
    main()
