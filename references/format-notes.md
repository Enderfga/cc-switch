# 格式核实记录（2026-09-12 起；agy 部分 2026-11-23）

核实版本：**Codex CLI 0.153.4**（源码 tag `rust-v0.153.4`）和 **Claude Code 2.1.269**（JS bundle
在 `~/.local/share/claude/versions/2.1.269` 里）。每条都注明了对照的代码位置。任一边升级后 resume 出问题，按这里逐项复查。

## Codex：写入（CC → Codex）

| 事实 | 代码位置 |
|---|---|
| `resume <id>` 先查 state DB；查不到就按文件名扫 `sessions/`，再用 `read_repair_rollout_path` 回填 DB。所以只需写对 rollout 文件，不用碰 sqlite | `rollout/src/list.rs` `find_thread_path_by_id_str_in_subdir` |
| 文件名 `sessions/YYYY/MM/DD/rollout-YYYY-MM-DDThh-mm-ss-<uuid>.jsonl`（本地时间），id 从文件名解析 | `rollout/src/list.rs`（`parse_timestamp_uuid_from_filename`、`find_thread_path_by_id_from_filenames`） |
| 每行格式 `{timestamp, ordinal?, type, payload}`，`type` 取值 session_meta / response_item / event_msg / compacted / turn_context …；`ordinal` 只有 paginated 模式需要，我们写 legacy 模式，不带 ordinal | `history/src/lib.rs` `RolloutLine`、`history/src/rollout_payload.rs`、`rollout/src/ordinal.rs` |
| SessionMeta 必填 id / timestamp / cwd / originator / cli_version；`source:"cli"` 才会出现在交互 picker 里；picker 按 `model_provider` 过滤；`base_instructions` 省略时回落到模型默认值 | `protocol/src/protocol.rs` `SessionMeta` |
| 条目布局照搬官方的外部会话导入（task_started → user_message 事件 + user response_item → agent_message 事件 + assistant response_item → … → token_count → task_complete）。官方导入只在 app-server 里用，CLI 调不到，而且会丢掉工具调用 | `external-agent-migration/src/sessions/export.rs` `rollout_items_from_messages`；`app-server/src/external_agent_migration/session_importer.rs` |
| UI 的对话轮次**只从 event 重建**；user 角色的 response_item 只在 hook prompt 时才会显示 | `app-server-protocol/src/protocol/thread_history.rs` `handle_response_item` |
| `<external_{key}>…</external_{key}>` 格式的 user 消息属于 `AdditionalContextUserFragment`：会发给模型（`for_prompt` 不过滤），但不算一轮用户输入 | `context-fragments/src/additional_context.rs`；`core/src/context_manager/history.rs` `is_user_turn_boundary` |
| 不写 turn_context 时 `reference_context_item` 为 NeverSet，下一轮会完整重新注入 AGENTS.md、环境等初始上下文 | `core/src/session/rollout_reconstruction.rs` |
| TokenUsage 的 5 个字段都是必填；resume 后上下文条读的是 `token_usage_record`，我们和官方导入一样不写，所以第一轮前显示 100% | `protocol/src/protocol.rs` `TokenUsage`、`percent_of_context_window_remaining` |
| 工具命令的环境里有 `CODEX_THREAD_ID` / `CODEX_SESSION_ID`；seatbelt 沙箱会设 `CODEX_SANDBOX=seatbelt`，并禁止执行 `ps` | `protocol/src/shell_environment.rs`；实测 |

## Codex：读取（Codex → CC）

- 真实的用户输入取自 `event_msg`：旧版是 `user_message`，0.153 起是 `item_completed` 且 `item.type == "UserMessage"`。
  user 角色的 response_item 里混着 AGENTS.md、environment_context、插件、技能列表等注入内容，不能直接当用户消息用。
- 助手文字取自 `response_item` 里 `message/assistant` 的 output_text；工具取自 `*_call` / `*_call_output`。
  code-mode 下 `custom_tool_call name=exec` 的输入是 JS 代码：只调用 `exec_command` 时抽出 `cmd`，否则原样保留。
