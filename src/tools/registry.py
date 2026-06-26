"""工具注册表：每个工具 = (Anthropic tool schema, 实现函数)。

已实现工具：
- read_file(path)            读文件（限制在 cwd 内）
- write_file(path, content)  写文件
- edit_file(path, old_string, new_string, replace_all)  精确替换，默认校验唯一
- multi_edit(path, edits)    批量精确替换，任一条失败则整体回滚不写盘
- list_dir(path)             列目录
- glob(pattern, path)        文件名模式匹配
- grep(pattern, path, ...)   递归正则搜索
- notebook_edit(path, cell_id/cell_index, source, edit_mode, cell_type)  编辑 .ipynb cell
- bash(command)              跑 shell 命令
- web_fetch(url, prompt)     抓取网页转文本
- web_search(query, max_results)  联网搜索（Bing HTML 后端；可选 Tavily key）
- todo_write(todos)          写入会话任务清单（存 shared，不入文件系统）

所有工具的实现函数签名统一为 fn(args: dict) -> str，便于 ToolNode 通用调用。
副作用工具一律以 cwd 为根，禁止 .. 逃逸（阶段六会再加权限层）。

todo_write 比较特殊：它写的是 shared 而非文件系统，因此由 TodoNode 专门处理，
不走 ToolNode 通用路径——但 schema 仍在此暴露给 LLM。
"""
import fnmatch
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from html.parser import HTMLParser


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


def multi_edit(args: dict) -> str:
    """批量精确替换：按顺序对同一文件应用多条 edit。

    任一条 edit 不存在/不唯一（且未 replace_all）则整体放弃，不写盘，
    错误回喂 LLM 让它修正后重试整批。
    """
    path = _rooted(os.getcwd(), args["path"])
    edits = args["edits"]
    if not edits:
        raise ValueError("edits 为空")

    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    applied = []
    for i, e in enumerate(edits):
        old, new, ra = e["old_string"], e["new_string"], e.get("replace_all", False)
        if old not in content:
            raise ValueError(f"edit #{i}: 未在 {args['path']} 找到 old_string，整批已回滚")
        count = content.count(old)
        if not ra and count > 1:
            raise ValueError(f"edit #{i}: old_string 出现 {count} 次不唯一，整批已回滚")
        content = content.replace(old, new) if ra else content.replace(old, new, 1)
        applied.append(f"#{i}({count}处{'全部' if ra else ''})")

    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return f"已在 {args['path']} 应用 {len(edits)} 处编辑: " + "; ".join(applied)


def notebook_edit(args: dict) -> str:
    """编辑 Jupyter notebook (.ipynb) 的 cell。

    edit_mode:
      - replace: 替换指定 cell 的 source（可同时改 cell_type）
      - insert:  在指定位置前插入新 cell（不指定位置则追加）
      - delete:  删除指定 cell
    定位 cell 用 cell_id（优先）或 cell_index。
    """
    path = _rooted(os.getcwd(), args["path"])
    if not path.endswith(".ipynb"):
        raise ValueError("notebook_edit 仅支持 .ipynb 文件")

    with open(path, "r", encoding="utf-8") as f:
        nb = json.load(f)
    cells = nb.get("cells", [])
    mode = args.get("edit_mode", "replace")
    cell_id = args.get("cell_id")
    cell_index = args.get("cell_index")
    cell_type = args.get("cell_type", "code")
    source = args.get("source", "")
    src_list = source.splitlines(keepends=True) if isinstance(source, str) else source

    def find_idx():
        if cell_id is not None:
            for i, c in enumerate(cells):
                if c.get("id") == cell_id:
                    return i
            raise ValueError(f"未找到 cell_id={cell_id!r}（共 {len(cells)} 个 cell）")
        if cell_index is not None:
            if not (0 <= cell_index <= len(cells)):
                raise ValueError(f"cell_index {cell_index} 越界（共 {len(cells)} 个 cell）")
            return cell_index
        raise ValueError("需提供 cell_id 或 cell_index 来定位 cell")

    if mode == "replace":
        idx = find_idx()
        if idx >= len(cells):
            raise ValueError(f"cell_index {idx} 越界，无法替换")
        cells[idx]["source"] = src_list
        if cell_type:
            cells[idx]["cell_type"] = cell_type
        msg = f"替换 cell #{idx}"
    elif mode == "insert":
        idx = find_idx() if (cell_id is not None or cell_index is not None) else len(cells)
        new_cell = {"cell_type": cell_type, "metadata": {}, "source": src_list}
        if cell_id:
            new_cell["id"] = cell_id
        cells.insert(idx, new_cell)
        msg = f"在位置 #{idx} 插入新 cell"
    elif mode == "delete":
        idx = find_idx()
        if idx >= len(cells):
            raise ValueError(f"cell_index {idx} 越界，无法删除")
        cells.pop(idx)
        msg = f"删除 cell #{idx}"
    else:
        raise ValueError(f"未知 edit_mode: {mode}")

    nb["cells"] = cells
    with open(path, "w", encoding="utf-8") as f:
        json.dump(nb, f, ensure_ascii=False, indent=1)
    return msg + f"；当前共 {len(cells)} 个 cell"


# ---------- 网络工具 ----------

