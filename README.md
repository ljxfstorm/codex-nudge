# Codex Nudge

面向单账号 Linux 服务器的小工具：观测 Codex 额度窗口，并在显式开启后，以低消耗请求启动新的额度窗口。无需安装 Codex，也无需服务器上有浏览器。

默认只读。额度显示 100% 不会单独触发请求；工具先区分浮动 reset 和已启动窗口，再在发送前复查。推理结果不明时停止，重启不会补发。自动唤醒优先处理普通 5h 窗口，仅有普通周窗口时处理周窗口；可另行显式开启到期重置机会兑换，其影响的额度窗口由服务端决定。

这是独立社区项目，采用实验性的 Codex 兼容认证和后端协议，不会增加订阅额度。接口支持及适用条款见[兼容性说明](docs/compatibility.md)。许可证为 [MIT](LICENSE)。

## 获取仓库后运行

需要 Linux 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。在仓库根目录运行，uv 会管理 Python 3.10+、本地环境和锁定的依赖：

```sh
uv sync --locked
uv run --locked codex-nudge --help
```

也可以直接执行 `uv run --locked codex-nudge …`，首次运行会自动准备环境。首版发布源码和版本 tag，不要求用户下载 wheel/sdist 或安装全局 Python 包。

## 配置与登录

状态目录应由当前用户独占，并与其他工具分开。配置包含状态路径、client ID、发送开关和查询间隔，不含凭据。先创建默认只读配置，再登录：

```sh
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json --state-dir ~/.local/state/codex-nudge setup --client-id YOUR_COMPATIBILITY_CLIENT_ID
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json login
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json doctor --online
```

