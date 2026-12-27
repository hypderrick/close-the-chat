#!/usr/bin/env python3
"""监测一个接入了「不怕关对话」的项目，分两层：

1. 开工成本（任何 Agent 都适用）：只看项目文件本身。按 AGENTS.md「做事之前先读」
   的登记，算出开工必读的字数（AGENTS.md + 标「每次」的文件）和每个登记文件的字数，
   对照工作机制里的上限。不管用的是哪个 Agent，它开工时都要读这些文件，
   所以这一层就是所有 Agent 共同的开工成本。
2. 对话用量（按 Agent 适配）：token 只记在各个 Agent 自己的本机记录里，格式各不相同。
   每个 Agent 一个适配器（找对话 + 分析），找到记录就统计，找不到就跳过并说明。
   新增 Agent 只要在「适配器」里加一项，不改别的。

   现有适配器：Claude Code、Codex、Antigravity（读它本机的对话索引和每个对话的
   transcript_full.jsonl；对话归哪个项目看它的工作区）。

只在本机统计，只输出数字和文件名，不输出对话内容。项目本身零改动。

用法：
  python3 工具/监测.py <项目路径> [<项目路径> ...] [--标签 v1.4] [--自 2026-12-09]
  python3 工具/监测.py --扫描 ~/Documents/Codex/project [--自 2026-12-21]
    --扫描：找出目录下所有接入了不怕关对话的项目，逐个统计，最后打一张总表。
    --自：只统计这天（含）以后还在用的对话（按对话最后一次活动算，
          开得早、一直拖着用的长对话也算进来）。

结果打印成表，同时给每个项目追加一行快照到 监测/<项目名>.jsonl（开发目录里，不发布）。
"""
import argparse
import datetime as dt
import glob
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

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
        路径 = os.path.join(项目, os.path.expanduser(相对))
        if os.path.isdir(路径):
            continue  # 登记的是文件夹，读法由登记行写明，不算字数
        n = 字数(路径)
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
    return {"开工必读": 必读, "开工必读合计": 合计, "按场景读": 场景, "问题": 超限, "进度条目": 进度条目(项目),
            "完成记录行数": 完成记录行数(项目), "版本": 版本(项目)}


def 版本(项目):
    try:
        m = re.search(r"工作机制（通用部分 (v[\d.]+)", open(os.path.join(项目, "AGENTS.md"), encoding="utf-8").read())
    except OSError:
        return None
    return m.group(1) if m else None


def 完成记录行数(项目):
    """进度-已完成.md 表格里的行数。快照之间行数不涨、事情却做完了，说明收尾没记。"""
    p = os.path.join(项目, "进度-已完成.md")
    if not os.path.exists(p):
        return None
    return sum(1 for l in open(p, encoding="utf-8")
               if l.startswith("|") and not l.startswith("|---") and "编号" not in l)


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


def 持续天数(开始, 结束):
    try:
        a = dt.datetime.fromisoformat(开始.replace("Z", "+00:00")[:19])
        b = dt.datetime.fromisoformat(结束.replace("Z", "+00:00")[:19])
    except (AttributeError, ValueError):
        return None
    return round((b - a).total_seconds() / 86400, 1)


