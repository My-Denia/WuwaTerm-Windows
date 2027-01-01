# WuwaTerm 桌面客户端开发与发布

面向普通用户的下载、安装、使用与更新说明见 [README.md](../README.md)。本文保留从源码构建、测试、契约来源校验、离屏截图捕获、依赖漏洞门禁与发布流程。

## 构建与测试

完整测试和构建由 CI 运行。推送分支并开拉取请求（草稿即可）：`CI` 工作流在 `pull_request` 和推送到 `main` 时启动，只推送其他分支不会启动。只改 `README*.md`、`CHANGELOG.md`、`docs/**`、`provenance/**` 的拉取请求按 `ci.yml` 的 `paths-ignore` 跳过 CI；GitHub 对拉取请求比较的是整个 PR 相对基线的改动，不是单个提交，PR 里只要有一个文件不在忽略列表里，整个 PR 都会运行。要对这样的分支做一次完整运行，手动 dispatch `ci.yml`：`gh workflow run ci.yml --ref <分支>`。手动 dispatch 只能指定分支或标签，运行的是它的最新提交，不能指定其中某个提交。CI 运行的内容：

- `Pure manuscript contract`（`ubuntu-latest`，Python 3.12，没有 Qt 和 keyring）：先从 `core-lock.json` 下载并校验预编译的 `wuwaterm` 与 manylinux 版 `_wuwaterm_text_kernel` wheel（无需 Rust 工具链），再检出固定的 Core、Web 源码并运行纯稿件与契约测试文件。
- `Windows build and contracts`（`windows-build.yml`）：由 `core-wheels` 作业按 `core-lock.json` 下载并校验预编译的 Core 与 `win_amd64` 原生内核 wheel，随后并行运行 `test (1/2)` 与 `test (2/2)`（`windows-latest`、`uv sync --locked`、安装校验后的 Core wheel 与完整 `pytest` 套件）、`screenshots`（离屏工作台截图）、`package`（`uv build --no-cache` 与制品检查、`build.ps1` PyInstaller 打包、ZIP 校验与解压自检、构建残留检查），并由汇总门禁 `build and test` 确认全部通过。

