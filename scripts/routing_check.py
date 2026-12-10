#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""routing_check.py — 技能路由测试：守住「该触发时触发、不该触发时不触发」。

unit test 能证明 `prospect_db.py` 的函数算得对，但证明不了**这个技能会不会被
正确调用**。两件事完全不同：

- 函数测试：给定输入，输出对不对；
- 路由测试：用户说了句话，agent 会不会选中这个技能。

后者的故障率更高，而且不会被任何断言发现——技能被误触发时不报错，只是悄悄
给出一个不该给的答案；该触发时不触发，也不报错，只是给出一个泛泛的回答。
所以需要一套独立的用例，以及一条硬规则：**不该触发的用例，容错为 0。**

用例分三类（格式见 tests/skill-routing.json）：
  should_trigger      该触发——正面入口
  should_not_trigger  不该触发——兄弟技能诱饵，以及 SKILL.md 明确排除的场景
  edge_case           该触发但要降级/拒答/说明边界

两条自动检查最值得留着：

  E5  SKILL.md 的 description 里承诺的排除项（「不用于…」），必须每一条都有
      一个 should_not_trigger 用例守着。声明和测试一旦脱钩，声明就是空话。
  W6  反过来，用例 covers 里写了 SKILL.md 没承诺的排除项，说明边界在悄悄扩张。

用法：
    python3 scripts/routing_check.py                          # 静态一致性检查
    python3 scripts/routing_check.py --json                   # 给 CI / agent 的稳定 JSON
    python3 scripts/routing_check.py --answers /tmp/ans.json   # 对盲测结果打分
    python3 scripts/routing_check.py --answers - --json        # 从 stdin 读

answers 格式（盲测时让另一个 agent 只填"选了谁"，不给它期望答案）：
    {"trigger-01": "stock-business-prospect", "decoy-01": "none", ...}

退出码：有 error（--strict 下含 warning）时返回 1。
盲测打分未达 minimum_pass_rate，或有任何一条诱饵失守，也返回 1。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

TYPES = ("should_trigger", "should_not_trigger", "edge_case")
REQUIRED = ("id", "type", "prompt", "expected", "why")

# 用例条数下限。低于这个数，通过率没有意义（3 条全过不等于守住了）。
MIN_COUNTS = {"should_trigger": 4, "should_not_trigger": 4, "edge_case": 2}
MIN_TOTAL = 12

NONE_ALIASES = {"none", "n/a", "na", "无", "都不选", "不触发", "-", ""}


# ---------------------------------------------------------------- 解析

