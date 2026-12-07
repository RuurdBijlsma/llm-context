#Requires -Version 5.1

<#
.SYNOPSIS
    Generates a comprehensive context for Large Language Models (LLMs) to help explain programming problems in a repository.

.DESCRIPTION
    This script automates the collection of project information to create a detailed context for an LLM.
    It gathers:
    - A file and directory tree structure (respecting all nested .gitignore files).
    - Content of files or directories selected via the clipboard.
    - The output of 'git diff' for uncommitted changes.

    The final context is placed on the clipboard. The script can be run from the Git repo root
    or any subdirectory inside it.
#>

# --- Configuration ---
# Excluded from BOTH the file tree and file contents (even if tracked by Git).
$additionalIgnorePatterns = @(
    ".sqlx/"
    "*.log"
    "media_dir/"
    ".kotlin/"
)

# Visible in the file tree, but skipped when reading file contents from copied folders.
$contentOnlyIgnorePatterns = @(
    "package-lock.json"
    "Cargo.lock"
    "*.jar"
    "*.png"
    "*.webp"
    "*.ico"
    "*.ttf"
    "*.bin"
    "*.avif"
    "*.jxl"
)

# Visible in the file tree, but skipped when reading file contents from copied folders if larger than this (0 = disabled).
$maxContentBytes = 250KB
# --- End of Configuration ---

$ErrorActionPreference = 'Stop'
$projectRoot = (Get-Location).Path
Write-Host "Project root set to: $projectRoot"

# --- Helper Functions ---

Function Read-YesNoPrompt($prompt, [ValidateSet('y', 'n')]$default)
{
    $options = if ($default -eq 'y') { '(Y/n)' } else { '(y/N)' }
    $response = Read-Host -Prompt "$prompt $options"
    if ([string]::IsNullOrWhiteSpace($response))
    {
        return $default
    }
    return $response.ToLower()
}

