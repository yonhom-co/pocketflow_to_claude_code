# PFCC — 用 PocketFlow 复刻 Claude Code

一个用 [PocketFlow](https://github.com/The-Pocket/PocketFlow) 的 100 行图编排做骨架、逐步补齐「血肉」而成的命令行 coding agent。

> 设计哲学：**PocketFlow 只管循环和路由，所有副作用都封装成 Node**；tool use 走 Anthropic 原生协议；增量验证。

## 架构

```
Prepare ─context─▶ ContextManager ─decide─▶ Decide ─tool─▶ Dispatcher ─▶ <ToolNode|TodoNode|SubAgentNode>
                       ▲                                                                  │
                       └── context ──────────────────────────────────────────────────────┘
Decide ─done─▶ End
```

- **DecideAction**：流式调 LLM（带 tool use + prompt cache），决定下一步
- **ToolDispatcher**：按工具名路由
- **ToolNode / TodoNode / SubAgentNode**：执行工具，结果回填 messages，回边循环
- **ContextManager**：每轮 Decide 前检查 token 预算，超阈值自动压缩历史

## 工具集

| 工具 | 说明 |
|---|---|
| `read_file` / `write_file` / `edit_file` / `multi_edit` | 文件读写编辑（edit 默认校验唯一性，multi_edit 整批原子） |
| `list_dir` / `glob` / `grep` | 目录列举与搜索 |
| `notebook_edit` | .ipynb cell 的 replace/insert/delete |
| `bash` | 执行 shell 命令 |
| `web_fetch` / `web_search` | 抓取网页 / 联网搜索（Bing 后端，可选 Tavily） |
| `todo_write` | 会话任务清单 |
| `spawn_agent` | 派子 agent 处理子任务（支持多任务线程并行） |

## 安装

```bash
# 需要 uv
uv venv && source .venv/bin/activate
uv pip install -e .
```

配置 API（火山方舟编程套餐，OpenAI/Anthropic 兼容端点）：

```bash
cat > .env <<'EOF'
ARK_API_KEY=ark-xxxxx
ARK_BASE_URL=https://ark.cn-beijing.volces.com/api/coding
ARK_MODEL=glm-5.2
ARK_MAX_TOKENS=8192
EOF
```

## 使用

```bash
pfcc                      # 多轮 REPL
pfcc "读 README 并总结"    # 单次执行后退出
pfcc --resume <session>   # 恢复会话
pfcc --list               # 列出会话
```

REPL 内斜杠命令：`/exit` `/clear` `/save [id]` `/sessions` `!<command>`（直接跑 shell）。

会话保存在 `~/.pfcc/sessions/`。

## 特性

- **原生 tool use**：Anthropic 协议，不用 prompt+YAML 解析
- **流式输出**：逐 token 打字效果
- **Ctrl+C 优雅中断**：第一次让模型收尾，第二次强制退出
- **上下文管理**：token 预算 + 自动压缩（保护 tool_use/tool_result 配对）+ prompt cache
- **权限安全**：allow/deny/ask 规则，危险命令黑名单，路径沙箱
- **子 Agent 并行**：`spawn_agent` 多任务线程并行

## 项目结构

```
src/
├── main.py          # REPL 入口
├── flow.py          # Flow 构建（主 + 子 agent）
├── nodes.py         # Prepare/ContextManager/Decide/Dispatcher/ToolNode/TodoNode/SubAgentNode
├── llm.py           # Anthropic 客户端
├── prompt.py        # 系统提示词
├── context.py       # token 估算 + 自动压缩
├── permissions.py   # 权限规则引擎
├── session.py       # 会话持久化
└── tools/registry.py  # 工具 schema + 实现
```

实现过程见 `IMPLEMENTATION_PLAN.md`（8 阶段，全部完成）。
