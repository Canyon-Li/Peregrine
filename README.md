# Peregrine

<!-- TODO: 仓库发布后补充 CI badge（把 <OWNER>/<REPO> 替换为实际仓库地址）：
[![CI](https://github.com/<OWNER>/<REPO>/actions/workflows/ci.yml/badge.svg)](https://github.com/<OWNER>/<REPO>/actions/workflows/ci.yml)
-->

![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![Node.js](https://img.shields.io/badge/Node.js-22-339933?logo=nodedotjs&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-yellow)

本地优先的对话式 Agent 工作台。

<!-- TODO: 放一张运行中的界面截图（对话 + 任务可视化），替换下面这行占位：
![Peregrine 界面截图](docs/screenshot.png)
-->

后端是一套完整的 Agent 运行时，前端提供对话、任务可视化与设置界面，二者通过
WebSocket RPC 通信。数据全部落在本地（SQLite + `.peregrine/` 目录），不依赖外部托管服务。

## 功能特性

- **工具系统与权限门控**
  - 内置 7 个工具：时间查询、文件读写与递归列目录（限定 workspace 内，防路径逃逸）、
    Shell 命令、HTTP 请求（默认拒绝解析到内网 / 回环地址的主机）、网页搜索
  - 权限三档：`allow` 直接执行 / `ask` 人工审批 / `deny` 拒绝且对模型不可见；
    无规则命中时默认 `ask`，多条规则命中时 `deny` 优先
  - 批准可选作用范围（本次 / 本 Run / 本会话），生成的放行规则强制「参数完全相同」
    才命中，不会放大既有权限
  - PLAN 模式只放行只读工具，执行层硬阻断写入类操作
  - MCP stdio Server 经 `.peregrine/mcp.json` 配置接入；远端工具延迟注册、按需激活，
    单个 Server 启动失败不影响其他
- **审批门控**
  - 审批请求持久化为 PENDING 记录，Web 断线不会自动放行；`approve` / `deny`
    在事务内执行、只能生效一次
  - Run 取消时批量取消其未决审批；Host 重启后清理无对应 Run 的孤儿记录
- **两层上下文管理**
  - 消息按对话块 / 工具轮分块，压缩以块为原子单位，不破坏工具调用协议；
    原始历史从不被修改
  - 第一层 · 工具轮压缩：每轮核算工具结果 token，超预算时先截短旧结果（保留首尾），
    仍不足则成组移除最旧工具轮；最近 2 个工具轮始终完整保留
  - 第二层 · 滚动摘要：对话超过触发线（默认输入预算的 80%）或未摘要块数超限时，
    用七字段结构化摘要（当前目标 / 用户约束 / 关键决定 / 已完成工作 / 当前状态 /
    未完成事项 / 重要事实）替代早期对话
  - 每次压缩产出结构化统计（压缩阶段、节省的 token 数），供前端「上下文透视」展示
- **长期记忆**
  - Core Memory（`CORE.md`，稳定信息，每次运行注入系统提示）+ Ordinary Memory
    （单条 Markdown 记忆，active / archived 生命周期）+ INDEX 投影
    （单行召回线索，由运行时自动重建）
  - 不用 SQLite / Embedding / 向量检索；模型经专用工具读写，运行时每轮注入
    Core、INDEX 与记忆策略
  - Run 结束后后台 Reflection 决定「恰好一个」记忆增量，确定性门控自动跳过
    寒暄等无长期价值场景
  - 容量维护：active 超上限（默认 25 条）时按访问热度选候选，独立小模型只做
    archive / defer 决策；归档可恢复、非删除
- **技能沉淀与审核**
  - 兼容 Agent Skills 的 `SKILL.md` 格式（YAML front matter + scripts / references
    资源），user 与 project 双层目录，同名项目层覆盖个人层
  - 渐进披露：目录只注入 name + description（独立 token 预算）；`skill_read`
    激活后完整指令逐步重新注入，不受上下文压缩影响
  - 技能学习两阶段：每累计 20 个 Completed Task 做一次聚类挖掘；命中聚类再基于
    Run Trace 中该任务的工具调用锚点做过程蒸馏
  - 候选默认 pending，`accept` 后才生成正式技能；Web 端支持技能安装 / 启停 /
    删除与 GitHub 导入
- **任务与运行生命周期**
  - Run 状态机：PENDING → RUNNING → COMPLETED / FAILED / CANCELLED / INTERRUPTED；
    中断后 `recover` 基于检查点创建新 Run 续跑
  - 检查点在每个模型请求与工具边界落盘；恢复时未决工具标注「结果不确定，
    重试前先验证」
  - Run 预算三级水位：WARNING（提示后继续）→ FINALIZING（只暴露交付工具并
    限制输出）→ EXCEEDED（终止 Run），token 与模型调用次数双约束
  - Task 独立于对话持久化（目标 / 约束 / 步骤 / 关键事实，revision 乐观锁），
    不因对话压缩丢失；PLAN 模式产出的计划经人工确认后落为任务
- **定时调度**
  - 三种触发：单次（ISO8601，带时区）、固定间隔、五段 CRON；时区用 IANA 名，
    重启后恢复全部调度
  - 到点向会话投递 prompt 启动一次 Run，触发来源结构化记录，与手动输入共用
    同一条执行链
  - 模型可用 `automation_create` 工具把「明早九点提醒我」转成结构化调度，
    时间合法性全在工具层校验
- **交付物与可观测**
  - Artifact：Agent 经 `artifact_publish` 显式发布的不可变交付物（file / url），
    file 类型流式复制进受管目录并计算 sha256，经只读端点提供下载
  - Trace：SQLite 记录 Run 摘要与完整事件流（模型调用、工具、审批、压缩、记忆、
    预算），并聚合分路用量（主 Agent / 上下文摘要 / 记忆反思 / 容量维护 / 总计）
- **评测框架**
  - 离线 pytest 回归（不调真实模型，CI 全量运行）
  - 可选真实模型 Eval：显式运行，覆盖 Agent Runtime / Memory / Skill Learning
    场景（Eval V1 已冻结，V2 规划中）
- **Web 工作台**
  - 对话页：会话管理、实时 Agent 轮次、思考过程与最终答案分离展示、审批卡、
    计划确认卡、当前任务条
  - 运行详情：逐事件时间线（按模型 / 工具 / 审批 / 记忆过滤）、上下文透视
    （压缩前后 token 对比）、用量与预算状态
  - 领域页：审批队列、按日期分组的交付物、记忆浏览（Core / active / archived）、
    自动化管理
  - 设置页：Provider / 模型配置与连接测试、技能与 MCP Server 的结构化管理及导入

## 架构

```text
web/（React + Zustand + TanStack Query）
        ⇅  WebSocket RPC
backend/（FastAPI + openai-agents 运行时）
        ⇅
本地数据：SQLite（aiosqlite） + .peregrine/（记忆、技能、MCP 配置等）
```

## 目录结构

```text
peregrine/
├── backend/                # Python Agent 运行时
│   ├── app/
│   │   ├── agent/          # Agent 运行时与工具调用
│   │   ├── approval/       # 工具审批门控
│   │   ├── context/        # 两层上下文管理与压缩
│   │   ├── memory/         # 长期记忆与容量维护
│   │   ├── tools/          # 内置工具、权限策略与网页搜索
│   │   ├── skills/         # 技能解析与审核
│   │   ├── run/ · task/    # 运行与任务生命周期
│   │   ├── automation/     # 定时调度
│   │   └── server/         # FastAPI 服务与 WebSocket RPC
│   └── tests/              # 测试（见 backend/tests/README.md）
└── web/                    # Vite + React + TypeScript 前端
```

（`app/` 下还有 checkpoint、artifact、mcp、conversation、extensions、trace 等子包，见 [backend/app/](backend/app/)。）

## 快速开始

### 前置要求

- Python 3.12+
- Node 22

### 后端

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m app.server --provider deepseek
```

服务默认监听 `127.0.0.1:8000`。API Key 放在 `backend/.env`（参考
[backend/.env.example](backend/.env.example)，该文件不入库）；配置了多个 Provider 时必须用
`--provider` 指定一个。`python -m app` 可启动终端 CLI 或完成首次模型设置。

### 前端

```bash
cd web
npm install
npm run dev
```

开发服务器监听 `127.0.0.1:5173`，默认连接 `127.0.0.1:8000` 的后端。

## 配置

所有配置通过 `backend/.env` 管理，完整项与默认值见
[backend/.env.example](backend/.env.example)。主要配置组：

| 配置组 | 关键项 | 说明 |
| --- | --- | --- |
| 模型 Provider | `MODEL_DEFAULT_PROVIDER`、`*_API_KEY`、`*_MODEL` | 支持多 Provider；配置多个时启动必须 `--provider` 指定 |
| 网页搜索 | `SEARCH_PROVIDER`、`TAVILY_API_KEY` | `auto` 时有 `TAVILY_API_KEY` 用 Tavily，否则 DuckDuckGo |
| MCP | `.peregrine/mcp.json` | stdio Server 配置；无配置文件则不启动，CLI 可用 `--mcp-config` 覆盖 |
| 长期记忆 | `MEMORY_REFLECTION_*`、`MEMORY_MAINTENANCE_*` | 文件型记忆，位于 `.peregrine/memory/` |
| Run 预算 | `RUN_BUDGET_*` | 单次 Run 的 Main Agent 累计 token / 调用数预算 |
| 上下文预算 | `CONTEXT_*` | 两层上下文的触发 / 目标比例与工具结果截短 |
| 技能学习 | `SKILL_LEARNING_*` | 从 Completed Task 提炼技能候选（需人工评审） |

## 测试与检查

```bash
cd backend
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
python -m ruff check .
python -m compileall -q app tests
```

前端：`npm test`、`npm run typecheck`、`npm run build`。CI 在 ubuntu 上运行以上全部步骤。

测试目录的组织方式（离线测试 / fixtures / 冻结的 Eval V1）见
[backend/tests/README.md](backend/tests/README.md)。

## 贡献

- 提交信息使用中文 Conventional Commits（如 `fix(tools): ...`）
- 提交前运行与 CI 相同的检查（见[测试与检查](#测试与检查)）
- 测试编写规范见 [backend/tests/README.md](backend/tests/README.md)

## 许可证

[MIT](LICENSE)