def 汇总(编号, 开始, 标题, 轮, 调用, 输出, 自动加载, 读, 缓存读=0, 缓存写=0, 轮次=None, 结束=None):
    首读 = {}
    for 第几轮, 名 in 读:
        首读.setdefault(名, 第几轮)
    return {
        "对话": 编号,
        "开始": 开始,
        "结束": 结束 or 开始,
        "持续天数": 持续天数(开始, 结束 or 开始),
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
    """逐行读 JSON。Codex 会把旧记录压缩成 .jsonl.zst，用系统的 zstd 命令解开读，不改原文件。"""
    if f.endswith(".zst"):
        进程 = subprocess.Popen(["zstd", "-dcq", f], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        行们 = io.TextIOWrapper(进程.stdout, encoding="utf-8", errors="replace")
    else:
        进程, 行们 = None, open(f, encoding="utf-8")
    try:
        for l in 行们:
            try:
                yield json.loads(l)
            except ValueError:
                pass
    finally:
        行们.close()
        if 进程:
            进程.wait()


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
    标题 = 开始 = 结束 = None
    已计, 调用, 输出, 轮, 读, 自动加载 = set(), [], 0, 0, [], []
    缓存读 = 缓存写 = 0
    轮次 = []
    for o in 逐行(f):
        t = o.get("type")
        if t == "custom-title":
            标题 = o.get("customTitle") or o.get("title") or 标题
        if o.get("timestamp"):
            开始 = 开始 or o["timestamp"]
            结束 = o["timestamp"]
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
    结果 = 汇总(os.path.basename(f)[:8], 开始, 标题, 轮, 调用, 输出, 自动加载, 读, 缓存读, 缓存写, 轮次, 结束)
    子 = sorted(glob.glob(os.path.join(glob.escape(f[:-len(".jsonl")]), "subagents", "**", "*.jsonl"), recursive=True))
    用量 = {}
    for x in 子:
        for o in 逐行(x):
            m = o.get("message") or {}
            if o.get("type") == "assistant" and m.get("usage"):
                u = m["usage"]
                用量.setdefault((x, m.get("id")), u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0))
    结果["子任务数"] = len(子)
    结果["子任务累计输入"] = sum(用量.values())
    return 结果


_codex索引 = None


def codex_索引():
    """[(文件, cwd, 对话ID, 类别, 父对话ID)]，类别：主 / 子 / 审查（Codex 自动开的权限审查）。
    只看每个文件的第一条 session_meta：子 Agent 的文件里后面还抄着父对话的那条。"""
    global _codex索引
    if _codex索引 is not None:
        return _codex索引
    文件们 = {}
    for 夹 in ("sessions", "archived_sessions"):  # 归档的对话也是真实用量
        for 尾 in (".jsonl", ".jsonl.zst"):
            for f in glob.glob(os.path.expanduser(f"~/.codex/{夹}/**/*{尾}"), recursive=True):
                文件们.setdefault(os.path.basename(f)[:-len(尾)], f)  # 同一份压缩前后都在时只算一次
    if not shutil.which("zstd"):
        压缩 = [k for k, f in 文件们.items() if f.endswith(".zst")]
        if 压缩:
            print(f"注意：{len(压缩)} 份 Codex 旧记录是压缩的，本机没有 zstd 命令，没有统计", file=sys.stderr)
        for k in 压缩:
            del 文件们[k]

    def 读开头(f):
        行 = 逐行(f)
        for i, o in enumerate(行):
            if i > 5:
                break
            if o.get("type") == "session_meta":
                p = o.get("payload") or {}
                源 = p.get("source")
                子 = 源.get("subagent") if isinstance(源, dict) else None
                派 = 子.get("thread_spawn") if isinstance(子, dict) else None
                类别 = "主" if not 子 else ("审查" if isinstance(子, dict) and 子.get("other") == "guardian" else "子")
                父 = p.get("parent_thread_id") or (派 or {}).get("parent_thread_id") or ""
                行.close()
                return f, nfc(p.get("cwd") or "").rstrip("/"), p.get("id"), 类别, 父
        行.close()
        return None

    with ThreadPoolExecutor(4) as 池:
        _codex索引 = [x for x in 池.map(读开头, 文件们.values()) if x]
    return _codex索引


def codex_编号(f):
    """文件名末尾是对话 ID，取前 8 位以外还要能区分同一时刻开的对话，所以取最后 8 位。"""
    return re.sub(r"\.jsonl(\.zst)?$", "", os.path.basename(f))[-8:]


def codex_子文件(f):
    """这个对话派出去的子 Agent 的记录文件（子 Agent 再派的也算），不含自动审查。"""
    索引 = codex_索引()
    待查 = [i for 文件, _, i, _, _ in 索引 if 文件 == f]
    结果 = []
    while 待查:
        父 = 待查.pop()
        for 文件, _, i, 类别, p in 索引:
            if 类别 == "子" and p == 父 and 文件 not in 结果:
                结果.append(文件)
                待查.append(i)
    return 结果


def codex_找(项目):
    return [f for f, cwd, _, 类别, _ in codex_索引() if 类别 == "主" and cwd == 项目]


def codex_分析(f, 项目, 模式):
    标题 = 开始 = 结束 = None
    调用, 输出, 轮, 读, 自动加载 = [], 0, 0, [], []
    缓存读 = 0
    轮次 = []
    for o in 逐行(f):
        t, p = o.get("type"), o.get("payload") or {}
        if o.get("timestamp"):
            开始 = 开始 or o["timestamp"]
            结束 = o["timestamp"]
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
    结果 = 汇总(codex_编号(f), 开始, 标题, 轮, 调用, 输出, 自动加载, 读, 缓存读, 0, 轮次, 结束)
    子 = codex_子文件(f)
    结果["子任务数"] = len(子)
    结果["子任务累计输入"] = sum(((o.get("payload") or {}).get("usage") or {}).get("input_tokens", 0)
                          for x in 子 for o in 逐行(x) if o.get("type") == "token_usage_record")
    return 结果


AGY = os.path.expanduser("~/.gemini/antigravity")
_agy索引 = None


def agy_索引():
    """读 Antigravity 的对话索引（复制一份再读，不碰正在用的库）：
    [(对话ID, 标题, 工作区路径列表, 父对话ID)]。"""
    global _agy索引
    if _agy索引 is not None:
        return _agy索引
    _agy索引 = []
    库 = os.path.join(AGY, "conversation_summaries.db")
    if not os.path.exists(库):
        return _agy索引
    临时 = tempfile.mkdtemp()
    try:
        for 后缀 in ("", "-wal", "-shm"):
            if os.path.exists(库 + 后缀):
                shutil.copy2(库 + 后缀, os.path.join(临时, "c.db" + 后缀))
        con = sqlite3.connect(os.path.join(临时, "c.db"))
        for cid, 标题, uris, 父 in con.execute(
                "select conversation_id, title, workspace_uris, parent_conversation_id from conversation_summaries"):
            try:
                路径 = [nfc(urllib.parse.unquote(u[len("file://"):])).rstrip("/") for u in json.loads(uris or "[]")
                      if u.startswith("file://")]
            except ValueError:
                路径 = []
            _agy索引.append((cid, 标题, 路径, 父 or ""))
        con.close()
    except sqlite3.Error:
        pass
    finally:
        shutil.rmtree(临时, ignore_errors=True)
    return _agy索引


def agy_记录(cid):
    return os.path.join(AGY, "brain", cid, ".system_generated", "logs", "transcript_full.jsonl")


def agy_找(项目):
    索引 = agy_索引()
    return [agy_记录(cid) for cid, _, 路径, 父 in 索引
            if not 父 and 项目 in 路径 and os.path.exists(agy_记录(cid))]


def agy_分析(f, 项目, 模式):
    cid = f.split(os.sep + "brain" + os.sep, 1)[1].split(os.sep, 1)[0]
    标题 = next((t for c, t, _, _ in agy_索引() if c == cid), None)
    开始 = 结束 = None
    调用, 输出, 轮, 读 = [], 0, 0, []
    缓存读 = 0
    轮次 = []
    for o in 逐行(f):
        if o.get("created_at"):
            开始 = 开始 or o["created_at"]
            结束 = o["created_at"]
        t = o.get("type")
        if t == "USER_INPUT":
            轮 += 1
        if t == "PLANNER_RESPONSE":
            # input_tokens 是没走缓存的部分，加上 cache_read_tokens 才是这次调用处理的输入
            调用.append(o.get("input_tokens", 0) + o.get("cache_read_tokens", 0))
            缓存读 += o.get("cache_read_tokens", 0)
            轮次.append(轮)
            输出 += o.get("output_tokens", 0)
            for c in o.get("tool_calls") or []:
                a = c.get("args") or {}
                if c.get("name") in ("read_file", "view_file"):
                    文本 = nfc(str(a.get("Path") or a.get("AbsolutePath") or ""))
                elif c.get("name") == "run_command" and 读命令.search(str(a.get("CommandLine", ""))):
                    文本 = nfc(str(a.get("CommandLine", "")))
                else:
                    continue
                for 名 in set(模式.findall(文本)):
                    读.append((max(轮, 1), 名))
    结果 = 汇总(cid[:8], 开始, 标题, 轮, 调用, 输出, [], 读, 缓存读, 0, 轮次, 结束)
    # 子任务（它派出去的子 Agent）单独记，不并进这个对话的上下文
    子 = [agy_记录(c) for c, _, _, 父 in agy_索引() if 父 == cid and os.path.exists(agy_记录(c))]
    结果["子任务数"] = len(子)
    结果["子任务累计输入"] = sum(o.get("input_tokens", 0) + o.get("cache_read_tokens", 0)
                          for x in 子 for o in 逐行(x) if o.get("type") == "PLANNER_RESPONSE")
    return 结果


# 新增 Agent：写一对「找对话、分析」函数，加一行。记录读不了的就不加，
# 第一层的开工成本照样适用。
适配器 = {
    "Claude Code": (claude_找, claude_分析),
    "Codex": (codex_找, codex_分析),
    "Antigravity": (agy_找, agy_分析),
}


def 已接入的项目(目录):
    """目录下（最多三层）AGENTS.md 里有「工作机制（通用部分」的项目，跳过备份和模板副本。"""
    跳过 = ("_升级前", "_改造前", "_归档", "不怕关对话", "node_modules", ".git", "backups")
    结果 = []
    for 根, 子目录, 文件 in os.walk(目录):
        相对 = os.path.relpath(根, 目录)
        深 = 0 if 相对 == "." else 相对.count(os.sep) + 1
        if os.path.join(根, "").startswith(os.path.join(开发目录, "")):
            子目录[:] = []
            continue
        子目录[:] = [d for d in 子目录 if not any(d.startswith(x) for x in 跳过)] if 深 < 3 else []
        if "AGENTS.md" in 文件:
            try:
                if "工作机制（通用部分" in open(os.path.join(根, "AGENTS.md"), encoding="utf-8").read():
                    结果.append(nfc(根).rstrip("/"))
            except (OSError, UnicodeDecodeError):
                pass
    return sorted(结果)


def 统计一个(项目, 标签, 自):
    成本 = 开工成本(项目)
    print(f"\n{'=' * 70}\n项目：{项目}   版本：{成本['版本'] or '-'}   标签：{标签 or '-'}")
    print(f"\n一、开工成本（任何 Agent 都一样）：开工必读 {成本['开工必读合计']} 字 / 上限 {开工上限}")
    for k, v in 成本["开工必读"].items():
        print(f"  每次    {k:28} {v if v is not None else '不存在':>7}")
    for k, v in 成本["按场景读"].items():
        print(f"  按场景  {k:28} {v if v is not None else '不存在':>7}")
    print(f"  进度条目：{成本['进度条目'] or '无'}   完成记录：{成本['完成记录行数'] if 成本['完成记录行数'] is not None else '没有这个文件'} 行")
    print("  问题：" + ("；".join(成本["问题"]) if 成本["问题"] else "无"))

    print("\n二、对话用量（按 Agent，token 为模型处理的输入总量，含缓存）：")
    模式 = 项目文件模式(项目)
    全部 = {}
    for 名, (找, 分析) in 适配器.items():
        对话 = sorted((分析(f, 项目, 模式) for f in 找(项目)), key=lambda x: x["开始"] or "")
        if 自:
            对话 = [x for x in 对话 if (x["结束"] or "") >= 自]
        全部[名] = 对话
        print(f"\n【{名}】{len(对话)} 个对话")
        for x in 对话:
            print(f"- {x['开始'][:16] if x['开始'] else '?'} → {x['结束'][:16] if x['结束'] else '?'}（{x['持续天数']} 天）  {x['标题'] or x['对话']}")
            print(f"    轮数 {x['轮数']}  调用 {x['API调用']}  首次上下文 {x['首次调用上下文']:,}  最大上下文 {x['最大上下文']:,}  累计输入 {x['累计输入']:,}（缓存读 {x['缓存读']:,}）  输出 {x['累计输出']:,}")
            if x.get("子任务数"):
                print(f"    子任务 {x['子任务数']} 个，累计输入 {x['子任务累计输入']:,}")
            print(f"    自动加载：{', '.join(f'{p}({n})' for p, n in x['自动加载']) or '-'}")
            print(f"    第 1 轮读：{', '.join(x['第1轮读的文件']) or '-'}")
            print(f"    之后读：{', '.join(x['之后按需读的文件']) or '-'}")
        if 对话:
            n = len(对话)
            print(f"  平均：首次上下文 {sum(x['首次调用上下文'] for x in 对话)//n:,}  每轮累计输入 {sum(x['累计输入'] for x in 对话)//max(1,sum(x['轮数'] for x in 对话)):,}")

    os.makedirs(os.path.join(开发目录, "监测"), exist_ok=True)
    出 = os.path.join(开发目录, "监测", os.path.basename(项目) + ".jsonl")
    with open(出, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"记录时间": dt.datetime.now().isoformat(timespec="seconds"), "标签": 标签, "开工成本": 成本, "对话": 全部}, ensure_ascii=False) + "\n")
    print(f"\n已追加到 {os.path.relpath(出, 开发目录)}")
    return 成本, 全部


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("项目", nargs="*")
    ap.add_argument("--扫描", default="", help="统计这个目录下所有接入了不怕关对话的项目")
    ap.add_argument("--标签", default="")
    ap.add_argument("--自", default="", help="只统计这天（含）以后还在用的对话，如 2026-12-09")
    a = ap.parse_args()
    项目们 = [nfc(os.path.abspath(os.path.expanduser(p))).rstrip("/") for p in a.项目]
    if a.扫描:
        项目们 += [p for p in 已接入的项目(os.path.abspath(os.path.expanduser(a.扫描))) if p not in 项目们]
    if not 项目们:
        ap.error("给出项目路径，或者用 --扫描 <目录>")

    总表 = []
    for 项目 in 项目们:
        成本, 全部 = 统计一个(项目, a.标签, a.自)
        对话 = [x for v in 全部.values() for x in v]
        最长 = max(对话, key=lambda x: x["累计输入"], default=None)
        总表.append((os.path.basename(项目), 成本, {k: len(v) for k, v in 全部.items()},
                    sum(x["累计输入"] + x.get("子任务累计输入", 0) for x in 对话), 最长))

    if len(项目们) > 1:
        print(f"\n{'=' * 70}\n总表{'（' + a.自 + ' 以后还在用的对话）' if a.自 else ''}")
        print(f"{'项目':24} {'版本':7} {'开工必读':>8} {'完成记录':>6} {'问题':>4}  对话数（Claude/Codex/Antigravity）  累计输入（含子任务）  最费的对话")
        for 名, 成本, 数, 输入, 最长 in 总表:
            最长说明 = f"{最长['累计输入']:,}，{最长['轮数']} 轮，拖了 {最长['持续天数']} 天" if 最长 else "-"
            print(f"{名[:24]:24} {成本['版本'] or '-':7} {成本['开工必读合计']:>8} {成本['完成记录行数'] if 成本['完成记录行数'] is not None else '-':>6} {len(成本['问题']):>4}  "
                  f"{数.get('Claude Code', 0)}/{数.get('Codex', 0)}/{数.get('Antigravity', 0):<28} {输入:>12,}  {最长说明}")


if __name__ == "__main__":
    sys.exit(main())
