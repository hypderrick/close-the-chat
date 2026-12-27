#!/usr/bin/env python3
"""给「升级前一周 vs 升级后一周」留对比数据，供以后做成动态展示。

和 工具/监测.py 用同一套找对话的办法（Claude Code、Codex、Antigravity），
但按每次调用的时间切窗口：只算落在窗口里的调用，开得早、一直拖着用的长对话也按时间切开。
只在本机读，结果写进 监测/对比/<名字>/（开发目录里，不发布）。

用法：
  python3 工具/对比.py 导出 --名 升级前 --从 2026-12-14T15:00 --到 2026-12-21T15:00 [--扫描 ~/Documents/Codex/project]
  python3 工具/对比.py 对比 升级前 升级后

导出的文件（都是 UTF-8 CSV / JSON，时间是 UTC 的 ISO 格式，日期按本机时区）：
  calls.csv          每次模型调用一行：哪个 Agent、哪个项目、哪个对话、第几句、上下文多大、是不是子 Agent
  turns.csv          用户每说一句一行：这一句触发了多少次调用、上下文从多大涨到多大、离上一句隔了多久
  conversations.csv  每个对话一行（只算窗口里的部分）
  daily.csv          每天 × 项目 × Agent 一行
  startup.csv        每个项目的版本、开工必读字数、完成记录行数（导出那一刻）
  summary.json       口径说明和总指标
对比 会把两份导出放在一起，写出 监测/对比/对比-<甲>-<乙>.json：总指标、逐日曲线、
最费的几个对话的上下文曲线，可以直接拿去做动态图。
"""
import argparse
import bisect
import csv
import datetime as dt
import importlib.util
import json
import os
import re
import statistics
import sys

开发目录 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("监测", os.path.join(开发目录, "工具", "监测.py"))
监测 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(监测)

重活门槛 = 30          # 一句话触发的调用（含子 Agent）达到这么多，算一轮「重活」
隔很久 = 6             # 小时：隔这么久回到旧对话，缓存早已失效
本地时区 = dt.datetime.now().astimezone().tzinfo


def 解析时间(s):
    """各家时间格式不一（Z 结尾、3/6/9 位小数、带不带时区），统一成 UTC。"""
    if not s:
        return None
    m = re.match(r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d(?::\d\d)?)(\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?$", s.strip())
    if not m:
        return None
    日, 时, 小数, 区 = m.groups()
    if len(时) == 5:
        时 += ":00"
    小数 = (小数 + "000000")[:7] if 小数 else ""
    区 = "+00:00" if 区 in (None, "Z") else (区 if ":" in 区 else 区[:3] + ":" + 区[3:])
    if m.group(4) is None:
        t = dt.datetime.fromisoformat(f"{日}T{时}{小数}").replace(tzinfo=本地时区 if 本地优先 else dt.timezone.utc)
    else:
        t = dt.datetime.fromisoformat(f"{日}T{时}{小数}{区}")
    return t.astimezone(dt.timezone.utc)


本地优先 = False  # 记录里没写时区的按 UTC；命令行参数没写时区的按本机时区（见 main）


# ---------- 逐次调用抽取：每个 Agent 一个 ----------

def claude_调用(f, 项目):
    """返回 (标题, 用户消息时间列表, 调用列表)。子 Agent 的记录在 <会话>/subagents/ 下。"""
    标题 = None
    首句 = None
    用户 = []
    按id = {}
    顺序 = []

    def 读(文件, 子):
        nonlocal 标题, 首句
        for o in 监测.逐行(文件):
            t = o.get("type")
            if t == "custom-title" and not 子:
                标题 = o.get("customTitle") or o.get("title") or 标题
            if t == "user" and not 子 and not o.get("isMeta") and not o.get("isSidechain"):
                c = o["message"]["content"]
                列 = c if isinstance(c, list) else []
                真 = isinstance(c, str) or any(isinstance(x, dict) and x.get("type") == "text" for x in 列)
                if 真 and not any(isinstance(x, dict) and x.get("type") == "tool_result" for x in 列):
                    用户.append(解析时间(o.get("timestamp")))
                    if 首句 is None:
                        文 = c if isinstance(c, str) else "".join(x.get("text", "") for x in 列 if isinstance(x, dict))
                        首句 = 文.strip().splitlines()[0][:30] if 文.strip() else None
            if t == "assistant":
                m = o["message"]
                u = m.get("usage") or {}
                k = (子, 文件, m.get("id"))
                工具数 = sum(1 for c in m.get("content", []) if isinstance(c, dict) and c.get("type") == "tool_use")
                if k in 按id:
                    按id[k]["tools"] += 工具数
                    continue
                if not u:
                    continue
                按id[k] = {
                    "t": 解析时间(o.get("timestamp")),
                    "ctx": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0),
                    "uncached": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                    "cache_read": u.get("cache_read_input_tokens", 0),
                    "output": u.get("output_tokens", 0),
                    "sub": 1 if (子 or o.get("isSidechain")) else 0,
                    "tools": 工具数,
                }
                顺序.append(k)

    读(f, False)
    子目录 = os.path.join(f[:-len(".jsonl")], "subagents")
    if os.path.isdir(子目录):
        for 名 in sorted(os.listdir(子目录)):
            if 名.endswith(".jsonl"):
                读(os.path.join(子目录, 名), True)
    return 标题 or 首句, [x for x in 用户 if x], [按id[k] for k in 顺序]