- `compacted.replacement_history` 里的 `compaction.encrypted_content` 是加密的，拿不到摘要明文，
  所以直接用 rollout 里保留的完整原始条目重建（`protocol/src/models.rs` `ResponseItem::Compaction`）。
- `thread_rolled_back.num_turns` 表示撤回最后 N 轮，读取时同样撤回。

## Claude Code：写入（Codex → CC）

| 事实 | bundle 里的定位字符串 / 函数 |
|---|---|
| `--resume <uuid>` 依次查：当前 cwd 的项目目录 → worktree 项目目录 → 扫描全部 projects。所以从任何目录都能找到；`--resume <path.jsonl>` 也可以 | `No conversation found with session ID`、`qK(`、`projectsScan` |
| 项目目录名规则：`/[^a-zA-Z0-9]/g → "-"`（按 UTF-16 码元替换）；超过 200 字符时截到前 200 位，再接 `-` 和 `Math.abs(javaHash).toString(36)` | `replace(/[^a-zA-Z0-9]/g,"-")` 附近的 `pT(` 与 `t9(` |
| loader 只收带 uuid 的 user/assistant/attachment/system/progress 条目。leaf 取最后一条非 sidechain 条目（有 last-prompt.leafUuid 时以它为准），然后沿 parentUuid 回溯，遇到 compact boundary 的 `parentUuid:null` 停止 | `loadTranscriptFile`、`No valid conversation chain found` |
| `isMeta: true` 的 user 消息：界面不显示，但会发给模型 | 实测（隐藏工具块里的细节能被答出来） |
| resume 时恢复模型：从新到旧扫 assistant 消息，跳过 `model === "<synthetic>"` 的。写 Codex 的模型名会报 "could not be restored"，所以统一写 `<synthetic>`。实测这类消息照样发给了 API | `Session model ${…} could not be restored`、`"<synthetic>"` |
| `--resume` 的列表会读 `custom-title` / `ai-title`（`{type, aiTitle|customTitle, sessionId}`）作为标题 | `ai-title`、`custom-title` 分支 |
| 当前会话 id 在 `CLAUDE_CODE_SESSION_ID`；进程的 `comm` 是 `claude` | 实测 |

## Claude Code：读取（CC → Codex）

- 按 loader 的逻辑取有效链（当前模型实际能看到的那段）：从 leaf 沿 parentUuid 回溯到最近一次压缩边界，
  压缩摘要（`isCompactSummary`）作为开头的隐藏上下文。
- 真实用户输入包括：非 isMeta 的 user 文本，以及 `attachment.type == "queued_command"` 且 `origin.kind` 为 human 或缺省的条目
  （用户在 agent 忙时插进来的话，数量不少）。以下内容进隐藏上下文：`<task-notification>`、`<cross-session-message>`、
  peer 来源的 queued_command、`<bash-stdout>`、`<local-command-stdout>`。`<command-name>` 还原成 `/cmd args`。
- 同一次 API 回复的各个 block（thinking / text / tool_use）在文件里是分开的多行，按顺序合并即可。
- **2.1.269 不落盘轮次中间的助手文字**：在同一轮里跟工具调用一起写出的文字，终端上能看到，但 jsonl 里没有
  （`apiBlockIndex` 连续、没有缺口，说明是有意不存，不是解析漏了）；每轮最后的回复会落盘。CC 自己 resume 时也看不到这些文字，
  所以迁移结果和 CC 自己 resume 的效果一致。副作用是长轮次里可能完全没有文字边界，因此切步骤时还会每 8 次工具调用切一刀。

## 端到端验证（2026-09-12 实测通过）

- CC 会话 6560ea70 → Codex（隔离的 CODEX_HOME）：`codex exec resume` 能答出最初请求、根因和修法（`kill -9 90929`，
  来自工具块），并原样引用了一条工具命令；Codex TUI 渲染了历史，隐藏块不显示，结尾有迁移标记。
