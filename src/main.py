"""PFCC —— 命令行 coding agent 入口（REPL）。

图：
    Prepare ─context─▶ ContextManager ─decide─▶ Decide ─tool─▶ Dispatcher ─▶ <ToolNode|TodoNode|SubAgentNode>
                          ▲                                                                     │
                          └── context ─────────────────────────────────────────────────────────┘
    Decide ─done─▶ End

用法：
    pfcc                      # 进入 REPL（多轮对话）
    pfcc "一次任务"           # 单次执行后退出
    pfcc --resume <id>        # 恢复会话
    pfcc --list               # 列出会话

斜杠命令（REPL 内）：
    /exit /quit   退出
    /clear        清空当前会话历史
    /save [id]    保存会话
    /sessions     列出会话
    !<command>    直接执行 shell 命令（不经 agent）

工作目录默认为当前目录，可用 PFCC_CWD 覆盖（测试用）。
"""
import os
import signal
import subprocess
import sys

from flow import build_flow
from session import list_sessions, load, new_session_id, save

BANNER = "PFCC — PocketFlow coding agent。输入任务，或 /exit 退出。"


def _setup_sigint(shared):
    """Ctrl+C：第一次置中断标志让模型收尾，第二次强制退出。"""
    state = {"count": 0}

    def on_sigint(signum, frame):
        state["count"] += 1
        if state["count"] >= 2:
            print("\n[强制退出]", flush=True)
            sys.exit(130)
        shared["interrupt"] = True
        print("\n[中断已记录，当前步骤完成后让模型收尾；再按一次 Ctrl+C 强制退出]", flush=True)

    return signal.signal(signal.SIGINT, on_sigint)


def run_turn(flow, shared):
    """跑一轮主流程（用户输入已在 shared['user_input']）。"""
    prev = _setup_sigint(shared)
    try:
        flow.run(shared)
    except KeyboardInterrupt:
        print("\n[已中断]")
    finally:
        signal.signal(signal.SIGINT, prev)


def repl(shared, session_id):
    """多轮交互循环。"""
    flow = build_flow()
    print(BANNER)
    if shared.get("messages"):
        print(f"(已恢复会话 {session_id}，{len(shared['messages'])} 条历史消息)")
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue

        # 斜杠命令
        if line.startswith("/"):
            cmd = line[1:].split(maxsplit=1)
            name = cmd[0]
            if name in ("exit", "quit"):
                break
            if name == "clear":
                shared["messages"] = []
                shared["todos"] = []
                print("[已清空会话历史]")
                continue
            if name == "save":
                sid = cmd[1].strip() if len(cmd) > 1 else session_id
                path = save(sid, shared)
                print(f"[已保存会话 {sid} → {path}]")
                continue
            if name == "sessions":
                for s in list_sessions():
                    print(f"  {s}")
                continue
            print(f"未知命令: /{name}")
            continue

        # !command 直接跑 shell
        if line.startswith("!"):
            res = subprocess.run(
                line[1:], shell=True, cwd=os.getcwd(),
                capture_output=True, text=True,
            )
            out = res.stdout + (("\n" + res.stderr) if res.stderr else "")
            print(out or "(无输出)")
            continue

        # 普通任务：交给 agent
        shared["user_input"] = line
        run_turn(flow, shared)


def main():
    args = sys.argv[1:]

    # --list
    if args and args[0] == "--list":
        for s in list_sessions():
            print(s)
        return

    # --resume <id>
    shared = {"messages": [], "todos": []}
    session_id = new_session_id()
    if args and args[0] == "--resume" and len(args) >= 2:
        session_id = args[1]
        try:
            data = load(session_id)
        except FileNotFoundError:
            print(f"会话不存在: {session_id}")
            return
        shared["messages"] = data.get("messages", [])
        shared["todos"] = data.get("todos", [])
        if data.get("cwd"):
            os.chdir(data["cwd"])
        args = args[2:]  # 剩余作为一次性任务

    cwd = os.environ.get("PFCC_CWD")
    if cwd:
        os.chdir(cwd)

    # 单次任务模式：pfcc "做某事"
    if args:
        user_input = " ".join(args)
        print(f"用户: {user_input}\n工作目录: {os.getcwd()}\n" + "=" * 60)
        shared["user_input"] = user_input
        run_turn(build_flow(), shared)
        # 单次执行后自动保存
        path = save(session_id, shared)
        print(f"\n[会话 {session_id} 已保存 → {path}]")
        return

    # REPL 模式
    print(f"工作目录: {os.getcwd()}    会话: {session_id}")
    repl(shared, session_id)
    # 退出时保存
    path = save(session_id, shared)
    print(f"[会话 {session_id} 已保存 → {path}]")


if __name__ == "__main__":
    main()
