# MindXL Fork 维护约定

[MindXL/ok-script](https://github.com/MindXL/ok-script) 在上游版本上维护 ChildSession 扩展。用 `origin` 保存本仓库，用 `upstream` 跟踪 [ok-oldking/ok-script](https://github.com/ok-oldking/ok-script)。发布步骤见[发行指南](release.md)。

## 分支与合并

按改动的交付对象选择短期分支。准备贡献给上游的通用改动从官方基线独立开发，MindXL 可以提前合入、适配和发布，无需等待上游接受 PR。

| 分支 | 起点 | 用途 |
| --- | --- | --- |
| `feature/*`、`fix/*`、`ci/*` | MindXL `master` | Fork 专属功能、修复和发布流程 |
| `upstream/fix/*`、`upstream/feature/*` | 官方正式标签或核实过的上游目标分支提交 | 通用修复或功能，作为上游 PR 的来源分支 |
| `adapt/*` | MindXL `master` | 合入通用分支，解决与 Fork 扩展的冲突并补充适配 |

- MindXL 主线及所有分支的普通提交按功能、测试、打包、文档等逻辑拆分，遵循 Conventional Commits。标题格式为 `type(scope): description`，省略作用域时使用 `type: description`。
- 按改动目的选择类型，如 `feat`、`fix`、`test`、`docs`、`refactor`、`perf`、`build`、`ci`、`chore`。同一模块沿用已有作用域，例如 `fix(child-session): Validate the agent handshake`。
- 普通提交的标题和正文统一使用英文，标题中的描述用祈使语气概括改动。新增代码注释沿用上游的英文风格。
- 向上游提交 PR 时，标题采用中英双语，正文以中文为主，必要时补充英文摘要。
- 推送、打标签和向上游提交 PR 均需明确授权。
- 如果 B 依赖 A，可以从 A 开始开发 B。两个功能需要分别查看或回退时，先把 A 合入 `master`，再把 B 直接合入 `master`。只有一起交付的子任务才逐级合入父分支。
- 所有合并使用 `git merge --no-ff --no-edit <分支或标签>`。即使能快进也保留合并提交，沿用 Git 自动生成的消息，不添加类型前缀，不传 `-m`。用 `git log --first-parent --oneline` 核对主线。
- 正式验收后保留对应提交，用新提交修正问题。保留已发布的 tag、安装包、哈希和实测记录。确认远程已保存并获得清理授权后，才用 `git branch -d` 删除已合并分支。

## 向上游贡献并在 Fork 提前使用

1. **选定共同基线。** 优先选用 MindXL 已合入且适用于上游目标分支的官方正式标签。先用 `git merge-base --is-ancestor <官方标签> master` 核实。若通用修改依赖更新的官方版本，先按下节评估并同步该版本，避免通过修复分支把无关的上游提交带入 Fork。
2. **独立开发通用改动。** 从选定基线创建通用分支，在官方代码上独立运行回归。只包含上游所需的实现、测试和文档。不要把 MindXL 主线或适配分支合回通用分支。
3. **在 Fork 验证和交付。** 从 MindXL `master` 创建 `adapt/*`，合入通用分支。冲突在适配分支解决，额外的 Fork 改动和测试单独提交。验收后将适配分支合入 `master`，按[发行指南](release.md)发布。无需额外适配时可直接将通用分支合入 `master`。
4. **独立提交上游 PR。** 这一步可以与 Fork 适配并行。更新并核实上游目标分支，用 `git log --oneline upstream/master..HEAD` 和 `git diff --stat upstream/master...HEAD` 在通用分支检查提交和文件范围。获授权后将通用分支推到 `origin`，在 GitHub 选择 `ok-oldking/ok-script:master` 为目标、`MindXL/ok-script` 的通用分支为来源。

下例以已合入的官方 `v3.0.38` 演示分支关系。实际操作时替换基线和主题，在各阶段完成提交和验证后再继续。

```powershell
$base = 'v3.0.38'
$common = 'upstream/fix/child-session-elevation'
$adapt = 'adapt/child-session-elevation'
git switch -c $common $base
# 提交通用修复及测试，在官方基线上验证

git switch -c $adapt master
git merge --no-ff --no-edit $common
# 单独提交 MindXL 适配及测试，完成 Fork 验收

git switch master
git merge --no-ff --no-edit $adapt
```

例如，ChildSession 提权修复应在官方代码中保留普通截图资源清理。持续截图流占用检查、共享内存回收和决策帧输入保护放在 MindXL 适配分支。消费项目自己的启动器改动留在消费项目仓库。

### PR 审核与后续同步

- 审核期间在通用分支追加修正，已合入 Fork 的提交避免变基或强推。需要提前使用修正时，从当前 MindXL `master` 新建适配分支，再次合入通用分支并回归。
- 官方发布后按下节同步正式标签。普通合并可检查原提交是否已成为官方标签的祖先。若上游采用 Squash 或 Rebase 合并，提交哈希可能变化，需对照 PR、实际差异与回归结果判断是否已覆盖，避免重复应用补丁。
- 若上游另行实现，核对行为后用新提交移除重复逻辑，保留仍需要的 Fork 适配。若 PR 未处理或未被接受，继续维护 Fork 中的修复，每次同步时复查。

## 同步官方版本

先核对远程和工作区。下例演示从官方 `v3.0.37` 升到 `v3.0.38`。按实际版本替换变量，只取目标官方标签。若新版本已经是主线祖先，跳过合并。

```powershell
git remote -v
git status --short --branch
git switch master
$from = 'v3.0.37'
$to = 'v3.0.38'
git fetch --no-tags upstream tag $to
git log --oneline "$from..$to"
git diff --stat $from $to
git diff $from $to -- .github/workflows .github/scripts pyproject.toml setup.py native
git merge --no-ff --no-edit $to
```

命令失败时先排查。遇到冲突，逐项核对双方改动，解决后暂存相关文件，用 `git commit --no-edit` 完成合并。核对官方构建矩阵、原生模块和依赖的变化，保留本仓库的标签筛选、Release 附件和 Pages 部署。检查新增工作流，避免意外发布到公共 PyPI。

运行相关回归和安装包自检。对照下表确认上游是否已提供同等功能，再决定是否保留定制实现。ChildSession 实测遵循 [AGENTS.md](../../AGENTS.md) 中的会话与权限要求。

### 定制与贡献记录

创建 PR、发布 Fork 版本或确认官方正式版本已包含改动时更新下表。上游 PR 合并后、正式版发布前，采用版本仍记为待发布。

| 改动 | 上游 PR | Fork 首次发布 | 官方采用版本 | 状态与参考 |
| --- | --- | --- | --- | --- |
| 按任务持续截图、决策帧输入保护和故障恢复 | — | `3.0.38+mindxl.1` | — | Fork 专属 · [设计](child-session-stream.md) · [验收](child-session-stream-s5.md) |
| 普通和决策帧绑定的原生相对鼠标输入 | — | `3.0.38+mindxl.1` | — | Fork 专属 · [设计](child-session-relative-input.md) · [交付记录](child-session-relative-input-r5.md) |
| ChildSession 管理员 Agent 启动竞争修复 | 未提交 | `3.0.39+mindxl.1` | — | 计划贡献 · [恢复与回归检查](child-session-recovery.md) |

## 版本与下游安装

Git 标签采用 `vX.Y.Z+mindxl.N`，包版本去掉开头的 `v`。`X.Y.Z` 是已合入的官方正式版本，`N` 从 1 起按发布递增。升级官方基线后重置为 1。例如 `v3.0.38+mindxl.1`、`v3.0.38+mindxl.2`、`v3.0.39+mindxl.1`。版本号均为示例，实际可用版本见 [Releases](https://github.com/MindXL/ok-script/releases)。

发布并验证索引后，下游在自己的 `requirements.txt` 中加入索引地址并固定完整版本。以下示例适用于带 OCR 和 Qt 的应用。

```text
--find-links https://mindxl.github.io/ok-script/wheels/
ok-script[default,ocr,qt]==3.0.38+mindxl.1
```

保留项目原有的可选依赖和 OpenCV 变体。使用下游自己的虚拟环境执行 `python -m pip install -r requirements.txt`，再运行 `python -m pip check` 并[确认原生模块路径](../../native/README.md#installed-projects)。升级或回退时只改固定版本，重新安装并重启应用。索引暂不可用时可下载 Release 中匹配的 Wheel，在本地目录用 `--find-links` 指向它。

回到官方版时，移除 MindXL 索引并在干净环境安装官方依赖。相同基础版本的 `==3.0.38` 也能匹配已安装的 `3.0.38+mindxl.1`，应核对 `python -m pip show ok-script` 的实际版本。
