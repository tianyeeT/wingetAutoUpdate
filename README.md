# wingetAutoUpdate

定时检查 `config/packages.yaml` 里的软件包，把 GitHub 上的新版本提交到 [microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs)。另外每周对照 winget 上已经合并的安装清单，把配置里缺少或标错的架构补进一份 Pull Request，供人工合并。也可以开一个 issue，把已经在 winget 里的软件包加进这份配置。

这些 workflow 都不会直接推送到默认分支。更新 winget 清单由 Komac 向 `microsoft/winget-pkgs` 开 PR；同步配置、以及通过 issue 添加软件包，都由本仓库的 workflow 向本仓库开 PR。

## 流程

下面几张图只概括三条 workflow 怎么读配置、何时开 Pull Request，后面的章节仍是逐步说明。这些流程都不会直接推送默认分支。

### 总览

```mermaid
flowchart TD
  yaml["config/packages.yaml<br/>共享配置"]

  subgraph checkFlow ["更新检查"]
    direction TB
    checkStart["约每天 12 次，或手动<br/>读取 yaml"] --> checkNew{"有新版本？"}
    checkNew -->|否| checkSkip["跳过"]
    checkNew -->|是| checkPr["Komac 开 PR 到<br/>microsoft/winget-pkgs<br/>不推本仓库默认分支"]
  end

  subgraph syncFlow ["同步架构"]
    direction TB
    syncStart["周一 06:00 UTC<br/>或手动"] --> syncCmp["对照最新已合并的<br/>installer manifest"]
    syncCmp --> syncNeed{"yaml 要补架构<br/>或改正标签？"}
    syncNeed -->|否| syncNone["不开 PR"]
    syncNeed -->|是| syncPr["向本仓库开 PR<br/>不推默认分支"]
    syncPr --> syncMerge["所有者合并后<br/>yaml 才更新"]
  end

  subgraph addFlow ["开 issue 添加包"]
    direction TB
    issueStart["带 add-package<br/>标签的 issue"] --> issueWho{"所有者，或有<br/>write、maintain<br/>或 admin？"}
    issueWho -->|否| issueDeny["跳过陌生人的 issue<br/>配置不改"]
    issueWho -->|是| issuePr["向本仓库开 PR<br/>不推默认分支"]
    issuePr --> issueMerge["合并后 yaml 才更新"]
  end

  yaml --> checkStart
  yaml --> syncStart
  yaml --> issueStart
```

### 更新检查（单个包）

