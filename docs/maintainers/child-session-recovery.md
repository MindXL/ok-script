# ChildSession Agent 恢复与回归检查

Windows 主端使用同一用户的子会话。连接远程桌面后，主端还要核对项目、会话、进程、实例和实际权限。只有握手结果符合当前设置，才允许启动或恢复任务。关闭管理员要求时，普通和管理员 Agent 都可使用。使用说明见 [Child session](../en/child-session.md)。

## 诊断恢复失败

| 现象 | 核对项与处置 |
| --- | --- |
| 桌面已连接，Agent 仍在启动 | 检查项目的 `logs/child_session_agent.log` 和 `%LOCALAPPDATA%\ok-script\child_session\agent-boot.log`。确认 UAC 结果、当前会话 ID 和权限设置。重试启动任务可复用已连接的桌面。 |
| Agent 报忙 | 停止运行中的任务，取消排队任务和独占作业，释放按键并关闭相关流。检查同一项目的其他客户端。控制连接断开后，采集线程和输入清理仍可能在运行。 |
| 旧版本或身份无法确认 | 保留原实例。待其空闲后正常关闭，再启动匹配版本。不要手工删除状态文件或终止其他客户端。 |
| 已收到退出应答，管理员 Agent 仍未启动 | 查看原进程是否正常退出、资源是否释放、原状态文件是否撤下。超时、异常退出和状态文件被替换都会阻止本次自动重启。新进程发布状态后还要重新握手。 |
| 远程桌面服务中断，注销失败 | 系统注销失败后，只有能核实当前子会话身份时才可由 Agent 兜底。无法取得会话 ID 时，等待服务恢复，重新连接并核对会话后再操作。 |

流控制连接与业务连接可以使用不同的 socket。两者必须对应同一个已认证的 Agent。通过 `input_for()` 绑定输入时，使用当前流的最近决策帧，复核目标、代次和时效。输入、启动应用或开停流的回包丢失时，先核实实际结果，禁止自动重放。暂停、切换设备或断线后，丢弃旧帧和输入绑定。只有同一次任务、原设备、原目标仍然有效时，才可在退出流上下文后显式调用 `recover_frame()`。

## Windows 命令提交与撤销

2027-01-01 在 `b908480` 排查，修复见 `159f24a` 和 `8fe4728`。主端协议仍为 v1。这里的提交指主端已决定将一份编码好的命令交给原 socket 执行一次 `sendall`。它早于内核接收字节、Agent 收包和设备动作。

### 复现与来源

在公开的 `AgentClient.call('click')` 路径中，先用 `ping` 建立连接。让状态文件读取在第二次访问时等待，另一线程执行 `invalidate_connection()` 并返回，再放行读取。原来 `_validate_status()` 先比较代次，再读取身份和配置。此时连接锁仍归输入线程，旧 socket 尚未关闭，`_exchange()` 会继续写入。仅移动一次代次比较还会遗漏排队、编码、控制连接和任务状态变化。

另用 `DeviceManager.invalidate_child_session()` 触发撤销。在 `0725d60` 和 `b908480` 的归档中，模拟 socket 的 `sendall` 都记录到 `(click, _socket_generation=0, _generation=1)` 并返回成功。修复后只记录到握手和探测，点击返回 `AgentNotReady`。复现不依赖消费项目的私有接口。

| 来源 | 历史及判断 | 首次回包丢失时 click / launch 的写入次数 |
| --- | --- | --- |
| 官方 `v3.0.38` (`dab4d97`)、`v3.0.39` 及调查时的 `upstream/master` (`e8c949f`) | ok-oldking 在 `3911f6e` 引入 Windows 客户端，按 PID、端口复用，重连后可重复副作用。`434484c` 加入 macOS，Windows 仍尝试两次。没有撤销代次、流、原生相对移动或发送前的 Windows 身份复核。 | 2 / 2 |
| MindXL `v3.0.38+mindxl.1` (`9a36de7`) | `01f15bf` 引入 `_exchange`，`4c1ee92` 引入 `stream_input`、`_input_once` 和输入未知结果，`0761e75` 加入原生位移。已有首个绑定前换连接和排队跨连接的风险。 | 1 / 2 |
| MindXL 通用分支 `upstream/fix/child-session-elevation` (`2dd7f3e`) | Mind 在 `099511f`、`6de31f3` 加强握手、实时身份和连接标识，`f5d24ba` 增加 `expected_connection` 并限制重试，`2d4ecdb` 增加空闲退出。这个本地分支尚未被官方采用。 | 1 / 1 |
| MindXL `v3.0.39+mindxl.1` (`0725d60`) 和 `b908480` | `c5bfb10` 合入官方 3.0.39，`6358c79` 合入通用分支。Mind 在适配分支 `64812b5` 加入 `_check_agent`、`_authorize` 和来源绑定，增加了任务检查后的阻塞区间。`8284bb3` 加入代次和异步撤销，产生本次具体竞争。`0725d60` 合入适配分支，之后只有维护表变化。 | 1 / 1 |

