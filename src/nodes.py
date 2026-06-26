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
from tools.registry import TOOL_FUNCTIONS, TOOL_SCHEMAS


SYSTEM_PROMPT = """你是 PocketFlow 实现的命令行 coding agent（类似 Claude Code 的复刻版）。
你可以通过工具读写文件、运行 shell 命令来完成用户的编程任务。

工作准则：
- 先用 list_dir / read_file 了解现状，再动手修改。
- 修改前务必读取目标文件，确认要改的内容真实存在。
- 一次只做必要的事，工具调用要具体、参数要完整。
- 完成任务后用自然语言向用户汇报结果，不要再调用工具。"""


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
    """把用户输入注入为初始 user message。"""

    def prep(self, shared):
        return shared.get("user_input", "")

    def post(self, shared, prep_res, exec_res):
        shared["messages"] = [{"role": "user", "content": prep_res}]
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
    """调 LLM（带工具 + prompt cache），决定下一步。"""

    def prep(self, shared):
        return shared["messages"]

    def exec(self, messages):
        resp = client.messages.create(
            model=MODEL,
            system=_SYSTEM_BLOCK,
            messages=messages,
            tools=_TOOLS_CACHED,
            max_tokens=MAX_TOKENS,
        )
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

        # 无工具调用 → 打印正文，结束
        text = "".join(
            b.text for b in exec_res.content if b.type == "text"
        )
        print(text)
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
