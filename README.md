# lt · 长期任务辅助工具 v0.9.6

`lt` 为本地命令设置时限，登记远期唤醒，并给跨会话的长任务留出可查的状态。

## 安装与第一次运行

下载并解压源码，保留 `lt.py`、`lt_task_records.py` 和 `lt_task_runner.py` 在同一目录。需要 Python 3.9+，仅使用标准库。在该目录运行：

```sh
python lt.py --version
python lt.py run --timeout 5s -- python -c "print('hello')"
python lt.py last
```

命令按操作者指定的权限运行。计划任务和会话投递需要单独配置。只审计自己有权读取的本地记录，分享输出前先检查路径和内容。

[Happily Play 项目页](https://happilyplay.com/projects/lt)

| 命令 | 做什么 | 对应案例 |
|---|---|---|
| `lt run` | 给命令加时间上限，到点结束整棵进程树，写回执 | 诊断挂起的构建命令 |
| `lt last` | 看最近的回执。换会话接手时先跑这个 | 跨会话接续 |
| `lt watch` | 有界地等待一个文件、日志、进程或探测条件 | 用一次命令等待工单产物 |
| `lt wait-until`、`lt wakes` | 登记远期唤醒、列出登记状态 | 跨日接续 |
| `lt audit`、`lt events` | 体检代理日志、查看统一事件 | 长休眠、轮询及档位漏传 |

## 版本记录

- 0.1：加入有界命令执行、进程树回收和 Codex 日志审计。
- 0.2：加入 `watch`、远期唤醒和多代理日志审计。
- 0.3：全局保存唤醒记录，清理已完成的 Windows 计划任务，接入 DeepSeek Harness，修正审计规则和跨平台路径比较。
- 0.4：显示唤醒记录的实际路径与来源，支持严格 `LT_HOME`、自定义唤醒时限和消息文件。
- 0.5：宿主机 `runner` 扫描受信工作区并用注册的模板恢复 Codex 会话。

## 长任务与监工

主人在选定的工作区运行 `lt runner add <目录> --deliver queue --resume-cmd <queue模板> --tasks`。干活的聊天在项目根目录运行 `lt task start --id <任务ID> --goal "<目标>"`，完成时运行 `lt task done --id <任务ID> --summary "<结果>"`。可在同一项目另开聊天，运行 `lt supervise --task <任务ID>` 登记监工。用 `lt task show --id <任务ID>` 看进度，监工用 `lt nudge --task <任务ID> --id <追问ID> --message "<具体问题>"` 发起追问。登记时直接调用 Python，ID 使用字面量。登记后过一两分钟运行 `lt task show --id <任务ID>` 检查结果。被拒时按显示的原因和提示改写命令。已归档的任务仍可用同一命令查看摘要。

默认停滞观察和主人消息静默期均为 10 分钟，监工每 30 分钟检查一次。固定追问与监工追问共享 5 次额度，连续两次追问均无工具进展也会停止追问。

停顿事件排队后，下一次定期检查从该事件的排队时间起算，并等监工处理完停顿事件。同一任务已有追问在排队或干活会话正在处理该追问时，宿主会把重复追问记为 `superseded`。用 `lt task show` 可查询状态和原因，工作区的签名请求保留原文。同一扫描出现多条追问时按创建时间处理，至多投递一条。`superseded` 记录不占追问额度，也不产生通知。

7. 开始一个预计超过 30 分钟、要分几轮做的任务时，先运行 `lt task start`；做完运行 `lt task done`。中途真需要主人决定时，写“需要主人决定：<问题>”再结束本轮。 `lt task start` 后过一两分钟运行 `lt task show --id <ID>` 确认已登记；被拒时照提示改写法重新声明，不要换 ID 硬试超过 3 次。 lt 命令单独运行，不要在前面加编码设置，lt 自己会处理中文输出。收到 `[lt 登记未生效` 时，照它说的重新运行一次。
8. 你是监工时，只汇报和追问，不替干活的会话做事，不改项目文件。

## lt run

```bash
python lt.py run --timeout 10m --idle-timeout 3m --name ue-probe --note "V42 A/B 实拍" --evidence "shots/*.png" --quiet -- python probe.py
```

`--` 后面是原本要跑的命令。

| 参数 | 说明 |
|---|---|
| `--timeout` | 总时长上限，默认 `30m`。写法：`90s`、`10m`、`1h30m` |
| `--idle-timeout` | 连续这么久没有输出，就按挂起处理 |
| `--evidence` | 本次产出的证据文件（glob，可重复写）。回执记下本次新生成的文件 |
| `--quiet` | 不回显输出，只写日志；失败时打印末尾 10 行。UE 这类输出多的命令建议加 |
| `--note` | 写进回执的备注，例如工单号和子项 |
| `--on-fail` / `--on-ok` | 自己指定回执里的"下一步"；不写就自动生成 |
| `--keep-orphans` | 默认会收回命令结束后留下的后台进程；加这个参数则保留 |
| `--shell` | 需要管道、重定向时，通过系统 shell 运行 |

- 结束后在 stderr 打一段以 `[lt]` 开头的总结；回执和完整日志在 `./.lt/receipts/`，也可以用环境变量 `LT_RECEIPTS` 改位置。
- 退出码：成功或失败时沿用命令自己的退出码，超时或挂起 124，被中断 130，启动失败 127。
- 回执中的 `exit_code` 保留子命令的原始退出码，`lt_exit_code` 是 `lt` 的退出码。超时或中断收回调用时，`terminated_by_lt` 为 `true`。POSIX 信号退出另外记录 `signal`。
- 回执格式 `lt-receipt/1`，主要字段：`status`、`log_tail`、`last_evidence`、`next_step`、`tree`。运行中每 15 秒刷新一次；如果 lt 被强杀，回执会停在 `running`，`lt last` 会把它标成"已失联"。
- 进程树怎么管：
  - macOS / Linux 用独立进程组，先发 TERM，再发 KILL。子进程自己 `setsid` 的话就管不到。
  - Windows 用 Job Object，并设了 `KILL_ON_JOB_CLOSE`，lt 自己被强杀时整棵树也会结束。Job Object 失败时退回 `taskkill /T /F`。

## lt last

```bash
python lt.py last -n 5
```

## lt watch

```bash
python lt.py watch --max 10m --name check-evidence --file evidence.json
python lt.py watch --max 10m --log editor.log --match 'HARBOR_V41_DONE'
```

| 条件 | 满足时返回 0 |
| --- | --- |
| `--file PATH` | 文件存在 |
| `--changed PATH` | 文件的修改时间或大小较初始状态有变化 |
| `--log PATH --match REGEX` | 启动后新增的日志匹配正则 |
| `--pid N` | 进程已经退出 |
| `--probe CMD` | shell 命令返回 0 |

一次选一个条件。`--max` 最长 30 分钟。`--interval` 默认 5 秒，最短 1 秒。`--backoff` 将间隔逐次翻倍，上限 60 秒。探测进程归入受管进程树，`--probe-timeout` 默认 30 秒，还受本次剩余总时限约束。运行中静默，结束时打印一行并留下 `kind=watch` 的回执。未满足返回 124，参数错误返回 2，中断返回 130。

## lt wait-until

```bash
python lt.py wait-until --in 12h --task LT-02 --resume '读取上一次的回执' --register none
python lt.py wakes
python lt.py wake --cancel <id>
```

使用 `--at 2026-12-03T09:00+08:00` 或 `--in 12h` 指定时间。登记后立即返回，打印记录的绝对路径和 `LT_HOME` 来源。记录写入 `<LT_HOME>/wakes/`，默认 `~/.lt`。新 `lt-wake/2` 记录包含 `home` 与 `home_source`（`env` 或 `default`），旧记录仍可读取。设置 `LT_HOME_REQUIRED=1` 时，`wait-until` 要求显式设置 `LT_HOME`，否则退出码为 2。

`--register auto` 在 Windows 用计划任务，在 POSIX 输出待安装的 cron 行。也可显式选 `windows`、`cron` 或 `none`。调度器到点执行 `lt wake <id>`。有 `--on-wake CMD` 时，通过 `lt run` 执行并写入回执，可用 `--on-wake-timeout` 指定时限，默认 `10m`。Windows 任务限时比该值多 5 分钟，唤醒结束后任务自动删除。Windows 计划任务使用 Interactive，仅在用户登录时运行。

`--on-wake` 命令可读取 `LT_WAKE_ID`、`LT_WAKE_SESSION`（登记时的来源会话，缺失时为空），以及 `LT_WAKE_MESSAGE_FILE`。后者指向 UTF-8 文件，内含 `[定时唤醒 <id>] <resume 文本>`，命令结束后临时文件会删除。

`lt wakes` 先显示当前 `LT_HOME` 和来源，再列出全局及当前目录的记录。`--here` 仅显示当前目录的登记，`--json` 输出 JSON，`--prune` 清理已结束记录残留的计划任务。使用 `--json` 时，路径说明写到标准错误。当前位置按实际配置显示“执行器监视中”或“无执行器”。执行器的续会话失败后，列表显示退出码，详情见记录及回执。全局和旧记录同名时，在原目录用 `lt wake --legacy <id>` 选择旧版记录，取消时再加 `--cancel`。

## lt runner

主人在宿主机的 `~/.lt/runner.json` 中配置续会话模板，默认也可用环境变量 `LT_HOME` 选择独立的宿主配置目录。例子中的路径需改为本机绝对路径：

```json
{
  "default_resume_cmd": "default",
  "max_late": "24h",
  "templates": {
    "default": {
      "prefix": ["C:/Codex/codex.exe", "exec", "--json", "-c", "approval_policy=\"never\"", "-c", "windows.sandbox=\"mxc\"", "-c", "sandbox_mode=\"workspace-write\"", "-c", "sandbox_workspace_write.network_access=false"],
      "codex_home": "C:/Users/Example/.codex"
    }
  },
  "workspaces": {}
}
```

然后在宿主机一次性运行 `python lt.py runner add <工作区>` 和 `python lt.py runner install`。有多个模板时可用 `--resume-cmd <模板名>` 选择。`runner list` 查看目录，`runner remove <目录>` 取消监视。`runner status` 首行显示最近一次 tick，随后每行列出最近 24 小时内的一条失败、错过或拒绝记录。Windows 安装时优先使用同目录的 `pythonw.exe`，找不到时使用 `python.exe`；`runner status` 在标准错误中显示计划任务实际使用的程序。Windows 安装名为 `lt-runner` 的每分钟任务，使用 Interactive、Limited 和 IgnoreNew。宿主需保持登录，睡眠期间到点的记录在恢复后的 tick 处理。`runner uninstall` 删除本配置登记的任务。POSIX 输出供主人手动安装的 cron 行。

代理只在工作区执行 `python lt.py wait-until --register runner --in 40m --task <工单> --resume <动作>`，然后结束本轮。记录写在工作区 `.lt/wakes`，会话 ID 默认从 `CODEX_THREAD_ID` 或 `LT_SESSION` 取得，必要时可用 `--session`。会话 ID 须为小写的 8-4-4-4-12 UUID。未被监视时请在回执里请主人运行提示中的 `runner add`。迟到超过 `max_late` 的记录标为 `missed`。带 `on_wake` 或校验失败的普通记录标为 `rejected`，原因可在 `lt wakes` 查看。`--on-wake-timeout` 控制续会话时限，默认 10 分钟。

`--resume` 要写得能独立执行：醒来的可能是一个看不到本轮对话的新会话。

Windows 在续会话失败、错过唤醒或拒绝记录时提交系统通知。可以在 `runner status` 查同一事件。通知提交结果写入宿主 `runner-notifications.log`。在沙箱里，如果 `lt last` 无法确认宿主进程，回执视图显示「无法确认（可能在沙箱外运行）」，可以在宿主机复查。

若续会话返回活动写入冲突，执行器把记录标为 `blocked`。`lt wakes` 和 `lt runner status` 可查看次数、下次重试时间和截止时间。宿主 `runner.json` 支持下列配置，每个模板可覆盖同名全局值。

| 配置 | 默认值 | 作用 |
|---|---|---|
| `conflict_retry` | `5m` | 两次续会话尝试之间的间隔 |
| `conflict_wait` | `6h` | 从第一次写入冲突开始计算的等待时限 |
| `on_conflict` | `notify` | 到期标为 `failed` 并提醒。设为 `new_session` 时，用同一模板开新会话并把任务交代从 stdin 传入，成功后写入 `fallback_session` |

Windows 第一次冲突会弹出通知，后续冲突重试保持静默。到期放弃或成功进入新会话时会再次提醒。其他续会话失败保留原有行为。损坏记录的原文前 4 KB 编成 base64，存入宿主事件库 `runner-incidents.sqlite3` 的 `rejected_payloads` 表，工作区只保留 `rejected` 记录。

exec 路径单独采集 stderr 和 stdout。只有目标会话的启动冲突报错与失败退出同时出现，并且 stdout 未出现已经开始执行的证据，才能重试。全局或模板可设置 `conflict_max_attempts`，默认 100。达到次数上限或截止时间后按 `on_conflict` 处理。

### 选择 queue 投递

在宿主 `runner.json` 里配置一个模板，设置 `"mode": "queue"`、`"prefix": ["<codex 可执行文件的绝对路径>", "queue"]` 和绝对路径 `"codex_home"`。运行 `lt runner add <工作区> --deliver queue --resume-cmd <模板名>` 为指定工作区开启。已有工作区默认使用 exec 和固定沙箱。`runner list` 显示当前投递方式。

Windows 保留仍存在的模板路径。若失效的模板路径指向 WindowsApps 中的 Codex 桌面版，runner 会从应用包清单选择同发布者的最高可用版本，并在宿主缓存结果。`runner status` 的标准错误会显示模板路径及当前选择，queue 回执会记录两条路径。此过程保留原 `runner.json`。

长任务的 queue 命令确定未启动时，本次投递记为 `failed`。任务仍符合原投递条件时，后续 tick 会用同一消息再次尝试，总计最多三次。第三次仍未启动时，Windows 提交一次通知。已启动后的非零退出、超时或中断均沿用原先的长任务结果和处理方式。

queue 工作区登记唤醒时，须在实际执行的 `lt wait-until --register runner` 命令中显式写入字面量 `--id <唯一ID>`。登记输出 `lt-wake-sig/2` 的 SHA-256 签名，签名字段包含 `created_at`。待投递的 0.8.0 旧签名需要在原会话重新登记。执行器核对来源会话 rollout 中登记命令自己的输出，再用单一 `--message=` 参数投递。排队状态会从 `queuing` 进入 `queued`，看到来源会话的 queue 用户轮次后才标记为 `fired`。

宿主事件库在投递前持久记录唤醒的 queue 签名与尝试次数。确认非零退出的唤醒排队尝试最多执行四次。工作区的尝试次数用于显示。成功和结果未知的认领均保留，后续恢复旧记录会被拒绝。exec 认领按工作区、唤醒 ID 和 owner 持久化，只有一次有效的写入冲突才能授予下一次冲突重试。保留宿主事件库可延续重放防护。

通过来源核验的 queue 唤醒按原会话的权限执行。核验依赖来源 rollout 可供宿主读取，并受保护免受其他工作区进程改写。如果原会话自己被诱导登记恶意唤醒，核验仍会接受该会话的登记。该会话也可以当场执行同样的动作。

宿主配置应放在工作区外，沙箱只读。执行器拒绝记录里的 `on_wake`，只用宿主配置的参数数组并校验会话 ID。唤醒正文经 UTF-8 stdin 输入。每次续会话独立执行，退出码及回执在记录中可查，失败后不会自动重试。宿主可在 `runner.log` 查看 tick，回执保存在工作区 `.lt/receipts`。

## lt audit

```bash
python lt.py audit "%USERPROFILE%/.codex/sessions/2026/11/28"
python lt.py audit <file> --format auto --json --redact --tz +08:00
python lt.py events <file> --format auto --redact
python lt.py audit --list-formats
```

| 规则 | 什么时候报 |
|---|---|
| `LONG_SLEEP` | 单次休眠超过 300 秒，包括工具休眠，也包括命令里的 `sleep`、`Start-Sleep`、`timeout /t` |
| `SLEEP_CHAIN` | 连续多次长休眠，中间没有其他调用 |
| `POLL_BURST` | ≤1000 毫秒的 `wait` 累计 ≥10 次 |
| `SPAWN_NO_EFFORT` | 派子代理时指定了模型，却漏传该格式的推理档位参数 |
| `LONG_CALL` | 可判定时长的非派发调用超过 30 分钟才返回，或持续到日志观察点仍未返回 |
| `USER_INTERRUPT` | 用户发言打断了还在等待的调用（中） |
| `USER_NUDGE` | 命中追问用词通常为低。沉默达到 `--call-max` 或仍有长调用时升为中，带 `after_silence=true` |

- 阈值都可以用参数调，见 `python lt.py audit -h`。
- `--json` 输出机器可读结果。`--strict` 在有发现时返回 1。
- 报告时间默认为系统本地时区。`--tz` 可指定 UTC 偏移量。`--redact` 隐去正文、任务名、模型名、文件路径和任意自定义工具名。
- 自动识别 Codex、Antigravity、Grok Build 和 DeepSeek Harness，可用 `--format codex|agy|grok|deepseek` 明确指定。Grok 的 `events.jsonl` 可借同目录的 `chat_history.jsonl` 关联工具参数和有时间锚点的用户消息。
- DeepSeek Harness v4 的 `.jsonl.zstd` 按顺序使用 Python 3.14+ 的 `compression.zstd`、已安装的 `zstandard`、PATH 中现有的 `zstd`。无可用解压后端时返回 2。用 `--redact` 生成可交付审计，原日志保持只读。
- 使用 `--format mapping:<文件>` 加载 [字段映射配置](formats/example-mapping.json)。`lt events` 每行输出一个 `lt-event/1` 事件。

代理使用约定见 [AGENT-RULES.md](AGENT-RULES.md)。

## 测试

```bash
python -m unittest tests/test_lt.py -v
```

原版 14 项测试曾在 macOS 上全部通过。审计测试读取 `../evidence` 的资料包样本。缺少样本时，依赖样本的三项会跳过。

| 样本 | 期望结果 |
|---|---|
| 案例 01 | 4 次 12 小时休眠，醒来后 9.973 / 12.454 / 12.938 秒再睡，用户打断 1 次 |
| 工单 27 | 89 次 1000 毫秒的 `wait` |
| V25 | 3 个子代理漏传档位 |

LT-01 在 Windows 11 25H2、Python 3.11.9 上验证了三层进程树超时、强杀 `lt`、后台子进程回收、UTF-8 和 GBK 日志以及 Ctrl+C。Windows 专项自动测试有四项，可在 Windows PowerShell 中单独运行。

```powershell
$env:PYTHONUTF8 = '1'
python lt.py run --timeout 5m --name lt-windows-specialized -- python -m unittest tests.test_lt.WindowsJobTest -v
```

## 演示

```bash
python lt.py run --timeout 20s --idle-timeout 5s --quiet --name hang-demo -- python examples/hang_demo.py
```

直接运行 `examples/hang_demo.py` 会一直卡住，模拟的是无输出的进程挂起。用 lt 运行，5 秒没有输出就会结束整棵进程树，并留下带报错行的回执。