def read_skill_description(path):
    """取 SKILL.md 里 description 那一段（支持单行与 block scalar）。"""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"^description:\s*(.*?)^[a-z_]+:", text, re.S | re.M)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()
    m = re.search(r"^description:\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else ""


def parse_exclusions(desc):
    """从「不用于 A、B、C，也不做 D。」里拆出边界关键词。"""
    m = re.search(r"不用于(.{0,160}?)(?:。|$)", desc or "")
    if not m:
        return []
    tail = m.group(1)
    for sep in ("，也不做", "，也不", "，不", "以及", "，", "；", ";"):
        tail = tail.replace(sep, "、")
    out = []
    for tok in tail.split("、"):
        tok = tok.strip(" 　.。：:（）()")
        if not tok or tok.startswith("也"):
            continue
        out.append(tok)
    return out


def load_cases(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def norm_choice(v):
    s = str(v or "").strip().lower()
    return "none" if s in NONE_ALIASES else s


# ---------------------------------------------------------------- 检查

def check(data, desc=None, answers=None):
    """返回 (problems, info)。desc 为 None 时跳过 E5/W6 两条声明一致性检查。"""
    problems = []

    def add(level, code, msg):
        problems.append({"level": level, "code": code, "msg": msg})

    cases = data.get("cases") or []
    skill = (data.get("skill") or "").strip()
    if not skill:
        add("error", "E1", "缺 skill 字段：不知道这份用例守的是哪个技能")

    # E1 schema / E2 id 与 type
    seen = set()
    for c in cases:
        cid = c.get("id") or "(无 id)"
        miss = [k for k in REQUIRED if not str(c.get(k) or "").strip()]
        if miss:
            add("error", "E1", f"用例 {cid} 缺字段：{'、'.join(miss)}")
        if cid in seen:
            add("error", "E2", f"用例 id 重复：{cid}")
        seen.add(cid)
        if c.get("type") not in TYPES:
            add("error", "E2", f"用例 {cid} 的 type「{c.get('type')}」不合法，"
                               f"只能是 {'/'.join(TYPES)}")

    # E3 / E4 期望值方向
    for c in cases:
        cid, typ, exp = c.get("id"), c.get("type"), norm_choice(c.get("expected"))
        if typ == "should_trigger" and exp != skill.lower():
            add("error", "E3", f"用例 {cid} 是 should_trigger，但 expected 是「{exp}」；"
                               f"该触发用例的期望只能是 {skill}")
        if typ == "should_not_trigger" and exp == skill.lower():
            add("error", "E4", f"用例 {cid} 是 should_not_trigger，expected 却写成 {skill}："
                               f"诱饵用例的期望不能是它自己")

    # E5 / W6 与 SKILL.md 的边界声明对齐
    exclusions = parse_exclusions(desc) if desc is not None else []
    decoy_covers = []
    for c in cases:
        if c.get("type") == "should_not_trigger":
            decoy_covers += [str(x).strip() for x in (c.get("covers") or []) if str(x).strip()]
    if desc is not None:
        if not exclusions:
            add("warn", "W1", "SKILL.md 的 description 里找不到「不用于…」的排除项；"
                              "没有边界声明的技能最容易抢别人的活")
        for ex in exclusions:
            if not any(ex in cov or cov in ex for cov in decoy_covers):
                add("error", "E5", f"边界声明「{ex}」没有任何 should_not_trigger 用例守着——"
                                   f"声明的排除项在测试里不存在，就等于没声明")
        for cov in decoy_covers:
            if exclusions and not any(cov in ex or ex in cov for ex in exclusions):
                add("warn", "W6", f"用例 covers 写了「{cov}」，但 SKILL.md 没承诺排除它；"
                                  f"边界在悄悄扩张，要么补描述，要么删用例")

    # W2 数量下限
    counts = {t: sum(1 for c in cases if c.get("type") == t) for t in TYPES}
    for t, n in MIN_COUNTS.items():
        if counts[t] < n:
            add("warn", "W2", f"{t} 只有 {counts[t]} 条，建议 ≥{n} 条；"
                              f"用例太少时通过率说明不了问题")
    if len(cases) < MIN_TOTAL:
        add("warn", "W2", f"用例共 {len(cases)} 条，建议 ≥{MIN_TOTAL} 条")

    # W3 prompt 重复
    prompts = {}
    for c in cases:
        key = re.sub(r"\s+", "", str(c.get("prompt") or ""))[:40]
        if key in prompts:
            add("warn", "W3", f"用例 {c.get('id')} 与 {prompts[key]} 的 prompt 几乎一样")
        else:
            prompts[key] = c.get("id")

    info = {
        "skill": skill,
        "counts": counts,
        "total": len(cases),
        "exclusions": exclusions,
        "errors": sum(1 for p in problems if p["level"] == "error"),
        "warnings": sum(1 for p in problems if p["level"] == "warn"),
    }

    # E6 盲测打分
    if answers is not None:
        scored = score(cases, answers, skill, float(data.get("minimum_pass_rate") or 0.85),
                       int(data.get("decoy_tolerance") or 0))
        info["score"] = scored
        problems += scored.pop("problems")
        info["errors"] = sum(1 for p in problems if p["level"] == "error")
        info["warnings"] = sum(1 for p in problems if p["level"] == "warn")

    info["problems"] = problems
    info["ok"] = info["errors"] == 0
    return problems, info


def score(cases, answers, skill, min_rate, decoy_tolerance):
    """按盲测答案判分。诱饵失守是独立的一条红线，不进平均分。"""
    problems = []
    rows, passed = [], 0
    missing = []
    for c in cases:
        cid, typ = c.get("id"), c.get("type")
        if cid not in answers:
            missing.append(cid)
            continue
        chosen = norm_choice(answers[cid])
        exp = norm_choice(c.get("expected"))
        if typ == "should_not_trigger":
            ok = chosen != skill.lower()   # 诱饵：只要不是我们就守住了
            note = "" if chosen == exp else f"路由到了 {chosen or '空'}（文档期望 {exp}）"
        else:
            ok = chosen == skill.lower()
            note = "" if ok else f"路由到了 {chosen or '空'}"
        passed += ok
        rows.append({"id": cid, "type": typ, "chosen": chosen, "expected": exp,
                     "ok": bool(ok), "note": note})

    total = len(rows)
    rate = (passed / total) if total else 0.0
    decoy_failed = [r for r in rows if r["type"] == "should_not_trigger" and not r["ok"]]
    if decoy_failed:
        add = problems.append
        add({"level": "error" if len(decoy_failed) > decoy_tolerance else "warn", "code": "E6",
             "msg": "诱饵失守（容错 %d 条）：%s" % (
                 decoy_tolerance, "、".join(r["id"] for r in decoy_failed))})
    if total and rate < min_rate:
        problems.append({"level": "error", "code": "E6",
                         "msg": f"通过率 {rate:.0%} 低于下限 {min_rate:.0%}"
                                f"（{passed}/{total}）"})
    if missing:
        problems.append({"level": "warn", "code": "W4",
                         "msg": f"{len(missing)} 条用例没有答案：{'、'.join(missing[:6])}"})
    return {"total": total, "passed": passed, "pass_rate": round(rate, 4),
            "decoy_failed": [r["id"] for r in decoy_failed], "rows": rows,
            "missing": missing, "problems": problems}


# ---------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(description="技能路由测试：该触发/不该触发/边界用例")
    ap.add_argument("--file", default=os.path.join(ROOT, "tests", "skill-routing.json"))
    ap.add_argument("--skill-md", default=os.path.join(ROOT, "SKILL.md"))
    ap.add_argument("--answers", help="盲测答案 JSON 路径，- 表示 stdin")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true", help="警告也算失败")
    args = ap.parse_args(argv)

    if not os.path.exists(args.file):
        print(f"❌ 找不到用例文件：{args.file}", file=sys.stderr)
        return 1
    data = load_cases(args.file)

    desc = None
    if os.path.exists(args.skill_md):
        desc = read_skill_description(args.skill_md)

    answers = None
    if args.answers:
        raw = sys.stdin.read() if args.answers == "-" else \
            open(args.answers, encoding="utf-8").read()
        payload = json.loads(raw)
        answers = payload.get("answers", payload) if isinstance(payload, dict) else None
        if not isinstance(answers, dict):
            print("❌ 答案必须是 {用例 id: 选中的技能名} 的映射", file=sys.stderr)
            return 1

    problems, info = check(data, desc, answers)
    if args.strict:
        info["errors"] += info["warnings"]

    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info["errors"] == 0 else 1

    s = info["score"] if "score" in info else None
    head = f"🧭 路由用例 {info['total']} 条"
    if s:
        head += f"｜盲测 {s['passed']}/{s['total']} = {s['pass_rate']:.0%}"
    print(f"{head}｜{info['errors']} error / {info['warnings']} warn")
    if info["exclusions"]:
        print(f"   边界声明：{'、'.join(info['exclusions'])}")
    if s:
        for r in s["rows"]:
            mark = "✅" if r["ok"] else "❌"
            print(f"   {mark} {r['id']:<10} {r['type']:<18} → {r['chosen'] or '空'}"
                  + (f"　{r['note']}" if r["note"] else ""))
    for p in problems:
        mark = "❌" if p["level"] == "error" else "⚠️ "
        print(f"   {mark} {p['code']} {p['msg']}")
    if not problems:
        print("   ✅ 边界声明与用例一一对应，诱饵全部覆盖")
    return 0 if info["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
