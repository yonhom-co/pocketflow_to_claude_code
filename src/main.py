"""AgentFlow 入口。

图：
    Prepare ─context─▶ ContextManager ─decide─▶ Decide ─tool─▶ Dispatcher ─▶ ToolNode
                          ▲                                                      │
                          └── context ─────────────────────────────────────────┘
    Decide ─done─▶ End

运行：uv run python src/main.py [用户指令]
工作目录默认为当前目录，可用 PFCC_CWD 环境变量覆盖（用于测试）。
流式输出：Decide 流式打印文本。Ctrl+C：置中断标志，下轮 Decide 注入打断提示让模型收尾。
"""
import os
import signal
import sys

from pocketflow import Flow

from nodes import (
    ContextManager,
    DecideAction,
    End,
    Prepare,
    TodoNode,
    ToolDispatcher,
    make_tool_node,
)
from tools.registry import TOOL_FUNCTIONS


# 工具名 → 节点构造方式。todo_write 写 shared，用专门的 TodoNode；其余走通用 ToolNode。
SPECIAL_NODES = {"todo_write": TodoNode}


def build_flow() -> Flow:
    prepare = Prepare()
    ctx = ContextManager()
    decide = DecideAction(max_retries=3, wait=5)  # LLM 限流时退避重试
    dispatcher = ToolDispatcher()
    end = End()

    prepare - "context" >> ctx
    ctx - "decide" >> decide
    decide - "tool" >> dispatcher
    decide - "done" >> end

    # 所有工具（含 todo_write）一条边；todo_write 用 TodoNode，其余 ToolNode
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


def main():
    cwd = os.environ.get("PFCC_CWD")
    if cwd:
        os.chdir(cwd)
    user_input = " ".join(sys.argv[1:]) or "列出当前目录有哪些文件，然后读 README.md 总结这个项目是做什么的。"
    print(f"用户: {user_input}\n工作目录: {os.getcwd()}\n" + "=" * 60)
    flow = build_flow()
    shared = {"user_input": user_input}

    # Ctrl+C：置中断标志，让下一轮 Decide 优雅收尾而非硬终止。
    # 第一次中断设标志；连续第二次中断才真正退出。
    state = {"count": 0}

    def on_sigint(signum, frame):
        state["count"] += 1
        if state["count"] >= 2:
            print("\n[强制退出]", flush=True)
            sys.exit(130)
        shared["interrupt"] = True
        print("\n[中断请求已记录，将在当前步骤完成后让模型收尾；再按一次 Ctrl+C 强制退出]", flush=True)

    prev_handler = signal.signal(signal.SIGINT, on_sigint)

    try:
        flow.run(shared)
    except KeyboardInterrupt:
        # 极端情况下仍漏出的中断：直接结束
        print("\n[已中断]")
    finally:
        signal.signal(signal.SIGINT, prev_handler)

    print("\n" + "=" * 60)
    print(f"轮次结束。共 {len(shared.get('messages', []))} 条消息。")


if __name__ == "__main__":
    main()
