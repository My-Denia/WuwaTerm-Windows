<#
.SYNOPSIS
    Version-bounded, self-checked one-folder PyInstaller build for the
    WuwaTerm desktop client.

.DESCRIPTION
    Builds dist/WuwaTerm/WuwaTerm.exe from WuwaTerm.spec using
    this product's own virtual environment (.venv). Fails loudly if the
    venv, PySide6, or pyinstaller are missing, rather than falling back to a
    system Python or a different GUI toolkit. No code signing is performed.

    What "version-bounded, self-checked" claims, precisely: the spec is
    committed, the dependency ranges in pyproject.toml bound what may
    be installed, this exact script is what CI runs on windows-latest, and the
    artifact it produces is started with --self-check before the build is
    called a success.

    It then packages that folder as dist/WuwaTerm-<version>-windows-x64.zip,
    the release asset name, with <version> read from the built package rather
    than written here. The zip is produced only after the self-check has
    passed, so an artifact that cannot start is never packaged. Both outputs
    stay in dist/, which .gitignore excludes.

    The committed uv.lock pins the resolved dependencies used by CI.
    The runner image and interpreter patch may change, so this does not claim
    bit-for-bit reproducibility.
#>

$ErrorActionPreference = "Stop"

$ClientRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPython = Join-Path $ClientRoot ".venv\Scripts\python.exe"
$SpecFile = Join-Path $ClientRoot "WuwaTerm.spec"

if (-not (Test-Path $VenvPython)) {
    Write-Error @"
Client virtual environment not found at: $VenvPython
Create it first, from the product directory:
  uv sync --locked --managed-python --python 3.12.16 --extra dev --extra build
Then download and install the Core and native kernel wheels pinned by core-lock.json (see README.md).
"@
    exit 1
}

if (-not (Test-Path $SpecFile)) {
    Write-Error "Spec file not found at: $SpecFile"
    exit 1
}

& $VenvPython -c "import PySide6" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Error "PySide6 is not importable in $VenvPython. Run: $VenvPython -m pip install -e `"$ClientRoot[dev]`""
    exit 1
}

& $VenvPython -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Error "pyinstaller is not importable in $VenvPython. Run: $VenvPython -m pip install -e `"$ClientRoot[build]`""
    exit 1
}

& $VenvPython -c "import wuwaterm" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Error @"
The Core Python wheel (wuwaterm) is not importable in $VenvPython.
uv sync --locked does not install it. Download and install the wheels pinned by core-lock.json:
  python scripts\core_lock.py --check
  python scripts\core_lock.py download --platform win_amd64 --dest core-wheels
  uv pip install --python $VenvPython --no-deps --force-reinstall (Get-Item core-wheels\wuwaterm-*.whl).FullName (Get-Item core-wheels\wuwaterm_text_kernel-*.whl).FullName
Then verify:
  $VenvPython -c "import wuwaterm"
"@
    exit 1
}

& $VenvPython -c "import _wuwaterm_text_kernel as k, wuwaterm_client.segmentation as s; assert k.SOURCE_COMMIT == s.KERNEL_SOURCE_COMMIT, (k.SOURCE_COMMIT, s.KERNEL_SOURCE_COMMIT)" 2>$null
if ($LASTEXITCODE -ne 0) {
    $ExpectedKernelCommit = (& $VenvPython -c 'import ast, pathlib, sys; tree = ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")); print(next((n.value.value for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "KERNEL_SOURCE_COMMIT" for t in n.targets) and isinstance(n.value, ast.Constant)), "unknown"))' "$ClientRoot\src\wuwaterm_client\segmentation.py" 2>$null)
    Write-Error @"
_wuwaterm_text_kernel is missing or does not match KERNEL_SOURCE_COMMIT ($ExpectedKernelCommit) in $VenvPython.
uv sync --locked does not install this native wheel. Download and install the wheels pinned by core-lock.json:
  python scripts\core_lock.py --check
  python scripts\core_lock.py download --platform win_amd64 --dest core-wheels
  uv pip install --python $VenvPython --no-deps --force-reinstall (Get-Item core-wheels\wuwaterm-*.whl).FullName (Get-Item core-wheels\wuwaterm_text_kernel-*.whl).FullName
Then verify:
  $VenvPython -c "import _wuwaterm_text_kernel as k, wuwaterm_client.segmentation as s; assert k.KERNEL_VERSION == s.EXPECTED_KERNEL_VERSION and k.SOURCE_COMMIT == s.KERNEL_SOURCE_COMMIT"
"@
    exit 1
}