class _TextExtractor(HTMLParser):
    """把 HTML 转成纯文本，丢弃 script/style，block 元素间补换行。"""

    _BLOCK = {"p", "div", "br", "li", "tr", "blockquote", "section", "article",
              "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6", "pre"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif tag in self._BLOCK and self.parts:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK and self.parts:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    p = _TextExtractor()
    p.feed(html)
    text = "".join(p.parts)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def web_fetch(args: dict) -> str:
    """抓取 URL 并转成纯文本。

    prompt 参数保留以对齐 Claude Code 的 WebFetch 语义，但本实现不调用子模型，
    直接返回正文文本（截断），由主 agent 自行阅读。
    """
    url = args["url"]
    max_chars = args.get("max_chars", 20000)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; pfcc-agent)"})
    with urllib.request.urlopen(req, timeout=args.get("timeout", 30)) as r:
        raw = r.read()
        charset = "utf-8"
        ct = r.headers.get("content-type", "")
        if "charset=" in ct:
            charset = ct.split("charset=")[-1].split(";")[0].strip()
        html = raw.decode(charset, errors="replace")
    text = _html_to_text(html)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n...(已截断，共 {len(text)} 字符)"
    return f"URL: {url}\n内容长度: {len(text)} 字符\n\n{text}"


def web_search(args: dict) -> str:
    """联网搜索。优先用 Tavily API（若配置 TAVILY_API_KEY），否则回退 Bing HTML 抓取。"""
    query = args["query"]
    max_results = args.get("max_results", 8)
    tavily_key = os.getenv("TAVILY_API_KEY")

    if tavily_key:
        return _tavily_search(query, max_results, tavily_key)
    return _bing_search(query, max_results)


def _tavily_search(query, max_results, api_key) -> str:
    payload = json.dumps({
        "query": query, "max_results": max_results, "include_answer": True,
    }).encode()
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode())
    lines = []
    if data.get("answer"):
        lines.append(f"摘要: {data['answer']}\n")
    for i, item in enumerate(data.get("results", [])[:max_results], 1):
        lines.append(f"[{i}] {item.get('title','')}\n    {item.get('url','')}\n    {item.get('content','')[:200]}")
    return "\n".join(lines) if lines else "(无结果)"


def _bing_search(query, max_results) -> str:
    """Bing HTML 结果页抓取（无 key，可能随页面改版失效，best-effort）。"""
    url = "https://www.bing.com/search?q=" + urllib.parse.quote(query) + "&count=20"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        html = r.read().decode("utf-8", errors="replace")

    # 每条结果：<h2 ...><a ... href="URL" ...>TITLE</a></h2> 后跟 b_caption <p>SNIPPET</p>
    results = []
    for m in re.finditer(
        r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>\s*</h2>(.*?)(?=<h2|<li class="b_algo"|$)',
        html, re.S,
    ):
        href = m.group(1)
        title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        snippet_match = re.search(r"<p[^>]*>(.*?)</p>", m.group(3), re.S)
        snippet = re.sub(r"<[^>]+>", "", snippet_match.group(1)).strip() if snippet_match else ""
        if href.startswith("http") and title:
            results.append((href, title, snippet))
        if len(results) >= max_results:
            break

    if not results:
        return "(Bing 未解析到结果；页面结构可能已改版，可配置 TAVILY_API_KEY 走 Tavily)"
    lines = [f"[{i}] {t}\n    {h}\n    {s[:200]}" for i, (h, t, s) in enumerate(results, 1)]
    return "\n".join(lines)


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
        "name": "multi_edit",
        "description": (
            "对同一文件批量应用多条精确编辑（edits 数组，每项含 old_string/new_string/replace_all）。"
            "按顺序应用；任一条失败则整批回滚不写盘。比连续多次 edit_file 更省往返。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_string": {"type": "string"},
                            "new_string": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["old_string", "new_string"],
                    },
                },
            },
            "required": ["path", "edits"],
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
        "name": "notebook_edit",
        "description": (
            "编辑 Jupyter notebook (.ipynb) 的 cell。edit_mode: replace(替换 source)/insert(插入)/delete(删除)。"
            "用 cell_id 或 cell_index 定位 cell。source 为新 cell 的完整内容。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "edit_mode": {"type": "string", "enum": ["replace", "insert", "delete"], "description": "默认 replace"},
                "cell_id": {"type": "string", "description": "目标 cell 的 id（优先于 cell_index）"},
                "cell_index": {"type": "integer", "description": "目标 cell 的下标（0 起）"},
                "cell_type": {"type": "string", "enum": ["code", "markdown"], "description": "默认 code"},
                "source": {"type": "string", "description": "replace/insert 时的新内容"},
            },
            "required": ["path", "edit_mode"],
        },
    },
    {
        "name": "web_fetch",
        "description": "抓取一个 URL 的网页内容并转成纯文本返回（自动截断）。适合读取文档/文章/README。",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "prompt": {"type": "string", "description": "想从页面了解什么（保留参数，本实现直接返回正文）"},
                "max_chars": {"type": "integer", "description": "最大返回字符数，默认 20000"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "web_search",
        "description": "联网搜索关键词，返回标题/URL/摘要列表。无 TAVILY_API_KEY 时用 Bing 后端。",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "description": "默认 8"},
            },
            "required": ["query"],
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
    {
        "name": "spawn_agent",
        "description": (
            "派生一个子 agent 处理独立子任务，返回其最终答案。"
            "适用于：把大任务拆成独立子任务并行/隔离执行，减少主上下文占用。"
            "传 prompt(单个任务) 或 tasks(任务列表，并行执行多个子 agent)。"
            "子 agent 有独立会话，继承当前工作目录与工具，但不看主会话历史。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "单个子任务描述"},
                "tasks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "多个独立子任务，将并行执行",
                },
            },
        },
    },
]

# name -> 实现函数（todo_write 除外，由 TodoNode 处理）
TOOL_FUNCTIONS = {
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "multi_edit": multi_edit,
    "list_dir": list_dir,
    "glob": glob_tool,
    "grep": grep,
    "bash": bash,
    "notebook_edit": notebook_edit,
    "web_fetch": web_fetch,
    "web_search": web_search,
}
