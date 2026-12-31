# ChildSession 原生相对鼠标输入

设计基线为 `feature/child-session-stream` 的 `6ffa215`，开发分支为 `feature/child-session-relative-input`。普通输入和决策帧绑定输入均已接通。任务开发见[下游调用指南](../en/child-session.md#native-relative-mouse-input)。维护者可查阅[阶段验收记录](child-session-relative-input-execution-plan.md)、[R4 三种移动方式对照实测](child-session-relative-input-r4.md)和 [R5 交付报告](child-session-relative-input-r5.md)。背景见 [ChildSession 设计](child-session-plan.md)和[决策帧输入](child-session-stream.md#绑定决策帧)。

## 1. 接口与兼容性

现有 [ChildSessionInteraction](../../ok/device/interaction_methods/child_session.py) 将 `move_relative(dx, dy)` 交给 [Agent Input](../../ok/child_session/agent_input.py)。本机 pynput 的 `Controller.move` 读取当前位置并相加，Windows 后端用 `SetCursorPos` 设置结果。依赖相对运动数据的应用可能没有响应。另一个同名的[任务方法](../../ok/task/task.py) `self.move_relative(x, y)` 按客户区比例定位。两者都保留原语义。

给旧方法加 `native=True` 可以少一个方法，但旧 Agent 的参数提取会忽略未知字段，易静默执行旧动作。选择 **ChildSession 专用方法与独立命令** `move_relative_native(dx, dy, *, no_coalesce=False)`。无需改基类、其他设备、默认配置或现有任务。

```python
# 普通 ChildSession 输入
self.executor.interaction.move_relative_native(dx, dy)

# 持续截图时，使用产生决策的那张帧
with self.capture_stream() as stream:
    packet = stream.wait_next(timeout=timeout)
    if packet is not None:
        dx, dy = decide(packet.image)
        inputs = stream.input_for(packet, max_age=max_age)
        inputs.move_relative_native(dx, dy, no_coalesce=True)
```

- 两个分量均为有符号 32 位整数，允许单轴、对角、负数和零。正值向右、向下。主端与 Agent 均拒绝越界、浮点、布尔位移及非布尔开关，禁止隐式截断。每次调用只提交一个事件。
- 位移是 Windows 相对输入量，实际指针位移可能受系统设置影响。不开绝对定位，不查询、居中或复原指针。调用方决定输入量、间隔、反馈帧条件和异常后的新决策。
- 成功正常返回。普通旧方法的 `_call` 会记录并吞掉 `AgentError`，新方法两条路径均须向调用方传播异常。绑定调用必须经过 `_bound_call`，不能降级成普通调用。

## 2. 通信、仲裁与目标校验

保持协议版本 1、原认证和本机 TCP 连接。新 Agent 在 `hello` 和 `ping` 的能力列表中增加 `relative_mouse_v1`，涵盖两种 MOVE 标志。普通请求和绑定请求示意如下，`decision` 沿用完整的现有帧契约。

```python
params = dict(dx=dx, dy=dy, no_coalesce=no_coalesce)
ordinary = dict(cmd="move_relative_native", **params)
bound = dict(cmd="stream_input", action="move_relative_native", params=params,
             decision=protocol.decision_request(packet, expires_ns))
```

|接入位置|约束|
|---|---|
|[protocol.py](../../ok/child_session/protocol.py)、[client.py](../../ok/child_session/client.py)|新命令加入 `INPUT_COMMANDS`，使用输入锁及 `_input_once`。在当前输入连接握手后、发送前核验能力。断线重连重新判断。旧主端忽略新增能力。旧 Agent 缺能力时新调用明确失败，保留旧调用，无探测性输入或自动替代。|
|[agent_server.py](../../ok/child_session/agent_server.py)、[stream_input.py](../../ok/child_session/stream_input.py)|普通和绑定路径共用参数解析、`AgentInputs._lock` 和同一个 Agent 输入对象。普通原生移动在排队前记录 HWND 和 PID，提交前复核二者并要求前台恰为该 HWND。同进程的其他窗口也会被拒绝。两条原生路径均不抢前台，旧命令的前台恢复策略不变。|
|[任务上下文](../../ok/task/capture_stream.py)与[写线程](../../ok/child_session/stream_worker.py)|绑定路径还需 `frame_stream_input_v1`。沿用主端任务与设备配对、连接、会话、窗口、前台、截止时间检查。Agent 取得输入锁后和实际注入前通过 guard 核查代、已发布序号和时间、有效期、目标身份、尺寸及会话，失焦不抢回。|

两条路径都比对发现目标窗口时记录的 HWND 和 PID，拒绝已被另一进程复用的缓存句柄。前台校验与系统注入之间仍有竞争窗口，不能保证事件最终由指定应用消费。

不持有帧互斥锁执行输入，不改变 WGC 线程、共享内存布局、取帧游标、控制心跳或按键释放所有权。无独立输入进程、命名管道、第三方依赖或游戏专用逻辑。

## 3. Win32 边界和结果

在 Agent 内用标准库 `ctypes` 延迟加载 `user32`，声明 [SendInput](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput) 的参数与返回类型，启用线程本地 last-error。按 [INPUT](https://learn.microsoft.com/en-us/windows/win32/api/winuser/ns-winuser-input) 定义 DWORD 类型和自然对齐的鼠标、键盘、硬件联合体。[MOUSEINPUT](https://learn.microsoft.com/en-us/windows/win32/api/winuser/ns-winuser-mouseinput) 使用两个 LONG、三个 DWORD 和指针宽度的 ULONG_PTR。禁止强制紧密打包。

|Windows ABI|MOUSEINPUT 大小|dwExtraInfo 偏移|联合体在 INPUT 中的偏移|INPUT 大小|
|---|---:|---:|---:|---:|
|x86|24|20|4|28|
|x64|32|24|8|40|

以 `sizeof(INPUT)` 传入结构大小。类型为 `INPUT_MOUSE`，标志为 `MOUSEEVENTF_MOVE`，按需或上 `MOUSEEVENTF_MOVE_NOCOALESCE`，其余字段清零。后者控制 `WM_MOUSEMOVE` 合并，Raw Input 接收须独立观测。

|事件|主端可见结果|
|---|---|
|前置检查拒绝或参数无效|未注入。沿用参数、Agent 或流异常。|
|返回 1 且回执完整|确认插入系统输入队列。目标响应另测。|
|返回 0|明确失败。调用前清零、返回后立即读取错误码，即使错误码为零也报告失败。不能据此断定 UIPI。绑定路径须区别于 `guard.submitted` 后的一般异常。|
|进入系统调用后异常、异常计数、发送中断、回执丢失或矛盾|Agent 可回包时标记 `unknown`。主端抛 `InputOutcomeUnknown` 并关闭该连接，禁止重发，包括用旧方法补发。|

## 4. 实施与验收

1. 实现 Win32 封装和参数契约。用假系统调用检查两种 ABI 布局、标志、轴向、边界、调用次数、零返回和未知结果，验证原生路径没有指针位置读写。分开报告布局模拟与真实架构运行。
2. 接通普通与绑定命令。用真实套接字和模拟设备覆盖新旧握手、重连、串行化、预检后过期、失焦、窗口或会话切换、停流、发送后断连、异常回执。断言拒绝时零调用，结果未知时至多一次。回归原有按键、截图及停流。
3. 扩展 [S5 测试窗口](../../benchmarks/child_session_target.py)和[跨会话工具](../../benchmarks/child_session_lab.py)。隔离构建、安装并自检原生 wheel，确认加载安装包及原生 WGC。仅在同用户子会话中对已核验 PID、HWND、窗口类和前台的可控窗口发输入。注册鼠标 Raw Input，分别记录 `WM_INPUT` 的相对分量、`WM_MOUSEMOVE` 和接收时间。测试后释放窗口、Agent、映射及测试任务。
4. 在相同分辨率、呈现频率和权限下交替测试旧移动、MOVE、MOVE 加 NOCOALESCE。普通和决策帧绑定分组。单次输入测调用到回执、窗口接收的 P50/P95。连续输入核对提交量、消息数、方向、累计位移和吞吐。消息无法逐次匹配时只报聚合值。持续截图与无输入基线比较有效帧率、帧龄、跳号和超时。记录样本量、预热、环境、命令和未验证项。
5. 更新[下游指南](../en/child-session.md)、[开发 skill](../../.agents/skills/develop/SKILL.md)、[持续截图参考](../../.agents/skills/develop/references/child-session-stream.md)及测试指引。维护者实测报告单列离线、安装包与子会话证据。具体游戏的镜头效果由下游验收。
