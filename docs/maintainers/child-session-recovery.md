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
