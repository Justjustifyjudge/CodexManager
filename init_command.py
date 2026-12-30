#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v11 · /init 项目基线初始化（读本地文件 → 建初始方向树 + facts）。

不变量：
  - 全程只用白名单只读工具读取 project_roots 内的文件与 git 历史，全量审计、脱敏、限幅
  - 只建立基线事实与初始节点（pending_human_review），不擅自开互斥方向枝、不切换 current_node
  - 不写 DS1214 上下文、不派发 Codex、不触碰其他进程；幂等，已有不可变快照绝不原地改写
"""
import json
import re
from pathlib import Path

from action_trace import ActionTrace
from context_manager import SYSTEM_PROMPT
from i18n import lang_of, t as tr
from store import clip, now_iso

PRIORITY_DOCS = ["AGENTS.md", "MEMORY.md", "PROJECT_SUMMARY.md", "README.md"]
MAX_MATERIAL_CHARS = 12000
MAX_INIT_NODES = 4
MAX_FACTS = 16

INIT_PROMPT = """当前时间：{now}
当前项目：{project}
关键节点判定标准：{criteria}

以上是 Manager 通过只读工具从本地项目读取的真实材料（文档 + git 历史）。
请基于这些材料输出项目基线初始化方案。输出必须是一个完整 JSON 对象，以 {{ 开头、以 }} 结尾，不要 Markdown 代码块、不要任何前后解释：
{{"summary":"中文基线摘要，1-2 句","facts":["可核查事实并注明来源，最多 10 条，每条≤120字"],"initial_nodes":[{{"key_node_reason":"关键节点理由≤80字","direction_statement":"方向陈述≤100字"}}],"pending_direction_questions":["待确认方向问题，最多 2 条"]}}