对照用 Git 归档分别加载各版客户端，内存 socket 对首个业务命令返回 EOF，若重连则应答成功。表中计数不含握手。两次写入说明有重复执行风险，不代表观察到了两次实机动作。可用 `git log -S 'def invalidate_connection' -- ok/child_session/client.py`、`git blame 0725d60 -- ok/child_session/client.py` 及合并父提交复核。上游可独立贡献只读重试白名单、输入结果未知和连接绑定测试，复用已有通用分支。带流控制、决策帧及原生输入的修复留在 Fork。后续合入官方版本时按[维护约定](fork.md)重新比对。

### 取消边界

- 新调用可在撤销后重新握手。调用者若依赖更早的观察，必须保存当时非空的 `connection_id` 并传 `expected_connection`。普通输入不携带任务、帧或窗口授权。首次连接前没有已认证的目标可供追溯。
- 副作用请求在等待连接锁之前记录代次，取得锁后和连接建立后核对。关闭已认证连接也换代。旧请求不得跨代提交，已过期的连接标识在建立连接前被拒绝，避免误关替代连接。握手发布、身份和权限复核都检查撤销。握手或窗口查询已发送不等于业务命令已发送。
- `_exchange` 编码后核验当前 Agent、会话、能力和权限。绑定输入先在输入连接查实时窗口，随后在身份检查后复核本地停止事件、任务、执行权、设备和帧。开流前复核启动取消，空闲退出前复核进程、恢复条件和客户端代次。外部 `stream_input(check_current=...)` 仍在最终身份核验之前调用一次。
- `_dispatch_lock` 只排序本进程内撤销、连接标识更新和写入许可。绑定输入还检查控制连接、停流标记、输入 socket 和截止时间。发起开流的客户端从开流时就记录代次，独立输入客户端在首次绑定时固定 socket。不在短锁内读文件、调用任务、访问帧映射、执行网络 I/O 或等待连接锁。原连接锁仍覆盖请求和回执。单次读写增加短临界区，绑定输入增加本地停止轮询和状态核对，无额外网络往返。未测实机延迟。
- 撤销先取得许可锁时，旧业务写入为零。写入先获准时，即使在调用系统函数前被调度出去，撤销返回后仍可能产生效果。撤销不等待写入或回包。收到确切回执按回执处理，写入中断或回执不明的输入抛 `InputOutcomeUnknown`，关闭连接，禁止补发。启动应用和控制命令失败也不重放，`AgentError` 本身无法证明没有执行。仅 `ping`、`window_info`、`top_windows` 和 `frame` 可按原规则重试传输错误。
- 过期或被取代的任务帧抛 `StaleDecision`，停流或绑定连接变更通常抛 `StreamStopped`，任务退出、暂停和取消仍按执行器异常处理。Agent 独立复核发布记录、帧龄和目标。前台、外部配置或设备仍可能在最后一次采样后变化。主端拒发和 Agent 收到后拒绝执行应区别记录。
- 普通移动、点击、拖动、文字、键盘、滚轮、前台和原生相对移动共用单发路径。旧版非绑定交互可能记录并吞掉 `AgentError`，需要确认时直接用客户端。GUI 和 MCP 的任务停止不自动撤销任意普通调用。持续截图通过任务运行代次、暂停、作业取消、设备配对及关闭事件失效。按需截图故障恢复仍用 `expected_source` 校验 Agent 来源，允许同一来源的新连接，不能续用旧输入绑定。
- 普通按住状态可跨断线保留。已排队的普通抬起可在相同身份和权限要求下重新握手，显式连接限制仍生效。撤销或权限变化也可能令释放失败，需核实状态。绑定抬起跳过焦点和帧龄限制，断线和停流按拥有者清理。过期流不得释放新一代按键。切换权限前先停止任务并释放按键。
- macOS 保留独立握手、能力判断、单次尝试和严格报错。共享编码与输入回执路径不加载 Windows API。离线测试不能验证 Swift 和系统回调。

