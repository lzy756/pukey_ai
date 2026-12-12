#requires -Version 5.1
<#
.SYNOPSIS
    Build pukey_ai/native/pukey_bridge.dll with MinGW-w64 g++.

.DESCRIPTION
    Compiles every pukey_ai/native/*.cpp into one self-contained DLL using the
    compiler flags defined below.  Windows PowerShell 5.1 compatible.

.PARAMETER Compiler
    Path to g++.exe.  Defaults to D:\msys2\mingw64\bin\g++.exe.

.PARAMETER Output
    Output DLL path.  Defaults to <script dir>\pukey_bridge.dll.

.PARAMETER SourceDir
    Directory containing the .cpp sources.  Defaults to the script directory.

.PARAMETER Clean
    Remove an existing output DLL before compiling.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File pukey_ai\native\build.ps1

.EXAMPLE
    .\build.ps1 -Compiler 'C:\msys64\mingw64\bin\g++.exe' -Clean
#>
[CmdletBinding()]
param(
    [string]$Compiler = 'D:\msys2\mingw64\bin\g++.exe',
    [string]$Output = '',
    [string]$SourceDir = '',
    [switch]$Clean
)

$ErrorActionPreference = 'Stop'

$scriptDir = $PSScriptRoot
if (-not $scriptDir) {
    $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
}

if (-not $SourceDir) {
    $SourceDir = $scriptDir
}
$SourceDir = (Resolve-Path -LiteralPath $SourceDir).Path

if (-not $Output) {
    $Output = Join-Path $scriptDir 'pukey_bridge.dll'
}
$Output = [System.IO.Path]::GetFullPath($Output)

if (-not (Test-Path -LiteralPath $Compiler -PathType Leaf)) {
    throw "g++ compiler not found: $Compiler"
}

$sources = @(Get-ChildItem -LiteralPath $SourceDir -Filter '*.cpp' -File |
    Sort-Object -Property Name |
    ForEach-Object { $_.FullName })

if ($sources.Count -eq 0) {
    throw "No .cpp sources found in $SourceDir"
}

if ($Clean -and (Test-Path -LiteralPath $Output)) {
    Remove-Item -LiteralPath $Output -Force
}

$outputDir = Split-Path -Parent $Output
if ($outputDir -and -not (Test-Path -LiteralPath $outputDir)) {
    New-Item -ItemType Directory -Path $outputDir -Force | Out-Null
}

$compileArgs = @(
    '-std=c++20',
    '-O2',
    '-Wall',
    '-Wextra',
    '-Wno-unused-parameter',
    '-shared',
    '-static',
    '-static-libgcc',
    '-static-libstdc++',
    '-o', $Output
) + $sources

Write-Host ("Compiler : {0}" -f $Compiler)
Write-Host ("Sources  : {0}" -f ($sources -join ', '))
Write-Host ("Output   : {0}" -f $Output)

& $Compiler @compileArgs
if ($LASTEXITCODE -ne 0) {
    throw "g++ failed with exit code $LASTEXITCODE"
}
if (-not (Test-Path -LiteralPath $Output -PathType Leaf)) {
    throw "g++ reported success but did not produce $Output"
}

$built = Get-Item -LiteralPath $Output
Write-Host ("Built    : {0} ({1} bytes)" -f $built.FullName, $built.Length)