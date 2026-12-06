## 长命令和等待（lt）

1. 可能超过 1 分钟的命令，一律用 `python <lt>/lt.py run --timeout <上限> --name <名字> --note "<工单/子项>" -- <命令>`。上限按预期耗时的 2–3 倍给，UE 这类输出多的加 `--quiet`。
2. 命令失败或超时，先读 lt 打印的回执和"下一步"，改了原因再重试；同一个问题最多重试 3 次，然后停下报告。
3. 等一件几分钟内会发生的事（文件出现、日志出现某行、进程结束），用一次 `lt watch --max <≤30m> <条件>`，不要反复调用 sleep 或 wait。
4. 等超过 30 分钟的事（自然事件、明天、某个截止时间），用 `lt wait-until --at/--in ... --task ... --resume "<醒来做什么>"`，然后结束本轮，写"本轮完成 X，下一步 Y，已登记 <时间> 唤醒"。不准在对话里守着等。`--resume` 要写得能独立执行：醒来的可能是一个看不到本轮对话的新会话。
   在采用 queue 投递的工作区，登记时在实际调用里显式写入字面量 `--id <唯一ID>`，方便宿主核对登记调用及对应输出。
5. 接手别人的任务时，先跑 `lt last -n 5` 和 `lt wakes`，看清上一轮停在哪、全局有没有未触发的唤醒。只看当前目录时用 `lt wakes --here`。
6. 需要等外部事件时，用 lt wait-until --register runner 登记唤醒，然后结束本轮。登记失败并提示目录未被监视时，不要改用其他方式自己等，在回执里写明请主人运行提示中的命令。

7. 开始一个预计超过 30 分钟、要分几轮做的任务时，先运行 `lt task start`；做完运行 `lt task done`。中途真需要主人决定时，写“需要主人决定：<问题>”再结束本轮。 `lt task start` 后过一两分钟运行 `lt task show --id <ID>` 确认已登记；被拒时照提示改写法重新声明，不要换 ID 硬试超过 3 次。 lt 命令单独运行，不要在前面加编码设置，lt 自己会处理中文输出。收到 `[lt 登记未生效` 时，照它说的重新运行一次。
8. 你是监工时，只汇报和追问，不替干活的会话做事，不改项目文件。

## 各代理读取的项目指令

| 代理 | 指令文件名和位置 | 依据 |
| --- | --- | --- |
| Codex | 从项目根到当前工作目录逐级查找。每级优先 `AGENTS.override.md`，其次 `AGENTS.md`，再查配置中的 `project_doc_fallback_filenames`，取首个非空文件。找不到项目根时只查当前目录。 | 2026-11-30，HTTP 200。“it checks for `AGENTS.override.md`, then `AGENTS.md`, then any fallback names” [OpenAI 官方指南](https://learn.chatgpt.com/docs/agent-configuration/agents-md#how-codex-discovers-guidance) |
| Google Antigravity（`agy`） | 从 `agy` 启动目录向上查到仓库根。每级可用 `AGENTS.md`、`GEMINI.md`、`.agents/AGENTS.md`、`.agents/GEMINI.md` 或 `.agents/rules/*.md`，也兼容旧路径 `.agent/rules/*.md`。模块化规则需声明有效的 YAML `trigger`。 | 2026-11-30，HTTP 200。“Workspace and directory rules: `AGENTS.md`, `GEMINI.md`, or `.agents/rules/*.md`” [Google Antigravity Rules](https://antigravity.google/docs/rules/#directory-scoped-rules) |
| DeepSeek Harness | 默认 `dsh-base` 配置从项目根（默认以 `.git` 标记）到会话工作目录逐级加载 `AGENTS.md` 和 `CLAUDE.md`，再加载相应的本地覆盖文件 `AGENTS.local.md` 和 `CLAUDE.local.md`。配置可更换候选文件名或停用指令插件。 | 2026-11-30，HTTP 200。“`AGENTS.md` and `CLAUDE.md` are the base candidates” [DeepSeek 官方指令插件文档](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/context/agent-instructions/README.md#use-this-package) |
| Grok Build | 启动加载要求目录受信任。Git 项目从仓库根到当前目录逐级查找 `Agents.md`、`Claude.md`、`CLAUDE.md`、`CLAUDE.local.md`、`AGENT.md`、`AGENTS.md` 和 `.grok/rules/*.md`。兼容设置可加入 `.claude/CLAUDE*.md`、`.claude/rules/*.md` 和 `.cursor/rules/*.md`。找不到 Git 仓库时，启动阶段只查当前目录的项目规则。 | 2026-11-30，HTTP 200。“a folder that contains both `AGENTS.md` and `CLAUDE.md` contributes both” [xAI Grok Build 官方用户指南](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/12-project-rules.md#supported-file-names) |