- Codex 会话 01a08137 → CC：`claude -p --resume` 答对了交付物和工具命令；只出现在 assistant 文字里的
  "9 月 22 日"也答出来了（说明 `<synthetic>` 消息被发给了模型）；CC TUI 渲染正常，没有模型恢复警告。
- 往返 CC → Codex → CC：原 CC 工具输出里的 PID 90929 → 29128 等细节都保留下来，模型能说清三段迁移链。
- `--launch tmux`：`zsh -ic 'cx resume <id>'` 展开成 `codex --dangerously-bypass-approvals-and-sandbox resume <id>`，
  非默认 home 通过 `tmux new-session -e` 传进去。
- 在 Codex seatbelt 沙箱里执行 `switch`：能正确判断出 Codex → CC 方向（`CODEX_SANDBOX` 优先）。

## CC 登录凭据与 CLAUDE_CONFIG_DIR（2026-10-31 核实，CC 2.1.316）

macOS 钥匙串条目名由 `K2()` 生成：`Claude Code${OAUTH_FILE_SUFFIX}-credentials`，只要设置了
`CLAUDE_CONFIG_DIR`（且没设 `CLAUDE_SECURESTORAGE_CONFIG_DIR`），就追加 `-<sha256(目录)[:8]>`。
所以 `CLAUDE_CONFIG_DIR=~/.claude` 和不设是两个登录身份。拉起默认 home 时必须 `unset`，不能 export 默认值。

## Antigravity (agy)：读取（agy → CC / Codex）（2026-11-23 核实，agy 1.5.14）

| 事实 | 依据 |
|---|---|
| 每个会话是 `~/.gemini/antigravity-cli/conversations/<id>.db`（SQLite，WAL 模式）。`steps(idx, step_type, status, step_payload, …)`，`step_payload` 是序列化的 `gemini_coder.Step` | `.schema`；`type.googleapis.com/gemini_coder.Step` 出现在 payload 里 |
| 字段号取自 agy 二进制里编译进去的 FileDescriptorProto（Go protobuf 的 rawDesc）：在二进制里找 `\x0a<长度>third_party/gemini_coder/proto/trajectory.proto` 这类串，从那里按 FileDescriptorProto 解析，用 `google.protobuf.descriptor_pb2` 打印 `Step`、`CortexStep*`、`ChatToolCall` 等消息 | 用到的 proto：`third_party/gemini_coder/proto/trajectory.proto`、`third_party/jetski/cortex_pb/cortex.proto`、`third_party/jetski/codeium_common_pb/codeium_common.proto` |
| 字段号实际上不会变：agy 自己要能恢复旧会话，存储格式必须向后兼容 | — |
| Step：1 type、4 status、5 metadata；oneof payload 随 type：14 USER_INPUT→19，15 PLANNER_RESPONSE→20，132 GENERIC（所有工具结果）→140，101 SYSTEM_MESSAGE→114，23 CHECKPOINT→30，98 CONVERSATION_HISTORY→111，17 ERROR_MESSAGE→24。全机 165 个会话里只出现过这 7 种 | `CortexStepType` 枚举；全量统计 |
| status：2 RUNNING、3 DONE、4 INVALID（跳过）、5 CLEARED、6 CANCELED、7 ERROR、12 INTERRUPTED | `CortexStepStatus` |
| metadata：1 created_at（Timestamp {1 秒, 2 纳秒}）、3 source（2 MODEL、3 USER_IMPLICIT、4 USER_EXPLICIT、5 SYSTEM）、4 tool_call（ChatToolCall {1 id, 2 name, 3 arguments_json}） | `CortexStepMetadata` |
| USER_INPUT：2 user_response；3 items（TextOrScopeItem {1 text \| 2 scope item}）；5 images；9 media；12 user_config，其中 12 是 workspace 的 file:// URI | `CortexStepUserInput` |
| PLANNER_RESPONSE：1 response、8 modified_response、3 thinking（不迁）、7 tool_calls | `CortexStepPlannerResponse` |
| GENERIC：工具名/参数在 metadata.tool_call；140.2 = GenericStepResult {1 result（模型看到的输出）, 7 full_output_uri（brain 下的 output.txt）} | `CortexStepGeneric`、`GenericStepResult` |
| CHECKPOINT = agy 的上下文压缩：30.5 session_summary、30.12 包含到第几步。之前的步骤被标成 CLEARED：用户消息只剩 items 里的文本，planner 的 tool_calls 和工具输出被清掉，回复文字还在 | 实测 eae6cdc8（357 步、5 个检查点） |
| SYSTEM_MESSAGE：114.1 message、114.3 event_type（`task_notification`、`*_reminder` 等） | 实测 |
| 标题 / 工作目录 / 最后活动时间看 `conversation_summaries.db`（title、preview、workspace_uris = JSON 数组、last_modified_time、nesting_depth > 0 是子 agent）。会话库文件的 mtime 会被批量改写（11-23 03:47 全部被改过一次），不能拿来排序 | `.schema`；实测 |
| `brain/<id>/.system_generated/logs/transcript_full.jsonl` 是 agy 自己导出的可读记录，但常常缺最后的步骤（164 个会话里有 18 个比数据库少，正好缺最新的回复或报错），所以只在说明里作为"可 grep 的副本"提供，不当数据源 | 全量比对 |
| 读法：`sqlite3` 以 `file:...?mode=ro` 打开；WAL 读者不阻塞 agy 写入；只读打开失败时复制 db + wal 再读 | — |

