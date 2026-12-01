<#
.SYNOPSIS
    Installs the CuraMCPServer plugin into a Cura configuration folder.

.DESCRIPTION
    Copies .\CuraMCPServer to %APPDATA%\cura\<version>\plugins\CuraMCPServer, replacing any
    previous copy. Without -CuraVersion it picks the newest version folder in %APPDATA%\cura.
    Restart Cura afterwards.

.EXAMPLE
    .\install.ps1
    .\install.ps1 -CuraVersion 5.14
    .\install.ps1 -CuraVersion 5.14 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$CuraVersion,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'CuraMCPServer'
$curaRoot = Join-Path $env:APPDATA 'cura'

if (-not (Test-Path $curaRoot)) {
    throw "No Cura configuration found at $curaRoot. Start Cura once, then run this script again."
}

$versions = Get-ChildItem $curaRoot -Directory |
    Where-Object { $_.Name -match '^\d+\.\d+$' } |
    Sort-Object { [version]$_.Name } -Descending

if ($CuraVersion) {
    $target = $versions | Where-Object { $_.Name -eq $CuraVersion } | Select-Object -First 1
    if (-not $target) {
        $found = ($versions | ForEach-Object { $_.Name }) -join ', '
        throw "No configuration folder for Cura $CuraVersion in $curaRoot (found: $found). Start Cura $CuraVersion once so it creates the folder."
    }
} else {
    $target = $versions | Select-Object -First 1
    if (-not $target) { throw "No Cura version folders in $curaRoot. Start Cura once first." }

    # Warn when a newer Cura is installed than the newest config folder.
    $installed = Get-ChildItem 'C:\Program Files' -Directory -Filter 'UltiMaker Cura *' -ErrorAction SilentlyContinue |
        ForEach-Object { if ($_.Name -match '(\d+\.\d+)\.\d+$') { [version]$Matches[1] } } |
        Sort-Object -Descending | Select-Object -First 1
    if ($installed -and $installed -gt [version]$target.Name) {
        Write-Warning "Cura $installed is installed but has no configuration folder yet; installing into $($target.Name). Start Cura $installed once, then run: .\install.ps1 -CuraVersion $($installed.Major).$($installed.Minor)"
    }
}

$pluginDir = Join-Path $target.FullName 'plugins\CuraMCPServer'

if (Test-Path $pluginDir) {
    Remove-Item $pluginDir -Recurse -Force
}

if ($Uninstall) {
    Write-Host "Removed the plugin from $pluginDir. Restart Cura."
    return
}

New-Item -ItemType Directory -Force (Split-Path $pluginDir) | Out-Null
New-Item -ItemType Directory -Force $pluginDir | Out-Null
Get-ChildItem $source -File | Where-Object { $_.Extension -in '.py', '.json' } |
    Copy-Item -Destination $pluginDir
# Printer connections and accessories live in a package of their own.
$printers = Join-Path $pluginDir 'printers'
New-Item -ItemType Directory -Force $printers | Out-Null
Get-ChildItem (Join-Path $source 'printers') -File -Filter '*.py' | Copy-Item -Destination $printers

Write-Host "Installed CuraMCPServer into $pluginDir"
Write-Host "Restart Cura $($target.Name). The server listens on http://127.0.0.1:7789/mcp"
Write-Host "Log: $(Join-Path $target.FullName 'cura.log')"
