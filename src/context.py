"""上下文管理：token 估算 + 自动压缩。

策略：
- messages[0] 是初始用户任务，永远保留。
- 其余消息按「轮」分组：一轮 = 一条 assistant 消息（可能含 tool_use）+ 紧跟的
  user tool_result 消息。整轮作为一个不可分割单元，避免切断 tool_use/tool_result 配对
  导致 API 报错。
- 当估算 token 超过阈值时：保留最近 N 轮原样，把更早的若干轮摘要成一条 user 消息，
  并与初始任务合并成首条 user 消息（保持 user/assistant 交替合法）。

token 估算用启发式（字符数 / 3.5），足以做阈值决策；不依赖外部 tokenizer。
"""
import json
import os

from llm import MAX_TOKENS, MODEL, client

# 上下文预算与触发阈值（PFCC_CONTEXT_BUDGET / PFCC_KEEP_RECENT 可覆盖，用于测试）
CONTEXT_BUDGET = int(os.getenv("PFCC_CONTEXT_BUDGET", "100000"))
COMPACT_THRESHOLD = 0.8           # 达到预算的 80% 触发压缩
KEEP_RECENT_ROUNDS = int(os.getenv("PFCC_KEEP_RECENT", "4"))  # 压缩时保留最近几轮


def _msg_text(msg) -> str:
    """把一条消息的内容拍平成字符串，用于 token 估算与摘要。"""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(block.get("text", ""))
        elif btype == "thinking":
            parts.append(block.get("thinking", ""))
        elif btype == "tool_use":
            parts.append(f"[tool_use {block.get('name')}] " + json.dumps(block.get("input", {}), ensure_ascii=False))
        elif btype == "tool_result":
            c = block.get("content")
            parts.append(c if isinstance(c, str) else json.dumps(c, ensure_ascii=False))
    return "\n".join(parts)


def _is_tool_result(msg) -> bool:
    content = msg.get("content")
    if isinstance(content, list) and content:
        return any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        )
    return False


def estimate_tokens(messages) -> int:
    """启发式估算 messages 的 token 数（字符数 / 3.5，含工具 schema 的大致开销）。"""
    chars = sum(len(_msg_text(m)) for m in messages)
    return int(chars / 3.5) + 500  # +500 兜底 system/tools 开销


def group_rounds(messages):
    """把 messages[1:] 按 (assistant + 可选 tool_result) 分轮。"""
    rounds = []
    i = 1
    n = len(messages)
    while i < n:
        round_msgs = [messages[i]]
        i += 1
        if i < n and messages[i]["role"] == "user" and _is_tool_result(messages[i]):
            round_msgs.append(messages[i])
            i += 1
        rounds.append(round_msgs)
    return rounds


def _summarize(rounds) -> str:
    """把若干轮对话摘要成一段文本。"""
    transcript = []
    for r in rounds:
        for m in r:
            role = m["role"]
            transcript.append(f"[{role}] {_msg_text(m)[:1500]}")
    blob = "\n\n".join(transcript)

    resp = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        system=(
            "你在为一个 coding agent 做会话压缩。把下面这段历史对话压成一份精炼摘要，"
            "保留：已完成的操作与结果、关键决策、未解决的待办、重要的文件路径与代码片段。"
            "用要点形式，不要寒暄。"
        ),
        messages=[{"role": "user", "content": blob}],
    )
    text = "".join(b.text for b in resp.content if b.type == "text")
    return text.strip() or "(摘要为空)"


def compact_if_needed(messages):
    """超阈值则压缩，返回 (new_messages, compacted_bool, info)。"""
    est = estimate_tokens(messages)
    if est < CONTEXT_BUDGET * COMPACT_THRESHOLD:
        return messages, False, f"tokens≈{est} 未达阈值，无需压缩"

    rounds = group_rounds(messages)
    # 至少要压缩掉 2 轮才有意义，且保留最近 KEEP_RECENT_ROUNDS 轮
    if len(rounds) <= KEEP_RECENT_ROUNDS + 1:
        return messages, False, f"tokens≈{est} 但轮次不足({len(rounds)})，暂不压缩"

    to_summarize = rounds[: len(rounds) - KEEP_RECENT_ROUNDS]
    keep = rounds[len(rounds) - KEEP_RECENT_ROUNDS :]

    summary = _summarize(to_summarize)

    initial = messages[0]
    merged_user = {
        "role": "user",
        "content": (
            f"{_msg_text(initial)}\n\n"
            f"---\n[之前的对话已被压缩为以下摘要]\n{summary}"
        ),
    }
    new_messages = [merged_user]
    for r in keep:
        new_messages.extend(r)

    new_est = estimate_tokens(new_messages)
    return (
        new_messages,
        True,
        f"tokens≈{est}→{new_est}，压缩 {len(to_summarize)} 轮，保留 {len(keep)} 轮",
    )
