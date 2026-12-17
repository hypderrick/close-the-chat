#!/usr/bin/env python3
"""监测一个接入了「不怕关对话」的项目，分两层：

1. 开工成本（任何 Agent 都适用）：只看项目文件本身。按 AGENTS.md「做事之前先读」
   的登记，算出开工必读的字数（AGENTS.md + 标「每次」的文件）和每个登记文件的字数，
   对照工作机制里的上限。不管用的是哪个 Agent，它开工时都要读这些文件，
   所以这一层就是所有 Agent 共同的开工成本。
2. 对话用量（按 Agent 适配）：token 只记在各个 Agent 自己的本机记录里，格式各不相同。
   每个 Agent 一个适配器（找对话 + 分析），找到记录就统计，找不到就跳过并说明。
   新增 Agent 只要在「适配器」里加一项，不改别的。

只在本机统计，只输出数字和文件名，不输出对话内容。项目本身零改动。

用法：
  python3 工具/监测.py <项目路径> [--标签 v1.4] [--自 2026-12-09]

结果打印成表，同时追加一行快照到 监测/<项目名>.jsonl（开发目录里，不发布）。
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import sys
import unicodedata

开发目录 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 与模板 AGENTS.md「一、骨架和读文件」里的上限一致
开工上限 = 6000
单文件上限 = 5000


def nfc(s):
    return unicodedata.normalize("NFC", s)


def 字数(路径):
    try:
        return len(open(路径, encoding="utf-8").read())
    except (OSError, UnicodeDecodeError):
        return None


# ---------- 第一层：开工成本（与 Agent 无关） ----------

def 登记文件(项目):
    """从 AGENTS.md「做事之前先读」读出登记的文件：[(相对路径, 是否每次, 原行)]。"""
    p = os.path.join(项目, "AGENTS.md")
    if not os.path.exists(p):
        return []
    文本 = open(p, encoding="utf-8").read()
    m = re.search(r"###\s*做事之前先读\n(.*?)(?=\n##)", 文本, re.S)
    if not m:
        return []
    结果 = []
    for 行 in m.group(1).splitlines():
        r = re.match(r"\s*-\s*`([^`]+)`", 行)
        if r:
            结果.append((r.group(1), "每次" in 行, 行.strip()))
    return 结果


def 开工成本(项目):
    agents = 字数(os.path.join(项目, "AGENTS.md")) or 0
    必读 = {"AGENTS.md": agents}
    场景 = {}
    for 相对, 每次, _ in 登记文件(项目):
        n = 字数(os.path.join(项目, 相对))
        (必读 if 每次 else 场景)[相对] = n
    合计 = sum(v or 0 for v in 必读.values())
    超限 = []
    if 合计 > 开工上限:
        超限.append(f"开工必读 {合计} 字，超过 {开工上限}")
    for k, v in 场景.items():
        if v and v > 单文件上限:
            超限.append(f"{k} {v} 字，超过 {单文件上限}")
        if v is None:
            超限.append(f"{k} 登记了但不存在")
    已登记 = set(必读) | set(场景)
    for p in sorted(glob.glob(os.path.join(项目, "沉淀", "*.md"))):
        相对 = "沉淀/" + nfc(os.path.basename(p))
        if 相对 not in 已登记:
            超限.append(f"{相对} 没有登记")
    return {"开工必读": 必读, "开工必读合计": 合计, "按场景读": 场景, "问题": 超限, "进度条目": 进度条目(项目)}


def 进度条目(项目):
    p = os.path.join(项目, "进度.md")
    行 = {}
    if os.path.exists(p):
        for l in open(p, encoding="utf-8"):
            if l.startswith("|") and not l.startswith("|---") and "编号" not in l:
                for 状态 in ["已收到", "处理中", "待你验收", "需要你决定", "已完成"]:
                    if f"| {状态}" in l or f"|{状态}" in l:
                        行[状态] = 行.get(状态, 0) + 1
                        break
    return 行


def 项目文件模式(项目):
    """会被统计「读了哪些」的项目文件：规约、机制，加上登记过的文件。"""
    名 = [re.escape(x) for x, _, _ in 登记文件(项目)]
    固定 = [r"AGENTS\.md", r"CLAUDE\.md", r"进度(?:-已完成)?\.md", r"沉淀/[^\s'\"|;>*$`]+?\.md", r"机制/[^\s'\"|;>*$`]+?\.md"]
    return re.compile("(" + "|".join(sorted(set(固定 + 名), key=len, reverse=True)) + ")")


读命令 = re.compile(r"\b(cat|sed|head|tail|less|grep|rg|nl|awk)\b|readFile|read_file")


def 汇总(编号, 开始, 标题, 轮, 调用, 输出, 自动加载, 读, 缓存读=0, 缓存写=0, 轮次=None):
    首读 = {}
    for 第几轮, 名 in 读:
        首读.setdefault(名, 第几轮)
    return {
        "对话": 编号,
        "开始": 开始,
        "标题": 标题,
        "轮数": 轮,
        "API调用": len(调用),
        "首次调用上下文": 调用[0] if 调用 else 0,
        "最大上下文": max(调用) if 调用 else 0,
        "累计输入": sum(调用),
        "累计输出": 输出,
        "缓存读": 缓存读,
        "缓存写": 缓存写,
        "未缓存": sum(调用) - 缓存读 - 缓存写,
        # 每次调用的输入量和它属于第几轮，用来拟合「上下文怎么随轮数增长」
        "调用序列": 调用,
        "调用所在轮": 轮次 or [],
        "自动加载": 自动加载,
        "第1轮读的文件": sorted(k for k, v in 首读.items() if v == 1),
        "之后按需读的文件": sorted(f"{k}@第{v}轮" for k, v in 首读.items() if v > 1),
    }


def 逐行(f):
    for l in open(f, encoding="utf-8"):
        try:
            yield json.loads(l)
        except ValueError:
            pass


# ---------- 第二层：各 Agent 的适配器 ----------

def claude_找(项目):
    结果 = []
    for f in glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")):
        for i, o in enumerate(逐行(f)):
            if i > 40:
                break
            if o.get("cwd"):
                if nfc(o["cwd"]).rstrip("/") == 项目:
                    结果.append(f)
                break
    return 结果


def claude_分析(f, 项目, 模式):
    标题 = 开始 = None
    已计, 调用, 输出, 轮, 读, 自动加载 = set(), [], 0, 0, [], []
    缓存读 = 缓存写 = 0
    轮次 = []
    for o in 逐行(f):
        t = o.get("type")
        if t == "custom-title":
            标题 = o.get("customTitle") or o.get("title") or 标题
        if o.get("timestamp") and not 开始:
            开始 = o["timestamp"]
        if t == "attachment" and (o.get("attachment") or {}).get("type") == "instructions":
            for x in o["attachment"].get("files", []):
                自动加载.append((os.path.relpath(nfc(x["path"]), 项目), len(x.get("content", ""))))
        if t == "user" and not o.get("isMeta") and not o.get("isSidechain"):
            c = o["message"]["content"]
            列 = c if isinstance(c, list) else []
            真提问 = isinstance(c, str) or any(isinstance(x, dict) and x.get("type") == "text" for x in 列)
            if 真提问 and not any(isinstance(x, dict) and x.get("type") == "tool_result" for x in 列):
                轮 += 1
        if t == "assistant":
            m = o["message"]
            u = m.get("usage") or {}
            if m.get("id") not in 已计 and u:
                已计.add(m.get("id"))
                调用.append(u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0))
                缓存读 += u.get("cache_read_input_tokens", 0)
                缓存写 += u.get("cache_creation_input_tokens", 0)
                轮次.append(轮)
                输出 += u.get("output_tokens", 0)
            for c in m.get("content", []):
                if not (isinstance(c, dict) and c.get("type") == "tool_use"):
                    continue
                inp = c.get("input", {})
                if c["name"] == "Read":
                    文本 = nfc(inp.get("file_path", ""))
                elif c["name"] == "Bash" and 读命令.search(inp.get("command", "")):
                    文本 = nfc(inp.get("command", ""))
                else:
                    continue
                for 名 in set(模式.findall(文本)):
                    读.append((max(轮, 1), 名))
    return 汇总(os.path.basename(f)[:8], 开始, 标题, 轮, 调用, 输出, 自动加载, 读, 缓存读, 缓存写, 轮次)


def codex_找(项目):
    结果 = []
    for f in glob.glob(os.path.expanduser("~/.codex/sessions/**/*.jsonl"), recursive=True):
        for i, o in enumerate(逐行(f)):
            if i > 5:
                break
            if o.get("type") == "session_meta":
                if nfc((o.get("payload") or {}).get("cwd", "")).rstrip("/") == 项目:
                    结果.append(f)
                break
    return 结果


def codex_分析(f, 项目, 模式):
    标题 = 开始 = None
    调用, 输出, 轮, 读, 自动加载 = [], 0, 0, [], []
    缓存读 = 0
    轮次 = []
    for o in 逐行(f):
        t, p = o.get("type"), o.get("payload") or {}
        if o.get("timestamp") and not 开始:
            开始 = o["timestamp"]
        if t == "world_state":
            a = (p.get("state") or {}).get("agents_md") or {}
            if a.get("text") and not 自动加载:
                自动加载.append(("AGENTS.md", len(a["text"])))
        if t == "event_msg" and p.get("type") == "item_completed" and (p.get("item") or {}).get("type") == "UserMessage":
            轮 += 1
            if 标题 is None:
                文 = "".join(x.get("text", "") for x in p["item"].get("content", []) if isinstance(x, dict))
                标题 = 文.strip().splitlines()[0][:30] if 文.strip() else None
        if t == "token_usage_record":
            u = p.get("usage") or {}
            调用.append(u.get("input_tokens", 0))  # 含缓存部分
            缓存读 += u.get("cached_input_tokens", 0)
            轮次.append(轮)
            输出 += u.get("output_tokens", 0)
        if t == "response_item" and p.get("type") in ("custom_tool_call", "function_call"):
            文本 = nfc(str(p.get("input") or p.get("arguments") or ""))
            if 读命令.search(文本):
                for 名 in set(模式.findall(文本.replace("\\", ""))):
                    读.append((max(轮, 1), 名))
    return 汇总(os.path.basename(f)[-44:-36], 开始, 标题, 轮, 调用, 输出, 自动加载, 读, 缓存读, 0, 轮次)


# 新增 Agent：写一对「找对话、分析」函数，加一行。记录读不了的（比如二进制格式）就不加，
# 第一层的开工成本照样适用。
适配器 = {
    "Claude Code": (claude_找, claude_分析),
    "Codex": (codex_找, codex_分析),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("项目")
    ap.add_argument("--标签", default="")
    ap.add_argument("--自", default="", help="只统计这个日期（含）之后开始的对话，如 2026-12-09")
    a = ap.parse_args()
    项目 = nfc(os.path.abspath(os.path.expanduser(a.项目))).rstrip("/")

    成本 = 开工成本(项目)
    print(f"项目：{项目}   标签：{a.标签 or '-'}")
    print(f"\n一、开工成本（任何 Agent 都一样）：开工必读 {成本['开工必读合计']} 字 / 上限 {开工上限}")
    for k, v in 成本["开工必读"].items():
        print(f"  每次    {k:28} {v if v is not None else '不存在':>7}")
    for k, v in 成本["按场景读"].items():
        print(f"  按场景  {k:28} {v if v is not None else '不存在':>7}")
    print(f"  进度条目：{成本['进度条目'] or '无'}")
    print("  问题：" + ("；".join(成本["问题"]) if 成本["问题"] else "无"))

    print("\n二、对话用量（按 Agent，token 为模型处理的输入总量，含缓存）：")
    模式 = 项目文件模式(项目)
    全部 = {}
    for 名, (找, 分析) in 适配器.items():
        对话 = sorted((分析(f, 项目, 模式) for f in 找(项目)), key=lambda x: x["开始"] or "")
        if a.自:
            对话 = [x for x in 对话 if (x["开始"] or "") >= a.自]
        全部[名] = 对话
        print(f"\n【{名}】{len(对话)} 个对话")
        for x in 对话:
            print(f"- {x['开始'][:16] if x['开始'] else '?'}  {x['标题'] or x['对话']}")
            print(f"    轮数 {x['轮数']}  调用 {x['API调用']}  首次上下文 {x['首次调用上下文']:,}  最大上下文 {x['最大上下文']:,}  累计输入 {x['累计输入']:,}（缓存读 {x['缓存读']:,}）  输出 {x['累计输出']:,}")
            print(f"    自动加载：{', '.join(f'{p}({n})' for p, n in x['自动加载']) or '-'}")
            print(f"    第 1 轮读：{', '.join(x['第1轮读的文件']) or '-'}")
            print(f"    之后读：{', '.join(x['之后按需读的文件']) or '-'}")
        if 对话:
            n = len(对话)
            print(f"  平均：首次上下文 {sum(x['首次调用上下文'] for x in 对话)//n:,}  每轮累计输入 {sum(x['累计输入'] for x in 对话)//max(1,sum(x['轮数'] for x in 对话)):,}")
    print("\n没有适配器的 Agent（比如记录是二进制格式的）只能看第一层。")

    os.makedirs(os.path.join(开发目录, "监测"), exist_ok=True)
    出 = os.path.join(开发目录, "监测", os.path.basename(项目) + ".jsonl")
    with open(出, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"记录时间": dt.datetime.now().isoformat(timespec="seconds"), "标签": a.标签, "开工成本": 成本, "对话": 全部}, ensure_ascii=False) + "\n")
    print(f"\n已追加到 {os.path.relpath(出, 开发目录)}")


if __name__ == "__main__":
    sys.exit(main())
