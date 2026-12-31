# MindXL Fork 维护约定

[MindXL/ok-script](https://github.com/MindXL/ok-script) 在上游版本上维护 ChildSession 扩展。用 `origin` 保存本仓库，用 `upstream` 跟踪 [ok-oldking/ok-script](https://github.com/ok-oldking/ok-script)。发布步骤见[发行指南](release.md)。

## 分支与合并

- 从 `master` 建立短期分支。功能用 `feature/`，修复用 `fix/`，发布流程用 `ci/`。普通提交用中文说明目的，按功能、测试、打包、文档拆分。
- 如果 B 依赖 A，可以从 A 开始开发 B。两个功能需要分别查看或回退时，先把 A 合入 `master`，再把 B 直接合入 `master`。只有一起交付的子任务才逐级合入父分支。
- 所有合并使用 `git merge --no-ff --no-edit <分支或标签>`。即使能快进也保留合并提交，沿用 Git 自动生成的消息，不传 `-m`。用 `git log --first-parent --oneline` 核对主线。
- 正式验收后保留对应提交，用新提交修正问题。保留已发布的 tag、安装包、哈希和实测记录。确认远程已保存并获得清理授权后，才用 `git branch -d` 删除已合并分支。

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

| 定制功能 | 维护参考 |
| --- | --- |
| 按任务持续截图、决策帧输入保护和故障恢复 | [设计](child-session-stream.md) · [验收](child-session-stream-s5.md) |
| 普通和决策帧绑定的原生相对鼠标输入 | [设计](child-session-relative-input.md) · [交付记录](child-session-relative-input-r5.md) |

## 版本与下游安装

Git 标签采用 `vX.Y.Z+mindxl.N`，包版本去掉开头的 `v`。`X.Y.Z` 是已合入的官方正式版本，`N` 从 1 起按发布递增。升级官方基线后重置为 1。例如 `v3.0.38+mindxl.1`、`v3.0.38+mindxl.2`、`v3.0.39+mindxl.1`。版本号均为示例，实际可用版本见 [Releases](https://github.com/MindXL/ok-script/releases)。

发布并验证索引后，下游在自己的 `requirements.txt` 中加入索引地址并固定完整版本。以下示例适用于带 OCR 和 Qt 的应用。

```text
--find-links https://mindxl.github.io/ok-script/wheels/
ok-script[default,ocr,qt]==3.0.38+mindxl.1
```

保留项目原有的可选依赖和 OpenCV 变体。使用下游自己的虚拟环境执行 `python -m pip install -r requirements.txt`，再运行 `python -m pip check` 并[确认原生模块路径](../../native/README.md#installed-projects)。升级或回退时只改固定版本，重新安装并重启应用。索引暂不可用时可下载 Release 中匹配的 Wheel，在本地目录用 `--find-links` 指向它。

回到官方版时，移除 MindXL 索引并在干净环境安装官方依赖。相同基础版本的 `==3.0.38` 也能匹配已安装的 `3.0.38+mindxl.1`，应核对 `python -m pip show ok-script` 的实际版本。
