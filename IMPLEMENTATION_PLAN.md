# 用 PocketFlow 实现 Claude Code 的分步方案

> 目标：用 PocketFlow 的图编排作为 **Agent 主循环骨架**，把工具、上下文、流式、权限等「血肉」逐层补齐，最终得到一个可在终端运行、能读写文件/跑命令/改代码的 coding agent。
>
> 原则：**框架只管循环和路由，所有副作用都封装成 Node**；tool use 走 Anthropic SDK 原生协议（不靠 prompt+YAML 解析）；增量验证，每一步都能跑。

---

## 0. 架构总览

```
                    ┌──────────────────────────────────────┐
                    │              AgentFlow                │
   user input ───▶ │  Prepare ─▶ Decide ─▶ Dispatch ──┐   │ ───▶ final answer
                    │                  ▲               │   │
                    │                  └── ToolNode ◀──┘   │  (循环：Decide→工具→Decide)
                    └──────────────────────────────────────┘
                          shared: messages, tool_results, budget, cwd
```

对应 PocketFlow 元素：

| Claude Code 概念          | PocketFlow 实现                                                         |
| ------------------------- | ----------------------------------------------------------------------- |
| Agent 主循环              | `Flow(start=decide)`，工具节点回边到 `decide`                           |
| LLM 决策（选工具/出答案） | `DecideAction(Node)`，`exec` 调 Claude API + tool use                   |
| 工具调用                  | 每个工具一个 `Node`（Read/Bash/Edit/Grep…），`prep` 取参数，`exec` 执行 |
| 工具路由                  | `Dispatch` 节点按 `tool_name` 返回 action，Flow 走对应边                |
| 会话历史                  | `shared["messages"]`                                                    |
| 结束判定                  | `Decide` 在模型 `stop_reason=end_turn`（无工具调用）时返回 `"done"`     |

---

## 阶段一：环境与最小骨架（Day 1）

### Step 1.1 项目初始化

- 用 `uv` 创建 `.venv`：`uv venv && source .venv/bin/activate`
- 依赖：`火山引擎-coding plan api`（端点 `https://ark.cn-beijing.volces.com/api/coding`，模型 `glm-5.2`，key 放 `.env` 不入库）、`pocketflow`（本地引用 `PocketFlow/pocketflow`）
- 把 PocketFlow 作为本地包：`uv pip install -e ./PocketFlow` 或直接 `sys.path`
- 初始化 git：`git init`，首个 commit

### Step 1.2 最小可运行 Flow（不含真工具）

实现 3 个节点，跑通「读输入 → LLM 回答 → 打印」：

```python
class Prepare(Node):
    def prep(self, shared): return shared["user_input"]
    def post(self, shared, prep_res, exec_res):
        shared["messages"] = [{"role":"user","content":prep_res}]
        return "default"

class AskLLM(Node):
    def exec(self, prompt): return call_llm(prompt)   # 纯文本，无工具
    def post(self, shared, prep_res, exec_res):
        print(exec_res); shared["answer"] = exec_res
        return "done"

prepare, ask = Prepare(), AskLLM()
prepare >> ask
Flow(start=prepare).run({"user_input":"你好"})
```

**验证**：终端能跑通一轮问答。✅ 退出本阶段的标准。

---

## 阶段二：Tool Use 主循环（核心，Day 2–3）

这是把 PocketFlow 的 agent 模式换成 **Anthropic 原生 tool use** 的关键一步——不用 YAML 解析。

### Step 2.1 定义工具 schema

把每个工具写成 Anthropic 的 `tools=[{name, description, input_schema}]` 格式，集中在一个 `tools/registry.py`。

先实现 4 个基础工具：

- `read_file(path)` — 读文件
- `write_file(path, content)` — 写文件
- `bash(command)` — 跑 shell 命令
- `list_dir(path)` — 列目录

### Step 2.2 DecideAction 节点（带 tool use）

```python
class DecideAction(Node):
    def prep(self, shared): return shared["messages"], shared["tools"]
    def exec(self, inputs):
        messages, tools = inputs
        resp = client.messages.create(
            model="claude-sonnet-4-6",
            messages=messages, tools=tools, max_tokens=4096,
        )
        return resp  # 含 stop_reason / content blocks
    def post(self, shared, prep_res, exec_res):
        shared["messages"].append({"role":"assistant","content":exec_res.content})
        if exec_res.stop_reason == "tool_use":
            # 取出 tool_use block，交给 Dispatch
            shared["pending_tool"] = next(b for b in exec_res.content if b.type=="tool_use")
            return "tool"
        return "done"
```

