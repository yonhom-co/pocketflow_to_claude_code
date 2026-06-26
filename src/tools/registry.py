"""工具注册表：每个工具 = (Anthropic tool schema, 实现函数)。

已实现工具：
- read_file(path)            读文件（限制在 cwd 内）
- write_file(path, content)  写文件
- edit_file(path, old_string, new_string, replace_all)  精确替换，默认校验唯一
- list_dir(path)             列目录
- glob(pattern, path)        文件名模式匹配
- grep(pattern, path, ...)   递归正则搜索
- bash(command)              跑 shell 命令
- todo_write(todos)          写入会话任务清单（存 shared，不入文件系统）

所有工具的实现函数签名统一为 fn(args: dict) -> str，便于 ToolNode 通用调用。
副作用工具一律以 cwd 为根，禁止 .. 逃逸（阶段六会再加权限层）。

todo_write 比较特殊：它写的是 shared 而非文件系统，因此由 TodoNode 专门处理，
不走 ToolNode 通用路径——但 schema 仍在此暴露给 LLM。
"""
import fnmatch
import os
import re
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


def edit_file(args: dict) -> str:
    """精确字符串替换。

    默认要求 old_string 在文件中唯一，避免误改；除非 replace_all=True。
    若 old_string 不存在或（非 replace_all 时）不唯一，抛错回喂 LLM 重试。
    """
    path = _rooted(os.getcwd(), args["path"])
    old = args["old_string"]
    new = args["new_string"]
    replace_all = args.get("replace_all", False)

    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    if old not in content:
        raise ValueError(f"未在 {args['path']} 中找到 old_string。请先用 read_file 确认内容。")

    count = content.count(old)
    if not replace_all and count > 1:
        raise ValueError(
            f"old_string 在 {args['path']} 中出现 {count} 次，不唯一。"
            "请提供更长的上下文使其唯一，或设 replace_all=true。"
        )

    new_content = content.replace(old, new) if replace_all else content.replace(old, new, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_content)
    how = "全部替换" if replace_all else "替换 1 处"
    return f"已在 {args['path']} {how}（共 {count} 处匹配）"


def list_dir(args: dict) -> str:
    path = _rooted(os.getcwd(), args["path"])
    entries = sorted(os.listdir(path))
    return "\n".join(entries) if entries else "(空目录)"


def glob_tool(args: dict) -> str:
    """递归匹配文件名，返回相对路径列表。"""
    root = _rooted(os.getcwd(), args.get("path", "."))
    pattern = args["pattern"]
    matches = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if fnmatch.fnmatch(name, pattern):
                rel = os.path.relpath(os.path.join(dirpath, name), os.getcwd())
                matches.append(rel)
    matches.sort()
    if not matches:
        return f"(无匹配 {pattern})"
    return "\n".join(matches)


def grep(args: dict) -> str:
    """递归正则搜索文件内容，返回 file:line:match。"""
    root = _rooted(os.getcwd(), args.get("path", "."))
    pattern = args["pattern"]
    ignore_case = args.get("ignore_case", False)
    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as e:
        raise ValueError(f"非法正则: {e}")

    max_results = args.get("max_results", 200)
    results = []
    for dirpath, _dirs, files in os.walk(root):
        # 跳过常见无关目录
        if any(seg in (".git", ".venv", "__pycache__", "node_modules")
               for seg in dirpath.split(os.sep)):
            continue
        for name in files:
            fpath = os.path.join(dirpath, name)
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    for lineno, line in enumerate(f, 1):
                        if regex.search(line):
                            rel = os.path.relpath(fpath, os.getcwd())
                            results.append(f"{rel}:{lineno}:{line.rstrip()[:200]}")
                            if len(results) >= max_results:
                                results.append(f"...(已截断至 {max_results} 条)")
                                return "\n".join(results)
            except (OSError, UnicodeDecodeError):
                continue
    return "\n".join(results) if results else "(无匹配)"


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


# todo_write 的实现不在 registry 里——它要写 shared，由 TodoNode 专门处理。
# 这里只放 schema 让 LLM 能调用。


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
        "name": "edit_file",
        "description": (
            "对文件做精确字符串替换：把 old_string 替换为 new_string。"
            "默认要求 old_string 在文件中唯一；不唯一会报错，需提供更长上下文或设 replace_all=true。"
            "替换前应先用 read_file 确认 old_string 真实存在。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
                "replace_all": {"type": "boolean", "description": "替换全部匹配，默认 false"},
            },
            "required": ["path", "old_string", "new_string"],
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
        "name": "glob",
        "description": "递归匹配文件名，返回相对路径列表。pattern 支持 shell 通配符如 *.py。",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string", "description": "搜索根目录，默认当前目录"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "grep",
        "description": "递归正则搜索文件内容，返回 file:line:match。自动跳过 .git/.venv 等。",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Python 正则"},
                "path": {"type": "string", "description": "搜索根目录，默认当前目录"},
                "ignore_case": {"type": "boolean"},
                "max_results": {"type": "integer", "description": "最大返回条数，默认 200"},
            },
            "required": ["pattern"],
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
    {
        "name": "todo_write",
        "description": (
            "更新会话任务清单。传入完整的 todos 数组（覆盖式）。"
            "用于多步任务的进度跟踪。每项含 subject 与 status(pending/in_progress/completed)。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "subject": {"type": "string"},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                        },
                        "required": ["subject", "status"],
                    },
                },
            },
            "required": ["todos"],
        },
    },
]

# name -> 实现函数（todo_write 除外，由 TodoNode 处理）
TOOL_FUNCTIONS = {
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "list_dir": list_dir,
    "glob": glob_tool,
    "grep": grep,
    "bash": bash,
}
