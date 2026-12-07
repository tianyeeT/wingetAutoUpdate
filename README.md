# wingetAutoUpdate

定时检查 `config/packages.yaml` 里的软件包，把 GitHub 上的新版本提交到 [microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs)。另外每周对照 winget 上已经合并的安装清单，把配置里缺少或标错的架构补进一份 Pull Request，供人工合并。也可以开一个 issue，把已经在 winget 里的软件包加进这份配置。

这些 workflow 都不会直接推送到默认分支。更新 winget 清单由 Komac 向 `microsoft/winget-pkgs` 开 PR；同步配置、以及通过 issue 添加软件包，都由本仓库的 workflow 向本仓库开 PR。

## 配置 `config/packages.yaml`

`packages` 是一个列表。被注释掉的条目不会参与检查。

| 字段 | 含义 |
| --- | --- |
| `id` | 日志里使用的短名字 |
| `winget-id` | winget 包标识，例如 `Casey.Just` |
| `version-source` | 上游版本来源。`type: github` 时填写 `owner` 和 `repo`，读取最新 release 的 tag。也支持 `api` 和 `webpage` |
| `version-parser` | `type: regex` 时用 `pattern` 从 tag 中取出版本，`tag-filter` 不符合则忽略该 tag |
| `installers` | 安装包列表。每项包含 `architecture`（`x86`、`x64`、`arm64`、`neutral` 等）、`url`、`installer-type`。可选 `scope`（`user` 或 `machine`），只有同一架构下还要区分安装范围时才需要 |
| `skip-checks` | 列表里包含 `url-check` 时，回退到配置 URL 时不做可访问性检查。从上一版清单推导出的 URL 仍会检查 |

`url` 里的占位符：

- `{version}`：点分版本，例如 `1.2.3`
- `{version_underscore}`：下划线版本，例如 `1_2_3`
- `{version//./_}`：旧写法，仍然会展开成下划线版本。新配置请用 `{version_underscore}`

版本号不在 URL 里、或者写成 `1-2-3` 这类其它格式时，无法自动生成模板，同步任务会跳过并写在 PR 说明里。

配置格式保持兼容：已有字段不用改。同步任务只在架构缺失或标错时追加、改正条目，不会因为清单里的 URL 换了文件名就改掉已经标对的架构。

## 更新 workflow

`.github/workflows/winget-update.yml` 大约每天跑 12 次，也可以手动触发。它对每个包：

1. 读取上游最新版本，并按数字顺序（不是字符串顺序）读取 winget-pkgs 里的最新版本目录。`1.10.0` 比 `1.9.0` 新。
2. 如果这份版本的目录已经在 winget-pkgs 里，或者同一包和版本已经有 open、merged 或 closed 的 PR，就跳过并记下 PR 链接。Komac 遇到已有 PR（包括已关闭的）会退出 0 且不再开新 PR，这种情况也算跳过，不算提交失败。
3. 读取上一版 installer manifest，把其中每个安装包 URL 里的旧版本换成新版本，并用 HEAD（失败则 GET）确认链接有效。这样 arm64 等行会各自拿到自己的 URL，而不是沿用上一次清单时被填成同一个 x64 链接。
4. 无法从上一版清单得到完整且有效的 URL 时，回退到 `packages.yaml`，同样做可访问性检查。配置必须盖住上一版清单里的每个架构。
5. 上面两步仍不完整（链接 404、版本号无法套进 URL，或上一版有的架构配置里没有）时，读取该包 GitHub `releases/latest`。tag 对不上这次要提交的版本时，改取 `releases/tags/<version>` 或 `releases/tags/v<version>`。只从资源里挑 Windows 安装包：扩展名是 exe、msi、msix、appx、zip、7z，或文件名含 win/windows，并排除 linux、macos、dmg、AppImage，以及校验和、签名文件。架构从文件名判断（x64/amd64/win64、x86/win32/ia32、arm64/aarch64；`x86_64` 算 x64）。同一架构有多个文件时，优先沿用上一版清单或配置里的安装类型（exe、zip、msi、7z）。只换了连字符和下划线的文件名（例如 `win-setup` 与 `win_setup`）视为同一个安装包。对不上或分不清的文件会跳过并写明原因。
6. 上一版清单里的某个架构，在新 release 的资源里确认已经不存在，就从这次提交里去掉，并写明是因为新版本不再提供。仅仅是模板 URL 返回 404、但 release 里仍有改名后的同架构文件时，不会去掉。读不到 release 时也不去掉，整包跳过。
7. 新 release 里多出来、且能明确判断的 Windows 架构（例如 arm64）会一并提交，不要求 `packages.yaml` 事先写上。
8. 交给 Komac 的 URL 每种安装包只保留一个（架构，再加上安装类型和 scope）。同一文件给 user / machine 两个 scope 用时，URL 只传一次。
9. Komac 2.14 的 `update --urls` 会继承上一版的全部 installer。少传一个 URL 不会删掉对应架构，反而可能把别的架构的链接填进去，造成 DuplicateInstallerEntry；多出来的架构也不会被加进清单。因此只要要删掉已确认消失的架构，或要加上新架构，脚本会先 `komac update --dry-run --output <目录>` 生成清单，再改写其中的 installer：去掉消失的行、写上选中的 URL，并补上新架构（SHA256 用 Komac 已经算好的值，否则用 release asset 的 sha256）。然后用同一套重复项检查（相同的安装类型、架构、locale，且 scope 没有区分开）。通过后执行 `komac submit <目录> --yes`，提交的是改写后的清单，而不是再跑一遍会继承旧行的 `update`。无法安全去掉继承行时跳过，不会提交。
10. 不需要改清单结构时，仍用 `komac update --dry-run --output <目录>` 检查重复项，通过后再 `komac update ... --submit`。有重复就跳过。全部包处理完之后，只要有一次提交失败，job 就以非 0 退出。