def codex_调用(f, 项目):
    标题 = None
    用户, 调用 = [], []

    def 读(文件, 子):
        nonlocal 标题
        本文件 = []
        for o in 监测.逐行(文件):
            t, p = o.get("type"), o.get("payload") or {}
            if not 子 and t == "event_msg" and p.get("type") == "item_completed" and (p.get("item") or {}).get("type") == "UserMessage":
                用户.append(解析时间(o.get("timestamp")))
                if 标题 is None:
                    文 = "".join(x.get("text", "") for x in p["item"].get("content", []) if isinstance(x, dict))
                    标题 = 文.strip().splitlines()[0][:30] if 文.strip() else None
            if t == "token_usage_record":
                u = p.get("usage") or {}
                本文件.append({"t": 解析时间(o.get("timestamp")), "ctx": u.get("input_tokens", 0),
                            "uncached": u.get("input_tokens", 0) - u.get("cached_input_tokens", 0),
                            "cache_read": u.get("cached_input_tokens", 0), "output": u.get("output_tokens", 0),
                            "sub": 1 if 子 else 0, "tools": None})
            if t == "response_item" and p.get("type") in ("function_call", "custom_tool_call") and 本文件:
                本文件[-1]["tools"] = (本文件[-1]["tools"] or 0) + 1
        调用.extend(本文件)

    读(f, False)
    for x in 监测.codex_子文件(f):
        读(x, True)
    调用.sort(key=lambda x: x["t"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return 标题, [x for x in 用户 if x], 调用


def agy_调用(f, 项目):
    cid = f.split(os.sep + "brain" + os.sep, 1)[1].split(os.sep, 1)[0]
    索引 = 监测.agy_索引()
    标题 = next((t for c, t, _, _ in 索引 if c == cid), None)
    用户, 调用 = [], []

    def 读(文件, 子):
        for o in 监测.逐行(文件):
            if o.get("type") == "USER_INPUT" and not 子:
                用户.append(解析时间(o.get("created_at")))
            if o.get("type") == "PLANNER_RESPONSE":
                调用.append({"t": 解析时间(o.get("created_at")),
                           "ctx": o.get("input_tokens", 0) + o.get("cache_read_tokens", 0),
                           "uncached": o.get("input_tokens", 0), "cache_read": o.get("cache_read_tokens", 0),
                           "output": o.get("output_tokens", 0), "sub": 1 if 子 else 0,
                           "tools": len(o.get("tool_calls") or [])})

    读(f, False)
    待查 = [cid]
    while 待查:  # 子 Agent 还可能再派子 Agent
        父 = 待查.pop()
        for c, _, _, p in 索引:
            if p == 父:
                待查.append(c)
                if os.path.exists(监测.agy_记录(c)):
                    读(监测.agy_记录(c), True)
    调用.sort(key=lambda x: x["t"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return 标题, [x for x in 用户 if x], 调用


抽取 = {
    "Claude Code": (监测.claude_找, claude_调用),
    "Codex": (监测.codex_找, codex_调用),
    "Antigravity": (监测.agy_找, agy_调用),
}


# ---------- 导出 ----------

def 本地日期(t):
    return t.astimezone(本地时区).date().isoformat()


def 导出(a):
    从, 到 = 解析时间(a.从), 解析时间(a.到)
    if not (从 and 到):
        sys.exit("--从 和 --到 要写成 2026-12-14T15:00 这样（没写时区的按本机时间）")
    目录 = os.path.abspath(os.path.expanduser(a.扫描))
    项目们 = 监测.已接入的项目(目录)
    出 = os.path.join(开发目录, "监测", "对比", a.名)
    os.makedirs(出, exist_ok=True)

    调用行, 轮行, 对话行, 启动行 = [], [], [], []
    for 项目 in 项目们:
        名 = os.path.relpath(项目, 目录)
        成本 = 监测.开工成本(项目)
        启动行.append({"project": 名, "version": 成本["版本"], "startup_chars": 成本["开工必读合计"],
                     "startup_limit": 监测.开工上限, "done_rows": 成本["完成记录行数"],
                     "open_items": sum(成本["进度条目"].values())})
        for agent, (找, 取) in 抽取.items():
            for f in 找(项目):
                标题, 用户, 调用 = 取(f, 项目)
                conv = os.path.basename(f)[:8] if agent != "Antigravity" else f.split(os.sep + "brain" + os.sep, 1)[1][:8]
                if agent == "Codex":
                    conv = 监测.codex_编号(f)
                用户.sort()
                窗内 = [c for c in 调用 if c["t"] and 从 <= c["t"] < 到]
                if not 窗内:
                    continue
                # 每次调用属于第几句：最近一条不晚于它的用户消息
                for c in 窗内:
                    c["turn"] = bisect.bisect_right(用户, c["t"])
                for c in 窗内:
                    调用行.append({"agent": agent, "project": 名, "conv": conv, "title": 标题 or "",
                                 "t": c["t"].isoformat(), "date": 本地日期(c["t"]), "turn": c["turn"],
                                 "ctx": c["ctx"], "uncached": c["uncached"], "cache_read": c["cache_read"],
                                 "output": c["output"], "sub": c["sub"],
                                 "tools": "" if c["tools"] is None else c["tools"]})
                # 按句汇总（只算窗口里的句子）
                各句 = {}
                for c in 窗内:
                    各句.setdefault(c["turn"], []).append(c)
                重活 = 0
                for 第几句, cs in sorted(各句.items()):
                    主 = [c for c in cs if not c["sub"]]
                    子 = [c for c in cs if c["sub"]]
                    句时 = 用户[第几句 - 1] if 第几句 >= 1 else None
                    上句 = 用户[第几句 - 2] if 第几句 >= 2 else None
                    隔 = round((句时 - 上句).total_seconds() / 3600, 2) if 句时 and 上句 else ""
                    heavy = int(len(cs) >= 重活门槛)
                    重活 += heavy
                    轮行.append({"agent": agent, "project": 名, "conv": conv, "turn": 第几句,
                                 "t": 句时.isoformat() if 句时 else "", "date": 本地日期(句时) if 句时 else 本地日期(cs[0]["t"]),
                                 "gap_hours": 隔, "main_calls": len(主), "sub_calls": len(子),
                                 "main_input": sum(c["ctx"] for c in 主), "sub_input": sum(c["ctx"] for c in 子),
                                 "start_ctx": 主[0]["ctx"] if 主 else "", "peak_ctx": max((c["ctx"] for c in 主), default=""),
                                 "first_uncached": 主[0]["uncached"] if 主 else "", "heavy": heavy})
                主 = [c for c in 窗内 if not c["sub"]]
                对话行.append({"agent": agent, "project": 名, "conv": conv, "title": 标题 or "",
                             "first": 窗内[0]["t"].isoformat(), "last": 窗内[-1]["t"].isoformat(),
                             "span_days": round((窗内[-1]["t"] - 窗内[0]["t"]).total_seconds() / 86400, 2),
                             "user_msgs": len(各句), "calls": len(主), "sub_calls": len(窗内) - len(主),
                             "input": sum(c["ctx"] for c in 主), "sub_input": sum(c["ctx"] for c in 窗内 if c["sub"]),
                             "uncached": sum(c["uncached"] for c in 窗内), "output": sum(c["output"] for c in 窗内),
                             "peak_ctx": max((c["ctx"] for c in 主), default=0), "heavy_turns": 重活})

    # 每天 × 项目 × Agent
    天 = {}
    for r in 调用行:
        k = (r["date"], r["project"], r["agent"])
        d = 天.setdefault(k, {"date": k[0], "project": k[1], "agent": k[2], "user_msgs": 0, "calls": 0,
                             "input": 0, "uncached": 0, "output": 0, "sub_input": 0})
        d["calls"] += 1
        d["input"] += r["ctx"]
        d["uncached"] += r["uncached"]
        d["output"] += r["output"]
        d["sub_input"] += r["ctx"] if r["sub"] else 0
    for r in 轮行:
        k = (r["date"], r["project"], r["agent"])
        if k in 天:
            天[k]["user_msgs"] += 1

    def 写(文件, 行, 列):
        with open(os.path.join(出, 文件), "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=列)
            w.writeheader()
            w.writerows(行)

    写("calls.csv", 调用行, ["agent", "project", "conv", "title", "t", "date", "turn", "ctx", "uncached", "cache_read", "output", "sub", "tools"])
    写("turns.csv", 轮行, ["agent", "project", "conv", "turn", "t", "date", "gap_hours", "main_calls", "sub_calls", "main_input", "sub_input", "start_ctx", "peak_ctx", "first_uncached", "heavy"])
    写("conversations.csv", 对话行, ["agent", "project", "conv", "title", "first", "last", "span_days", "user_msgs", "calls", "sub_calls", "input", "sub_input", "uncached", "output", "peak_ctx", "heavy_turns"])
    写("daily.csv", sorted(天.values(), key=lambda d: (d["date"], d["project"], d["agent"])),
      ["date", "project", "agent", "user_msgs", "calls", "input", "uncached", "output", "sub_input"])
    写("startup.csv", 启动行, ["project", "version", "startup_chars", "startup_limit", "done_rows", "open_items"])

    总 = 指标(调用行, 轮行, 对话行, 启动行)
    总["分Agent"] = {ag: 指标([r for r in 调用行 if r["agent"] == ag], [r for r in 轮行 if r["agent"] == ag],
                          [r for r in 对话行 if r["agent"] == ag], 启动行) for ag in 抽取}
    摘要 = {"名字": a.名, "窗口": [从.isoformat(), 到.isoformat()], "导出时间": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
          "项目": [r["project"] for r in 启动行], "口径": 口径说明(), "指标": 总}
    with open(os.path.join(出, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(摘要, fh, ensure_ascii=False, indent=2)
    print(f"导出到 {os.path.relpath(出, 开发目录)}：{len(调用行):,} 次调用，{len(轮行):,} 句，{len(对话行)} 个对话，{len(启动行)} 个项目")
    打印指标(总)


def 中位(xs):
    xs = [x for x in xs if x != "" and x is not None]
    return int(statistics.median(xs)) if xs else 0


def 指标(调用行, 轮行, 对话行, 启动行):
    输入 = sum(r["ctx"] for r in 调用行)
    子输入 = sum(r["ctx"] for r in 调用行 if r["sub"])
    重 = [r for r in 轮行 if r["heavy"]]
    回去 = [r for r in 轮行 if r["gap_hours"] != "" and r["gap_hours"] >= 隔很久]
    每句 = [r["main_input"] + r["sub_input"] for r in 轮行]
    return {
        "用户消息数": len(轮行),
        "模型调用次数": len(调用行),
        "累计输入": 输入,
        "未缓存输入": sum(r["uncached"] for r in 调用行),
        "输出": sum(r["output"] for r in 调用行),
        "每句话平均输入": int(输入 / len(轮行)) if 轮行 else 0,
        "每句话输入中位数": 中位(每句),
        "子Agent输入占比": round(子输入 / 输入, 4) if 输入 else 0,
        "重活轮数": len(重),
        "重活调用里派给子Agent的占比": round(sum(r["sub_calls"] for r in 重) / max(1, sum(r["main_calls"] + r["sub_calls"] for r in 重)), 4),
        "重活轮主对话峰值上下文中位数": 中位(r["peak_ctx"] for r in 重),
        "重活轮主对话输入合计": sum(r["main_input"] for r in 重),
        "对话峰值上下文中位数": 中位(r["peak_ctx"] for r in 对话行),
        "对话数": len(对话行),
        "窗口里拖过2天的对话数": sum(1 for r in 对话行 if r["span_days"] >= 2),
        "隔6小时以上回到旧对话次数": len(回去),
        "回旧对话第一次调用的未缓存输入": sum(r["first_uncached"] or 0 for r in 回去),
        "开工必读平均字数": int(sum(r["startup_chars"] for r in 启动行) / len(启动行)) if 启动行 else 0,
        "开工必读超上限项目数": sum(1 for r in 启动行 if r["startup_chars"] > r["startup_limit"]),
        "完成记录总行数": sum(r["done_rows"] or 0 for r in 启动行),
    }


def 口径说明():
    return {
        "累计输入": "每次模型调用处理的输入 token 之和，含走缓存的部分",
        "未缓存输入": "没走缓存的输入（Claude Code 的缓存写入也算在这里），这部分按全价计费",
        "每句话平均输入": "用户每说一句，背后所有模型调用（含子 Agent）处理的输入合计的平均；不同周干的活不一样，用它比比用总量公平",
        "重活轮": f"一句话触发 {重活门槛} 次以上调用（含子 Agent）的轮次",
        "重活轮主对话峰值上下文中位数": "重活轮里主对话上下文最大到多少；重活派出去以后这个数应该明显变小",
        "隔6小时以上回到旧对话": f"同一个对话里两句话隔了 {隔很久} 小时以上；缓存已失效，第一次调用要按全价重读历史",
        "子Agent": "算进派活的那个对话；Codex 自动开的权限审查不是派出去的活，不计入",
        "窗口": "只算调用时间落在窗口里的部分；对话开得早、窗口里还在用的，也按时间切开",
    }


def 打印指标(m):
    for k, v in m.items():
        if k == "分Agent":
            continue
        print(f"  {k:24} {v:,}" if isinstance(v, int) else f"  {k:24} {v}")


# ---------- 对比 ----------

def 曲线(名, 前几=5):
    """最费的几个对话：主对话每次调用的上下文（按调用顺序），子 Agent 的调用单独标出。"""
    目录 = os.path.join(开发目录, "监测", "对比", 名)
    行 = list(csv.DictReader(open(os.path.join(目录, "calls.csv"), encoding="utf-8")))
    各 = {}
    for r in 行:
        各.setdefault((r["agent"], r["project"], r["conv"]), []).append(r)
    最费 = sorted(各.items(), key=lambda kv: -sum(int(r["ctx"]) for r in kv[1]))[:前几]
    return [{"agent": k[0], "project": k[1], "conv": k[2], "title": rs[0]["title"],
             "points": [{"t": r["t"], "ctx": int(r["ctx"]), "sub": int(r["sub"]), "turn": int(r["turn"])} for r in rs]}
            for k, rs in 最费]


def 逐日(名):
    目录 = os.path.join(开发目录, "监测", "对比", 名)
    天 = {}
    for r in csv.DictReader(open(os.path.join(目录, "daily.csv"), encoding="utf-8")):
        d = 天.setdefault(r["date"], {"date": r["date"], "user_msgs": 0, "calls": 0, "input": 0, "uncached": 0, "sub_input": 0})
        for k in ("user_msgs", "calls", "input", "uncached", "sub_input"):
            d[k] += int(r[k])
    return [天[k] for k in sorted(天)]


def 对比(a):
    def 读(名):
        return json.load(open(os.path.join(开发目录, "监测", "对比", 名, "summary.json"), encoding="utf-8"))
    甲, 乙 = 读(a.甲), 读(a.乙)
    print(f"{'指标':26} {a.甲:>16} {a.乙:>16}   变化")
    变化 = {}
    for k, v in 甲["指标"].items():
        if k == "分Agent":
            continue
        w = 乙["指标"].get(k)
        比 = f"{(w - v) / v:+.0%}" if isinstance(v, (int, float)) and v else "-"
        变化[k] = {"前": v, "后": w, "变化": 比}
        print(f"{k:26} {v:>16,} {w:>16,}   {比}" if isinstance(v, int) else f"{k:26} {v:>16} {w:>16}   {比}")
    结果 = {"前": {"名字": a.甲, "窗口": 甲["窗口"], "逐日": 逐日(a.甲), "最费的对话": 曲线(a.甲)},
          "后": {"名字": a.乙, "窗口": 乙["窗口"], "逐日": 逐日(a.乙), "最费的对话": 曲线(a.乙)},
          "指标": 变化, "分Agent": {"前": 甲["指标"].get("分Agent"), "后": 乙["指标"].get("分Agent")}, "口径": 甲["口径"]}
    出 = os.path.join(开发目录, "监测", "对比", f"对比-{a.甲}-{a.乙}.json")
    json.dump(结果, open(出, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n已写出 {os.path.relpath(出, 开发目录)}（逐日曲线、最费对话的上下文曲线，可直接做动态图）")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="命令", required=True)
    e = sub.add_parser("导出")
    e.add_argument("--名", required=True)
    e.add_argument("--从", required=True)
    e.add_argument("--到", required=True)
    e.add_argument("--扫描", default="~/Documents/Codex/project")
    c = sub.add_parser("对比")
    c.add_argument("甲")
    c.add_argument("乙")
    a = ap.parse_args()
    global 本地优先
    if a.命令 == "导出":
        本地优先 = True
        a.从, a.到 = 解析时间(a.从).isoformat(), 解析时间(a.到).isoformat()
        本地优先 = False
        导出(a)
    else:
        对比(a)


if __name__ == "__main__":
    sys.exit(main())
