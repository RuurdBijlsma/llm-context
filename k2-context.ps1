param(
    [Parameter(Position = 0)][string]$Action = 'help',
    [Parameter(Position = 1)][string]$Target
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$ProcessDir = "$env:APPDATA\Creality\Creality Print\7.3\user\9164085783\process"

$StripKeys = @(
    'machine_start_gcode', 'machine_end_gcode', 'change_filament_gcode',
    'before_layer_change_gcode', 'filament_start_gcode', 'filament_end_gcode',
    'filament_ramming_parameters', 'flush_volumes_matrix', 'flush_volumes_vector',
    'transmittance_matrix', 'thumbnails', 'head_wrap_detect_zone',
    'small_area_infill_flow_compensation_model', 'wiping_volumes_extruders'
)

function Show-Help {
    Write-Host ""
    Write-Host "k2-context.ps1 - Creality Print <-> AI Clipboard Bridge" -ForegroundColor Cyan
    Write-Host "-------------------------------------------------------" -ForegroundColor DarkGray
    Write-Host "  k2-context grab [file.3mf | preset]   Copy clean settings JSON to clipboard (default: newest .3mf)"
    Write-Host "  k2-context patch [file.3mf]           Merge clipboard JSON into <file>_tuned.3mf (no restart needed!)"
    Write-Host "  k2-context apply <PresetName>         Save clipboard JSON as a User preset (close Creality Print first)"
    Write-Host ""
}

function Get-Latest3mf([string]$PathArg) {
    if ($PathArg -and (Test-Path $PathArg)) { return (Resolve-Path $PathArg).Path }
    $candidates = Get-ChildItem -Path (Get-Location), "$env:USERPROFILE\Desktop", "$env:USERPROFILE\Documents", "$env:USERPROFILE\Downloads" -Filter '*.3mf' -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending
    if (-not $candidates) { throw "No .3mf found. Pass a path: k2-context grab .\model.3mf" }
    return $candidates[0].FullName
}

function Get-ClipboardJson {
    $raw = (Get-Clipboard -Raw) -replace '^\s*```(?:json)?\s*|\s*```\s*$', ''
    if ([string]::IsNullOrWhiteSpace($raw)) { throw "Clipboard is empty." }
    return ($raw | ConvertFrom-Json)
}

switch ($Action.ToLower()) {
    'grab' {
        if ($Target -and -not $Target.EndsWith('.3mf') -and (Test-Path "$ProcessDir\$Target.json")) {
            Get-Content "$ProcessDir\$Target.json" -Raw | Set-Clipboard
            Write-Host "Copied user preset '$Target.json' to clipboard." -ForegroundColor Green
            break
        }

        $file = Get-Latest3mf $Target
        $zip = [System.IO.Compression.ZipFile]::OpenRead($file)
        try {
            $entry = $zip.GetEntry('Metadata/project_settings.config')
            if (-not $entry) { throw "No Metadata/project_settings.config inside $file" }
            $reader = [System.IO.StreamReader]::new($entry.Open())
            $raw = $reader.ReadToEnd()
            $reader.Dispose()
        } finally {
            $zip.Dispose()
        }

        $obj = $raw | ConvertFrom-Json
        $clean = [ordered]@{}
        foreach ($p in $obj.PSObject.Properties) {
            if ($StripKeys -notcontains $p.Name) { $clean[$p.Name] = $p.Value }
        }
        $clean | ConvertTo-Json -Depth 10 | Set-Clipboard
        Write-Host "Copied settings from '$(Split-Path $file -Leaf)' to clipboard." -ForegroundColor Green
    }

    'apply' {
        if (-not $Target) { throw "Usage: k2-context apply <PresetName>" }
        if (Get-Process | Where-Object { $_.ProcessName -match 'Creality' }) {
            throw "Close Creality Print first so it doesn't overwrite your preset on exit."
        }

        $clipObj = Get-ClipboardJson
        $targetJson = "$ProcessDir\$Target.json"
        $targetInfo = "$ProcessDir\$Target.info"

        $refFile = if (Test-Path $targetJson) { $targetJson } else { (Get-ChildItem $ProcessDir -Filter '*.json' | Select-Object -First 1).FullName }
        $refObj = if ($refFile) { Get-Content $refFile -Raw | ConvertFrom-Json } else { $null }

        $out = [ordered]@{}
        foreach ($p in $clipObj.PSObject.Properties) {
            $out[$p.Name] = if ($p.Value -is [array]) { @($p.Value | ForEach-Object { [string]$_ }) } else { [string]$p.Value }
        }
        $out['from'] = 'User'
        $out['is_custom_defined'] = '0'
        $out['name'] = $Target
        $out['print_settings_id'] = $Target
        if (-not $out.Contains('base_id')) { $out['base_id'] = 'GP004' }
        if (-not $out.Contains('inherits')) { $out['inherits'] = if ($refObj.inherits) { $refObj.inherits } else { '0.20mm Standard @Creality K2 Pro 0.4 nozzle' } }
        if (-not $out.Contains('version')) { $out['version'] = if ($refObj.version) { [string]$refObj.version } else { '7.3.3.6461' } }

        if (Test-Path $targetJson) { Copy-Item $targetJson "$targetJson.bak" -Force }
        [System.IO.File]::WriteAllText($targetJson, ($out | ConvertTo-Json -Depth 10), $Utf8NoBom)

        $ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $infoText = "sync_info = update`nuser_id = `nsetting_id = `nbase_id = GP004`nupdated_time = $ts`n"
        [System.IO.File]::WriteAllText($targetInfo, $infoText, $Utf8NoBom)

        Write-Host "Updated '$Target.json' (+ .info). Reopen Creality Print." -ForegroundColor Green
    }

    'patch' {
        $src = Get-Latest3mf $Target
        $clipObj = Get-ClipboardJson
        $dest = [System.IO.Path]::ChangeExtension($src, $null).TrimEnd('.') + '_tuned.3mf'
        Copy-Item $src $dest -Force

        $SkipMeta = @('from', 'name', 'print_settings_id', 'version', 'base_id', 'is_custom_defined', 'inherits')

        $zip = [System.IO.Compression.ZipFile]::Open($dest, 'Update')
        try {
            $entry = $zip.GetEntry('Metadata/project_settings.config')
            if (-not $entry) { throw "No Metadata/project_settings.config inside $src" }
            $reader = [System.IO.StreamReader]::new($entry.Open())
            $proj = $reader.ReadToEnd() | ConvertFrom-Json
            $reader.Dispose()

            foreach ($p in $clipObj.PSObject.Properties) {
                if ($SkipMeta -contains $p.Name) { continue }
                $existingProp = $proj.PSObject.Properties[$p.Name]
                if ($existingProp) {
                    if ($existingProp.Value -is [array] -and $p.Value -isnot [array]) {
                        $proj.($p.Name) = @([string]$p.Value)
                    } elseif ($p.Value -is [array]) {
                        $proj.($p.Name) = @($p.Value | ForEach-Object { [string]$_ })
                    } else {
                        $proj.($p.Name) = [string]$p.Value
                    }
                } else {
                    $val = if ($p.Value -is [array]) { @($p.Value | ForEach-Object { [string]$_ }) } else { [string]$p.Value }
                    $proj | Add-Member -NotePropertyName $p.Name -NotePropertyValue $val
                }
            }

            if ($proj.different_settings_to_system -and $proj.different_settings_to_system.Count -gt 0) {
                $diffSet = [System.Collections.Generic.HashSet[string]]::new()
                foreach ($k in ($proj.different_settings_to_system[0] -split ';' | Where-Object { $_ })) { [void]$diffSet.Add($k) }
                foreach ($p in $clipObj.PSObject.Properties) {
                    if ($SkipMeta -notcontains $p.Name) { [void]$diffSet.Add($p.Name) }
                }
                $proj.different_settings_to_system[0] = ($diffSet | Sort-Object) -join ';'
            }

            $entry.Delete()
            $newEntry = $zip.CreateEntry('Metadata/project_settings.config')
            $writer = [System.IO.StreamWriter]::new($newEntry.Open(), $Utf8NoBom)
            $writer.Write(($proj | ConvertTo-Json -Depth 10))
            $writer.Dispose()
        } finally {
            $zip.Dispose()
        }

        Write-Host "Created '$dest' with clipboard settings merged." -ForegroundColor Green
    }

    default {
        Show-Help
    }
}