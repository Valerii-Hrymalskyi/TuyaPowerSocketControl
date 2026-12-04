<#
Installs the repository's Python into Utils/Bin/Windows/Python3 - the folder of this script.

The interpreter is not kept in git. This script puts CPython 3.15 here, beside itself - python.org's NuGet package
"python", refused unless its SHA-256 is the one pinned below - and installs the packages of requirements.txt (beside
it too) into it, each wheel checked against its own pinned hash. tuya.cmd at the repository root runs the scripts
with this python.exe; nothing is installed system-wide, no PATH or registry entry is touched. The same installer as
in EMFW DLMS v2.x (Utils/Bin/Windows/Python3 there), with this project's version, cache folder and requirements.

Utils/Bin/Windows/install.cmd runs it, with every other installer there: once after cloning, and again after a pull
that changes this script's Python version or requirements.txt. It compares what is installed (installed.txt) with
both and does nothing when they match; otherwise the interpreter is replaced whole. Only this script and
requirements.txt belong to the folder (they are in git); everything else in it is the interpreter and goes with it.

The package is downloaded once per user into %LOCALAPPDATA%\LeadeR\Python and shared by every clone; pip keeps its
own cache of the wheels. Without the network: -Source <folder> holding python.<version>.nupkg and the wheels
(Utils/Bin/README.md says how to fill one).

Exit codes: 0 installed or already up to date; 1 failed (the line says why; a half-done install is redone next run).

Examples (from the repository root):
  Utils\Bin\Windows\install.cmd
  Utils\Bin\Windows\install.cmd -Source \\server\share\offline
  powershell -ExecutionPolicy Bypass -File Utils\Bin\Windows\Python3\install.ps1 -Force