### 发送前业务校验提案（尚未实施）

建议后续为需要单次授权的任务提供显式单发入口。现有 `expected_connection` 固定连接，`expected_source` 固定来源，`input_for` 固定任务决策帧。它们都不能在最后一次阻塞检查后消耗业务授权。把回调直接混入 `request(**kwargs)` 还会与协议字段和只读重试混淆。全局拦截器则可能误拦清理，或把一个任务的授权带给另一任务。

以下为候选签名。窗口元组依次为会话、目标 PID、HWND、客户区宽和高。参数使用协议单位，拖动时间为秒。

```python
# AgentClient
def call_once(self, cmd: str, /, *, params: Mapping[str, object],
              expected_connection: object,
              expected_window: tuple[int, int, int, int, int] | None = None,
              before_send: Callable[[], None] | None = None) -> dict: ...

# TaskCaptureStream
def submit_input(self, packet: FramePacket, action: str, /, *, max_age: float,
                 params: Mapping[str, object], expected_connection: object,
                 before_send: Callable[[], None] | None = None) -> dict: ...
```

```python
# Proposed usage. The application owns the permit and the observation.
client.call_once("click", params={"x": x, "y": y}, expected_connection=connection,
                 expected_window=target, before_send=permit.consume_if_current)

# Separate decision and permit for a stream action.
stream.submit_input(packet, "move_relative_native", max_age=0.2,
                    params={"dx": dx, "dy": dy, "no_coalesce": False},
                    expected_connection=connection, before_send=move_permit.consume_if_current)
```

1. 先建立连接，保存非空标识，用 `client.call("window_info", expected_connection=connection)` 获取同连接观察。调用方在锁外完成耗时识别和可重复检查。绑定路径使用真实任务流和最近的帧。
2. 新入口只允许明确列出的业务输入和单发 `launch`。启动应用可以没有窗口。绑定入口只接受可绑定动作，框架生成决策字段。保留现有释放、停流和恢复路径，拒绝任意管理命令。参数先快照和校验，再持原连接锁复核窗口、编码、核验来源、身份、权限、能力和任务有效性。
3. 在原连接锁内、许可短锁外至多调用一次 `before_send`。成功必须返回 `None`，返回其他值按拒绝处理并抛 `AgentError`，业务异常原样传播。拒绝时业务写入为零，已完成的只读预检不回滚。禁止回调中调用客户端、阻塞等待、访问网络或获取可能反向等待的锁。实现时用线程级重入保护拒绝嵌套发送，不能依赖可重入连接锁。回调可原子核对并消耗应用自己的授权。
4. 回调后仅做本地任务、设备、帧和停止复核及最终许可检查，随后单发。撤销、过期或任务变更可导致授权已消耗但零写入。授权不自动恢复，业务状态如在回调后变化，只有框架可观察到的撤销能拦截。传输结果未知沿用现有异常，无自动补发。旧入口不调用业务代码，Agent 协议无需变更。
5. 验证成功、拒绝、异常、重入、锁竞争、回调期间撤销/暂停/换设备/过期、丢回执、重复授权、释放与新旧调用兼容。通用单发可单独评估上游贡献，流入口依赖 Fork。应用可逐步用公开标识、窗口观察和这两个入口替代直接访问客户端内部成员，继续自行管理动作互斥、业务帧、授权消耗、取消和结果确认。

### 2027-01-01 离线验证

