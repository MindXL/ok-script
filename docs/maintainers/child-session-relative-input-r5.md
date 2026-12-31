# ChildSession 原生相对鼠标输入交付报告

2026-12-31，`feature/child-session-relative-input`。普通交互和决策帧绑定交互均可显式调用 `move_relative_native(dx, dy, *, no_coalesce=False)`。两条路径的回执只确认系统接收。目标窗口的消息和应用画面需分别验证。选用入口、单位和错误处理见[下游指南](../en/child-session.md#native-relative-mouse-input)。

[实施记录](child-session-relative-input-execution-plan.md)从持续截图基线 `6ffa215` 开始。R1 `acb4246` 实现 Win32 封装，R2 `0761e75` 接通两条输入路径，R3 `7b6f1ef` 验证安装包配对，R4 `b626fec` 完成窗口与截图对照。R5 只更新文档和随包分发的 skill，未改动 Python 或原生运行时源码。实机数据沿用 R3、R4，R5 做了离线回放和新包验证。

## 离线回归

Windows 11 x64（26300），CPython 3.12.10 x64，MSVC 14.44，Windows SDK 10.0.26100.0。以下各行有重叠，不累加。

| 检查 | 证据 |
|---|---|
| 模拟 ABI | 固定 32 位和 64 位指针宽度，核对自然对齐和事件字节。按 `MOUSEINPUT` 大小、`dwExtraInfo` 偏移、联合体偏移、`INPUT` 大小的顺序，x86 为 24/20/4/28，x64 为 32/24/8/40。 |
| 实际进程 | R1 在 x86、x64 Windows SDK 程序各核对三组字节，x64 Python 另以同签名 DLL 验证错误码。R5 安装包中 x64 Python 的实际布局为 32/24/8/40。 |
| 协议与输入 | 管理员 ChildSession 回归中，原生移动专项 261 项通过。覆盖两端参数校验、当前连接能力、排队后换窗、失焦、帧过期和停流。前置拒绝时零次注入。系统返回零且回执完整时明确失败。提交后断线、超时或矛盾回执均按结果未知处理，无重发。 |
| 全仓 | 普通权限下，仓库虚拟环境加载 R5 原生扩展后通过 1,910 项，跳过 70 项，失败 0 项。首次未加载扩展时多跳过的 41 项均在本轮通过。 |
| ChildSession | Windows UAC 提权后通过 693 项，失败 0 项。按用例名核对，全部 64 个因创建 `Global\` 映射返回 WinError 5 而跳过的用例均已通过。剩余 6 个全仓跳过项为显式启用的跨会话传输测试 1 项和需要窗口的测试 5 项。 |
| 安装包与示例 | R5 安装包专项 393 项通过。另用实际任务对象、套接字、生产映射和模拟输入设备执行文档中的普通移动、绑定移动、辅助函数及原有点击示例，16 项通过。覆盖首帧等待超时、明确失败、结果未知、反馈超时和画面未确认。 |

## 安装包与复测命令

三个本地测试包均为 `cp312-cp312-win_amd64`。新端安装 `default,qt`，旧端安装 `default`，均使用 `opencv-python-headless==5.1.0.95`。管理员权限下，R3 旧包通过 115 项，新包通过 393 项。R5 以 `b626fec` 加四份下游文档构建，复测与 R3 新包相同的 393 项。

| 用途 | 版本 | wheel SHA-256 |
|---|---|---|
| R3 旧端 | `3.0.37+r3.f3d50b7` | `3f0e5133858c27f6dcace21e8a19305b318f6b895aac3239e09d93ce1d36da4a` |
| R3 新端及 R4 两端 | `3.0.37+r3.a4bad30` | `0f2ee3c63ac50697494d4d8d611731464c0a6f624865aa78ee4b7b249e49c9fa` |
| R5 交付检查 | `3.0.37+r5.f0e3345` | `d26a434153f2730d12e768a53c7e24330eae8974bc1dd4f9762f218a1dad6c04` |

三包均通过 `twine check`、`pip check` 和原生模块自检。R5 用 `-I` 核对加载位置和安装来源，wheel 中 `ok/` 下 304 个文件与安装目录逐字节相符。与 R3 新包相比，仅重编译的原生扩展及 `develop/SKILL.md`、`develop/references/child-session-stream.md`、`write-test/SKILL.md` 三份资源有字节差异。安装后能读取 7 个 skill，持续截图参考及相对链接均可解析。

本机 R5 目录为 `E:\temp\ok-r5-f0e3345-57317b3a`。`wheels` 保存测试包，`offline` 保存 JUnit XML 和回放结果，`logs` 保存构建及测试日志。16 项示例检查使用该目录中的临时脚本 `src-r5/tests/test_r5_snippets.py`，单独计数。

以下命令复测仓库和安装包的正式用例。在 R5 提交的仓库根目录使用 PowerShell 7，沿用 [S5 构建方法](child-session-stream-s5.md)。包版本后缀和哈希沿用实测记录，源码提交号对应拆分后的历史。

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$dir = Join-Path $env:TEMP "ok-r5-$(New-Guid)"
New-Item -ItemType Directory "$dir\wheels" | Out-Null
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -m venv "$dir\build" "$dir\new"
$build = "$dir\build\Scripts\python.exe"
$new = "$dir\new\Scripts\python.exe"
git archive --format=zip --output="$dir\source.zip" HEAD
& $py -m zipfile -e "$dir\source.zip" "$dir\src"
& $build -m pip install build twine mkdocs-material==9.7.7
$env:OK_SCRIPT_BUILD_VERSION = '3.0.37+r5.f0e3345'
$env:OK_SCRIPT_BUILD_NATIVE = '1'
& $build -m build --wheel --outdir "$dir\wheels" "$dir\src"
$wheel = (Get-ChildItem "$dir\wheels\*.whl").FullName
Get-FileHash $wheel
& $build -m twine check $wheel
& $new -m pip install "$wheel[default,qt]" opencv-python-headless==5.1.0.95 pytest
& $new -m pip check
& $new -I "$dir\src\.github\scripts\check_wheel.py"
Remove-Item Env:OK_SCRIPT_BUILD_NATIVE,Env:OK_SCRIPT_BUILD_VERSION

$env:NO_PROXY = 'localhost,127.0.0.1,::1'
$env:PYTHONPATH = "$dir\new\Lib\site-packages\ok\_bin"
& $py -m pytest
```

在管理员 PowerShell 中从同一仓库根目录运行下列离线专项。将 `$dir` 设为上一步生成的目录，使用生产 `Global\` 映射。安装包测试只向解释器提供测试文件路径，避免检出目录遮蔽已安装的包。

```powershell
$env:PYTHONPATH = "$dir\new\Lib\site-packages\ok\_bin"
$child = (Get-ChildItem tests\test_child_session*.py).FullName
& .\.venv\Scripts\python.exe -m pytest @child
$tests = "$dir\src\tests"
$cases = @((Get-ChildItem "$tests\test_child_session_relative_mouse*.py").FullName)
foreach ($name in 'stream_agent','bound_input','stream_input','stream_mcp','stream_win32','stream_client','stream_faults') {
    $cases += "$tests\test_child_session_$name.py"
}
& "$dir\new\Scripts\python.exe" -I -m pytest @cases
```

## 跨会话窗口与截图证据

两次实测均为同用户、管理员主端会话 1、普通权限 Agent 和独立窗口会话 2。目标为 1920×1080、60 Hz 动态窗口，使用原生 WGC 和 `Global\` 共享对象。R5 核对包哈希、会话号及原始记录，只读回放以下两个正式目录。

- **R3 窗口接收**　`E:\temp\ok-r3-a4bad30\acceptance`。三种新旧配对共 10 组，60 次成功回执均匹配同向 `WM_MOUSEMOVE`。24 次原生移动逐条匹配相对 `WM_INPUT`。新主端接旧 Agent 时，两种原生入口均在发送前拒绝，动作请求数为 0。停流后均恢复按需截图。配对表、观察区间与文件哈希见[阶段记录](child-session-relative-input-execution-plan.md)。
- **R4 输入对照**　`E:\temp\ok-r4-a4bad30\cross-session-01`。86 组回放与封存结果一致。剔除预热后 6,360 次调用全部确认，两种原生方法的 4,240 条相对消息与请求序列相符。单次接收延迟只取唯一匹配的消息，合并样本后按线性插值计算 P50/P95。连续输入按整组统计，普通串行各 300 次，旧移动、MOVE、MOVE 加 NOCOALESCE 分别观测到 11、292、300 条普通消息。
- **R4 截图对照**　按同路径、同负载与无输入基线比较。以绘制编号变化次数除以首尾取帧返回时间差，3,200 个区间均有变化，最大降幅为 0.0138 FPS，发布跳号和读取超时均为 0。各轮数据、分母、文件哈希及重测命令见 [R4 实测报告](child-session-relative-input-r4.md)。

```powershell
& .\.venv\Scripts\python.exe -I benchmarks\child_session_mouse.py 'E:\temp\ok-r3-a4bad30\acceptance'
& .\.venv\Scripts\python.exe -I benchmarks\child_session_relative_metrics.py 'E:\temp\ok-r4-a4bad30\cross-session-01'
```

## 限制与未验证项

- 未运行 x86 Python，未验证其他架构、其他系统版本、普通主端或提权 Agent、提权目标窗口的原生移动。R5 新包未重新采集实机数据。
- 旧移动没有观测到相对 Raw Input。R4 普通串行旧移动第 3 轮第 69 次确认后位置未变，轮末向下偏 5 像素，原因未明。普通消息数的差额无法区分合并与丢失。前台复核与系统注入之间仍可能切换窗口。
- 单个测试窗口无法验证具体游戏是否消费事件。位移量、反馈时机、镜头效果和成功条件由下游实测。
- 下游文档及其引用的翻译说明通过 MkDocs 严格构建。全站 `mkdocs build --strict` 在 R4 基线和 R5 均因维护者页面指向站点目录外的仓库文件产生 108 条相同警告。