Function Test-PathAgainstPatterns([string]$relativePath, [string[]]$patterns)
{
    $normalized = $relativePath.Replace('\', '/').TrimStart('/')

    foreach ($rawPattern in $patterns)
    {
        $pattern = $rawPattern.Trim()
        if ([string]::IsNullOrWhiteSpace($pattern) -or $pattern.StartsWith('#'))
        {
            continue
        }

        $isRooted = $pattern.StartsWith('/')
        $corePattern = $pattern.TrimStart('/').TrimEnd('/')
        $regex = [regex]::Escape($corePattern).Replace('\*', '.*').Replace('\?', '.')

        $finalRegex = if ($isRooted)
        {
            '^' + $regex + '($|/)'
        }
        else
        {
            '(^|/)' + $regex + '($|/)'
        }

        if ($normalized -match $finalRegex)
        {
            return $true
        }
    }

    return $false
}

Function ConvertTo-GitExcludePathspecs([string[]]$patterns)
{
    $pathspecs = New-Object System.Collections.Generic.List[string]
    foreach ($rawPattern in $patterns)
    {
        $pattern = $rawPattern.Trim()
        if ([string]::IsNullOrWhiteSpace($pattern) -or $pattern.StartsWith('#'))
        {
            continue
        }

        $isRooted = $pattern.StartsWith('/')
        $isDir = $pattern.EndsWith('/')
        $corePattern = $pattern.TrimStart('/').TrimEnd('/')
        if ([string]::IsNullOrWhiteSpace($corePattern))
        {
            continue
        }

        $prefix = if ($isRooted) { '' } else { '**/' }
        $suffix = if ($isDir) { '/**' } else { '' }
        $pathspecs.Add(":(exclude,glob)$prefix$corePattern$suffix")
    }
    return $pathspecs.ToArray()
}

Function Get-RepoRelativeFiles([string]$targetDir, [string[]]$extraIgnorePatterns)
{
    $rawFiles = @(git -C $targetDir -c core.quotePath=false ls-files --cached --others --exclude-standard)
    if ($LASTEXITCODE -ne 0)
    {
        throw "git ls-files failed in '$targetDir'. Ensure you are inside a Git repository."
    }

    $results = New-Object System.Collections.Generic.List[string]
    foreach ($rel in $rawFiles)
    {
        if ([string]::IsNullOrWhiteSpace($rel)) { continue }

        # Skip tracked files that were deleted locally in the working tree
        $fullPath = Join-Path $targetDir ($rel -replace '/', '\')
        if (-not [System.IO.File]::Exists($fullPath)) { continue }

        if (Test-PathAgainstPatterns -relativePath $rel -patterns $extraIgnorePatterns) { continue }

        $results.Add($rel)
    }

    return $results
}

Function Format-FileTree([string[]]$relativePaths)
{
    $rootNode = @{}
    foreach ($rel in $relativePaths)
    {
        $parts = $rel -split '/'
        $curr = $rootNode
        for ($i = 0; $i -lt $parts.Count; $i++)
        {
            $part = $parts[$i]
            $isFile = ($i -eq $parts.Count - 1)
            if ($isFile)
            {
                if (-not $curr.ContainsKey($part))
                {
                    $curr[$part] = $null
                }
            }
            else
            {
                if (-not $curr.ContainsKey($part) -or $null -eq $curr[$part])
                {
                    $curr[$part] = @{}
                }
                $curr = $curr[$part]
            }
        }
    }

    $lines = New-Object System.Collections.Generic.List[string]

    function Walk-Tree([hashtable]$node, [string]$indent)
    {
        # Directories first, then files, sorted alphabetically
        $keys = @($node.Keys | Sort-Object -Property @{ Expression = { $null -eq $node[$_] } }, @{ Expression = { $_ } })
        for ($i = 0; $i -lt $keys.Count; $i++)
        {
            $name = $keys[$i]
            $isLast = ($i -eq $keys.Count - 1)
            $marker = if ($isLast) { "\-- " } else { "+-- " }
            $lines.Add("$indent$marker$name")

            if ($null -ne $node[$name])
            {
                $newIndent = $indent + $(if ($isLast) { "    " } else { "|   " })
                Walk-Tree -node $node[$name] -indent $newIndent
            }
        }
    }

    Walk-Tree -node $rootNode -indent ""
    return $lines
}

# --- Main Logic ---

$contextBuilder = New-Object System.Text.StringBuilder

# 1. File & Directory Structure
if ((Read-YesNoPrompt -prompt "`nAdd folder structure?" -default 'n') -eq 'y')
{
    $files = Get-RepoRelativeFiles -targetDir $projectRoot -extraIgnorePatterns $additionalIgnorePatterns
    $treeOutput = Format-FileTree -relativePaths $files

    $contextBuilder.AppendLine("## File & Directory Structure") | Out-Null
    $contextBuilder.AppendLine('```') | Out-Null
    $contextBuilder.AppendLine(".") | Out-Null
    $contextBuilder.Append(($treeOutput -join [Environment]::NewLine)) | Out-Null
    $contextBuilder.AppendLine() | Out-Null
    $contextBuilder.AppendLine('```') | Out-Null
    $contextBuilder.AppendLine() | Out-Null
    Write-Host "Added file & directory structure ($($files.Count) files)." -ForegroundColor Green
}

# Create a URI for the project root to be used for calculating relative paths.
$baseUri = [System.Uri]([System.IO.Path]::Combine($projectRoot, " "))
$allContentIgnorePatterns = $additionalIgnorePatterns + $contentOnlyIgnorePatterns

# 2. Process files from clipboard
$clipboardItems = Get-Clipboard -Format FileDropList -ErrorAction SilentlyContinue
if ($clipboardItems)
{
    Write-Host "`nProcessing $($clipboardItems.Count) item(s) from the clipboard..." -ForegroundColor Yellow

    foreach ($item in $clipboardItems)
    {
        $itemPath = $item.FullName
        if (-not (Test-Path -LiteralPath $itemPath)) { continue }

        if (Test-Path -LiteralPath $itemPath -PathType Container)
        {
            Write-Host "`nAdding all files in directory: $($item.Name)" -ForegroundColor Yellow
            $dirFiles = Get-RepoRelativeFiles -targetDir $itemPath -extraIgnorePatterns $allContentIgnorePatterns

            foreach ($relInDir in $dirFiles)
            {
                $fullFile = Join-Path $itemPath ($relInDir -replace '/', '\')
                $relativePath = [System.Uri]::UnescapeDataString($baseUri.MakeRelativeUri([System.Uri]$fullFile).ToString())

                if (Test-PathAgainstPatterns -relativePath $relativePath -patterns $allContentIgnorePatterns)
                {
                    continue
                }

                $fileLength = ([System.IO.FileInfo]::new($fullFile)).Length
                if ($maxContentBytes -gt 0 -and $fileLength -gt $maxContentBytes)
                {
                    $fileSizeKB = [math]::Ceiling($fileLength / 1KB)
                    $maxSizeKB = [math]::Round($maxContentBytes / 1KB)
                    Write-Host "- Skipped ($fileSizeKB KB > $maxSizeKB KB): $relativePath" -ForegroundColor DarkYellow
                    continue
                }

                $contextBuilder.AppendLine("## File: $relativePath") | Out-Null
                $contextBuilder.AppendLine('```') | Out-Null
                $contextBuilder.AppendLine([System.IO.File]::ReadAllText($fullFile)) | Out-Null
                $contextBuilder.AppendLine('```') | Out-Null
                $contextBuilder.AppendLine() | Out-Null
                Write-Host "- Added: $relativePath" -ForegroundColor Green
            }
        }
        else
        {
            $relativePath = [System.Uri]::UnescapeDataString($baseUri.MakeRelativeUri([System.Uri]$itemPath).ToString())

            $contextBuilder.AppendLine("## File: $relativePath") | Out-Null
            $contextBuilder.AppendLine('```') | Out-Null
            $contextBuilder.AppendLine([System.IO.File]::ReadAllText($itemPath)) | Out-Null
            $contextBuilder.AppendLine('```') | Out-Null
            $contextBuilder.AppendLine() | Out-Null
            Write-Host "Added: $($item.Name)" -ForegroundColor Green
        }
    }
}

# 3. Add Git Diff
if ((Read-YesNoPrompt -prompt "`nAdd uncommitted changes (git diff)?" -default 'n') -eq 'y')
{
    git -C $projectRoot rev-parse --verify --quiet HEAD | Out-Null
    $diffTarget = if ($LASTEXITCODE -eq 0) { "HEAD" } else { "--cached" }
    $diffExcludePathspecs = @(ConvertTo-GitExcludePathspecs -patterns $allContentIgnorePatterns)

    $gitArgs = @("-C", $projectRoot, "diff", $diffTarget, "--", ".") + $diffExcludePathspecs
    $gitDiff = & git @gitArgs
    if ($LASTEXITCODE -ne 0)
    {
        throw "git diff failed in '$projectRoot'."
    }

    if ($gitDiff)
    {
        $contextBuilder.AppendLine("## Git Diff (Uncommitted Changes)") | Out-Null
        $contextBuilder.AppendLine('```diff') | Out-Null
        $contextBuilder.AppendLine(($gitDiff -join [Environment]::NewLine)) | Out-Null
        $contextBuilder.AppendLine('```') | Out-Null
        $contextBuilder.AppendLine() | Out-Null
        Write-Host "Added git diff." -ForegroundColor Green
    }
    else
    {
        Write-Host "No uncommitted changes to add."
    }
}

# --- Finalisation ---
$contextBuilder.ToString() | Set-Clipboard
Write-Host "`nSuccess! The context has been generated and copied to your clipboard." -ForegroundColor Cyan