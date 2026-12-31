# ChildSession 按任务启用共享内存持续截图

基线为 `v3.0.37`（`f1f9fb3`），开发分支为 `feature/child-session-stream`。S1～S4 已接入帧传输、Agent 写线程、控制协议、任务上下文和可选的决策帧输入保护。S5 的[原生包与跨会话实测](child-session-stream-s5.md)记录了权限要求、48 组对照、60 分钟长跑、启停和恢复结果。见[实施计划](child-session-stream-execution-plan.md)和 [Child session device](child-session-plan.md)。

## 1. 选型与范围

保留 `ChildSession` 截图与输入配对。普通任务继续按需取帧。需要连续观察的任务显式申请一段持续采集时间，结束后回到按需模式。首版用 **Agent 内部单写线程、主会话创建单槽纯内存映射、主端复制最新完整帧**。保留现有本机 TCP 通道用于认证、控制、输入和按需取帧。RDP 仍负责预览。

写线程复用 Agent 已有的目标窗口、采集对象和退出机制，避免单独启动和管理另一个进程。采集和输入共享进程，必须验证写线程阻塞、异常和取消时的控制响应。若无法可靠取消或影响输入，保留同一主端接口，再评估进程隔离。

**首版范围**

- Windows x64，同机同用户、一个前台目标窗口、一个流所有者。先验证原生 WGC。尺寸取实际客户区。没有流时不启动写线程、不创建映射。
- 底座提供帧号、时间、等待新帧、失效通知与资源回收。调用方决定何时启用、如何筛选和处理帧、何时发出下一次操作。
- 保持桌面 WGC、非 Windows 导入、现有 ChildSession 配置、输入模式及 RDP 设置。首版不加全局默认开关、独立截图模式、多槽队列、磁盘映射或零拷贝视图。

## 2. 从现有调用链接入

|现有位置|改动边界|
|---|---|
|[task.py](../../ok/task/task.py) 的 `ExecutorOperation`、[capture_stream.py](../../ok/task/capture_stream.py)、[TaskExecutor.py](../../ok/task/TaskExecutor.py)|提供任务上下文和带元数据的等待入口。普通 `next_frame()` 仍返回图像。共用尺寸、场景、快照与模糊遮罩的更新逻辑。|
|[DeviceManager.py](../../ok/device/DeviceManager.py)、[child_session.py](../../ok/device/capture_methods/child_session.py)|维持原 capture、window、interaction、client 的对象关联。流附着在当前 `ChildSessionCaptureMethod` 上，切换设备、替换截图对象和 `close()` 都撤销流。|
|[client.py](../../ok/child_session/client.py)、[protocol.py](../../ok/child_session/protocol.py)|在现有握手中协商能力，新增有界的流控制请求。逐帧等待走本地事件，不占用输入连接的 `_lock`。|
|[agent_server.py](../../ok/child_session/agent_server.py)|按连接管理流所有权，统一仲裁 `Agent.frame()` 与持续采集。复用 `GameWindow`、覆盖窗口刷新、裁剪和现有 WGC 实现。|
|[ChildSessionInteraction](../../ok/device/interaction_methods/child_session.py)、[stream_input.py](../../ok/child_session/stream_input.py)、[agent_input.py](../../ok/child_session/agent_input.py)|沿用客户端坐标与按键转换，串行执行输入，校验决策帧并按代清理已按下的键鼠。|
|[windows_graphics.py](../../ok/device/capture_methods/windows_graphics.py)|优先复用已有请求、取消与关闭能力，先测并发再决定是否需要改动。|
|[stream.py](../../ok/child_session/stream.py)、[stream_win32.py](../../ok/child_session/stream_win32.py)、[stream_worker.py](../../ok/child_session/stream_worker.py)|分别负责帧与状态契约、Windows 映射和同步对象、Agent 写线程。原生 API 延迟导入，协议与状态机可用假时钟和内存替身单测。|

### 在任务中使用持续截图

