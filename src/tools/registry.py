"""工具注册表：每个工具 = (Anthropic tool schema, 实现函数)。

阶段二先实现 4 个基础工具：
- read_file(path)        读文件（限制在 cwd 内）
- write_file(path, content)  写文件
- bash(command)          跑 shell 命令
- list_dir(path)         列目录

所有工具的实现函数签名统一为 fn(args: dict) -> str，便于 ToolNode 通用调用。
副作用工具一律以 shared["cwd"] 为根，防止越权（阶段六会再加权限层）。
"""
import os
import subprocess


def _rooted(cwd: str, path: str) -> str:
    """把 path 解析到 cwd 之下，返回绝对路径；禁止 .. 逃逸。"""
    cwd = os.path.abspath(cwd)
    full = os.path.abspath(os.path.join(cwd, path))
    if not (full == cwd or full.startswith(cwd + os.sep)):
        raise PermissionError(f"路径越界，禁止访问 cwd 之外: {path}")
    return full


def read_file(args: dict) -> str:
    path = _rooted(os.getcwd(), args["path"])
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def write_file(args: dict) -> str:
    path = _rooted(os.getcwd(), args["path"])
    with open(path, "w", encoding="utf-8") as f:
        f.write(args["content"])
    return f"已写入 {len(args['content'])} 字节到 {args['path']}"


def list_dir(args: dict) -> str:
    path = _rooted(os.getcwd(), args["path"])
    entries = sorted(os.listdir(path))
    return "\n".join(entries) if entries else "(空目录)"


def bash(args: dict) -> str:
    cmd = args["command"]
    # 统一在工作目录执行；阶段六再细化沙箱
    res = subprocess.run(
        cmd, shell=True, capture_output=True, text=True,
        cwd=os.getcwd(), timeout=args.get("timeout", 120),
    )
    out = res.stdout
    if res.stderr:
        out += ("\n[stderr]\n" + res.stderr) if out else res.stderr
    if res.returncode != 0:
        out += f"\n[exit={res.returncode}]"
    return out or "(无输出)"


# Anthropic tool schema 列表（顺序即工具暴露顺序）
TOOL_SCHEMAS = [
    {
        "name": "read_file",
        "description": "读取文本文件内容。路径相对当前工作目录。",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "写入文本文件（覆盖）。路径相对当前工作目录。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "list_dir",
        "description": "列出目录下的文件与子目录名。路径相对当前工作目录。",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "bash",
        "description": "执行 shell 命令并返回 stdout/stderr。用于跑测试、git、脚本等。",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "description": "超时秒数，默认 120"},
            },
            "required": ["command"],
        },
    },
]

# name -> 实现函数
TOOL_FUNCTIONS = {
    "read_file": read_file,
    "write_file": write_file,
    "list_dir": list_dir,
    "bash": bash,
}
