# 格式核实记录（2026-09-12）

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

- Claude Code → Codex（隔离的 CODEX_HOME）：无界面 resume 能回答历史中的请求和工具细节；TUI 渲染历史及迁移标记，隐藏块不显示。
- Codex → Claude Code：无界面 resume 能回答历史中的交付物、工具命令和助手文字细节；TUI 渲染正常，没有模型恢复警告。
- 往返 Claude Code → Codex → Claude Code：工具输出细节继续保留。
- `--launch tmux`：非默认 home 通过 `tmux new-session -e` 传入；启动命令取决于用户配置。
- 在 Codex seatbelt 沙箱里执行 `switch`：能正确判断出 Codex → CC 方向（`CODEX_SANDBOX` 优先）。