# The version is read BEFORE anything is built, and the stale archive of that
# same version is removed BEFORE anything is built, because the guarantee being
# made is "a failed build leaves no archive that looks like its output". Doing
# the removal down beside the packaging would only reach it after PyInstaller
# and the self-check had both passed - so a build that failed at either of
# those would leave yesterday's zip of the same version sitting in dist\,
# looking exactly like the thing that just failed to be produced.
#
# It is read from the package this environment installs - the same interpreter
# PyInstaller is about to freeze - rather than from a string in this script or
# a hand-parsed pyproject.toml, so the name on the asset is the version the
# program reports about itself. tests/test_api_version_compat.py pins
# that constant against `version` in pyproject.toml.
#
# The name is exact and load-bearing: the release workflow uploads this zip.
$Version = (& $VenvPython -c "import wuwaterm_client; print(wuwaterm_client.__version__)")
if ($LASTEXITCODE -ne 0) {
    Write-Error "Could not read wuwaterm_client.__version__ from $VenvPython."
    exit 1
}
$Version = "$Version".Trim()
if ([string]::IsNullOrWhiteSpace($Version)) {
    Write-Error "wuwaterm_client.__version__ is empty; refusing to name an asset after it."
    exit 1
}
$ZipPath = Join-Path $ClientRoot "dist\WuwaTerm-$Version-windows-x64.zip"
if (Test-Path $ZipPath) {
    Write-Host "Removing the previous archive before building: $ZipPath"
    Remove-Item -LiteralPath $ZipPath -Force
}

# Windows version resource: render into the gitignored build directory
# from the single source of truth ($Version). PyInstaller's spec embeds this
# into WuwaTerm.exe so the binary carries genuine Windows FileVersionInfo.
$VersionScript = Join-Path $ClientRoot "scripts\pyinstaller_version_info.py"
$VersionInfoFile = Join-Path $ClientRoot "build\version_info.txt"
& $VenvPython $VersionScript $VersionInfoFile --version $Version
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to generate PyInstaller version resource at: $VersionInfoFile"
    exit 1
}

# The dependency scan walks PATH to resolve the DLLs an extension module
# needs, so the interpreter's own runtime directory goes first: otherwise any
# other OpenSSL installed on the build machine wins and the artifact ships a
# libssl/libcrypto pair that its own _ssl.pyd cannot load.
$InterpreterDllDir = & $VenvPython -c "import sys, pathlib; print(pathlib.Path(sys.base_prefix) / 'DLLs')"
$OriginalPath = $env:PATH
$env:PATH = "$InterpreterDllDir;$env:PATH"

Push-Location $ClientRoot
try {
    & $VenvPython -m PyInstaller --noconfirm --clean $SpecFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
    $env:PATH = $OriginalPath
}

$ExePath = Join-Path $ClientRoot "dist\WuwaTerm\WuwaTerm.exe"
if (-not (Test-Path $ExePath)) {
    Write-Error "Build finished but the expected artifact was not found at: $ExePath"
    exit 1
}

# The stylesheets have to be IN the artifact, and nothing else here would
# notice if they were not. The application degrades to no styling when it
# cannot read them - deliberately, so a missing resource is not a failed
# start-up - which means the self-check below would still exit 0 and the
# defect would first appear as an unstyled window on the owner's desk. The
# spec lists the files and a client test compares that list to the directory;
# this is the other half, catching a target path that does not land where the
# application looks.
$DistRoot = Join-Path $ClientRoot "dist\WuwaTerm"

# Stage the verified release bytes outside PyInstaller's dependency analysis.
& $VenvPython (Join-Path $ClientRoot "scripts/core_lock.py") stage-windows --dest (Join-Path $DistRoot "core")
if ($LASTEXITCODE -ne 0) { throw "Could not stage the locked Windows Core" }

# Hard gate: no dictionary database may be packaged. terms.db and
# knowledge.db are built on the owner's machine from licensed game data, and
# redistributing them inside the release ZIP is exactly what must not happen.
$DatabaseFiles = @(Get-ChildItem -Path $DistRoot -Recurse -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '(?i)\.(db|sqlite|sqlite3)$' })
if ($DatabaseFiles.Count -gt 0) {
    Write-Error "Refusing to package dictionary databases: $($DatabaseFiles.FullName -join ', ')"
    exit 1
}
Write-Host "Verified no dictionary database is packaged under $DistRoot"
$StyleSheets = @(Get-ChildItem -Path $DistRoot -Filter "*.qss" -File -Recurse -ErrorAction SilentlyContinue)
if ($StyleSheets.Count -eq 0) {
    Write-Error "Build finished but no .qss stylesheet was packaged under: $DistRoot"
    exit 1
}
Write-Host "Packaged stylesheets: $($StyleSheets.Count)"

# The desktop loads these files by name. Check each committed icon and its
# notices in the frozen resource directory, not merely the spec's declaration.
$SourceIcons = Join-Path $ClientRoot "src\wuwaterm_client\resources\icons"
$BundledIcons = Join-Path $DistRoot "_internal\resources\icons"
foreach ($Resource in Get-ChildItem -LiteralPath $SourceIcons -File) {
    $Bundled = Join-Path $BundledIcons $Resource.Name
    if (-not (Test-Path -LiteralPath $Bundled)) {
        throw "Missing packaged icon resource: $($Resource.Name)"
    }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $Bundled).Hash -ne (Get-FileHash -Algorithm SHA256 -LiteralPath $Resource.FullName).Hash) {
        throw "Packaged icon resource differs: $($Resource.Name)"
    }
}