### 更新 workflow 需要的权限和 secret

job 权限：`contents: read`、`pull-requests: write`、`issues: write`（Komac 用 token 向 winget-pkgs 开 PR，这里的权限给 Actions 自己的 checkout 用）。

| Secret | 用途 |
| --- | --- |
| `GITHUB_TOKEN` | 自动提供。脚本用它读取 GitHub release 和 winget-pkgs |
| `WINGET_PKGS_TOKEN` | 经典 PAT，勾选 `public_repo`。Komac 用它向 `microsoft/winget-pkgs` 开 PR。fine-grained token 目前不能创建那个 PR |
| `GIT_USER_NAME` / `GIT_USER_EMAIL` | 可选。不设置时用 `Winget Bot` / `bot@example.com` |

## 同步 workflow

`.github/workflows/sync-installers.yml` 每周一 06:00 UTC 跑一次，也可以 `workflow_dispatch`。它不会修改 winget-pkgs。

对配置里的每个包，读取 winget-pkgs 默认分支上最新版本的 installer manifest：

- 配置里没有的架构：用清单 URL 生成模板，确认把清单版本代回去之后链接仍可访问，然后追加一条 installer。
- 配置 URL 其实对应另一个架构（例如标成 x64，文件名却是 `win-x86`）：改正 `architecture`。
- 版本号不在 URL 里、模板代回后对不上、或链接打不开：跳过，写进 PR 正文和 job summary。
- 架构已经标对、只是 URL 和清单不一致：不改文件，在说明里记一笔。

有改动时，workflow 推送分支 `sync/winget-installers-<run id>` 并打开 PR。没有改动则不开 PR。默认分支不会被直接推送。

### 同步 workflow 需要的权限

```yaml
permissions:
  contents: write
  pull-requests: write
```

`contents: write` 用来推送同步分支，`pull-requests: write` 用来创建 PR。使用 Actions 自带的 `GITHUB_TOKEN` 即可，不需要 `WINGET_PKGS_TOKEN`。这个 token 对公开的 `microsoft/winget-pkgs` 只做读取。

本地预览（不写文件、不开 PR）：

```bash
python scripts/sync_installers.py --config config/packages.yaml --summary-file sync-report.md
```

确认之后再加 `--write` 更新 yaml。`--write` 也只改工作区文件。

## 通过 issue 添加软件包

`.github/workflows/add-package.yml` 在带 `add-package` 标签的 issue 被打开、编辑或打上该标签时运行，也可以用 `workflow_dispatch` 手动填 issue 编号。它只处理已经在 `microsoft/winget-pkgs` master 上的软件包。还没进 winget 的新软件包不在这个流程里。

