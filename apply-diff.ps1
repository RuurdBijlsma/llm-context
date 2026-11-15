#Requires -Version 5.1

<#
.SYNOPSIS
    Applies a git diff or patch copied to the clipboard to the current Git repository.
.DESCRIPTION
    This script extracts a diff from the clipboard (even if wrapped in markdown code blocks)
    and applies it to the repository using 'git apply'.
#>

$ErrorActionPreference = 'Stop'

# --- Verify Git Repository ---
try {
    $isGitRepo = git rev-parse --is-inside-work-tree 2>$null
    if ($isGitRepo -ne "true") {
        Write-Error "Error: The current directory is not inside a Git repository."
        exit 1
    }
}
catch {
    Write-Error "Error: Git is not installed or not available in the system PATH."
    exit 1
}

# --- Read Clipboard Content ---
$clipboardText = Get-Clipboard -Raw
if ([string]::IsNullOrWhiteSpace($clipboardText)) {
    Write-Warning "The clipboard is empty or does not contain text."
    exit 0
}

# --- Parse Diff Content ---
$lines = $clipboardText -split '\r?\n'
$diffLines = [System.Collections.Generic.List[string]]::new()
$inBlock = $false
$foundBlock = $false

# 1. Attempt to extract content inside markdown code blocks (e.g., ```diff ... ```)
foreach ($line in $lines) {
    if ($line -match '^```(diff)?\s*$') {
        if (-not $inBlock) {
            $inBlock = $true
            $foundBlock = $true
            continue
        } else {
            $inBlock = $false
            break # Stop extracting after closing the first code block
        }
    }
    if ($inBlock) {
        $diffLines.Add($line)
    }
}

# 2. Fallback: If no code blocks were found, look for the first 'diff --git' header 
if (-not $foundBlock) {
    $startIndex = -1
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match '^diff --git') {
            $startIndex = $i
            break
        }
    }
    if ($startIndex -ne -1) {
        for ($i = $startIndex; $i -lt $lines.Count; $i++) {
            $diffLines.Add($lines[$i])
        }
    } else {
        # Fallback 3: If no headers are found, ingest the whole raw content 
        $diffLines.AddRange($lines)
    }
}

$diffContent = $diffLines -join [Environment]::NewLine

# Validate that we have something resembling a diff
if (-not ($diffContent -match '(?sm)^diff --git|@@ -\d+')) {
    Write-Error "Error: Clipboard content does not appear to contain a valid git diff."
    exit 1
}

# --- Write Diff to Temporary File ---
# We use a UTF-8 encoding without BOM to prevent issues with git processing
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
$tempFile = [System.IO.Path]::GetTempFileName()

try {
    [System.IO.File]::WriteAllText($tempFile, $diffContent, $utf8NoBom)

    Write-Host "Verifying patch..." -ForegroundColor Yellow

    # Test applying the patch (Dry-run)
    git apply --check $tempFile 2>$null
    $checkExitCode = $LASTEXITCODE

    if ($checkExitCode -eq 0) {
        Write-Host "Patch looks clean. Applying..." -ForegroundColor Green
        git apply --verbose $tempFile
    } else {
        # Fallback to a 3-way merge in case of minor whitespace/line ending conflicts
        Write-Warning "Standard 'git apply' failed validation. Attempting with 3-way merge fallback..."
        git apply --check --3way $tempFile 2>$null
        
        if ($LASTEXITCODE -eq 0) {
            Write-Host "Applying with 3-way merge..." -ForegroundColor Yellow
            git apply --3way --verbose $tempFile
        } else {
            Write-Host "`nError: Standard and 3-way applications both failed. Run output below:" -ForegroundColor Red
            git apply $tempFile
            exit 1
        }
    }
}
finally {
    # Ensure cleanup of the temp file
    if (Test-Path $tempFile) {
        Remove-Item $tempFile -Force
    }
}

Write-Host "`nSuccess: The diff has been applied." -ForegroundColor Cyan