#>
[CmdletBinding()]
param(
    # A folder to install from without the network: python.<version>.nupkg and the wheels of requirements.txt.
    [string]$Source,
    # Reinstall even when the installed interpreter is up to date.
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

# The interpreter: python.org's NuGet package "python" (the regular build, not python-freethreaded), published by the
# Python Software Foundation. nuget.org's catalog holds its SHA-512 (checked 2026-12-04, python.exe signed by the PSF);
# the SHA-256 below is of the same file. A new version: change these two lines, and requirements.txt where a wheel is
# per-version (cffi, charset-normalizer).
$PythonVersion = '3.15.2'
$PackageName   = "python.$PythonVersion.nupkg"
$PackageUrl    = "https://www.nuget.org/api/v2/package/python/$PythonVersion"
$PackageSha256 = '294F5ED7AB97148FCBB57B8C06BA428F6D282C2BBAA266DBE3137284497998F0'

$target       = $PSScriptRoot
$staging      = Join-Path $target '.new'
$retired      = Join-Path $target '.old'
$requirements = Join-Path $target 'requirements.txt'
$python       = Join-Path $target 'python.exe'
$stampFile    = Join-Path $target 'installed.txt'
$cacheDir     = Join-Path $env:LOCALAPPDATA 'LeadeR\Python'
# The folder's own entries: the two files in git and the two swap folders. Everything else in it is the interpreter.
$own          = 'install.ps1', 'requirements.txt', '.new', '.old'

trap {
    Write-Host "Python3/install.ps1: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}

function Remove-Tree([string]$Path) {
    if (Test-Path -LiteralPath $Path) { [IO.Directory]::Delete($Path, $true) }
}

function Remove-Entry([IO.FileSystemInfo]$Entry) {
    if ($Entry -is [IO.DirectoryInfo]) { [IO.Directory]::Delete($Entry.FullName, $true) }
    else { [IO.File]::Delete($Entry.FullName) }
}

# The interpreter's entries in this folder.
function Get-Interpreter {
    @(Get-ChildItem -LiteralPath $target -Force | Where-Object { $own -notcontains $_.Name })
}

# The order entries move in: python.exe first out of this folder, last into it. So python.exe is here only while a
# whole interpreter is, and its absence marks a run stopped halfway through a swap.
function Get-MoveOrder($Entries, [switch]$PythonLast) {
    @($Entries | Sort-Object -Property @{ Expression = { $_.Name -eq 'python.exe' }; Descending = -not $PythonLast })
}

# Puts the previous interpreter back from .old, python.exe last; an entry of the same name here gives way to it.
function Restore-Retired {
    foreach ($entry in (Get-MoveOrder (Get-ChildItem -LiteralPath $retired -Force) -PythonLast)) {
        $place = Join-Path $target $entry.Name
        if (Test-Path -LiteralPath $place) { Remove-Entry (Get-Item -LiteralPath $place -Force) }
        Move-Item -LiteralPath $entry.FullName -Destination $place
    }
    Remove-Tree $retired
}

# True when a program runs from the interpreter in $Path: Windows keeps a running .exe and its loaded .dll from
# being opened for writing. Checked before a delete, so that no running Python loses its library under it - a
# delete stops only at the first locked file, the ones before it are gone.
function Test-InUse([string]$Path) {
    foreach ($file in Get-ChildItem -LiteralPath $Path -File | Where-Object { $_.Extension -in '.exe', '.dll' }) {
        try { ([IO.File]::Open($file.FullName, 'Open', 'ReadWrite', 'None')).Close() }
        catch { return $true }
    }
    $false
}

function Get-Sha256([string]$Path) {
    (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash
}

# What an up-to-date install records in installed.txt: the interpreter package and the requirements file, its line
# endings aside (the file goes through core.autocrlf).
function Get-Stamp {
    $text = (Get-Content -LiteralPath $requirements -Encoding UTF8) -join "`n"
    $sha = [Security.Cryptography.SHA256]::Create()
    $bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($text))
    $hash = -join ($bytes | ForEach-Object { $_.ToString('x2') })
    "python $PythonVersion $PackageSha256`nrequirements $hash"
}

# The verified .nupkg: from -Source, or from the per-user cache, downloading it there first when it is missing or
# not the pinned file.
function Get-Package {
    if ($Source) {
        $file = Join-Path $Source $PackageName
        if (-not (Test-Path -LiteralPath $file)) { throw "$PackageName is not in $Source" }
    } else {
        $file = Join-Path $cacheDir $PackageName
        if ((Test-Path -LiteralPath $file) -and (Get-Sha256 $file) -eq $PackageSha256) { return $file }
        New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
        $part = "$file.part"
        Write-Host "Downloading $PackageUrl"
        [Net.ServicePointManager]::SecurityProtocol =
            [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        # Windows PowerShell's progress bar slows Invoke-WebRequest down many times over.
        $progress = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'
        try { Invoke-WebRequest -UseBasicParsing -Uri $PackageUrl -OutFile $part }
        finally { $ProgressPreference = $progress }
        Move-Item -Force -LiteralPath $part -Destination $file
    }
    $actual = Get-Sha256 $file
    if ($actual -ne $PackageSha256) {
        if (-not $Source) { Remove-Item -Force -LiteralPath $file }
        throw "$file has SHA-256 $actual, not the pinned $PackageSha256 - refused"
    }
    $file
}

# Runs the installed python.exe. pip writes its warnings to stderr, which Windows PowerShell turns into terminating
# errors under 'Stop' when the output is redirected: the exit code alone decides here.
function Invoke-Python {
    $eap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $python @args 2>&1 | ForEach-Object { Write-Host "$_" } }
    finally { $ErrorActionPreference = $eap }
    if ($LASTEXITCODE -ne 0) { throw "python $($args -join ' ') failed with exit code $LASTEXITCODE" }
}


# A whole install is one with installed.txt, written last of all. A run stopped or failed halfway - .old there, and
# here no python.exe or no installed.txt - left the previous interpreter in .old: it is put back first, before
# anything that needs the network or -Source. With python.exe here the swap had been done and all that is here is the
# new interpreter; without it the entries here may be the old interpreter's own not yet moved aside, and only those
# with a twin in .old give way.
if ((Test-Path -LiteralPath $retired) -and
    -not ((Test-Path -LiteralPath $python) -and (Test-Path -LiteralPath $stampFile))) {
    if (Test-Path -LiteralPath $python) { Get-MoveOrder (Get-Interpreter) | ForEach-Object { Remove-Entry $_ } }
    Restore-Retired
    Write-Host "An unfinished install was undone: the previous interpreter is back in $target."
}

if ($Source) { $Source = (Resolve-Path -LiteralPath $Source).Path }

$stamp = Get-Stamp
if (-not $Force -and (Test-Path -LiteralPath $python) -and (Test-Path -LiteralPath $stampFile)) {
    $installed = ((Get-Content -LiteralPath $stampFile -Raw) -replace "`r", '').Trim()
    if ($installed -eq $stamp) {
        # What an earlier run had to leave behind goes now, unless something still runs from it or holds it.
        try { Remove-Tree $staging } catch { }
        if ((Test-Path -LiteralPath $retired) -and -not (Test-InUse $retired)) { try { Remove-Tree $retired } catch { } }
        Write-Host "Python $PythonVersion in $target is up to date."
        exit 0
    }
}

$package = Get-Package

# .old, after the recovery above: the interpreter an earlier run replaced and could not delete.
if (Test-Path -LiteralPath $retired) {
    if (Test-InUse $retired) {
        throw "$retired is still used by a running program - close it (a running tuya.cmd, a console standing in it) and run again"
    }
    Remove-Tree $retired
}

Write-Host "Unpacking $PackageName"
Remove-Tree $staging
Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::ExtractToDirectory($package, $staging)

# The interpreter here moves aside into .old, python.exe first. A program running from it does not stop that (it goes
# on running from .old); an open file or a console standing in one of its folders does, and then what moved is put
# back and nothing has changed.
$current = Get-Interpreter
if ($current.Count) {
    New-Item -ItemType Directory -Path $retired | Out-Null
    try {
        foreach ($entry in (Get-MoveOrder $current)) {
            Move-Item -LiteralPath $entry.FullName -Destination (Join-Path $retired $entry.Name)
        }
    }
    catch {
        $reason = $_.Exception.Message
        try { Restore-Retired }
        catch { Write-Host "Not all of $retired is back yet ($($_.Exception.Message)); the next run puts it back." -ForegroundColor Yellow }
        try { Remove-Tree $staging } catch { }
        throw "$target is in use ($reason) - close what runs from it (a running tuya.cmd, a console standing in it) and run again"
    }
}

# The new interpreter moves in, python.exe last, and then the packages: the launchers pip writes into Scripts/ hold
# the interpreter's absolute path. Until they are in and checked, the previous interpreter waits in .old and comes
# back on any failure (no network, a wheel missing from -Source): a half-installed Python is never left here.
try {
    foreach ($entry in (Get-MoveOrder (Get-ChildItem -LiteralPath (Join-Path $staging 'tools') -Force) -PythonLast)) {
        Move-Item -LiteralPath $entry.FullName -Destination (Join-Path $target $entry.Name)
    }
    # The NuGet package carries pip (3.15.2: pip 26.2.2); ensurepip puts its bundled wheel in should a package come
    # without one - offline, and ignoring the user's pip settings by itself.
    Write-Host "Installing pip (ensurepip)"
    Invoke-Python -I -m ensurepip
    # --isolated: no PIP_* variable and no pip.ini of the user's (PIP_TARGET, PIP_USER, PIP_REQUIRE_VIRTUALENV...)
    # may send the packages anywhere but into this interpreter. A proxy in HTTP(S)_PROXY still applies.
    Write-Host "Installing the packages of $(Split-Path -Leaf $requirements)"
    $pip = @('-I', '-m', 'pip', '--isolated', 'install', '--disable-pip-version-check', '--no-warn-script-location',
             '--only-binary', ':all:', '--require-hashes', '-r', $requirements)
    if ($Source) { $pip += @('--no-index', '--find-links', $Source) }
    Invoke-Python @pip
    Invoke-Python -I -m pip --isolated check --disable-pip-version-check
    # Every pin of the requirements file is installed in this interpreter, at its version.
    $pins = @(Get-Content -LiteralPath $requirements | ForEach-Object {
        if ($_ -match '^\s*([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)') { "$($Matches[1])==$($Matches[2])" }
    })
    $check = "import sys, re, importlib.metadata as m; n = lambda s: re.sub('[-_.]+', '-', s).lower(); " +
             "d = {n(x.metadata['Name']): x.version for x in m.distributions()}; " +
             "bad = [p for p in sys.argv[1:] if d.get(n(p.split('==')[0])) != p.split('==')[1]]; " +
             "print(sys.version.split()[0], 'with', len(sys.argv) - 1 - len(bad), 'of', len(sys.argv) - 1, " +
             "'pinned packages', ('- missing or another version: ' + ', '.join(bad)) if bad else ''); " +
             "sys.exit(1 if bad else 0)"
    Invoke-Python -I -c $check @pins
    [IO.File]::WriteAllText($stampFile, "$stamp`n")
}
catch {
    # Undone here when it can be; when it cannot (a file of the new interpreter held open), the next run does it,
    # by the missing installed.txt.
    $failure = $_
    try {
        Get-MoveOrder (Get-Interpreter) | ForEach-Object { Remove-Entry $_ }
        if (Test-Path -LiteralPath $retired) {
            Restore-Retired
            Write-Host "The previous interpreter is back in $target."
        }
    }
    catch {
        Write-Host "The previous interpreter is not back yet ($($_.Exception.Message)); the next run puts it back." -ForegroundColor Yellow
    }
    try { Remove-Tree $staging } catch { }
    throw $failure
}
Write-Host "Python $PythonVersion installed in $target."
# What is left goes last, a failure to delete it no longer matters: .new (a console may stand in it), and the
# previous interpreter, which a program still running from it keeps until a later run deletes it.
try { Remove-Tree $staging } catch { }
if (Test-Path -LiteralPath $retired) {
    if (Test-InUse $retired) {
        Write-Host "$retired is still used by a running program; a later run deletes it." -ForegroundColor Yellow
    } else {
        try { Remove-Tree $retired }
        catch { Write-Host "$retired could not be deleted ($($_.Exception.Message)); a later run deletes it." -ForegroundColor Yellow }
    }
}
exit 0
