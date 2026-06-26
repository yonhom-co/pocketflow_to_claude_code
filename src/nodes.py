"""Agent 主循环的节点实现。

图结构：
    Prepare ─▶ ContextManager ─▶ Decide ─▶ Dispatcher ─▶ <ToolNode> ─┐
                   ▲                  ▲                  │           │
                   │                  │     (还有待执行工具) ─▶ Dispatcher
                   └── (工具执行完) ───┘                              │
                                                                       │
    ToolNode/TodoNode 执行完 → ContextManager（检查是否需压缩）→ Decide
    Decide 在 stop_reason != tool_use 时返回 "done" 结束。

shared 状态：
    messages          : list[dict]   完整会话（Anthropic messages 格式）
    pending_tools     : list[dict]   本轮 Decide 产出的、尚未执行的 tool_use 块
    current_tool      : dict         Dispatcher 弹出、正在交给 ToolNode 执行的块
    tool_results      : list[dict]   本轮累积的 tool_result 块，结束后作为一条 user 消息回填
"""
import copy

from pocketflow import Node

from context import compact_if_needed, estimate_tokens
from llm import MAX_TOKENS, MODEL, client
import permissions
from prompt import SYSTEM_PROMPT
from tools.registry import TOOL_FUNCTIONS, TOOL_SCHEMAS


def _blocks_to_dicts(blocks):
    """把 SDK 返回的 content block 对象转成可塞回 messages 的 dict。"""
    return [b.model_dump(exclude_none=True) for b in blocks]


