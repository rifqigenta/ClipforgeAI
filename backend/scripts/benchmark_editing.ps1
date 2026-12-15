[CmdletBinding()]
param(
    [ValidateSet(3, 20, 90)]
    [int]$DurationSeconds = 3
)

$ErrorActionPreference = 'Stop'
$backendRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $backendRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Backend virtual environment not found. Create it using the documented setup first.'
}

$baselineIds = @((Get-Process python, node, chrome, ffmpeg -ErrorAction SilentlyContinue).Id)
$runDirectory = Join-Path ([System.IO.Path]::GetTempPath()) ("clipforge-benchmark-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $runDirectory | Out-Null
$stdoutPath = Join-Path $runDirectory 'stdout.log'
$stderrPath = Join-Path $runDirectory 'stderr.log'
$previousRun = $env:CLIPFORGE_RUN_REAL_RENDER_E2E
$previousDuration = $env:CLIPFORGE_E2E_DURATION_SECONDS
$env:CLIPFORGE_RUN_REAL_RENDER_E2E = '1'
$env:CLIPFORGE_E2E_DURATION_SECONDS = [string]$DurationSeconds

try {
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    $test = Start-Process -FilePath $python `
        -ArgumentList @('-m', 'unittest', 'tests.test_editing_e2e_integration', '-v') `
        -WorkingDirectory $backendRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath

    $peakWorkingSet = 0L
    $peakProcessCount = 0
    $lastCpuSeconds = 0.0
    while (-not $test.HasExited) {
        $test.Refresh()
        $processes = @(Get-Process python, node, chrome, ffmpeg -ErrorAction SilentlyContinue | Where-Object { $_.Id -notin $baselineIds })
        $workingSet = ($processes | Measure-Object -Property WorkingSet64 -Sum).Sum
        $cpuSeconds = ($processes | Measure-Object -Property CPU -Sum).Sum
        if ($null -ne $workingSet) { $peakWorkingSet = [Math]::Max($peakWorkingSet, [long]$workingSet) }
        $peakProcessCount = [Math]::Max($peakProcessCount, $processes.Count)
        if ($null -ne $cpuSeconds) { $lastCpuSeconds = [double]$cpuSeconds }
        Start-Sleep -Milliseconds 500
    }
    $test.WaitForExit()
    $test.Refresh()
    $clock.Stop()
    $exitCode = [int]$test.ExitCode

    $stdout = if (Test-Path -LiteralPath $stdoutPath) { Get-Content -LiteralPath $stdoutPath -Raw } else { '' }
    $stderr = if (Test-Path -LiteralPath $stderrPath) { Get-Content -LiteralPath $stderrPath -Raw } else { '' }
    Write-Output ([pscustomobject]@{
        duration_seconds = $DurationSeconds
        exit_code = $exitCode
        wall_seconds = [Math]::Round($clock.Elapsed.TotalSeconds, 2)
        sampled_peak_working_set_mib = [Math]::Round($peakWorkingSet / 1MB, 1)
        sampled_process_count_peak = $peakProcessCount
        sampled_cpu_seconds = [Math]::Round($lastCpuSeconds, 2)
        stdout = $stdout.Trim()
        stderr = $stderr.Trim()
    } | ConvertTo-Json -Depth 3)
    if ($exitCode -ne 0) { throw "Synthetic benchmark workflow failed with exit code $exitCode." }
}
finally {
    if ($null -eq $previousRun) { Remove-Item Env:\CLIPFORGE_RUN_REAL_RENDER_E2E -ErrorAction SilentlyContinue }
    else { $env:CLIPFORGE_RUN_REAL_RENDER_E2E = $previousRun }
    if ($null -eq $previousDuration) { Remove-Item Env:\CLIPFORGE_E2E_DURATION_SECONDS -ErrorAction SilentlyContinue }
    else { $env:CLIPFORGE_E2E_DURATION_SECONDS = $previousDuration }
    Remove-Item -LiteralPath $runDirectory -Recurse -Force -ErrorAction SilentlyContinue
}