```mermaid
flowchart TD
  readPkg["从 yaml 读取一个包"] --> upstream["取上游最新版本"]
  upstream --> wingetVer["取 winget 最新版本<br/>按数字排序<br/>1.10 比 1.9 新"]
  wingetVer --> isNewer{"上游更新？"}
  isNewer -->|否| skipOld["跳过"]
  isNewer -->|是| already{"版本目录已在<br/>winget-pkgs？<br/>或同包同版本已有<br/>open、merged、<br/>非 Stale 的 closed PR？"}
  already -->|是| skipPr["跳过并记下 PR<br/>Stale 关闭则<br/>--skip-pr-check<br/>重新提交"]

  subgraph resolveUrl ["按顺序解析 URL"]
    direction TB
    urlEntry["先看上一版清单<br/>把版本换进去<br/>HEAD，失败则 GET"] --> prevOk{"完整且有效？"}
    prevOk -->|否| fromYaml["再看 yaml 模板<br/>再检查链接"]
    fromYaml --> yamlOk{"仍然完整？"}
    yamlOk -->|否| fromRel["最后看该版本的<br/>GitHub release"]
    fromRel --> relOk{"读得到 release？"}
    relOk -->|否| skipRel["整包跳过<br/>不删架构"]
    relOk -->|是| matchWin["只留 Windows 安装包<br/>exe、msi、msix<br/>appx、zip、7z<br/>或文件名含 win、windows"]
    matchWin --> matchDrop["去掉 linux、macos、dmg<br/>以及 AppImage<br/>校验和和签名"]
    matchDrop --> matchRule["架构从文件名判断<br/>优先上一版安装类型<br/>连字符与下划线<br/>视为同一文件"]
    matchRule --> archRule["确认消失的旧架构<br/>才从这次提交去掉<br/>仅模板返回 404<br/>改名文件还在则保留"]
    archRule --> archAdd["明确的新架构也加上<br/>例如 arm64<br/>yaml 里没有也可以"]
    archAdd --> usable{"安装包能确定<br/>且链接有效？"}
    usable -->|否| skipAmb["跳过，不提交<br/>不按未确认的结果<br/>删除架构"]
  end

  already -->|否| urlEntry
  prevOk -->|用这组| archChange{"要增加或删除架构？"}
  yamlOk -->|用这组| archChange
  usable -->|用这组| archChange
  archChange -->|是| rewritePath["komac update --dry-run<br/>生成清单<br/>再改写 installer"]
  rewritePath --> unsafe{"有重复？<br/>dry-run 未通过？<br/>或无法安全<br/>去掉继承行？"}
  unsafe -->|是| skipSubmit["跳过，不提交"]
  unsafe -->|否| submitClean["komac submit<br/>整理后的文件"]
  archChange -->|否| sameShape["结构不变<br/>能确定的架构写成 url|arch<br/>komac update --dry-run"]
  sameShape --> dryOk{"有重复，<br/>或 dry-run 未通过？"}
  dryOk -->|是| skipSubmit
  dryOk -->|否| labelOk{"Komac 改写了<br/>已确定的架构？"}
  labelOk -->|是| restoreArch["改回上一版架构<br/>komac submit 打印出的清单"]
  labelOk -->|分不清| skipSubmit
  labelOk -->|否| submitUpdate["komac update --submit<br/>同样带上 url|arch"]
  submitClean --> outcome{"提交结果"}
  restoreArch --> outcome
  submitUpdate --> outcome
  outcome -->|"已有 PR"| skipKomac["退出 0，记下链接<br/>不算提交失败"]
  outcome -->|成功| doneOk["本包完成"]
  outcome -->|失败| jobFail["记入失败<br/>全部包跑完后<br/>job 非 0 退出"]
```

### 同步架构（简图）

```mermaid
flowchart TD
  syncTick["周一 06:00 UTC<br/>或手动"] --> readManifest["读取每个包<br/>winget-pkgs 默认分支<br/>最新 installer manifest"]
  readManifest --> addArch["缺少的架构<br/>能做成模板<br/>代回后链接可访问<br/>则追加"]
  readManifest --> fixLabel["标错的架构<br/>改正标签<br/>例如标成 x64<br/>文件名却是 win-x86"]
  readManifest --> skipBad["版本号不在 URL 里<br/>代回对不上<br/>或链接打不开<br/>跳过，并写入说明"]
  readManifest --> keepUrl["架构已经标对<br/>只是 URL 不同<br/>不改文件<br/>说明里记一笔"]
  addArch --> hasEdit{"yaml 有改动？"}
  fixLabel --> hasEdit
  skipBad --> hasEdit
  keepUrl --> hasEdit
  hasEdit -->|否| noSyncPr["不开 PR"]
  hasEdit -->|是| openSyncPr["推送分支<br/>sync/winget-installers<br/>加上本次运行号<br/>向本仓库开 PR<br/>不推默认分支"]
```

### 通过 issue 添加软件包（简图）

```mermaid
flowchart TD
  issueForm["添加软件包表单<br/>winget 包标识<br/>或 GitHub 仓库<br/>至少填一项<br/>也可手动填编号"] --> mayAdd{"是所有者，或有<br/>write、maintain<br/>或 admin？"}
  mayAdd -->|否| denyStranger["跳过陌生人<br/>配置不改<br/>issue 保持打开"]
  mayAdd -->|是| resolvePkg["到 winget-pkgs 解析<br/>已经合并的包"]
  resolvePkg --> inWinget{"已经在 winget？"}
  inWinget -->|否| notInWinget["还没进 winget<br/>issue 保持打开"]
  inWinget -->|是| makeEntry["生成一条 yaml<br/>版本来源是<br/>GitHub Releases<br/>用最新 Release 代回<br/>再检查链接"]
  makeEntry --> rejectEntry{"重复的 winget-id？<br/>含已注释条目<br/>近 90 天有其他<br/>自动更新账号？<br/>或无法模板化<br/>或链接打不开？"}
  rejectEntry -->|是| stayOpen["整包跳过<br/>用中文说明原因<br/>issue 保持打开"]
  rejectEntry -->|否| openAddPr["推送分支<br/>add-package/issue-编号<br/>向本仓库开 PR<br/>并中文评论 issue<br/>不推默认分支"]
```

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