## Antigravity (agy)：写入（CC / Codex → agy）（2026-12-06 升级核实，agy 1.5.25 / CC 2.1.337）

- 不生成原生会话。回放写成一段文本：首行 `# 会话主题：<title>` + `<external_handoff_note>`（带"迁移编号"）+ 可选 `<external_handoff_project_context>`（CC → agy 自动桥接当前目录 `CLAUDE.md` 与 Claude `MEMORY.md`，因 agy 只自动加载 `GEMINI.md` / `AGENTS.md`）+ 行首的 `<external_handoff_history>` 块 + 结尾标记 + 结构化接管确认提示（3–5 行概括项目/进展/待办，不调工具）。
- **标题修复**：早期首条消息以 `<external_handoff_note>` 开头、以"请先用一两句话确认已经接上"结尾时，agy 的标题生成模型会直接回答尾句，导致所有迁移会话在 `conversation_summaries.db` 与 Nexus Fleet 里都变成"收到，已接管会话。请指示。"。现在：① 首行加 `# 会话主题：<title>`（自动过滤 `/model` 或过短的无效旧标题，回退为目录名）并改写尾句，agy 自动标题即准确；② **默认不再自动往窗口里发 `/rename`**（此前默认发 `/rename` 既会在界面弹出 `> /rename`，还会把 CC 几周前的过期 `ai-title` 如 `[cc] Chrome 浏览器访问权限`、`[cc] /model` 套到新会话上），仅当用户显式传 `--name` 且 agy 真正完成最终文字回复并空闲后才执行 `/rename`。
- **完成判定与忙态检测修复（2026-12-08）**：`agy_handoff_conversation` 改为要求 `PLANNER_RESPONSE` 无 `tool_calls` 且含非空文字才算接上（防止模型中途调工具时提前判定完成）；`BUSY_RE` 增加 agy 1.5.25 自定义 `statusLine` 下隐藏 `esc to cancel` 后的盲文旋转指示符 `[⠋-⠏]\s+\S`。
- **`workspace_uris` 修复**：`agy --prompt-interactive` 不带 `--add-dir` 时会把 `conversation_summaries.db` 里的 `workspace_uris` 留空（导致 `list --cwd` 和后续切出找不到目录）；实测加上 `--add-dir <cwd>` 后 `workspace_uris` 立即正常落盘为 `["file://<cwd>"]`。
- **预算与 `ARG_MAX` 护栏**：agy 运行 1M 上下文的 Gemini 4，默认预算提至 120k tokens。macOS `ARG_MAX` 为 1 MiB（实测单参数 800 KB 可行，无 Linux 128 KB `MAX_ARG_STRLEN` 限制）；脚本设 650 KB 硬上限，超出时自动将完整回放落盘为 `~/.cache/cc-switch/agy-archive-*.md`（保留 7 天），内联消息缩回安全体积并附路径供 `read_file`。
- **CC 2.1.337 读取改进**：
  - 大文件（>8 MB，如 800 MB 长会话）从尾部按 8 MB → 32 MB → 128 MB 递增扫描，直到链回溯到 `parentUuid:null`；783 MB 会话加载从 ~10 秒降到 ~0.3 秒。
  - `cwd` 取有效链上最新的 `cwd`（不再卡在文件首行旧目录）；休眠记录 `--from <名>` 优先采用休眠清单里的 `cwd`。
  - 允许压缩后 0 轮（仅 `preamble` 压缩摘要）会话迁移；CC → agy 遇到压缩后 0 轮时默认沿 `compact_boundary.logicalParentUuid` 跨一级回溯，同时保留最新压缩摘要与压缩前轮次。
  - `isApiErrorMessage: true`（如分类器拦截）不作为助手回复回放，改写为上下文注记。