# The built executable must carry the expected Windows version resource.
# An exe with empty or mismatched FileVersionInfo fails here before
# reaching the self-check or packaging.
$ExeInfo = (Get-Item -LiteralPath $ExePath).VersionInfo
if ($ExeInfo.ProductName -ne "WuwaTerm") {
    Write-Error "Built executable ProductName mismatch: '$($ExeInfo.ProductName)' (expected 'WuwaTerm')"
    exit 1
}
if ($ExeInfo.FileVersion -ne $Version) {
    Write-Error "Built executable FileVersion mismatch: '$($ExeInfo.FileVersion)' (expected '$Version')"
    exit 1
}
if ($ExeInfo.ProductVersion -ne $Version) {
    Write-Error "Built executable ProductVersion mismatch: '$($ExeInfo.ProductVersion)' (expected '$Version')"
    exit 1
}
if ([string]::IsNullOrWhiteSpace($ExeInfo.FileDescription)) {
    Write-Error "Built executable FileDescription is empty."
    exit 1
}
if ($ExeInfo.FileDescription -ne "WuwaTerm desktop client") {
    Write-Error "Built executable FileDescription mismatch: '$($ExeInfo.FileDescription)' (expected 'WuwaTerm desktop client')"
    exit 1
}
if (-not [string]::IsNullOrEmpty($ExeInfo.CompanyName)) {
    Write-Error "Built executable CompanyName must be empty, got: '$($ExeInfo.CompanyName)'"
    exit 1
}
Write-Host "Verified Windows version resource on $ExePath (ProductName: $($ExeInfo.ProductName), Version: $($ExeInfo.ProductVersion))"

# A produced file is not a working program. This runs the artifact's own
# start-up rehearsal: it imports and constructs everything a normal start
# does, off-screen, and exits without showing a window, asking for a
# credential or contacting an external server. A build whose entry script cannot import
# its own package fails here instead of at the owner's desk.
$env:QT_QPA_PLATFORM = "offscreen"
$SelfCheck = Start-Process -FilePath $ExePath -ArgumentList "--self-check" -Wait -PassThru
Remove-Item Env:\QT_QPA_PLATFORM
if ($SelfCheck.ExitCode -ne 0) {
    Write-Error "The built artifact failed its start-up self-check (exit code $($SelfCheck.ExitCode)): $ExePath"
    exit 1
}

Write-Host "Build succeeded and passed its start-up self-check: $ExePath"

# The release asset, and only now: everything above had to pass first, so a
# build that cannot start is never packaged. `$Version` and `$ZipPath` were
# resolved at the top and any previous archive of this version was deleted
# there, before the build, so a failure at ANY stage above leaves no zip at all
# rather than yesterday's.
# $DistRoot is the FOLDER, with no wildcard, so the archive keeps a single
# `WuwaTerm\` directory at its root: extracting it anywhere yields one folder
# holding the whole portable program, which is what README.md tells the
# reader to expect. `dist\WuwaTerm\*` would spray the interpreter, the Qt
# runtime and several hundred files into whatever directory they extracted to.
Compress-Archive -Path $DistRoot -DestinationPath $ZipPath -CompressionLevel Optimal
if (-not (Test-Path $ZipPath)) {
    Write-Error "Packaging finished but no archive was written to: $ZipPath"
    exit 1
}

$ZipBytes = (Get-Item -LiteralPath $ZipPath).Length

# Hard gates on the release asset itself, not only on the folder it came
# from: a size ceiling that keeps the download sane, and the same database
# refusal read from the archive's own entry list.
# Keep the GUI budget and account separately for the locked runtime.
$CoreLock = Get-Content -Raw (Join-Path $ClientRoot "core-lock.json") | ConvertFrom-Json
$MaxZipBytes = 60MB + $CoreLock.windows_bundle.size
if ($ZipBytes -gt $MaxZipBytes) {
    # A failed build must not leave an archive that looks like its output.
    Remove-Item -LiteralPath $ZipPath -Force
    Write-Error "Release asset is $([math]::Round($ZipBytes / 1MB, 1)) MB, over the $([math]::Round($MaxZipBytes / 1MB, 0)) MB limit: $ZipPath"
    exit 1
}
Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction SilentlyContinue
$ZipArchive = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
try {
    $ForbiddenEntries = @($ZipArchive.Entries | Where-Object { $_.FullName -match '(?i)\.(db|sqlite|sqlite3)$' })
}
finally {
    $ZipArchive.Dispose()
}
if ($ForbiddenEntries.Count -gt 0) {
    Remove-Item -LiteralPath $ZipPath -Force
    Write-Error "Refusing to publish an archive containing dictionary databases: $($ForbiddenEntries.FullName -join ', ')"
    exit 1
}
Write-Host "Release asset: $ZipPath ($ZipBytes bytes, $([math]::Round($ZipBytes / 1MB, 1)) MB)"