### Step 2.3 ToolDispatcher 节点（路由）

不直接执行，只做**路由决策**：

```python
class ToolDispatcher(Node):
    def prep(self, shared): return shared["pending_tool"]
    def post(self, shared, prep_res, exec_res):
        return shared["pending_tool"].name   # action = 工具名
```

在 Flow 里把 `dispatcher - "read_file" >> read_node`、`- "bash" >> bash_node` … 逐一连边。

### Step 2.4 通用工具执行节点

所有工具共用一个基类，`exec` 调真实函数，`post` 把结果包成 `tool_result` 喂回 messages，再回边到 `decide`：

```python
class ToolNode(Node):
    def prep(self, shared): return shared["pending_tool"].input
    def exec(self, args): return self.fn(args)          # 如 read_file
    def post(self, shared, prep_res, exec_res):
        shared["messages"].append({
            "role":"user",
            "content":[{"type":"tool_result",
                        "tool_use_id": shared["pending_tool"].id,
                        "content": str(exec_res)}]
        })
        return "decide"   # 回边循环
```

**验证**：让 agent 完成「列出当前目录文件 → 读 README → 总结」这类多步任务。✅

---

## 阶段三：补齐 Claude Code 核心工具（Day 4–5）

按优先级补齐，每个工具 = 一个 `ToolNode` + 一条 dispatcher 边：

| 优先级 | 工具                          | 说明                             |
| ------ | ----------------------------- | -------------------------------- |
| P0     | `edit_file(path, old, new)`   | 字符串精确替换，替换前校验唯一性 |
| P0     | `grep(pattern, path)`         | 递归搜索，支持正则               |
| P0     | `glob(pattern)`               | 文件名匹配                       |
| P1     | `todo_write(todos)`           | 任务清单，写入 shared            |
| P1     | `multiedit` / `notebook_edit` | 批量编辑、ipynb                  |
| P2     | `web_fetch` / `web_search`    | 联网                             |

**关键工程点**：

- `edit_file` 必须**先读取再校验 old_string 唯一**，失败回错给 LLM 重试（利用 Node 的 `max_retries`）
- 所有文件操作以 `shared["cwd"]` 为根，防止越权

---

## 阶段四：上下文管理（Day 6–7）

这是 Claude Code 的真正难点，必须做：

### Step 4.1 Token 预算与自动压缩

- `ContextManager` 节点插在 `Decide` 之前：估算 `messages` token 数
- 超过阈值（如 80%）时触发**摘要压缩**：把最早的 N 轮工具调用用一个 `Summarize(Node)` 压成一段总结，替换原 messages
- 用 `tiktoken`/API 的 `count_tokens` 估算

### Step 4.2 Prompt Caching

- `system` prompt 和 `tools` 设 `cache_control: {type:"ephemeral"}`
- 保持 messages 结构稳定，命中 5 分钟缓存，降本提速

### Step 4.3 系统提示词

- 写一个 Claude Code 风格的 system prompt：身份、工具使用规范、代码风格、安全约束
- 作为 `Decide` 的 `system` 参数传入

**验证**：长会话（>50 轮工具调用）不爆 token、不丢关键上下文。✅

---

## 阶段五：流式输出与中断（Day 8）

### Step 5.1 流式

- `Decide.exec` 改用 `client.messages.stream(...)`，逐 token 打印文本部分
- 工具调用 block 累积完成后再路由
- 基于 `AsyncNode` 重写主循环，避免阻塞

### Step 5.2 中断

- 监听 Ctrl+C：设置 `shared["interrupt"]` 标志
- 下一次 `Decide` 前检查，注入一条「用户打断了你」的 user message，让模型优雅收尾

**验证**：流式打字效果 + Ctrl+C 能干净中断。✅

---

## 阶段六：权限与安全（Day 9）

### Step 6.1 权限层

- 在 `ToolNode.post` 之前插一个 `PermissionGate` 节点
- 对 `bash`/`write_file`/`edit_file` 这类副作用工具，按 `settings.json` 的 allow/deny 规则匹配
- 未命中规则 → 打印提示，等用户在终端输 `y/n`，或直接拒绝