- 核实看会话库：新出现的 `.db` 里第一条 USER_INPUT 带本次迁移编号，且其后有 status=DONE 的 PLANNER_RESPONSE；若出现 `AGY_ERROR` 步骤或屏幕出现未登录/配额报错则立即早停失败，不再等满 150 秒。
- agy 的信任记录在 `~/.gemini/antigravity-cli/settings.json` 的 `trustedWorkspaces`，按精确路径（`/Users/you` 已信任不代表子目录信任），
  新目录会弹 "Do you trust the contents of this project?"，默认高亮 Yes。实测框还停在界面上时，第一条消息已经处理完、回复已写进会话库，所以核实要同时看界面上没有这个框。
- 再从 agy 转出去时，第一条消息允许以 `# 会话主题：...` 开头；`<external_handoff_history>` 块原样作为携带上下文，旧说明与 `<external_handoff_project_context>` 均丢弃（避免切回 CC 时重复叠加）。提取时必须按行首锚定。
- `agy_open` 改为上下文管理器：只读回退复制时同步带 `-wal` / `-shm`，退出自动删除临时目录。
- agy 给它执行的命令设 `ANTIGRAVITY_CONVERSATION_ID`（还有 `ANTIGRAVITY_TRAJECTORY_ID`、`ANTIGRAVITY_AGENT` 等），进程名是 `agy`，命令直接挂在 agy 进程下。
- 界面：忙时左下角 `esc to cancel`，空闲 `? for shortcuts` 或自定义 statusLine；长命令会被移到后台任务（footer 显示 `1 task(s)`）。

## 端到端验证（2026-11-23 实测通过）

- CC 合成会话 → agy（tmux，`ca`）：agy 第一句回复就复述出端口、模式、暗号和"下一步改 9000"；之后让它跑命令再问，答案仍对。
- 该 agy 会话 → CC：`claude -p --resume` 三问全对（暗号、端口、agy 里最后执行的 `sleep 25`）；→ Codex：`codex exec resume` 同样全对。
- 在 agy 窗口里执行 `switch --launch tmux`：识别为 agy、切回 CC 核实通过，原 agy 窗口自动关闭。
- 在 CC 窗口里执行 `switch --to agy --launch tmux --target-cwd <新目录>`：信任框被自动确认，agy 接上，原 CC 窗口自动关闭。
  这一步发现并修了一个问题：新 agy 进程的命令行参数里有整段历史（提到原会话名），被当成"指向原窗口的依赖"而阻止关窗；现在排除目标会话自己的进程树。
- `agy --dangerously-skip-permissions --conversation <id> -p "…"` 可以做无界面探针。