硬性约束：
- 只写材料中确实存在的事实与已发生的阶段，禁止编造指标、结论或路径。
- initial_nodes 只允许已发生的基线阶段节点，最多 {max_nodes} 个；禁止互斥方向分支或切换当前节点。
- 保持 JSON 简短完整，确保一次输出完毕；材料不足则返回 initial_nodes 空数组。
- 请用 {language} 输出 summary、key_node_reason、direction_statement 与 pending_direction_questions。"""


def _tool(k, trace, turn_id, seq, name, args, label=None):
    out = k.tools.call(name, **args)
    trace.add(turn_id, seq, "tool", label or ("读取 " + name), tool=name, args=args,
              result=clip(json.dumps(out, ensure_ascii=False, default=str), 700),
              ok=bool(out.get("ok")))
    return out


def _extract_json(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S)
    if fenced:
        s = fenced.group(1).strip()
    for candidate in (s, s[s.find("{"):s.rfind("}") + 1] if "{" in s else s):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and ("facts" in obj or "initial_nodes" in obj):
                return obj
        except Exception:
            pass
    # 截断恢复：补全末尾缺失的 } ] 引号
    a = s.find("{")
    if a >= 0:
        frag = s[a:]
        for suffix in ("}", "]}", '"}]}', '"]}'):
            try:
                obj = json.loads(frag + suffix)
                if isinstance(obj, dict) and ("facts" in obj or "initial_nodes" in obj):
                    return obj
            except Exception:
                continue
    return None


def _slug(text, fallback):
    s = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")
    return (s[:24] or fallback)


def _repo_root(k):
    return (k.cfg.get("direction_tree", {}) or {}).get("repo_root") or (
        str(k.tools.roots[0]) if getattr(k.tools, "roots", None) else ".")


def _discover_docs(k, trace, turn_id, seq, repo_root):
    """通过只读 list_dir 发现项目内初始化文档，不递归扫大目录。"""
    docs = []
    root = _tool(k, trace, turn_id, seq, "list_dir", {"path": repo_root}, "盘点项目根目录")
    names = [str(it.get("name") or "") for it in (root.get("items") or [])
             if it.get("type") == "file" and not str(it.get("name") or "").endswith(" [DENY]")]
    for p in PRIORITY_DOCS:
        if p in names:
            docs.append(p)
    status = sorted([n for n in names if n.startswith("STATUS_SUMMARY_") and n.endswith(".md")], reverse=True)[:1]
    docs.extend(status)
    for n in names:
        if n.startswith("MLLM_Visual_Token_Efficiency_Research_Report") and n.endswith(".md"):
            docs.append(n)
            break
    if "new_topic_selection_analysis.md" in names:
        docs.append("new_topic_selection_analysis.md")
    paper_dir = str(Path(repo_root) / "paper")
    paper = _tool(k, trace, turn_id, seq, "list_dir", {"path": paper_dir}, "盘点 paper 目录")
    pnames = [str(it.get("name") or "") for it in (paper.get("items") or [])
              if str(it.get("name") or "").endswith(".md") and not str(it.get("name") or "").endswith(" [DENY]")]
    docs.extend([str(Path(repo_root) / "paper" / n) for n in sorted(pnames)[:2]])
    return [str(Path(repo_root) / d) for d in list(dict.fromkeys(docs))[:8]]


def run_init(k, rec, force=False):
    seq = int(rec["seq"])
    lang = lang_of(rec.get("lang"))
    tid = str(rec.get("turn_id") or ("t_" + now_iso().replace(":", "").replace("+", "_") + "_" + str(seq)))
    project = k.project
    trace = ActionTrace(k.store)
    trace.add(tid, seq, "init_start", "开始 /init：通过只读工具盘点本地项目文件与 git 历史",
              detail={"force": bool(force)})

    cp = k.ctx.load_checkpoint()
    if cp.get("init_baseline") and not force:
        ts = k.tree.get_tree_state(project)
        msg = tr(lang, "init_idempotent", ts=str(cp["init_baseline"].get("ts")),
                 nodes=str(ts["key_node_count"]), facts=str(len(cp.get("facts") or [])),
                 cur=str(ts["current_node"]))
        trace.add(tid, seq, "init_idempotent", "已有初始化基线，跳过重复建树")
        k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": tid},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=tid, backfilled=False)
        return {"ok": True, "text": msg, "turn_id": tid, "already_replied": True}

    repo_root = _repo_root(k)
    docs = _discover_docs(k, trace, tid, seq, repo_root)
    materials = []
    used = 0
    loaded = []
    for rel in docs:
        out = _tool(k, trace, tid, seq, "read_file", {"path": rel, "max_chars": 2200}, "读取 " + rel)
        if not out.get("ok"):
            continue
        content = str(out.get("content") or "")
        block = "【文件】" + Path(rel).name + "\n" + clip(content, 2200)
        if used + len(block) > MAX_MATERIAL_CHARS and materials:
            break
        materials.append(block)
        try:
            short = str(Path(rel).relative_to(Path(repo_root)))
        except Exception:
            short = Path(rel).name
        loaded.append(short)
        used += len(block)
    git_log = _tool(k, trace, tid, seq, "get_git_log", {"max_count": 12}, "读取 git 历史")
    git_status = _tool(k, trace, tid, seq, "get_git_status", {}, "读取 git 状态")
    materials.append("【git log】\n" + clip(str(git_log.get("log") or ""), 1500))
    materials.append("【git status】\n" + clip(str(git_status.get("status") or ""), 600))
    trace.add(tid, seq, "init_scan", "只读盘点完成：" + str(len(loaded)) + " 份文档 + git 历史",
              result={"files": loaded, "material_chars": used})

    criteria = (k.cfg.get("direction_tree", {}) or {}).get("key_node_criteria") or []
    prompt = INIT_PROMPT.format(now=now_iso(), project=project,
                                criteria="、".join(str(c) for c in criteria),
                                max_nodes=MAX_INIT_NODES,
                                language=tr(lang, "llm_language"))
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "【/init 本地盘点材料】\n" + "\n".join(materials) + "\n\n" + prompt}]
    plan = None
    raw = ""
    last_err = ""
    for attempt in range(1, 3):
        try:
            raw = k.call_ds1214(messages)
            plan = _extract_json(raw)
            if plan:
                break
            last_err = "DS1214 未返回合法 JSON 初始化方案（len=" + str(len(raw)) + "）"
        except Exception as e:
            last_err = str(e)
        if attempt == 1:
            trace.add(tid, seq, "init_retry", "DS1214 方案解析失败，重试一次：" + clip(last_err, 180), ok=False)
    if not plan:
        k.store.atomic_write(k.store.path("init_last_raw.txt"), clip(raw, 6000))
        k.store.audit("init_ds1214_error", seq=seq, turn_id=tid, error=clip(last_err, 500),
                      raw_len=len(raw), raw_head=clip(raw, 300), ds_context_written=False)
        msg = tr(lang, "init_error", files=len(loaded), names="、".join(loaded),
                 error=clip(last_err, 200))
        trace.add(tid, seq, "init_error", msg, ok=False)
        k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": tid},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=tid, backfilled=False)
        return {"ok": False, "text": msg, "turn_id": tid, "already_replied": True}

    summary = clip(str(plan.get("summary") or ""), 1200)
    facts = [clip(str(x), 400) for x in (plan.get("facts") or []) if str(x or "").strip()][:MAX_FACTS]
    proposals = (plan.get("initial_nodes") or [])[:MAX_INIT_NODES]
    questions = [clip(str(x), 300) for x in (plan.get("pending_direction_questions") or []) if str(x or "").strip()][:3]
    trace.add(tid, seq, "init_plan", "DS1214 基线方案：" + str(len(facts)) + " 条事实 / " +
              str(len(proposals)) + " 个初始节点",
              result={"summary": summary, "facts_count": len(facts), "nodes": len(proposals),
                      "questions": questions})

    # 写 checkpoint facts（去重追加，不覆盖既有事实与方向指令）
    existing_facts = list(cp.get("facts") or [])
    added_facts = [f for f in facts if f not in existing_facts]
    cp["facts"] = (existing_facts + added_facts)[-60:]
    cp["init_baseline"] = {
        "ts": now_iso(), "turn_id": tid, "files": loaded,
        "fact_count": len(added_facts), "node_ids": [],
    }

    # 在方向树下追加初始基线节点（不可变快照 + pending 人确认；不切 current_node、不开枝）
    tree_obj = k.tree.load()
    p = k.tree.project(project)
    existing_ids = list(p.get("nodes") or [])
    existing_snaps = {}
    for nid in existing_ids:
        s = k.tree.load_snapshot(project, nid)
        if s:
            existing_snaps[nid] = (str(s.get("key_node_reason") or ""), str(s.get("direction_statement") or ""))
    added_nodes = []
    for idx, prop in enumerate(proposals, 1):
        if not isinstance(prop, dict):
            continue
        reason = clip(str(prop.get("key_node_reason") or ""), 300)
        statement = clip(str(prop.get("direction_statement") or ""), 300)
        if not reason or not statement:
            continue
        if any(r == reason and st == statement for r, st in existing_snaps.values()):
            continue
        # 按已发生阶段顺序串成父子链，而非全部平级挂在 root
        parent = added_nodes[-1]["node_id"] if added_nodes else (existing_ids[-1] if existing_ids else p["root_node"])
        nid = "n_%03d_%s" % (len(existing_ids) + len(added_nodes), _slug(statement, "init"))
        while nid in existing_ids or nid in [a["node_id"] for a in added_nodes]:
            nid += "x"
        snap, status = k.tree.freeze_snapshot(
            project, nid, parent_node_id=parent,
            key_node_reason=reason, direction_statement=statement,
            decision_owner="manager_init", human_review_state="pending",
        )
        added_nodes.append({"node_id": nid, "parent_node_id": parent,
                            "reason": reason, "statement": statement, "snapshot": status})
    if added_nodes:
        tree_obj = k.tree.load()
        p = tree_obj["projects"].get(project) or k.tree.project(project)
        if project not in tree_obj["projects"]:
            tree_obj["projects"][project] = p
        p.setdefault("parent_map", {})
        p.setdefault("node_turns", {})
        for a in added_nodes:
            if a["node_id"] not in p["nodes"]:
                p["nodes"].append(a["node_id"])
            p["parent_map"][a["node_id"]] = a["parent_node_id"]
            p["node_turns"][a["node_id"]] = tid
        p["key_node_count"] = max(0, len(p["nodes"]) - 1)
        k.tree.save(tree_obj)
        k.tree.align_current_node(project, added_nodes[-1]["node_id"], reason="/init 对齐最新已发生基线节点")
    cp["init_baseline"]["node_ids"] = [a["node_id"] for a in added_nodes]
    k.ctx.save_checkpoint(cp)
    k.progress.derive_dashboard(k.state())
    k.store.audit("init_baseline", seq=seq, turn_id=tid, ds_context_written=False,
                  files=loaded, facts=len(added_facts),
                  nodes=cp["init_baseline"]["node_ids"], force=bool(force))
    trace.add(tid, seq, "init_commit", "基线已写入：" + str(len(added_facts)) + " 条事实 / " +
              str(len(added_nodes)) + " 个初始节点（待确认，未开枝、未写 DS 上下文）",
              result={"facts": len(added_facts), "nodes": cp["init_baseline"]["node_ids"]})

    cur_node = added_nodes[-1]["node_id"] if added_nodes else p["current_node"]
    rollback = added_nodes[-1]["parent_node_id"] if added_nodes else (p.get("rollback_point") or p["root_node"])
    sep = "；" if lang == "zh" else "; "
    lines = [tr(lang, "init_done", files=len(loaded), facts=len(added_facts),
                nodes=len(added_nodes), cur=cur_node, rollback=rollback)]
    if summary:
        lines.append(tr(lang, "init_summary", summary=summary))
    if added_nodes:
        lines.append(tr(lang, "init_nodes", nodes=sep.join(
            a["node_id"] + " (" + a["reason"][:60] + ")" if lang == "en"
            else a["node_id"] + "（" + a["reason"][:60] + "）" for a in added_nodes)))
    if questions:
        lines.append(tr(lang, "init_questions", questions=sep.join(questions)))
    if not added_nodes:
        lines.append(tr(lang, "init_no_nodes"))
    msg = "\n".join(lines)
    k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": tid,
                                                     "init_baseline": cp["init_baseline"]},
                   origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                   turn_id=tid, backfilled=False)
    return {"ok": True, "text": msg, "turn_id": tid, "already_replied": True,
            "facts": len(added_facts), "nodes": cp["init_baseline"]["node_ids"]}
