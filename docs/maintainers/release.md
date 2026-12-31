# 发布 MindXL 版本

[发布工作流](../../.github/workflows/publish.yml) 将六个发行文件上传到 [GitHub Release](https://github.com/MindXL/ok-script/releases)，再部署 [Wheel 索引](https://mindxl.github.io/ok-script/wheels/)。Actions 产物只用于任务间传递文件。本仓库不向公共 PyPI 发布，无需 PyPI 令牌。

## 首次发布前

1. 在 `MindXL/ok-script` 确认 GitHub Actions 已启用且允许工作流使用的 actions。发布任务需要 `contents: write`，Pages 任务需要 `pages: write` 和 `id-token: write`。
2. 在 **Settings → Pages → Build and deployment** 选择 **GitHub Actions**。检查 `github-pages` 环境允许从 MindXL 标签部署。工作流管理整个 Pages 站点，索引位于 `/ok-script/wheels/`。详情见 [GitHub Pages 工作流配置](https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-workflows-with-github-pages)。
3. 按 [Fork 维护约定](fork.md) 核对官方基线和发布序号。确认工作区干净，目标提交已合入本地 `master`，回归和打包检查通过。遇到未提交的改动时先确认发布范围。

## 检查与发布

下面用首版号举例。先核对远程地址、主线历史和本地、远程标签。已存在的版本不可复用。官方标签必须指向发布提交的祖先，版本号各段不带前导零。

```powershell
$tag = 'v3.0.38+mindxl.1'
git status --short --branch
git remote -v
git log --first-parent -5 --oneline
git tag --list $tag
git ls-remote --tags origin "refs/tags/$tag"
git merge-base --is-ancestor ($tag.Split('+')[0]) master
```

仅在明确获准创建标签并推送后执行以下命令。逐条确认成功，只推送本次主分支和指定标签。普通分支推送不会触发本发布工作流。

```powershell
git push origin master
git tag $tag master
git push origin "refs/tags/$tag"
```

## 验证

1. 查看 [Publish MindXL Release](https://github.com/MindXL/ok-script/actions/workflows/publish.yml)。版本校验去掉开头的 `v`，通过 `OK_SCRIPT_BUILD_VERSION` 传给构建。Windows x64 构建 CPython 3.11～3.14 的四个原生 Wheel，Linux 构建通用 Wheel 和源码包。每个任务都检查发行文件，并在源码导入路径外运行[安装包自检](../../.github/scripts/check_wheel.py)。
2. 检查 Release 的六个附件和说明。首次说明从对应上游版本算起，后续从主线前一个 MindXL 标签算起，列出期间的非合并提交。
3. Pages 从已发布的 MindXL 正式版重新生成索引。确认本版有五个带 SHA-256 的 Wheel 链接，旧版仍可访问。可在 Windows x64 的干净虚拟环境下载验包，核对文件名含当前 Python 对应的 `cp3xx` 和 `win_amd64`。

```powershell
$py = '.\.venv\Scripts\python.exe'
$dir = Join-Path $env:TEMP ("ok-wheel-" + [guid]::NewGuid())
& $py -m pip download --no-index --no-deps --only-binary=:all: --dest $dir --find-links https://mindxl.github.io/ok-script/wheels/ "ok-script==$($tag.Substring(1))"
Get-ChildItem $dir -Filter *.whl | Get-FileHash -Algorithm SHA256
```

4. 确认[下游安装](fork.md#版本与下游安装)和原生模块加载，记录版本、提交、工作流结果、Release 与索引地址。

## 失败处理

保留原标签和已发布的附件。先检查失败任务、日志、Release 草稿和已有附件。临时故障可在确认不会重复发布后重跑失败的任务。若仅 Pages 失败，修正部署设置后只重跑失败的 Pages 任务，它会重新读取历次 Release。若需要修改已打标签的代码，先报告问题，修复后按新序号另行申请发布。
