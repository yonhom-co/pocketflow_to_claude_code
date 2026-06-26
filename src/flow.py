"""Flow 构建。从 main.py 抽出，供 SubAgentNode 复用，避免循环依赖。

build_flow() 构建主 AgentFlow；build_subagent_flow() 构建子 agent 流程
（结构相同，但子 agent 的 DecideAction 关闭流式打印，避免多线程输出混乱）。
"""
from pocketflow import Flow

from nodes import (
    ContextManager,
    DecideAction,
    End,
    Prepare,
    SubAgentNode,
    TodoNode,
    ToolDispatcher,
    make_tool_node,
)
from tools.registry import TOOL_FUNCTIONS


# 工具名 → 节点构造方式。
# todo_write / spawn_agent 写 shared 或嵌套流程，用专门节点；其余走通用 ToolNode。
SPECIAL_NODES = {"todo_write": TodoNode, "spawn_agent": SubAgentNode}


def _wire(prepare, ctx, decide, dispatcher, end):
    """共用连边逻辑。"""
    prepare - "context" >> ctx
    ctx - "decide" >> decide
    decide - "tool" >> dispatcher
    decide - "done" >> end

    all_tools = list(TOOL_FUNCTIONS) + [n for n in SPECIAL_NODES if n not in TOOL_FUNCTIONS]
    for name in all_tools:
        if name in SPECIAL_NODES:
            node = SPECIAL_NODES[name]()
        else:
            node = make_tool_node(name)
        dispatcher - name >> node
        node - "dispatch" >> dispatcher  # 还有工具 → 回 Dispatcher
        node - "context" >> ctx           # 工具执行完 → 经 ContextManager → Decide
    return Flow(start=prepare)


def build_flow() -> Flow:
    """主 AgentFlow：DecideAction 流式打印。"""
    return _wire(
        Prepare(), ContextManager(),
        DecideAction(max_retries=3, wait=5),
        ToolDispatcher(), End(),
    )


def build_subagent_flow() -> Flow:
    """子 AgentFlow：与主流程同构，但 DecideAction 非流式（子 agent 多线程并行时不打印）。"""
    return _wire(
        Prepare(), ContextManager(),
        DecideAction(max_retries=3, wait=5),  # 流式开关由 shared["quiet"] 控制
        ToolDispatcher(), End(),
    )