下面的命令用于自行构建（不接受未签名发布包时，见 [获取与运行](../README.md#获取与运行)），也用于复现 CI 红灯。在 Windows 的仓库根目录中，安装 Python 3.12 和 uv 0.14.0 后，先同步 `uv.lock` 锁定的纯 Python/Qt 依赖，再按 `core-lock.json` 下载并校验预编译的匹配 `cp311-abi3-win_amd64` 原生内核 wheel 与 Core Python wheel（版本与文件摘要见 [core-lock.json](../core-lock.json)，构建脚本会核对内核提交，无需 Rust 工具链）：

```powershell
uv sync --locked --managed-python --python 3.12.16 --extra dev --extra build
python scripts\core_lock.py --check
python scripts\core_lock.py download --platform win_amd64 --dest core-wheels
uv pip install --python .venv\Scripts\python.exe --no-deps --force-reinstall (Get-Item core-wheels\wuwaterm-*.whl).FullName (Get-Item core-wheels\wuwaterm_text_kernel-*.whl).FullName
```

`download` 在写入前校验 SHA-256 与 wheel 元数据，校验不符即拒绝安装；缓存目录用 `--reuse-verified` 复用时也会重新校验。源码直连默认通过当前 Python 解释器运行 `-m wuwaterm.core_cli`，与安装版共用独立 Core 管理和词库更新流程。常规构建与 CI 只消费 `core-lock.json` 锁定的 Core Release 资产。

安装完成后校验版本一致性，再运行测试与打包：

```powershell
.venv\Scripts\python.exe -c "import _wuwaterm_text_kernel as k, wuwaterm_client.segmentation as s; assert k.KERNEL_VERSION == s.EXPECTED_KERNEL_VERSION and k.SOURCE_COMMIT == s.KERNEL_SOURCE_COMMIT, (k.KERNEL_VERSION, k.SOURCE_COMMIT, s.KERNEL_SOURCE_COMMIT)"
.venv\Scripts\python.exe -m pytest
pwsh -NoProfile -File .\build.ps1
```

构建脚本用 PyInstaller 生成 `dist\WuwaTerm\WuwaTerm.exe`，按锁文件、正式版 manifest v2 和 SHA256SUMS 校验 Windows x64 ZIP 并解压到包内的 `core/`，核对图标资源并运行离屏自检（含 `_wuwaterm_text_kernel` 导入、`SOURCE_COMMIT` 校验、本地 Core 启动、空词库能力协商与退出），通过后创建 `dist\WuwaTerm-<版本>-windows-x64.zip`。这些构建没有代码签名。`uv.lock` 固定依赖，但构建环境并非逐字节可复现。

复现单个失败的测试：`uv sync` 在仓库根目录创建 `.venv`，安装上述 `_wuwaterm_text_kernel` wheel 后，用其中的 Python 按节点名指定，只运行这一个测试。解释器和上面整套命令、CI 的 `windows-build.yml` 用的是同一个，例如：

```powershell
.venv\Scripts\python.exe -m pytest tests/test_manuscript.py::test_serializing_runtime_fields_never_exports_trust
```

常规测试使用模拟 HTTP 和内存凭据存储。打包作业还会启动解压后的本地 Core，用合成词库验证导入、查词和切换，不调用模型。独立运行纯稿件文件测试无需 Qt 或 keyring（仍需已安装对应 Python 版本的 `_wuwaterm_text_kernel` wheel）：

```powershell
python -m pip install pytest
$env:PYTHONPATH = "src"
python -m pytest tests/test_manuscript.py
```

### 契约来源校验

跨产品契约测试还需 Node 22.19+ 及 [固定的 Core 和 Web 源码](../contracts/sources.json)。`WUWATERM_CORE_ROOT` 指向固定 Core 提交的仓库根目录，`WUWATERM_WEB_ROOT` 指向固定 Web 提交下包含 `package.json`、`lib/` 和 `contracts/` 的 `web/` 目录。先在该 Web 目录运行 `npm ci --omit=dev --omit=optional --ignore-scripts`，安装稿件解析和校验所需的运行依赖。源码文件哈希与记录不符会失败；设置 `WUWATERM_CONTRACTS_REQUIRED=1` 后，缺少源码或 Node 也会失败。CI 强制执行 Core API 和 Web 双向稿件测试。

重构前（`e6835f3`）与当前工作台架构（`bd239c7`）的 6 项量化性能对照结果见 [工作台性能对照基准报告](benchmarks/workbench-before-after.md)；500 / 1000 / 2000 段大稿的后续两轮定向优化分别见 [D2 报告](benchmarks/d2-before-after.md) 与 [D3 报告](benchmarks/d3-before-after.md)（一次性性能对比脚本已退役，最后所在提交 `04a58c7`）。

## 截图捕获

`scripts/capture_workbench.py` 用于在固定合成状态下捕获工作台离屏截图，以便视觉检查：

```powershell
python scripts/capture_workbench.py OUT_DIR [--scale 1.5] [--size 1440x900] [--themes light,dark] [--modes plain,semantic] [--only 07,13]
```

所有请求都发往进程内 mock 传输层，配置写在临时目录中：不会联网、不触及凭据管理器、不读取本机设置，文本均为合成数据。离屏截图只反映指定 DPR 下的布局、层次与配色，不等同于真实 Windows 显示器、输入法候选窗或 ClearType 效果。

CI 的 `screenshots` 作业（见 [`.github/workflows/windows-build.yml`](../.github/workflows/windows-build.yml)）在 `windows-latest` 上并行执行 `--scale 1` 和 `--scale 1.5`，通过 `WUWATERM_CAPTURE_FONT_DIR` 指向缓存的 `NotoSansCJKsc-Regular.otf` / `NotoSansCJKsc-Bold.otf` 并设置 `WUWATERM_REQUIRE_SC_FONT=1`，最后上传 `workbench-screenshots` artifact。

## 依赖漏洞门禁

`.github/workflows/dependency-audit.yml` 审计 `uv.lock` 锁定的依赖集合：critical 和 high 的 advisory（漏洞公告）让 CI 失败，medium 和 low 只打印。它回答的是 `uv sync --locked` 不回答的问题——锁能解析、与 `pyproject.toml` 一致、构建装的确实是锁里的版本，这些都不说明某个固定版本有没有已披露的漏洞。

### 审计的对象

门禁用与 `windows-build.yml` 相同的 uv 导出已提交的锁：

```powershell
uv export --frozen --format requirements-txt --no-hashes --all-extras --no-emit-project > requirements-locked.txt
```

`--frozen` 只读 `uv.lock`，不重新解析；`--all-extras` 把 dev 和 build 两组依赖一并导出；`--no-emit-project` 排除本项目自己。导出为空或被截断是这门禁最怕的假绿，所以审计之前先检查 `pyside6`、`httpx`、`keyring`、`qasync`、`pyinstaller`、`pytest` 都在，缺一个就失败。

`pip-audit` 固定 `2.10.1`，用 `--no-deps` 只读这份锁定清单。它为 `-r` 建的临时环境里已经装了 `pip`、`wheel`、`setuptools`、`packaging`，被 pip 判为“已满足”的锁定项不进报告；门禁把这四项单列为只警告、不失败（当前是 `packaging` 和 `setuptools`），每次运行都写清自己没读到什么。四项之外，导出里有而报告里没有的锁定项算覆盖不全，判为不可信。对账还要求导出的每一行都能读成“名称==版本”加可选的环境标记，读不出来同样不可信。

### 什么会让它失败

- critical 或 high 漏洞。
- 读不出严重级别。`pip-audit` 不报严重级别，门禁从 OSV 记录读 GitHub 的标签（`database_specific.severity`），优先查 `GHSA-` 编号，同一漏洞的多条记录合并成一条。查不到级别的按阻断处理：没人能分类的版本不算干净证据。只有 `pip-audit` 真找到漏洞时才请求 OSV，干净的一次运行不发请求。
- 报告不可信：文件缺失、为空、截断或不是合法 JSON；有依赖 `pip-audit` 没能收集；`pip-audit` 的退出码不是 0 或 1，或者退出码是 1 而报告里没有漏洞。这几种都以 exit 2 结束。

medium 和 low 会带编号和修复版本打印出来，不失败。处理办法是抬高 `pyproject.toml` 里的下限，或给传递依赖加约束，并记录这条漏洞为什么不适用；把门禁改绿不算。

### 什么时候跑

推送到 `main`；改了依赖输入的 PR（`pyproject.toml`、`uv.lock`、判据脚本及其测试、这个 workflow 本身）；每周一 04:37 UTC 的定时运行；手动 dispatch。漏洞是针对不会变的版本发布的，一周没有提交也可能变红。

它刻意不是 `ci.yml` 里的 job，也不要设成 required status check。`pull_request.paths` 是 workflow 级过滤，不碰依赖文件的 PR 根本不会启动它；设成 required check，这类 PR 就会永远等一个不会出现的状态。挂进 `ci.yml` 则会让不碰依赖的 PR 跳过测试矩阵和 Windows 构建，让每周的定时运行顺带构建 EXE 和发布 ZIP，而 `ci.yml`、`windows-build.yml` 的 job 名是 `release.yml` 校验过的来源，加 job 会改变发布运行时看到的东西。

### 它明确不覆盖什么

- 只在 Windows 上生效的锁定项。审计跑在 Linux runner 上，`sys_platform == 'win32'` 的 3 项（`colorama`、`pefile`、`pywin32-ctypes`）和 `sys_platform == 'darwin'` 的 1 项（`macholib`）按标记排除，不计入覆盖缺口；本地在 Windows 上跑时，覆盖范围按本机平台重新计算。
- PyInstaller 打进 `WuwaTerm.exe` 的第三方代码：门禁只看 PyPI 上的发行版，不看可执行文件内部。
- 非 PyPI 来源：`contracts/sources.json` 固定的 Core、Web 源码和 Node 契约工具链不在审计范围内。
- 审计之后才发布的漏洞，由下一次定时运行发现。

### 本地怎么跑

在仓库根目录，PowerShell 7（`pwsh`，与 `build.ps1` 相同；Windows PowerShell 5.1 的重定向默认写 UTF-16，判据脚本会拒绝这个文件）：

```powershell
uv export --frozen --format requirements-txt --no-hashes --all-extras --no-emit-project > requirements-locked.txt
foreach ($name in 'pyside6','httpx','keyring','qasync','pyinstaller','pytest') {
  if (-not (Select-String -Path requirements-locked.txt -Pattern "^$name==" -Quiet)) { throw "requirements-locked.txt is missing $name" }
}
uv run --no-project --python 3.12 --with pip-audit==2.10.1 python -m pip_audit -r requirements-locked.txt --no-deps --strict --progress-spinner off --format json -o pip-audit.json
$status = $LASTEXITCODE
uv run --no-project --python 3.12 --with pip-audit==2.10.1 python scripts/check_dependency_advisories.py pip-audit.json --audit-exit $status --export requirements-locked.txt
```

判据脚本要在带 `pip-audit` 的环境里跑，因为对账要用 `packaging` 解析环境标记；用裸 `python` 会报错。`requirements-locked.txt` 和 `pip-audit.json` 没有进 `.gitignore`，跑完删掉。

### 失败时看哪里

job 名是 `locked dependencies (critical/high)`。每条阻断的漏洞会有一条注释，写明包名、漏洞编号和修复版本。成功和失败都会上传 `dependency-audit-report-<run_attempt>`，内容是 `pip-audit.json` 和 `requirements-locked.txt`；名字带 attempt 号，重跑才不会和上一次的上传撞名。

## 发布

在 `releases/<版本号>.md` 中写入中英文更新说明，草稿从对应的构建提交读取。

`release.yml` 手动构建指定的完整 main 祖先提交，要求该提交在 `main` 上的 CI 完整成功——`push` 运行，或对同一提交手动 dispatch 的 `ci.yml` 运行；默认只验证产物，取消 dry run 才创建草稿。若发布控制提交与源码完全相同、主干 CI 首次完整成功且产物仍可下载，会复用实际验证过的 ZIP（校验官方产物摘要、内置 Core/Web 来源及 ZIP 哈希）；旧控制、缺失或不符时仍完整重建，也可选择 `force_rebuild` 强制重建。只改 `README.md`、`README.*.md`、`CHANGELOG.md`、`docs/**`、`provenance/**` 的提交不启动 `ci.yml`，因为这类改动到不了运行时、契约、依赖和打包出的 exe；发布必须改 `pyproject.toml` 和 `src/wuwaterm_client/__init__.py` 里的版本，这两个文件不在跳过清单里，所以发布源码总有自己的一次完整运行。因此不要把 `ci.yml` 的 job 设成 required status check：只改文档的 PR 不会启动它，设了就会永远等一个不会出现的状态。需要时可以用 `workflow_dispatch` 对 `main` 手动跑整套 CI。草稿包含 ZIP、`SHA256SUMS` 和记录版本、源码提交、ZIP 哈希及未签名状态的 manifest。检查产物及实际 Windows 启动后，再单独发布草稿。发布草稿和构建是两个步骤。

发布草稿用下面的命令（`vX.Y.Z` 换成这次的标签，`<源码提交>` 换成发布的完整源码提交）：

```bash
gh release edit vX.Y.Z --repo My-Denia/WuwaTerm-Windows --draft=false --prerelease=false --latest --target <源码提交>
```

发布后读回 `isDraft` 为 false、`targetCommitish` 等于源码提交、资产为 3 个（ZIP、`SHA256SUMS`、`manifest.json`）：

```bash
gh release view vX.Y.Z --repo My-Denia/WuwaTerm-Windows --json isDraft,targetCommitish,assets --jq '{isDraft, targetCommitish, assets: (.assets | length)}'
```

源码逐文件来源见 [provenance/client-source.json](../provenance/client-source.json)，许可信息见 [README.md](../README.md) 与 [LICENSE](../LICENSE)。
