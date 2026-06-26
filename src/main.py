"""AgentFlow 入口。

图：
    Prepare ─decide─▶ Decide ─tool─▶ Dispatcher ─<tool_name>─▶ ToolNode
                       ▲                                  │
                       │decide                            │dispatch（还有工具）
                       └──────────────────────────────────┘
    Decide ─done─▶ (结束)

运行：uv run python src/main.py [用户指令]
"""
import sys

from pocketflow import Flow

from nodes import DecideAction, End, Prepare, ToolDispatcher, make_tool_node
from tools.registry import TOOL_FUNCTIONS


def build_flow() -> Flow:
    prepare = Prepare()
    decide = DecideAction(max_retries=3, wait=5)  # LLM 限流时退避重试
    dispatcher = ToolDispatcher()
    end = End()

    prepare - "decide" >> decide
    decide - "tool" >> dispatcher
    decide - "done" >> end

    # 每个工具一条边：Dispatcher 按工具名路由 → 对应 ToolNode
    for name in TOOL_FUNCTIONS:
        node = make_tool_node(name)
        dispatcher - name >> node
        node - "dispatch" >> dispatcher  # 还有工具 → 回 Dispatcher
        node - "decide" >> decide         # 工具执行完 → 回 Decide

    return Flow(start=prepare)


def main():
    user_input = " ".join(sys.argv[1:]) or "列出当前目录有哪些文件，然后读 README.md 总结这个项目是做什么的。"
    print(f"用户: {user_input}\n" + "=" * 60)
    flow = build_flow()
    shared = {"user_input": user_input}
    flow.run(shared)
    print("\n" + "=" * 60)
    print(f"轮次结束。共 {len(shared.get('messages', []))} 条消息。")


if __name__ == "__main__":
    main()