### Step 6.2 沙箱

- `bash` 默认限制工作目录；危险命令（`rm -rf /`、`git push`）二次确认
- `write_file` 禁止写到 `cwd` 之外

**验证**：能拦截危险操作，符合 allowlist 的命令静默放行。✅

---

## 阶段七：子 Agent / 并行（Day 10–11，可选增强）

### Step 7.1 子 Agent

- 实现一个 `spawn_agent` 工具：内部新建一个子 `Flow`，带独立的 `shared`（继承 cwd、注入子任务）
- 子 Flow 跑完把结果作为 tool_result 返回主循环

### Step 7.2 并行批处理

- 多个独立子任务并行执行（如多文件审查）

> **实际实现偏离说明**：未使用 PocketFlow 的 `AsyncParallelBatchNode`，改用标准库
> `ThreadPoolExecutor`。原因：`AsyncParallelBatchNode` 的并行粒度是「节点 exec」而非「整条子 Flow」，
> 要用它跑并行子 agent，需把子 Flow 塞进一个 async batch node 的 exec，并要求主循环整体
> 改为 `AsyncFlow`/`AsyncNode`——牵连 DecideAction/ToolNode/ContextManager 全部异步化，且
> anthropic SDK 的同步 `.stream()` 与 async 混用别扭。权衡后用线程池：每个子 agent 在独立线程
> 跑同步子 Flow，互不干扰，改动最小最稳。**目标（多任务并行）已达成**，验证 4 任务并行 23.8s。
> 若未来主循环整体异步化，可再迁移到 `AsyncParallelBatchNode`。

---

## 阶段八：终端体验与收尾（Day 12）

### Step 8.1 REPL

- 用 `prompt_toolkit` 写交互循环：读用户输入 → 跑 `AgentFlow` → 渲染输出
- 支持 `/exit`、`/clear`、`!command`（直接跑 shell）等斜杠命令

### Step 8.2 会话持久化

- `shared` 序列化到 `~/.<project>/sessions/`，支持 `--resume`

### Step 8.3 打包

- `pyproject.toml` + console_scripts 入口 `pfcc`
- README、示例

---

## 里程碑与验证标准

| 阶段 | 可交付        | 验证                     |
| ---- | ------------- | ------------------------ |
| 一   | 单轮问答      | 跑通 hello               |
| 二   | tool use 循环 | 多步文件任务             |
| 三   | 编辑/搜索工具 | 能改一个真实 repo 的 bug |
| 四   | 上下文管理    | 50+ 轮不爆               |
| 五   | 流式+中断     | Ctrl+C 干净              |
| 六   | 权限          | 拦截危险命令             |
| 七   | 子 agent      | 并行审查                 |
| 八   | 终端产品      | `pfcc` 命令可用          |

---

## 关键设计决策（避免踩坑）

1. **用原生 tool use，不用 prompt+YAML**——PocketFlow 文档的 agent 示例靠解析 YAML，易碎且不支持复杂 schema。Anthropic SDK 的 tool use 才是 Claude Code 的真实做法。
2. **Dispatcher 只路由不执行**——保持「一个工具一个 Node」的对称结构，便于加权限、加日志、单测。
3. **副作用全部在 ToolNode.exec**——`Decide.exec` 保持纯（只调 LLM），利于重试和缓存。
4. **shared 是唯一状态**——messages、cwd、budget、todos 都进 shared，节点间不直接传引用。
5. **上下文管理是胜负手**——不要拖到最后，阶段四就要做，否则长任务必崩。
6. **PocketFlow 只做循环**——不要试图用它管 token、管流式、管权限，那些是 Node 内部的事。

---

## 不在本方案范围（坦白说）

以下 Claude Code 能力，PocketFlow 复刻成本极高或无意义，建议跳过或后续单独攻关：

- IDE 集成（VS Code/JetBrains 扩展，与框架无关）
- MCP server 协议（可后期作为「工具来源」接入）
- Hooks 系统（可在权限层粗糙模拟）
- 完整的 prompt cache 命中率优化、模型路由

**结论**：按此方案，阶段一~三（约 3 天）即可得到一个能用的 coding agent demo；阶段四~六（再 3 天）把它变成「相对可靠」；阶段七八是产品化。PocketFlow 提供了 1% 的循环骨架，剩下 99% 的工程量都在 Node 内部——这正是本方案的执行重点。