`.github/workflows/winget-update.yml` 的 cron 大约每天排 12 次，也可以手动触发。实际开始时间取决于 GitHub 的调度，定时任务经常被推迟，一天往往只跑两三次，而且可能晚几个小时。它对每个包：

1. 读取上游最新版本，并按数字顺序（不是字符串顺序）读取 winget-pkgs 里的最新版本目录。`1.10.0` 比 `1.9.0` 新。
2. 如果这份版本的目录已经在 winget-pkgs 里，或者同一包和版本已经有 open、merged，或并非因 Stale 关闭的 closed PR，就跳过并记下 PR 链接。因 Stale 关闭且没有合并的 PR（评论里有 `Close with reason: Stale`，或标签名含 Stale）允许重新提交。Komac 2.17.2 在 CI 里遇到任何已有 PR 都会直接退出 0，不开新 PR，也不打印旧版的 “There is already” 行。脚本只在确认是 Stale 关闭时，给 `komac update --submit` 加上 `--skip-pr-check`。`komac submit` 不检查已有 PR。Komac 退出 0 并写明已有 PR、又没有新建时，仍算跳过。退出 0 却既没有新建、也没有说明已有 PR，算提交失败，避免静默跳过。
3. 读取上一版 installer manifest，把其中每个安装包 URL 里的旧版本换成新版本，并用 HEAD（失败则 GET）确认链接有效。这样 arm64 等行会各自拿到自己的 URL，而不是沿用上一次清单时被填成同一个 x64 链接。
4. 无法从上一版清单得到完整且有效的 URL 时，回退到 `packages.yaml`，同样做可访问性检查。配置必须盖住上一版清单里的每个架构。
5. 上面两步仍不完整（链接 404、版本号无法套进 URL，或上一版有的架构配置里没有）时，读取该包 GitHub `releases/latest`。tag 对不上这次要提交的版本时，改取 `releases/tags/<version>` 或 `releases/tags/v<version>`。只从资源里挑 Windows 安装包：扩展名是 exe、msi、msix、appx、zip、7z，或文件名含 win/windows，并排除 linux、macos、dmg、AppImage，以及校验和、签名文件。架构从文件名判断（x64/amd64/win64、x86/win32/ia32、arm64/aarch64；`x86_64` 算 x64）。同一架构有多个文件时，配置里的文件名只对上其中一份就用那一份，否则优先沿用上一版清单或配置里的安装类型（exe、zip、msi、7z）。只换了连字符和下划线的文件名（例如 `win-setup` 与 `win_setup`）视为同一个安装包。对不上或分不清的文件会跳过并写明原因。
6. 上一版清单里的某个架构，在新 release 的资源里确认已经不存在，就从这次提交里去掉，并写明是因为新版本不再提供。仅仅是模板 URL 返回 404、但 release 里仍有改名后的同架构文件时，不会去掉。读不到 release 时也不去掉，整包跳过。
7. 新 release 里多出来、且能明确判断的 Windows 架构（例如 arm64）会一并提交，不要求 `packages.yaml` 事先写上。
8. 交给 Komac 的 URL 每种安装包只保留一个（架构，再加上安装类型和 scope）。同一文件给 user / machine 两个 scope 用时，URL 只传一次。安装包集合不变、且这个 URL 只对应一个已经确定的架构时，参数写成 `url|架构`（例如 `url|x64`）。同一个 URL 对应多个架构时不加后缀，也不挑选其中一个。
9. 要删掉已确认消失的架构，或要加上新架构时，脚本先 `komac update --dry-run --output <目录>` 生成清单，再改写其中的 installer：去掉消失的行、写上选中的 URL，并补上新架构（SHA256 用 Komac 已经算好的值，否则用 release asset 的 sha256）。然后用同一套重复项检查（相同的安装类型、架构、locale，且 scope 没有区分开）。通过后执行 `komac submit <目录> --yes`。无法安全改写时跳过，不会提交。同一架构有多份 Windows 安装包时，如果配置里的文件名只对上其中一份，就用那一份，而不是整包跳过。这条路径仍然传不带 `|架构` 的 URL。
10. 不需要改清单结构时，仍用 `komac update --dry-run` 检查重复项。Komac 2.17.2 在 `--dry-run` 时把清单打印到标准输出，不写 `--output`。每个 URL 只对应一个架构时，dry-run 和随后的 `komac update ... --submit` 都带上 `url|架构`，让 Komac 在读完安装包之后仍沿用上一版清单的架构。Inno 安装包经常被读成 x86。打印结果（或 dry-run 写出的 installer 文件）如果仍把这个 URL 标成别的架构，就把 `Architecture` 改回上一版的值，再用 `komac submit` 提交这份打印出的清单，避免再跑一遍会重新判断架构的 `update`。同一个 URL 有多个架构、而 Komac 写出的架构又不在其中时，跳过，不猜测。有重复也跳过。全部包处理完之后，只要有一次提交失败，job 就以非 0 退出。检查结束时，如果设置了 `GITHUB_STEP_SUMMARY`，会写入一份 Markdown：已提交、需要处理的跳过（例如包不存在、tag 过滤不匹配、dry-run 失败）、其它跳过、提交失败，以及仍开着且带 `*Validation-Error*` 标签的 winget-pkgs PR（例如 `URL-Validation-Error`）。校验标签查询失败只记警告，不让 job 失败。