在一次性任务、触发任务或 [MCP 任务](../../ok/core/mcp_runner.py) 的 `run()` 中按需进入上下文。进入时建立新一代流，默认等待首帧最多 3 秒，可用 `first_frame_timeout` 指定。首帧用于启动验证，第一次调用 `wait_next()` 会等更新的帧。完整的[只读示例任务](../../examples/child_session_stream.py)演示了进入和退出上下文时的按需截图。

```python
with self.capture_stream(first_frame_timeout=3.0) as stream:
    packet = stream.wait_next(timeout=0.15)
    if packet is not None:
        observe(packet.image, packet.seq, packet.capture_ns)
```

- 上下文只在当前执行器任务、当前 ChildSession 配对下有效。首版单所有者，重复申请明确报忙。任务退出、异常、取消都执行幂等释放。未申请的任务不改变行为。示例超时时间由调用方选择。
- `wait_next(after_seq=None, min_capture_ns=None, timeout=...)` 只返回当前代中比调用者游标更新的帧。可在复制前过滤过早的帧。可预期的单次等待超时返回 `None`，不发布快照、不推进已交付游标。失效、取消、目标改变与超时分开处理。等待使用单调截止时间，能被停止唤醒。
- 同一任务内 `next_frame()` 与 `wait_next()` 共用消费游标及成功发布逻辑，依旧支持只要图像的旧调用。保留 `self.frame` 的当前帧缓存语义。调试截图和其他读者不推进任务游标。若带元数据的读取不可用，显式报告给任务，由任务选择退出上下文后走 `next_frame()`，不伪造采集时间。
- 在任务真正执行时申请，在上下文退出或执行器清理任务时释放。`BaseTask.enable()` 会在入队前调用 `ensure_capture()`，因此不能在选设备或排队时就占用写端。流必须绑定实际执行的任务实例和本次运行，不能被下一次运行或其他线程继承。
- `TaskExecutor.next_frame()` 按需截图失败时可能休眠 1 秒。流内等帧使用可取消的本地等待。流启动、结束及失效时清除绑定旧目标的 `_frame`、`_last_frame`、时间与快照，防止调度器复用旧画面。

|调用结果|任务如何处理|
|---|---|
|`FramePacket`|读取 `packet.image`、`packet.seq` 和时间字段。此时 `self.frame` 返回同一张图，`self.next_frame()` 消费下一张新图。|
|`None`|本次没有满足条件的新帧。可以继续等待，超时本身不改变当前帧或快照。|
|`StreamBusy`|已有所有者，不能嵌套申请或在其他线程消费同一上下文。|
|`StreamPaused`|暂停打断等帧。退出旧上下文并在恢复后重新申请。未捕获时，一次性任务停止，触发任务保留启用状态。|
|`StreamStopped`|目标切换或本代已失效。离开旧上下文，恢复时重新确认目标、申请流并识别画面。|
|`AgentError` 或其他 `StreamError`|检查开流或传输错误。仅在确认原目标和采集状态安全时，才在上下文外显式改用按需截图。|
|`TaskDisabledException`、`FinishedException`|任务取消或程序退出，交还执行器处理。|

流异常见 [stream.py](../../ok/child_session/stream.py)。[StreamPaused](../../ok/task/capture_stream.py) 继承 `StreamStopped`。`AgentError` 见 [protocol.py](../../ok/child_session/protocol.py)。

### 绑定决策帧

需要按画面操作时，使用当前流返回的输入对象。示例中 0.5 秒为任务选取的有效期，坐标为客户区像素。

```python
with self.capture_stream() as stream:
    packet = stream.wait_next(timeout=0.15)
    if packet is not None and ready_to_click(packet.image):
        inputs = stream.input_for(packet, max_age=0.5)
        inputs.click(120, 80)
```