# system 与 tools 打上 cache_control，命中 5 分钟 prompt cache，降本提速。
# Ark 端点实测接受 cache_control（首调 cache_read=0 属正常）。
_SYSTEM_BLOCK = [
    {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
]
_TOOLS_CACHED = copy.deepcopy(TOOL_SCHEMAS)
if _TOOLS_CACHED:
    _TOOLS_CACHED[-1]["cache_control"] = {"type": "ephemeral"}


class Prepare(Node):
    """把用户输入追加为一条 user message。

    多轮 REPL 下 messages 已存在，则追加（保留历史）；首次则初始化。
    """

    def prep(self, shared):
        return shared.get("user_input", "")

    def post(self, shared, prep_res, exec_res):
        shared.setdefault("messages", []).append(
            {"role": "user", "content": prep_res}
        )
        return "context"


class ContextManager(Node):
    """在每次 Decide 前检查 token 预算，超阈值则压缩历史。

    压缩以「轮」为单位，保证 tool_use/tool_result 配对不被切断。
    """

    def prep(self, shared):
        return shared["messages"]

    def post(self, shared, prep_res, exec_res):
        new_messages, compacted, info = compact_if_needed(shared["messages"])
        if compacted:
            print(f"[Context] {info}")
            shared["messages"] = new_messages
        return "decide"


class End(Node):
    """终端节点：无后继，避免 Decide 返回 done 时触发 Flow ends 警告。"""
    pass


class DecideAction(Node):
    """调 LLM（流式 + 工具 + prompt cache），决定下一步。

    流式：逐 token 打印 text（打字效果），tool_use 的 input 增量累积但不打印。
    中断：若 shared["interrupt"] 被置位（Ctrl+C），在请求前注入一条「用户打断了你」
    的 user 消息并清除标志，让模型基于已有上下文优雅收尾。
    """

    def prep(self, shared):
        return shared

    def exec(self, shared):
        messages = shared["messages"]

        # 中断处理：注入打断提示，让模型收尾而非继续工具循环
        if shared.get("interrupt"):
            shared["interrupt"] = False
            messages.append({
                "role": "user",
                "content": "[用户打断了你] 请停止调用工具，基于已完成的进度，向用户简述当前状态与未完成事项。",
            })

        quiet = shared.get("quiet", False)  # 子 agent 静默，避免并行时输出混乱

        # 流式收集：text 边收边打印，tool_use 只累积
        text_parts = []
        with client.messages.stream(
            model=MODEL,
            system=_SYSTEM_BLOCK,
            messages=messages,
            tools=_TOOLS_CACHED,
            max_tokens=MAX_TOKENS,
        ) as stream:
            for ev in stream:
                if ev.type == "content_block_delta":
                    d = ev.delta
                    if d.type == "text_delta":
                        if not quiet:
                            print(d.text, end="", flush=True)
                        text_parts.append(d.text)
            resp = stream.get_final_message()

        # 文本若有输出则补一个换行
        if text_parts and not quiet:
            print()
        return resp

    def post(self, shared, prep_res, exec_res):
        # 1. 把 assistant 回复原样追加（保留 thinking / text / tool_use 块）
        shared["messages"].append({
            "role": "assistant",
            "content": _blocks_to_dicts(exec_res.content),
        })

        if exec_res.stop_reason == "tool_use":
            # 收集本轮所有 tool_use 块，交给 Dispatcher 逐个执行
            shared["pending_tools"] = [
                b.model_dump() for b in exec_res.content if b.type == "tool_use"
            ]
            shared["tool_results"] = []
            return "tool"

        # 无工具调用 → 文本已在 exec 流式打印过，保存答案并结束
        text = "".join(b.text for b in exec_res.content if b.type == "text")
        shared["answer"] = text
        return "done"


class ToolDispatcher(Node):
    """从 pending_tools 弹出一个，按其 name 路由到对应 ToolNode。"""

    def post(self, shared, prep_res, exec_res):
        shared["current_tool"] = shared["pending_tools"].pop(0)
        return shared["current_tool"]["name"]


class ToolNode(Node):
    """执行 shared["current_tool"]，把结果累积进 tool_results。

    每个子类通过 tool_name 指定要执行的工具；基类完成通用流程。
    """

    tool_name: str = ""

    def prep(self, shared):
        return shared["current_tool"]

    def exec(self, tool):
        # 权限门禁：副作用工具先过 permissions.decide，拒绝则不执行，错误回喂 LLM
        allowed, reason = permissions.decide(self.tool_name, tool.get("input", {}))
        if not allowed:
            return {"ok": False, "content": f"[权限拒绝] {reason}（工具 {self.tool_name} 未执行）"}
        fn = TOOL_FUNCTIONS[self.tool_name]
        try:
            return {"ok": True, "content": fn(tool["input"])}
        except Exception as e:  # 工具失败不中断循环，把错误回喂给 LLM 让它自行修正
            return {"ok": False, "content": f"{type(e).__name__}: {e}"}

    def post(self, shared, prep_res, exec_res):
        tool = shared["current_tool"]
        shared["tool_results"].append({
            "type": "tool_result",
            "tool_use_id": tool["id"],
            "content": exec_res["content"],
            "is_error": not exec_res["ok"],
        })
        # 还有待执行工具 → 回 Dispatcher；否则把所有 tool_result 作为一条 user 消息回填，
        # 经 ContextManager 检查压缩后回 Decide
        if shared["pending_tools"]:
            return "dispatch"
        shared["messages"].append({
            "role": "user",
            "content": shared["tool_results"],
        })
        shared["current_tool"] = None
        shared["tool_results"] = []
        return "context"


# 动态生成每个工具对应的 ToolNode 子类实例
def make_tool_node(name):
    return type(f"{name.title().replace('_','')}Node", (ToolNode,), {"tool_name": name})()


class TodoNode(Node):
    """todo_write：把任务清单写入 shared，不入文件系统。

    与 ToolNode 流程一致（执行→累积 tool_result→回边），只是执行体不同。
    覆盖式更新：传入的 todos 整体替换 shared["todos"]。
    """

    def prep(self, shared):
        return shared["current_tool"]

    def exec(self, tool):
        todos = tool.get("input", {}).get("todos", [])
        return todos

    def post(self, shared, prep_res, exec_res):
        shared["todos"] = exec_res
        # 打印当前清单，便于观察
        print("\n[Todo]")
        for t in exec_res:
            mark = {"pending": " ", "in_progress": ">", "completed": "x"}.get(t.get("status"), " ")
            print(f"  [{mark}] {t.get('subject','')}")
        print()
        shared["tool_results"].append({
            "type": "tool_result",
            "tool_use_id": shared["current_tool"]["id"],
            "content": f"已更新 {len(exec_res)} 项任务清单",
        })
        if shared["pending_tools"]:
            return "dispatch"
        shared["messages"].append({"role": "user", "content": shared["tool_results"]})
        shared["current_tool"] = None
        shared["tool_results"] = []
        return "context"


class SubAgentNode(Node):
    """spawn_agent：嵌套跑子 AgentFlow 处理独立子任务，结果回填主循环。

    输入：
      - prompt (str)        单任务：跑一个子 agent，返回其最终答案。
      - tasks (list[str])   多任务：线程池并行跑多个子 agent，返回各答案。

    子 agent 有独立 shared（自己的 messages），继承主 agent 的 cwd 与工具集，
    但 quiet=True（不流式打印，避免并行输出混乱），不继承主 agent 的会话历史。
    子 agent 自己的工具调用、上下文压缩、权限都独立生效。
    """

    def prep(self, shared):
        return shared["current_tool"]

    def exec(self, tool):
        from flow import build_subagent_flow  # 惰性导入，避免循环依赖

        inp = tool.get("input", {})
        tasks = inp.get("tasks")
        if tasks:
            return self._run_parallel(tasks, build_subagent_flow)
        prompt = inp.get("prompt", "")
        if not prompt:
            return {"ok": False, "content": "spawn_agent 需要 prompt 或 tasks 参数"}
        return self._run_one(prompt, build_subagent_flow)

    def _run_one(self, prompt, build_flow_fn):
        """跑单个子 agent，返回 {ok, content}。"""
        try:
            flow = build_flow_fn()
            shared = {"user_input": prompt, "quiet": True}
            flow.run(shared)
            answer = shared.get("answer", "(子 agent 未给出最终答案)")
            return {"ok": True, "content": answer}
        except Exception as e:
            return {"ok": False, "content": f"子 agent 失败: {type(e).__name__}: {e}"}

    def _run_parallel(self, tasks, build_flow_fn):
        """线程池并行跑多个子 agent。"""
        from concurrent.futures import ThreadPoolExecutor

        results = [None] * len(tasks)

        def run_idx(i, prompt):
            return i, self._run_one(prompt, build_flow_fn)

        max_workers = min(len(tasks), 4)  # 限制并发，避免限流
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(run_idx, i, p) for i, p in enumerate(tasks)]
            for f in futures:
                i, res = f.result()
                results[i] = res

        # 汇总各子任务结果
        lines = []
        for i, r in enumerate(results):
            status = "✓" if r["ok"] else "✗"
            lines.append(f"### 子任务 {i+1} {status}\n{r['content']}")
        return {"ok": True, "content": "\n\n".join(lines)}

    def post(self, shared, prep_res, exec_res):
        shared["tool_results"].append({
            "type": "tool_result",
            "tool_use_id": shared["current_tool"]["id"],
            "content": exec_res["content"],
            "is_error": not exec_res["ok"],
        })
        if shared["pending_tools"]:
            return "dispatch"
        shared["messages"].append({"role": "user", "content": shared["tool_results"]})
        shared["current_tool"] = None
        shared["tool_results"] = []
        return "context"