- 把相同的 `tests/test_child_session_dispatch.py` 和 `tests/test_child_session_recovery.py::test_revocation_during_final_process_check_cancels_retirement` 放入 `b908480` 的 Git 归档及修复工作区运行。33 例从 23 失败、10 通过变为全通过。内存对端分别记录原始写入、解码收包和模拟动作，用线程事件控制竞争。最终身份读取期间撤销的点击由一次调用、一次写入、一次收包、一次模拟执行变为一次调用、其余为零，返回 `AgentNotReady`。执行后撤销的原生移动保持各一次，有回执成功，丢回执为 `InputOutcomeUnknown`。控制和业务连接分别握手。模拟动作只证明主端允许写入，真实 Agent 仍可能拒绝。
- Windows x64、CPython 3.12.10、仓库虚拟环境，临时构建本仓库原生模块 0.5.1，仅对测试进程设置模块路径。按下节运行所有 145 个测试文件，2484 通过、87 跳过、22 条既有弃用警告。UAC 单独运行下节指定的 87 例全部通过，按 JUnit 标识补齐 70 项权限跳过，去重为 2554 通过、0 失败、17 跳过。剩余为跨会话 1、桌面和实时 WGC 5、macOS 11。Windows 上单独运行 Apple 相关测试 325 通过、11 跳过。未启动真实游戏或操作真实子会话。
- `git diff --check` 与变更 Python 文件的 `py_compile` 通过。额外用 mypy 2.5.0 的 `--explicit-package-bases --follow-imports=skip --ignore-missing-imports` 对照五个实现及基准文件，基线 8 项，当前 5 项均为 `protocol.py` 原有的可选值类型问题。再加 `--check-untyped-defs` 从 36 项降至 27 项，按文件和错误内容比较无新增。新增专项测试文件单独检查通过。全站 MkDocs 严格构建的基线与当前版本均有相同的 113 条警告。

## Windows 离线回归

在仓库根目录运行 PowerShell。使用独立临时目录，保持实机测试开关关闭。先确认当前进程实际加载的原生模块路径。需要原生覆盖时参考[构建说明](../../native/README.md)，并将回退路径的结果单独记录。

```powershell
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
$run = Join-Path $env:TEMP ("ok-recovery-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $run | Out-Null
$env:QT_QPA_PLATFORM = "offscreen"
if ($env:OK_CHILD_SESSION_STREAM_TEST -eq '1' -or $env:OK_DESKTOP_TEST -eq '1' -or $env:OK_WGC_TEST_HWND) {
    throw "Use a clean shell with live tests disabled"
}
& $py -c "from ok import _native; print(getattr(_native.native, '__file__', 'Python fallback'))"
$tests = (Get-ChildItem -File tests/test*.py | Sort-Object Name).FullName
& $py -m pytest -ra --basetemp="$run/full" --junitxml="$run/full.xml" @tests
$apple = (Get-ChildItem -File tests/test_macos*.py,tests/test_quartz*.py,tests/test_screencapturekit*.py).FullName
& $py -m pytest -ra --basetemp="$run/apple" --junitxml="$run/apple.xml" @apple
```

若创建 `Global\` 帧映射缺少权限，用标准 UAC 打开管理员 PowerShell，回到仓库根目录，仅重跑下列离线用例。映射、互斥锁和事件始终使用生产命名空间。Agent 的单实例锁按项目和 Windows 会话隔离，独立于帧传输。

```powershell
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
$run = Join-Path $env:TEMP ("ok-global-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $run | Out-Null
$tests = @(
    'tests/test_child_session_recovery.py::test_retirement_waits_for_both_stream_owner_and_worker'
    'tests/test_child_session_relative_mouse_timing.py'
    'tests/test_child_session_relative_mouse_wire.py'
    'tests/test_child_session_stream_agent.py'
    'tests/test_child_session_stream_faults.py'
    'tests/test_child_session_stream_input.py'
    'tests/test_child_session_stream_mcp.py'
    'tests/test_child_session_stream_win32.py'
)
& $py -m pytest -ra --basetemp="$run/cases" --junitxml="$run/global.xml" @tests
```

按 JUnit 的 `classname` 和 `name` 对照每条记录，确认权限跳过项均有提权结果，重复通过只计一次。单独核对原生扩展缺失、实机开关和平台依赖造成的跳过。Windows 上的 macOS 测试覆盖共享逻辑，Swift、PyObjC 和系统回调需在 macOS 上复验。

## 独立实机验收

Windows 验收使用同一用户的两个不同会话，记录主端和 Agent 的会话 ID、项目、构建版本和权限。用专用测试目标和独立运行目录，分别覆盖启动顺序、其他客户端占用、断线重连、首帧等待、停止超时、输入回执与资源释放。离线结果和历史基准分开保存。
