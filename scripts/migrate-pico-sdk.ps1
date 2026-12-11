[CmdletBinding()]
param(
    [string]$Source = 'C:\Users\Administrator\.pico-sdk',
    [string]$Destination = 'D:\DevTools\.pico-sdk'
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Source = [IO.Path]::GetFullPath($Source).TrimEnd('\')
$Destination = [IO.Path]::GetFullPath($Destination).TrimEnd('\')
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$Backup = "$Source.backup-$stamp"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$BuildScript = Join-Path $PSScriptRoot 'build.ps1'
$BuildDir = "build/rp2350-migration-$stamp"
$renamed = $false
$linked = $false

function Assert-NativeSuccess([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "$Step failed: exit code $LASTEXITCODE" }
}
function Test-IsReparse($Item) {
    return (($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)
}

if (-not (Test-Path -LiteralPath $Source -PathType Container)) { throw "Source missing: $Source" }
if (Test-IsReparse (Get-Item -LiteralPath $Source -Force)) { throw 'Source is already a link. No changes made.' }
if (Test-Path -LiteralPath $Destination) { throw "Destination already exists; choose a new empty location: $Destination" }
if (Test-Path -LiteralPath $Backup) { throw "Backup already exists: $Backup" }
if (-not (Test-Path -LiteralPath $BuildScript -PathType Leaf)) { throw "Build script missing: $BuildScript" }
$sourcePrefix = $Source + '\'
$destPrefix = $Destination + '\'
if ($destPrefix.StartsWith($sourcePrefix, [StringComparison]::OrdinalIgnoreCase) -or
    $sourcePrefix.StartsWith($destPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Source and destination must not contain each other.'
}
$required = @(
    'sdk\2.3.1\external\pico_sdk_import.cmake',
    'toolchain\15_2_Rel1\bin\arm-none-eabi-gcc.exe',
    'cmake\v4.3.4\bin\cmake.exe',
    'ninja\v1.13.2\ninja.exe',
    'picotool\2.3.1\picotool',
    'tools\2.3.1\pioasm'
)
foreach ($relative in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $Source $relative))) { throw "Missing dependency: $relative" }
}
$active = @(Get-Process | Where-Object {
    try { $_.Path -and $_.Path.StartsWith($sourcePrefix, [StringComparison]::OrdinalIgnoreCase) }
    catch { $false }
})
if ($active.Count) { throw "Close SDK processes first: $($active.ProcessName -join ', ')" }
Write-Host 'Close VS Code and stop all builds before continuing.'
Write-Host "Copying $Source -> $Destination"
$items = @(Get-ChildItem -LiteralPath $Source -Force -Recurse)
if (@($items | Where-Object { Test-IsReparse $_ }).Count) {
    throw 'Source contains nested links. Manual review is required; no files copied.'
}
$files = @($items | Where-Object { -not $_.PSIsContainer })
$totalBytes = ($files | Measure-Object -Property Length -Sum).Sum
$drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($Destination))
if ($drive.DriveFormat -ne 'NTFS') { throw 'This script requires an NTFS destination.' }
if ($drive.AvailableFreeSpace -lt ($totalBytes + 512MB)) { throw 'Insufficient destination disk space.' }
New-Item -ItemType Directory -Path $Destination -Force | Out-Null
& robocopy.exe $Source $Destination /E /COPY:DAT /DCOPY:DAT /R:2 /W:2 /XJ /NP /NFL /NDL
if ($LASTEXITCODE -ge 8) { throw 'Copy failed. Source is unchanged; partial destination retained for inspection.' }
Write-Host 'Verifying file sizes and SHA256 hashes. This may take several minutes.'
$copiedFiles = @(Get-ChildItem -LiteralPath $Destination -Force -Recurse -File)
if ($copiedFiles.Count -ne $files.Count) { throw 'File count mismatch. Source is unchanged.' }
foreach ($file in $files) {
    $relative = $file.FullName.Substring($sourcePrefix.Length)
    $copy = Get-Item -LiteralPath (Join-Path $Destination $relative) -Force
    if ($copy.Length -ne $file.Length) { throw "Size mismatch: $relative" }
    $originalHash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash
    $copyHash = (Get-FileHash -LiteralPath $copy.FullName -Algorithm SHA256).Hash
    if ($originalHash -ne $copyHash) { throw "Hash mismatch: $relative" }
}
try {
    Rename-Item -LiteralPath $Source -NewName ([IO.Path]::GetFileName($Backup))
    $renamed = $true
    New-Item -ItemType Junction -Path $Source -Target $Destination | Out-Null
    $linked = $true
    $junction = Get-Item -LiteralPath $Source -Force
    if ($junction.LinkType -ne 'Junction') { throw 'Expected a Windows directory junction.' }
    $actualTarget = [IO.Path]::GetFullPath([string](@($junction.Target)[0])).TrimEnd('\')
    if (-not $actualTarget.Equals($Destination, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Unexpected junction target: $actualTarget"
    }
    foreach ($relative in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $Source $relative))) { throw "Link access failed: $relative" }
    }
    & (Join-Path $Source 'toolchain\15_2_Rel1\bin\arm-none-eabi-gcc.exe') --version
    Assert-NativeSuccess 'Compiler check'
    & (Join-Path $Source 'cmake\v4.3.4\bin\cmake.exe') --version
    Assert-NativeSuccess 'CMake check'
    & (Join-Path $Source 'ninja\v1.13.2\ninja.exe') --version
    Assert-NativeSuccess 'Ninja check'
    & $BuildScript -PicoRoot $Source -BuildDir $BuildDir
    if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot "$BuildDir/agent_probe.uf2"))) {
        throw 'Build output missing.'
    }
}
catch {
    $failure = $_
    if ($linked) {
        # rmdir without /S removes only the junction, never its target contents.
        & $env:ComSpec /d /c "rmdir `"$Source`""
        Assert-NativeSuccess 'Remove junction during rollback'
    }
    if ($renamed) { Rename-Item -LiteralPath $Backup -NewName ([IO.Path]::GetFileName($Source)) }
    throw "Migration failed; original restored. D-drive copy retained. Error: $failure"
}
Write-Host "SUCCESS: $Source -> $Destination"
Write-Host "Build verified: $(Join-Path $ProjectRoot "$BuildDir/agent_probe.uf2")"
Write-Host "C-drive backup retained: $Backup"
Write-Host 'After checking your other projects and VS Code, delete ONLY that backup folder to reclaim C-drive space.'