client ID 需显式配置，说明见[兼容认证](docs/compatibility.md#兼容认证)。`setup` 不覆盖已有配置，也不登录、发送请求或启用服务。

登录链接可在另一台机器打开。授权后 localhost 页面可能无法访问，将地址栏完整 URL 粘贴到终端的隐藏提示中，不要放进命令或聊天。工具独立保存和续期凭据，不读取日常 Codex 登录。

`status` 查询额度，`status --offline` 只看本地认证；`doctor` 默认离线，`doctor --online` 只增加查询，不续期或推理。

## 观测和自动发送

先只读观测，确认后再选择自动发送。两条命令择一运行：

```sh
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json watch --no-send
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json watch --send
```

`--send` 只影响本次进程，也允许必要的凭据续期。持久开启可在初次 `setup` 时加 `--enable-send`，或主动修改配置中的 `send`；`--no-send` 强制覆盖为只读。查询和诊断命令始终不会因此发送请求。

**仅周额度账号**：仅有普通周窗口（604800 秒）且已开启发送的账号，现在也会自动唤醒。只想观测时使用 `--no-send`。两个窗口并存时只唤醒 5h。重置卡策略独立于唤醒窗口，开启后无卡时继续正常观测。自然到期和提前重置均按实际观测处理，截止时间已固定时跳过发送。日志中的 `duration_seconds` 标识目标窗口，`previous` 保留前一次样本。

普通轮询为 300 秒，已知边界后等待 5 秒，再用至少间隔 2 秒的查询确认浮动 reset；发送后约 5 秒、35 秒复核固定锚点。其他客户端先启动窗口时跳过。`--interval` 可改普通间隔，`--once` 只做一轮观测，最多发送一次，不等待完整复核。

请求采用固定的 `gpt-6-luna` / `low` / `Say OK.` 配方，无历史或工具定义，不回退模型。已实测独立登录、续期和连续两个自然 5h 窗口，单次消耗为 18–19 tokens；这是观测值，不是上限。usage 来自服务端完成事件，缺失时保持未知。

## 到期重置机会

`status --resets` 额外查询重置机会并显示脱敏标识、套餐支持、到期时间、临期起点（`redeem_at`，耗尽时可能更早兑换）及最低周用量门槛；时间字段为 Unix 秒。该命令不会消费机会。

```sh
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json status --resets
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json watch --send --reset-before-expiry 900
```

默认关闭到期兑换。上述 watch 命令开启自动兑换，并将临期提前量设为 900 秒；持久启用时，在配置 JSON 中加入 `"reset_before_expiry_seconds": 900`，并以发送模式运行。新配置也可通过 `setup --reset-before-expiry 900` 准备；`--no-send` 始终禁止兑换。提前量允许 60..86400 秒，值为 `null` 时关闭。

自动兑换只使用**早于周额度自然重置时间到期**的卡。两者同时到期、周窗口不明确或缺少重置时间时跳过。每次选择可用且套餐支持的最早到期卡，发送前在凭据锁内复查额度和同一张卡。

- 临期前，周额度已用 100% 且服务端明确禁止普通使用时，在轮询发现后提前兑换。仅耗尽 5h 不触发提前兑换。
- 进入临期后，周额度已用至少 20% 即可兑换。未达到时继续观察，直到满足条件或卡过期。配置 `"reset_min_weekly_used_percent": 20` 可调整门槛（0..100）。0 仅关闭临期用量门槛，仍检查周重置时间。

详见[重置卡策略与取舍](docs/reset-credit-policy.md)。每轮普通查询最多增加一次机会查询，兑换前和恢复阶段会额外查询。

兑换意图、机会 ID 和幂等键先保存，再执行独立兑换 POST，无模型推理。收到成功结果后仅查询确认；响应丢失时先查同一机会，仍可用且未到期时，最多四次 POST 使用原机会和原幂等键，遵守服务端等待要求。不会为恢复更换机会或键；未知协议、过期后结果仍不明或重试耗尽时停止。已持久化的同一兑换尝试不重新套用低使用量保护，避免额度已恢复后妨碍查询确认或原键恢复。正式确认前暂停自动推理。额度自然刷新与兑换不同，恢复额度及 reset 时间以兑换后的查询为准。

## 后台运行

`setup` 默认创建权限为 `0600` 的配置文件。系统服务也可以读取由可信管理员持有、服务组只读的 `0640` 配置。配置可控制自动发送和状态路径，请确保只有可信管理员能修改文件或替换其父目录中的内容。凭据和运行状态仍须由运行用户独占。

在不会被清理或移动的目录部署。`service` 仅生成文件，不安装或启动服务：

```sh
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json service --no-send > /tmp/codex-nudge.service
systemd-analyze --user --generators=no --man=no verify /tmp/codex-nudge.service
mkdir -p ~/.config/systemd/user
install -m 600 /tmp/codex-nudge.service ~/.config/systemd/user/codex-nudge.service
systemctl --user daemon-reload
systemctl --user enable --now codex-nudge.service
journalctl --user -u codex-nudge.service -f
```

自动发送需以 `service --send` 重新生成、安装文件，再 daemon-reload 并 restart。切换前停止其他自动唤醒服务；不同目录的工具不共享锁。SSH 断开后是否继续运行取决于主机的用户 linger 设置，本工具不修改它。

持续 watch 的普通额度与凭据验证 GET 遇到临时网络/5xx 错误时，依次等待 5、15、45 秒，最多额外尝试 3 次；429 每次至少等待 300 秒。可重试 GET 的 `Retry-After` 支持秒数和 HTTP 日期，等待取服务端要求与本地退避的较大值；最后一次失败仍先等待该响应指定的时间，再由 systemd 等待 300 秒重启。等待不跨手动重启保留。`--once` 不等待重试，发送前预检失败交给下次进程重新观测；认证、协议和状态错误停止。停止并禁用用 `systemctl --user disable --now codex-nudge.service`。更新代码前先停止服务，切换到目标 tag，执行 `uv sync --locked`，重新生成服务文件，再启动；移动仓库或环境也需重新生成。

### 只读共享诊断

在现有 watch 命令后追加 `--status-file /run/codex-nudge/status.json`，即可在每次健康状态更新时原子写入脱敏的 diagnostics 报告。默认不导出。请在私有状态目录之外准备专用目录，由服务用户持有，组和其他用户不可写。systemd 可用 `RuntimeDirectory=codex-nudge` 和 `RuntimeDirectoryMode=0750`，将授权读者加入服务组。快照权限为 `0640`，私有文件权限不变。无需额外网络请求。

报告中的时间判断只在生成时有效。读取时请比较当前时间与 `generated_at`、`watcher.runtime.next_action_at`，并通过 systemd 确认服务存活。导出失败时保留旧快照并记录 `status_export_failed`，不打断调度。systemd 默认在服务停止时清理运行目录。

## 恢复与反馈

凭据到期可显式 `login --refresh`。发送模式的 watcher 会对已保存的 `verification_pending` 凭据自动恢复 GET 验证，也可显式 `login --verify`；只读 watch 仍要求显式验证。等待回调时使用 `login --resume`。授权交换或续期结果不明时，用 `login --reauthorize` 重新授权，保留配置中的同一 client ID。推理结果不明时保留状态，不通过删除记录强制重试；具体阶段见[架构与恢复](docs/architecture.md)。

脱敏诊断可在 watcher 运行时导出，不联网，也不创建或修改状态：

```sh
umask 077
uv run --locked codex-nudge --config ~/.config/codex-nudge/settings.json diagnostics > diagnostics.json
```

报告包含环境、配置开关、认证阶段、窗口和最近一次 usage；不包含凭据、账户标识、路径、attempt ID、原始回复或日志。`watcher.runtime` 提供后台记录的版本、实际发送开关、最后成功查询、下次动作、读重试次数及安全错误分类；其中 `automatic_requests_enabled` 能反映进程的 `--send` 覆盖。`automatic_resets_enabled` 与 `reset_redeem_at` 表示实际到期兑换开关和下次目标时间，`reset_redemption` 提供独立兑换的阶段与结果。配置部分仍只表示配置文件。

离线 `diagnostics` 和共享 `status.json` 都有顶层 `health` 摘要。按 `state` 判断是否需要关注，`reason` 提供脱敏原因，`action` 给出建议操作。普通 `status` 命令查询账号额度，不用于判断常驻进程是否存活。

| state | 含义 | action |
| --- | --- | --- |
| `healthy` | 正常观测，包括等待额度恢复或正常续期 | `null` |
| `degraded` | 正在重试、等待凭据验证、观测逾期或因临时故障退出 | `null`，持续异常时检查服务 |
| `blocked` | 需要人工处理 | `reauthorize` 表示续期结果不明，需 `login --reauthorize`。其他异常为 `inspect`，先检查诊断详情 |
| `stopped` | 正常结束、收到停止信号或尚无观测记录 | `null` |

例如 `{"state":"blocked","reason":"reauthorization_required","action":"reauthorize"}`。Token 到期或单次 HTTP 401 不足以判定需要重新授权。

共享快照不会自行更新。外部监控应先检查 systemd 和文件是否存在，再用当前时间与 `max(updated_at, next_action_at) + 60` 比较（缺少下次动作时只用 `updated_at`）。服务在写入首份快照前失败时，文件可能缺失或属于上次运行。可在 systemd 中设置 `RuntimeDirectoryPreserve=yes` 保留退出时的快照，重启主机仍会清空 `/run`。

runtime 是最后一次本地快照，不证明进程仍活着；超过预定动作时间 60 秒未更新时 `overdue=true`，没有预定时间则从最后更新时间起算。退出时记录 `stopped_at` 与原因；watch 收到 SIGTERM（如 systemd 停止服务）会尽力写入 `stop_reason=terminated`、释放锁并正常退出，请求或续期的不确定标记仍保留。启动早期、落盘失败、强制结束或主机掉电可能只留下旧快照，服务存活状态以 `systemctl --user status codex-nudge.service` 为准。持续运行时，普通观测只在状态、使用权限、额度耗尽/恢复或活跃窗口截止时间明显变化时记录，稳定等待每小时输出一次心跳；部分额度百分比变化和 1 秒截止时间抖动不逐次记录。推理、复核、兑换、认证及错误重试事件保留，`--once` 始终输出本轮观测。查询频率与 runtime 快照不受日志压缩影响。日志保存在前台标准输出或用户 journal，由主机的 journal 保留策略管理。

开发和发布约定见 [CONTRIBUTING.md](CONTRIBUTING.md)。
