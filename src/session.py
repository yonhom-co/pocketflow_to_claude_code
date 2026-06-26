"""会话持久化：把 shared 序列化到 ~/.pfcc/sessions/，支持 --resume。

存储内容：messages、todos、cwd（不存工具的瞬态字段如 pending_tools）。
文件名：会话 id（时间戳 + 短随机后缀），但本项目内不引入 random/Date——
用单调计数 + 进程 pid 拼接保证单次运行内唯一；跨运行靠目录现有文件数兜底。
"""
import json
import os

SESSIONS_DIR = os.path.expanduser("~/.pfcc/sessions")


def _ensure_dir():
    os.makedirs(SESSIONS_DIR, exist_ok=True)


def new_session_id():
    """生成会话 id。用 pid + 目录内已有文件数保证基本唯一。"""
    _ensure_dir()
    existing = len([f for f in os.listdir(SESSIONS_DIR) if f.endswith(".json")])
    return f"sess-{os.getpid()}-{existing:04d}"


def save(session_id: str, shared: dict):
    """保存会话。只存可恢复字段。"""
    _ensure_dir()
    data = {
        "messages": shared.get("messages", []),
        "todos": shared.get("todos", []),
        "cwd": os.getcwd(),
    }
    path = os.path.join(SESSIONS_DIR, f"{session_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return path


def load(session_id: str) -> dict:
    """加载会话，返回 {messages, todos, cwd}。"""
    path = os.path.join(SESSIONS_DIR, f"{session_id}.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def list_sessions():
    """列出所有会话 id。"""
    if not os.path.isdir(SESSIONS_DIR):
        return []
    return sorted(f[:-5] for f in os.listdir(SESSIONS_DIR) if f.endswith(".json"))