- 只有本次执行在执行器线程上收到的最近一张 `FramePacket` 可绑定。任务消费下一帧或重置场景后，旧绑定不能再发动作。一次等帧超时、调试读图和写端继续发布不会推进任务游标。
- `max_age` 为正数，单位为秒，从 `capture_ns` 算起。识别、排队、传输、点击前悬停和拖动都计入帧龄。预留足够的操作时间。Agent 只保存最近 1024 次发布的采集时间用于核对序号，超出记录范围的帧也会被拒绝。
- 输入对象沿用 `ChildSessionInteraction` 的方法，例如 `click`、`move_relative`、`send_key`、`send_key_down` 和 `send_key_up`。`swipe` 的持续时间使用毫秒。原来的 `self.click()` 等任务方法仍是未绑定输入，调用方需要主动选择绑定。
- 主端检测到帧过期或已被替换时抛出 `StaleDecision`，可等待新帧重新识别。Agent 拒绝、连接故障或目标变化会使当前绑定失效。遇到 `InputOutcomeUnknown` 时，动作可能已部分或全部执行。先确认画面结果，禁止直接重发。它继承 `AgentError`，应在处理一般错误之前捕获。
- 持续按键用 `try/finally` 调用同一输入对象的 `send_key_up` 或 `mouse_up`。释放不依赖帧龄、当前游标或前台。停流或连接断开时 Agent 也会清理自己登记的按键，旧代的延迟释放不能影响新代。若驱动持续拒绝抬起，新一代的绑定动作会被拒绝，此时应先确认键鼠已释放。

### 显式恢复按需截图

若已经成功进入流，采集故障后先退出上下文。需要恢复时，在同一次任务中调用 `frame = stream.recover_frame()`。该调用只申请一次新截图，成功后 `self.frame` 更新为这张图。必须重新识别画面。若原写线程仍占用采集、已换代、设备变化、目标失焦或尺寸改变，恢复会报错，任务应停止。旧 Agent 不支持开流时可以沿用原来的按需路径。普通 `self.next_frame()` 跟随当前设备，不核验已经退出的流。

## 3. 数据与控制协议

### 帧契约

|字段|含义|
|---|---|
|`generation`、`seq`|每次启动生成新的随机实例标识。序号从 1 单调递增，0 代表未发布。只在同一代比较序号。|
|`session_id`、`pid`、`hwnd`、宽高、步长、像素格式|绑定子会话目标进程与窗口。Agent 实例另绑握手身份。不能把主端占位窗口的零句柄当作目标句柄。|
|`capture_ns`、`publish_ns`、`receive_ns`|同机两端使用 `time.perf_counter_ns()`。分别记录 WGC 返回、写完像素发布、主端复制完成。第一项不代表应用渲染时刻。接收时间只保存在主端。|
|`image`|主端独立、连续的 H×W×3 BGR uint8 数组，可跨下一次写入和流关闭继续持有。|

协议 v1 固定小端、定宽字段，布局由 `stream.py` 定义并以[固定字节样本](../../tests/test_child_session_stream_layout.py)锁定。步长为宽×3，宽高分别不超过 16384，像素总量不超过 128 MiB。映射总长度为 96 字节加步长×高。读取前校验布局、边界、目标与代号。尺寸变化整代失效，禁止原地扩容。

|字节偏移|v1 内容|
|---|---|
|0–15|魔数 `OKFS`、版本、头长、映射总长度|
|16–47|16 字节随机代号、会话 ID、PID、HWND|
|48–63|宽、高、步长、像素格式（1 为 BGR8）|
|64–95|状态、有效载荷长度、采集时间、发布时间、序号|
|96 起|完整 BGR 像素|

主端用新建的 `StreamSpec` 调用 `FrameStream.create(spec)`，写端用相同绑定调用 `FrameStream.attach(spec)`。状态依次为已创建、写端已附着、已发布。独立停止事件一旦置位，本代立即失效。对象名由代号派生，代号也应从普通日志中排除。