### 更新 workflow 需要的权限和 secret

job 权限只有 `contents: read`。`GITHUB_TOKEN` 用来 checkout，并读取 GitHub release 和公开的 winget-pkgs。向 winget-pkgs 开 PR 用的是 `WINGET_PKGS_TOKEN`，不是这个 job 的 token。写入 job summary 不需要额外权限。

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

## 由 Actions 打开的 Pull Request 上的测试

每周同步和「通过 issue 添加软件包」都用 `GITHUB_TOKEN` 推送分支并打开 Pull Request，作者是 `github-actions[bot]`。从 2026-06-11 起，这种 PR 触发的 `pull_request` workflow（本仓库是 Tests）会停在需要批准的状态，合并框显示 “workflow awaiting approval”。有写权限的人要点 **Approve workflows to run**，测试才会跑。

这是 GitHub 对 `GITHUB_TOKEN` 创建或更新 PR（opened、synchronize、reopened）的限制，用来避免 workflow 递归运行。仓库设置里没有开关可以关掉它，和 “Approval for running fork pull request workflows” 不是同一项。`push` 事件也不会因此再跑一遍 Tests。用个人访问令牌或 GitHub App 令牌代替 `GITHUB_TOKEN` 可以让测试自动开始，本仓库不增加这类密钥。

## 测试

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

测试覆盖 URL 模板、版本排序和重复 installer 判断。网络请求都是 mock，不会向 winget-pkgs 提交任何内容。

## 依赖

- Python 3.11
- `requirements.txt`（含 `ruamel.yaml`，同步时尽量保留 `packages.yaml` 的注释和缩进）
- [Komac 2.17.2](https://github.com/russellbanks/Komac/releases/tag/v2.17.2)，由更新 workflow 安装（`komac_2.17.2-1_amd64.deb`）。2.14.0 会拒绝 Inno Setup 6.7 安装包。`update` 支持 `--version`、`--urls`、`--submit`、`--dry-run`、`--output` 和 `--skip-pr-check`。`--urls` 里的一项可以写成 `url|架构`（`x86`、`x64`、`arm`、`arm64`、`neutral`），Komac 会在分析安装包之后采用这个架构。增删架构时仍用 `submit <目录> --yes` 提交整理后的清单。`--skip-pr-check` 只在旧 PR 因 Stale 关闭后重新提交时使用