用仓库所有者，或有 write / maintain / admin 权限的账号开 issue，并选「添加软件包」表单。填写 **winget 包标识**（例如 `Casey.Just`）或 **GitHub 仓库**（例如 `https://github.com/casey/just`），至少一项。安装类型、安装范围和备注可以留空。陌生人开的 issue 会被跳过，配置不会改。

脚本 `scripts/add_package.py` 复用同步任务里的清单读取和 URL 模板：

1. 包标识：读取 winget-pkgs master 上最新版本的 installer manifest，从 `InstallerUrl` 或 `PackageUrl` 得到 GitHub 仓库。
2. 只给了 GitHub 仓库：在 winget-pkgs 里搜索安装包 URL 指向该仓库的清单。找不到就说明还没进 winget，issue 保持打开。
3. 按现有 schema 生成一条配置：`version-source` 固定为 GitHub Releases，清单里的每个架构各一条，URL 写成 `{version}`（文件名是 `1_2_3` 时用 `{version_underscore}`），并带上 `installer-type`。
4. 用该仓库最新 Release 的版本代回模板，再用 HEAD（失败则 GET）确认链接能打开。模板化不了，或链接打不开，就整包跳过。
5. `config/packages.yaml` 里已经有同一个 `winget-id`（包括被注释掉的条目）则拒绝重复添加。
6. 最近 90 天内，如果这个包在 winget-pkgs 的提交或 PR 是由其他自动更新账号写的，就跳过，避免两边同时改清单。账号片段在 `scripts/add_package.py` 顶部的 `AUTOMATED_UPDATER_MARKERS`（Dumplings / SpecterShell、Anthelion、vedantmgoyal、wingetbot 一类）。只看作者，不看帮人合并的 committer。

成功时，workflow 推送分支 `add-package/issue-<编号>`（不会推默认分支），打开 Pull Request，正文含 `Closes #<issue>`，并在 issue 里用中文留言。失败时用中文说明原因，issue 保持打开。

目前只支持 GitHub Releases 作为版本来源。tag 需要是版本号，可以带一个 `v` 前缀。

### 使用前需要做的设置

1. 在本仓库创建一个名为 `add-package` 的 label。issue 表单只会套用已经存在的 label；workflow 也会尝试创建它，但第一次用表单之前需要先有这个 label。
2. 打开仓库 Settings → Actions → General → Workflow permissions，勾选 **Allow GitHub Actions to create and approve pull requests**。没勾的话，`GITHUB_TOKEN` 不能在本仓库创建 Pull Request。
3. 可选：已经用于向 winget-pkgs 提交更新的 secret `WINGET_PKGS_TOKEN`。配置了的话，读取 GitHub API 时会优先用它，减轻 `GITHUB_TOKEN` 的速率限制。不配置也可以跑。这个 token 只用来读，不用来向 winget-pkgs 提交新软件包。

workflow 权限：

```yaml
permissions:
  contents: write
  pull-requests: write
  issues: write
```

`contents: write` 用来推送 `add-package/issue-*` 分支，`pull-requests: write` 用来创建或更新 PR，`issues: write` 用来评论 issue。用 Actions 自带的 `GITHUB_TOKEN` 即可。

本地预览（不写文件、不开 PR）：

```bash
python scripts/add_package.py --config config/packages.yaml --winget-id Casey.Just --dry-run
python scripts/add_package.py --config config/packages.yaml --github-repo https://github.com/casey/just --dry-run
```

确认之后再加 `--write`。`--write` 也只改工作区里的 yaml，不会提交。

## 测试

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

测试覆盖 URL 模板、版本排序和重复 installer 判断。网络请求都是 mock，不会向 winget-pkgs 提交任何内容。

## 依赖

- Python 3.11
- `requirements.txt`（含 `ruamel.yaml`，同步时尽量保留 `packages.yaml` 的注释和缩进）
- [Komac 2.14.0](https://github.com/russellbanks/Komac/releases/tag/v2.14.0)，由更新 workflow 安装。`update` 支持 `--version`、`--urls`、`--submit`、`--dry-run` 和 `--output`，但不能删除已有 installer。去掉架构时改用 `submit <目录> --yes` 提交整理后的清单