写端用 `publish(image, capture_ns)` 发布，主端用 `wait_next(timeout=...)` 消费。两端均可用 `latest()` 取得不推进游标的快照。普通等帧超时返回 `None`，零超时只轮询一次。锁竞争超时抛出 `StreamLockTimeout`。两端均需退出上下文或调用 `close()`，最后一个在途操作结束后才释放本地句柄。持锁进程异常退出由互斥锁遗弃检测处理，锁外失联由 S2 控制连接负责。

### 建立与回收

底层客户端可直接使用 `with client.start_stream(first_frame_timeout=3.0) as stream:`。启动会消耗首张验证帧，`stream.latest()` 可读取当前快照，`stream.wait_next(timeout=0.15)` 等待更新。显式开流遇到旧 Agent 会抛出 `AgentError`，原连接仍可调用 `client.frame()`。控制连接每 2.5 秒查询状态，单次套接字超时为 3 秒，Agent 在连接空闲 10 秒后回收。停止等待写线程最多 1 秒，若仍处于 `stopping`，在其退出前拒绝新流与按需采集。

1. 主端复查当前 Agent、会话、前台、目标 PID、HWND 和客户区。为现有 `hello` 响应增加可选能力 `frame_stream_v1`。旧 Agent 缺少能力就保持原生路径。旧客户端仍可使用 `frame`。
2. 主会话在 Windows 全局命名空间（`Global\`）中为本代独占创建随机命名的纯内存映射、互斥锁、新帧事件与停止事件，供子会话访问。纯内存映射由系统分页文件支持（pagefile-backed mapping），应用无需创建磁盘文件。限定当前用户访问，拒绝重名。Agent 只能打开既有对象，校验初始化头部与本次绑定，不能在打开失败时另建同名对象。创建权限不足时不自动提权，返回明确原因。参见 [Windows 内核对象命名空间](https://learn.microsoft.com/en-us/windows/win32/termserv/kernel-object-namespaces)。
3. 在已认证的专用控制连接发送 `stream_start`，携带代号、布局、容量、对象标识和目标。保留原客户端供窗口信息和输入使用。写端校验后返回已受理，主端收到首张有效帧才转为运行。启动超时按失败路径完整回收。对象名和凭据不进入普通日志。
4. `stream_status` 返回本代状态、最近序号、错误类别和计数。`stream_stop` 仅停止匹配的代。重复开始同一请求不创建第二个写端，过期停止请求不能关闭新流。现有 `AgentClient.request()` 可能重连重试，控制连接重连必须重新协商，不跨连接续用旧代。
5. 绑定 `serve_connection` 的退出清理和主端失联超时。任务停止先撤销读写许可、唤醒等帧者，再取消 WGC 请求、限时等待写线程结束。双方各自释放视图、映射和同步句柄。只回收本代资源，停止流不调用注销会话或退出 Agent 的命令。

### 并发规则

- Agent 维护单一 WGC 所有者。切入流前等在途按需请求结束并交接采集资源。流内旧 `frame` 请求从最新已发布帧复制后按旧格式返回，不能再向 WGC 发起并发请求。停流结束后恢复按需捕获。额外读者不等待或重置任务的新帧通知。
- 写端在锁外取图、处理覆盖窗口、转换格式。锁内写像素及元数据，最后发布序号，解锁后通知。读端持锁检查序号和目标，复制完整图像后立即释放。模板、OCR、网络发送和等待线程退出均在锁外。事件只负责唤醒，状态和序号决定能否读，允许跳号，不补读积压帧。
- 锁超时、互斥锁被遗弃、写端异常或数据校验失败均禁止交付可疑帧。采集锁、状态锁、映射锁不能在等待 WGC 取消或线程退出时交叉持有。关闭超时将此采集实例标记不可用，禁止在旧线程仍占用 WGC 时并发回退。
- 当前 `Agent.frame()` 调用的 `do_get_frame_wait(2)` 只限制请求锁等待，不能当成采集或退出的总时限。S2 必须注入“已取得锁但无新画面”的情况，验证取消路径能唤醒写端，控制面和输入不会等待同一把采集锁。

## 4. 故障处置与输入边界

|事件|必须行为|
|---|---|
|旧 Agent、原生后端不可用、无全局映射创建权限|启动阶段返回不支持及原因。回收部分资源，仍允许原生按需截图。|
|指令到达前没有新帧、短时慢帧|在本次截止时间内等新帧。单次超时不重启流，不补发输入。连续失去进展时检查写端状态。|
|暂停、停止、任务异常、设备切换、程序退出|撤销当前代与待执行操作，取消等待并清理。恢复时重新申请，不复用暂停前画面。任务取消不触发自动回退。|
|窗口变化、失焦、尺寸变化、RDP 断开或 Agent 重启|立即禁止旧代继续驱动动作。恢复后重新核对身份、前台、尺寸及首张新帧，通知任务重新识别。禁止自动跨目标续跑。|
|采集线程失败或卡死|控制面保持响应并暴露错误。确认写端已释放且原目标仍有效，才允许显式切回原生并获取新帧。不能确认时停任务，不能静默使用缓存。|

主端通过普通输入连接协商 `frame_stream_input_v1`，比对控制连接对应的 Agent 实例，绕过窗口信息缓存重新查询目标。发送 `stream_input` 前再次检查任务、设备、停止事件和截止时间。旧 Agent 不支持该命令时直接报错。决策字段沿用 `stream_start` 的目标和布局，加上 `seq`、`capture_ns` 与绝对截止时间 `expires_ns`。

Agent 执行前复查当前代、发布记录、WTS 会话状态、PID、HWND、尺寸、前台和停止事件。绑定操作保留遮挡检查，失焦时不尝试抢回前台。停止与输入竞争时以每次实际输入前的最后一次校验为界，已发出的动作无法撤回。提交后丢失回执、回执无效或部分执行时报告结果未知。普通输入与绑定输入都不会因套接字异常自动重发。

每代流固定使用同一 WGC 会话。原生会话报错后，写端先撤销本代，再取消请求和关闭采集。写端开始发布后，如果连续 5 秒没有新发布，下一次心跳、输入校验或调试读图会使本代失效并报告 `CaptureStalled`。写线程退出前继续独占采集。专用的 `stream_recover_frame` 会核对最后一代已经退出，在按需采集前后复查原目标，并拒绝采集中途换代的结果。

## 5. 分阶段交付

|顺序|交付内容|通过条件|
|---|---|---|
|S1 帧契约和传输|独立实现布局、映射、读写和资源所有权，先用合成图案测试|覆盖重复序号、跳号、过早帧、跨代、坏头、溢出、超时、停止唤醒、锁遗弃、异常退出。读出的旧数组不会被后续帧改写。|
|S2 Agent 写线程和控制协议|能力协商、按需与持续互斥、启停、状态、连接清理|新旧端混用均可按需读。并行请求调试截图、输入和状态时，只有一个 WGC 所有者，断开持有连接能释放流。|
|S3 任务接入|上下文、元数据、执行器缓存、设备切换、暂停与退出|普通任务无行为变化。两个读入口不重复消费，同帧快照一致。取消等待不会落入 1 秒重试。|
|S4 故障和输入保护|隔离测试 Agent 中注入故障，核验输入与回退|写端抛错、卡住、持锁失败、主端退出、断连、重连及目标替换时，无旧帧驱动动作、无重复提交或遗留对象。|
|S5 打包与验收|Windows x64 原生 wheel、独立动态测试窗口、最小示例任务|从安装包运行下述对照，验证默认按需、显式开流、关闭后恢复按需和新旧端兼容。|

每阶段独立提交与回归。S1 使用[合成帧测试](../../tests/test_child_session_stream.py)、[Win32 进程测试](../../tests/test_child_session_stream_win32.py)和[跨会话实测](../../tests/test_child_session_stream_cross_session.py)。生产路径的 Win32 对象统一使用 `Global\`。普通权限不足时验证明确报错，依赖创建权限的测试显示跳过。以管理员权限运行时，创建失败会导致测试失败。生产路径不自动降级或提权。

S3 的[调度测试](../../tests/test_child_session_stream_task.py)使用真实帧游标和内存替身，[MCP 联测](../../tests/test_child_session_stream_mcp.py)使用 `Global\` 映射和真实套接字。设备与兼容性用例见 [test_child_session.py](../../tests/test_child_session.py)、[test_device_manager.py](../../tests/test_device_manager.py) 和 [test_task_executor_next_frame.py](../../tests/test_task_executor_next_frame.py)。

### S1 跨会话实测

Windows x64、Python 3.12.10。同一用户的主会话 1 和子会话 2 均以管理员权限运行测试进程。主端通过 Windows 查询子会话 ID，并复核写端 PID 34344 所属会话。复测时子会话处于连接状态（Active），测试结束后断开临时 RDP 预览，保留子会话登录。未操作游戏。

主端独占创建 `Global\` 映射、互斥锁与两个事件。写端绑定自己的消息窗口并打开现有对象。12 张 1920×1080 BGR8 合成帧的序号、目标、时间顺序和全部像素均通过校验。写端关闭后，主端收到停止信号，已复制数组仍然有效。两端关闭后可独占重建同名对象。该用例逐帧握手，不能用于推断帧率或 WGC 性能。

复测时在仓库根目录打开管理员 PowerShell，保留已登录的同用户 Windows 子会话。用例通过任务计划程序的 [RunEx](https://learn.microsoft.com/en-us/windows/win32/taskschd/registeredtask-runex) 在指定子会话启动一次性测试进程，结束后删除任务。临时目录仅传递控制信息，像素始终走共享内存。显式启用后如果缺少子会话或管理员权限，用例会失败。

```powershell
$env:OK_CHILD_SESSION_STREAM_TEST = '1'
try {
    $files = (Get-ChildItem tests/test_child_session_stream*.py).FullName
    & .\.venv\Scripts\python.exe -m pytest @files -o addopts=-ra -q -s
} finally {
    Remove-Item Env:OK_CHILD_SESSION_STREAM_TEST
}
```

### 验收方法

1. **合成帧测试**。写端生成按帧号确定的像素图案，在多个位置重复编码同一编号。读端校验整帧内容、尺寸、通道顺序和序号。模拟消费耗时 0、20、50、100、500 ms，允许跳号，拒绝半帧、同一序号重复交付及旧代帧。暂停消费者后先让写端发布多帧再固定写端，断言恢复后首读就是最后一次完整发布。
2. **独立窗口测试**。在隔离的 Windows 子会话中启动可调尺寸和刷新频率的测试窗口。交替展示静止画面和带可解码编号的动态画面。收到测试输入后更新独立的响应计数器并重绘。只向该窗口发送输入，失焦时停止。记录实际绘制次数，区分窗口画面编号与底座发布序号。静止画面允许像素相同。
3. **同机对照**。覆盖普通权限与提权组合、720p 和 1080p、运行中调整尺寸及多档刷新频率。按需与持续路径交错运行，分别测试纯读取和并发调试截图。每组至少 60 次输入，核对发送、回执、窗口计数和主端首次看到对应计数的时间。报告不同画面每秒、跳号、读取帧龄、输入回执和画面反馈的 P50/P95 及超时次数。按实际绘制频率解释吞吐，按需路径缺少采集时间时标为不可用。
4. **长跑与恢复**。连续运行至少 60 分钟，首尾各 5 分钟对比有效 FPS、帧龄、CPU、工作集、私有提交、句柄和最长停顿。重复启停至少 30 次，检查对象全部释放和资源增长是否趋稳。断开时保留目标进程，不以注销代替断连。记录人工重连与自动恢复各自结果。
5. **安装包验证**。按 [Windows wheel 构建流程](../../.github/workflows/publish.yml) 使用明确的构建版本和原生构建选项。在隔离环境验证包与新旧 Agent 配对，保留官方 3.0.37 回退。
