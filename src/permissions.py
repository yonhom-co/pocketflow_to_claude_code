"""权限层：对副作用工具做 allow/deny/ask 决策。

规则在 RULES 中配置，三类：
- allow : 命中则静默放行（用于安全的只读/常用命令）
- deny  : 命中则直接拒绝（用于危险命令，不可被 ask 覆盖）
- ask   : 命中则交互询问 y/n（默认兜底行为）

匹配对象：
- bash        : 按命令前缀匹配（如 "git status" 匹配 "git status -s"）
- 文件工具     : 按路径通配匹配（fnmatch），相对 cwd

决策优先级：deny > allow > ask > 默认ask。
非交互环境（无 tty）下 ask 自动转为 deny，避免无人值守时静默执行副作用。

危险命令黑名单 DANGER_PATTERNS 永远 deny，不可配置覆盖。
"""
import fnmatch
import os
import re
import sys

# ---- 危险命令黑名单（正则，永远拒绝）----
DANGER_PATTERNS = [
    r"\brm\s+-rf\s+/(?:\s|$)",          # rm -rf /
    r"\brm\s+-rf\s+~",                   # rm -rf ~
    r"\bmkfs\b",
    r"\bdd\s+.*of=/dev/",                # dd 写裸设备
    r":\(\)\s*\{\s*:\|:\&\s*\}\s*;",     # fork bomb
    r">\s*/dev/sd[a-z]",                 # 覆盖磁盘设备
    r"\bgit\s+push\s+.*--force\b.*\smain\b",   # 强推主分支（粗略）
    r"\bshutdown\b", r"\breboot\b", r"\bhalt\b",
]
_DANGER_RE = [re.compile(p) for p in DANGER_PATTERNS]

# ---- 规则配置 ----
# bash 命令前缀匹配；文件路径用 fnmatch 匹配（相对 cwd）。
RULES = {
    "bash": {
        # 安全的只读命令，静默放行
        "allow": [
            "ls", "pwd", "cat", "echo", "head", "tail", "wc",
            "git status", "git diff", "git log", "git branch",
            "grep", "find", "which", "python --version", "python -V",
            "pytest --collect-only",
        ],
        # 危险命令，直接拒绝（补充黑名单之外的）
        "deny": [
            "git push", "git reset --hard", "git clean -fd",
            "rm -rf", "sudo ",
        ],
    },
    "file_write": {  # write_file / edit_file / multi_edit / notebook_edit
        "allow": [],          # 默认都询问；可加 "*.md" 等放行
        "deny": [
            ".env",            # 永不许改密钥文件
            ".git/*",
        ],
    },
}

# 只读工具，无需权限检查（spawn_agent 本身只启动子 agent，子 agent 内部工具各自过权限）
READONLY_TOOLS = {"read_file", "list_dir", "glob", "grep", "web_fetch", "web_search", "todo_write", "spawn_agent"}

# 副作用文件工具 → 归类到 file_write 规则
FILE_WRITE_TOOLS = {"write_file", "edit_file", "multi_edit", "notebook_edit"}


def _cmd_matches_prefix(cmd: str, prefix: str) -> bool:
    """命令是否以 prefix 起始（按词边界，避免 'ls' 误匹配 'lsattr'）。

    用正则确保 prefix 后是空白或行尾，而非其他字符。
    """
    pat = r"^\s*" + re.escape(prefix) + r"(?:\s|$)"
    return re.match(pat, cmd) is not None


def _path_matches(path: str, pattern: str) -> bool:
    return fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, "**/" + pattern)


def _is_dangerous(cmd: str) -> bool:
    return any(r.search(cmd) for r in _DANGER_RE)


def _has_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask_user(tool: str, detail: str) -> bool:
    """交互式询问用户是否允许。非 tty 环境自动拒绝。"""
    if not _has_tty():
        print(f"[权限] 非交互环境，拒绝 {tool}: {detail}", flush=True)
        return False
    try:
        ans = input(f"[权限] 允许 {tool} 执行？{detail}  [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans in ("y", "yes")


def decide(tool: str, args: dict) -> tuple[bool, str]:
    """返回 (allowed, reason)。

    tool: 工具名
    args: 工具参数（含 command / path 等）
    """
    if tool in READONLY_TOOLS:
        return True, "只读工具，放行"

    # ---- bash ----
    if tool == "bash":
        cmd = args.get("command", "")
        if _is_dangerous(cmd):
            return False, "命中危险命令黑名单"
        rules = RULES["bash"]
        for p in rules["deny"]:
            if _cmd_matches_prefix(cmd, p):
                return False, f"命中 deny 规则: {p}"
        for p in rules["allow"]:
            if _cmd_matches_prefix(cmd, p):
                return True, f"命中 allow 规则: {p}"
        # 未命中 → 询问
        ok = _ask_user("bash", cmd[:80])
        return (ok, "用户允许" if ok else "用户拒绝")

    # ---- 文件写入类 ----
    if tool in FILE_WRITE_TOOLS:
        path = args.get("path", "")
        rules = RULES["file_write"]
        for p in rules["deny"]:
            if _path_matches(path, p):
                return False, f"命中 deny 规则: {p}"
        for p in rules["allow"]:
            if _path_matches(path, p):
                return True, f"命中 allow 规则: {p}"
        ok = _ask_user(tool, path)
        return (ok, "用户允许" if ok else "用户拒绝")

    # 未知副作用工具，保守询问
    ok = _ask_user(tool, str(args)[:80])
    return (ok, "用户允许" if ok else "用户拒绝")
