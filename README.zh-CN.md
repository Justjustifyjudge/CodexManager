# CodexManager

简体中文 · [English](README.md)

人在回路的 Codex 监督器：稀疏方向树、可回滚快照、低资源对话与执行轨迹。

![ManagerAgent 人机对话界面](docs/ui-preview.png)

一套轻量级、可自托管的 Codex 长会话监督层。人掌握绝对方向权，可配置的裁判 LLM 在明确的自治边界内行使托管判断力，Manager 负责维护版本化的方向环境树、上下文编译、人机交互与静态看板，并把每一步操作对人可见。

## 核心特性

- **方向环境树**：稀疏开枝（仅「关键节点 ∧ 互斥方向」同时成立才分支）、不可变父快照、经校验的回滚点（绝不执行 `git reset --hard`）、活跃枝上限 2。
- **人掌方向的自治分级**：A0–A3 边界、在线绝对覆盖、离线临时自治标记 `pending_human_review`、A3 红线即使离线也硬拦。
- **在线裁判链路与动作可见**：自然语言指令即时交由裁判 LLM 输出结构化 JSON 决策与自然语言回复；每次工具调用、决策、派发与结果写入 `action_trace.jsonl`，在对话中以可折叠步骤卡呈现。
- **排队、置顶、强制递交**：常驻空闲的 Codex CLI 不会阻塞监督；模型真忙时消息进入排队且不写裁判上下文，可显式「置顶」或「强制递交会话」——后者是人工授权例外，会并发派发独立的新 Codex 会话，绝不 kill 或抢占现有进程。
- **`/init` 基线初始化**：经白名单只读工具读取本地项目文档与 git 历史，生成基线事实与按阶段串联的初始方向树，并把 `current_node` 对齐到最新已确立阶段。
- **中英双语低资源 Web UI**：顶栏 `中文 / EN` 一键切换（`?lang=zh|en`），覆盖对话界面、状态标签、执行步骤、排队操作与 Manager 提示；单线程、token 保护、默认仅绑定 `127.0.0.1:8792`，按字节 offset 增量读取会话，无 SSE 与常驻看板服务；Manager 渲染静态多视图看板（总览 / 方向树 / 方案验收 / 运行治理），方向树页以真实层级呈现，并可展开查看每个节点的工作明细。
- **上下文隔离**：磁盘四层（H / T / E / L0–L3）、32k 编译视图、三级 compact；写人机会话时间线绝不写裁判 LLM 上下文。

## 快速开始

环境要求：Python 3.10+、[Codex CLI](https://github.com/openai/codex)，以及一个 OpenAI 兼容的 chat-completions 接口作为裁判 LLM。

```bash
git clone https://github.com/Justjustifyjudge/CodexManager.git
cd CodexManager
cp config.example.json config.json
# 编辑 config.json：填写 ds1214.url、ds1214.api_key、ds1214.model 与工作区路径

# 可选：先运行隔离单元测试
python -m unittest discover -s tests -p "test_*.py"

# 启动 Manager 常驻主循环与轻量在线输入框
./start.sh
```

打开 `http://127.0.0.1:8792/` 与 Manager 对话，或访问 `http://127.0.0.1:8792/dashboard/tree.html` 查看方向树。如需远程访问，建议通过 SSH 端口转发而非直接监听公网：

```bash
ssh -N -L 127.0.0.1:8792:127.0.0.1:8792 user@example.com
```

使用 `./stop.sh` 停止两个服务。

## 首次使用

在对话界面输入 `/init`（或点击快捷指令 `/init`）。Manager 会只读盘点 `direction_tree.repo_root` 下的文档与 git 历史，写入基线事实、串联初始节点并冻结不可变快照，然后把 `current_node` 对齐到最新阶段。方向树看板中展开任意节点，可查看该节点的执行步骤、人机会话、关联方案与 Codex 派发。

## 命令

| 命令 | 作用 |
|---|---|
| `/init [--force]` | 读取本地文件建立基线事实与初始方向树（幂等） |
| `/override <方向>` | 绝对方向覆盖，作废冲突提案 |
| `/confirm <review_id>` | 确认离线临时分支 |
| `/rollback <node_id>` | 将治理视角回滚到某快照（不执行 git reset） |
| `/presence online\|offline` | 设置人在场状态 |
| `/pause`、`/resume` | 暂停 / 恢复周期 |
| `/tree`、`/status`、`/dashboard`、`/cycle`、`/help` | 查看状态、重绘看板、手动触发一轮周期 |

CLI 参数：`--daemon`、`--input-box`、`--drain-inbox`、`--force-seq N`、`--init`、`--once`、`--dry-run`、`--render-dashboard`、`--align-tree`、`--migrate-conversation`、`--backfill-conversation`、`--conversation`、`--doctor`、`--budget`、`--inspect`、`--rollback`。

## 架构

完整设计、自治模型、上下文分层与 I0–I24 不变量见 [docs/DESIGN.md](docs/DESIGN.md)。

```
input_server.py (127.0.0.1, token) --入队--> inbox/*.jsonl
        |                                        |
        +-- 短命 cli.py --drain-inbox <-----------+
                       |
              commands.py / online_turn.py / init_command.py
                       |
        +--------------+--------------+
        |                             |
 kernel.py (周期主循环)        action_trace.jsonl / conversation.jsonl
        |                             |
 direction_tree.py             dashboard_render.py (静态站点)
 context_manager.py / policy.py / tools.py (只读) / progress_ledger.py
```

## 安全说明

- 切勿提交 `config.json`、`ui_token.txt`、运行态 JSONL、生成看板与日志；参见 `.gitignore`。
- Web UI 仅绑定回环地址并需要生成的 token；远程访问请走 SSH 隧道而非公开端口。
- 只读工具采用白名单（`list_*`、`read_*`、`search_*`、`get_*`），受 `project_roots` 路径守卫、脱敏、长度上限与全量审计约束；不提供任何写工具。

## 许可证

本项目基于 [MIT 许可证](LICENSE) 开源。
