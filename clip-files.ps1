#Requires -Version 5.1

<#
.SYNOPSIS
    Converts a list of file paths on the clipboard into a FileDropList on the clipboard.

.DESCRIPTION
    Reads a list of relative (or absolute) file/folder paths from the clipboard (or an optional file / stdin),
    resolves them against the current directory, ignores markdown formatting (fences, bullets, backticks),
    validates that they exist on disk, and places them onto the clipboard as a FileDropList so context.ps1
    can process them.
#>

param(
    [Parameter(Position = 0)]
    [string]$Source,

    [switch]$List,

    [switch]$Strict
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Get-Location).Path

Function Get-InputText([string]$SourcePath) {
    if ($SourcePath -eq '-') {
        return [Console]::In.ReadToEnd()
    }
    if (-not [string]::IsNullOrWhiteSpace($SourcePath)) {
        if (-not (Test-Path -LiteralPath $SourcePath -PathType Leaf)) {
            throw "Source file not found: $SourcePath"
        }
        return [System.IO.File]::ReadAllText((Resolve-Path -LiteralPath $SourcePath).Path)
    }
    return (Get-Clipboard -Raw -ErrorAction SilentlyContinue)
}

Function Parse-PathCandidate([string]$RawLine) {
    $line = $RawLine.Trim()
    if ([string]::IsNullOrWhiteSpace($line)) { return $null }

    # Skip markdown code fences and comment/heading lines
    if ($line -match '^(`{3,}|~{3,})') { return $null }
    if ($line -match '^#+\s') { return $null }

    # Strip leading markdown bullets, numbered lists, or task checkboxes
    $line = $line -replace '^(?:[-*•]|\d+[.)])\s+(?:\[[ xX]\]\s+)?', ''
    $line = $line.Trim()

    # Strip bold wrapper (**path**)
    if ($line -match '^\*\*(.+)\*\*$') {
        $line = $Matches[1].Trim()
    }

    # If line starts with a backtick-wrapped path (e.g. `src/main.rs` - description), extract it
    if ($line -match '^`([^`]+)`(?:\s|$)') {
        $line = $Matches[1].Trim()
    } else {
        # Otherwise strip matching outer quotes or backticks
        if (($line.StartsWith('"') -and $line.EndsWith('"')) -or
                ($line.StartsWith("'") -and $line.EndsWith("'")) -or
                ($line.StartsWith('`') -and $line.EndsWith('`'))) {
            if ($line.Length -ge 2) {
                $line = $line.Substring(1, $line.Length - 2).Trim()
            }
        }
    }

    if ([string]::IsNullOrWhiteSpace($line)) { return $null }
    return $line
}

Function Resolve-ExistingPath([string]$Candidate, [string]$BaseDir) {
    $normalized = ($Candidate -replace '/', '\').Trim()
    if ($normalized.StartsWith('.\')) {
        $normalized = $normalized.Substring(2)
    }

    $candidatesToTry = @($normalized)
    # Fallback: strip trailing :line or :line:col if literal path doesn't exist
    if ($normalized -match '^(.+?):\d+(?::\d+)?$') {
        $candidatesToTry += $Matches[1]
    }

    foreach ($item in $candidatesToTry) {
        if ([string]::IsNullOrWhiteSpace($item)) { continue }
        try {
            $full = if ([System.IO.Path]::IsPathRooted($item)) {
                [System.IO.Path]::GetFullPath($item)
            } else {
                [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($BaseDir, $item))
            }
        } catch {
            continue
        }

        if ([System.IO.File]::Exists($full) -or [System.IO.Directory]::Exists($full)) {
            return $full
        }
    }

    return $null
}

Function Set-ClipboardFileDropList([System.Collections.Specialized.StringCollection]$Paths) {
    Add-Type -AssemblyName System.Windows.Forms

    if ([System.Threading.Thread]::CurrentThread.GetApartmentState() -eq [System.Threading.ApartmentState]::STA) {
        [System.Windows.Forms.Clipboard]::SetFileDropList($Paths)
        return
    }

    # Fallback if host is running in MTA mode
    $rs = [runspacefactory]::CreateRunspace()
    $rs.ApartmentState = [System.Threading.ApartmentState]::STA
    $rs.Open()
    $ps = [powershell]::Create()
    $ps.Runspace = $rs
    try {
        [void]$ps.AddScript({
            param($FileCollection)
            Add-Type -AssemblyName System.Windows.Forms
            [System.Windows.Forms.Clipboard]::SetFileDropList($FileCollection)
        }).AddArgument($Paths)
        [void]$ps.Invoke()
        if ($ps.HadErrors) {
            throw $ps.Streams.Error[0]
        }
    } finally {
        $ps.Dispose()
        $rs.Dispose()
    }
}

# --- Main ---

$rawText = Get-InputText -SourcePath $Source
if ([string]::IsNullOrWhiteSpace($rawText)) {
    Write-Host "Clipboard/input does not contain any text." -ForegroundColor Yellow
    exit 1
}

$seen = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
$resolvedFiles = New-Object System.Collections.Generic.List[string]
$missingPaths = New-Object System.Collections.Generic.List[string]
$fileCount = 0
$dirCount = 0

foreach ($rawLine in ($rawText -split "\r\n|\r|\n")) {
    $candidate = Parse-PathCandidate -RawLine $rawLine
    if (-not $candidate) { continue }

    $fullPath = Resolve-ExistingPath -Candidate $candidate -BaseDir $projectRoot
    if ($fullPath) {
        if ($seen.Add($fullPath)) {
            $resolvedFiles.Add($fullPath)
            if ([System.IO.Directory]::Exists($fullPath)) {
                $dirCount++
            } else {
                $fileCount++
            }
            if ($List) {
                Write-Host "  + $candidate" -ForegroundColor Green
            }
        }
    } else {
        $missingPaths.Add($candidate)
    }
}

if ($missingPaths.Count -gt 0) {
    Write-Host "`nMissing path(s) ($($missingPaths.Count)):" -ForegroundColor DarkYellow
    foreach ($m in $missingPaths) {
        Write-Host "  ! $m" -ForegroundColor DarkYellow
    }
    if ($Strict) {
        Write-Host "`nAborted (-Strict): clipboard was not modified." -ForegroundColor Red
        exit 1
    }
}

if ($resolvedFiles.Count -eq 0) {
    Write-Host "`nNo existing files or folders found under '$projectRoot'. Clipboard was not modified." -ForegroundColor Red
    exit 1
}

$dropList = [System.Collections.Specialized.StringCollection]::new()
foreach ($p in $resolvedFiles) {
    [void]$dropList.Add($p)
}

Set-ClipboardFileDropList -Paths $dropList

$summaryParts = @()
if ($fileCount -gt 0) { $summaryParts += "$fileCount file(s)" }
if ($dirCount -gt 0) { $summaryParts += "$dirCount folder(s)" }

Write-Host "`nCopied $($resolvedFiles.Count) item(s) to clipboard ($($summaryParts -join ', '))." -ForegroundColor Cyan
Write-Host "You can now run context.ps1." -ForegroundColor DarkGray