# bench-strata.ps1 - benchmark the local Strata API (tokens/sec, time-to-first-token)
# Usage: .\bench-strata.ps1 [-MaxTokens 192] [-Runs 2] [-PromptFile <path>] [-NoHwinfo] [-HwinfoInterval 1]
#          [-SidecarRounds N]  run N rounds of sidecar embeddings+rerank (iGPU) concurrently with each run
# If scripts are blocked by execution policy, run:
#   powershell -ExecutionPolicy Bypass -File .\bench-strata.ps1 -Runs 5 ...
# Telemetry: hwinfo-bench-collect.py samples HWiNFO64 sensors in the background;
# every phase (warmup / run-N / warm-timings / cold-timings) is tagged and a
# CSV + per-phase summary land in .\telemetry\ (collection is never fatal).
# -TeleDuration auto-extends to cover the run; for long soaks pass it explicitly.
# -SidecarRounds is OPTIONAL and needs the external npu-hybrid-lab sidecar on
# port 8090; without it, runs proceed LLM-only. Not required for GPU tuning.
# Defaults are a short smoke test; the kit's headline numbers used a long prompt
# file + large -MaxTokens (the 24k coding bench).
param(
    [int]$MaxTokens = 192,
    [int]$Runs = 2,
    [string]$PromptFile,
    [switch]$NoHwinfo,
    [int]$HwinfoInterval = 1,
    [int]$TeleDuration = 900,
    [switch]$SkipTimings,
    [int]$SidecarRounds = 0,
    [int]$SidecarSpanSec = 0
)

$ErrorActionPreference = 'Stop'

# --- Locate the running instance's API endpoint + key -------------------------
$readyDir = "$env:LOCALAPPDATA\Strata\runtime"
$ready = Get-ChildItem "$readyDir\*.ready.json" -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $ready) {
    throw "No Strata ready file in $readyDir. Start Strata and load a model first. (For a non-Strata OpenAI-compatible server, use undervolt_sweep.py --api-url/--api-key instead.)"
}
$readyJson = Get-Content $ready.FullName -Raw | ConvertFrom-Json
$apiUrl  = $readyJson.api_url          # e.g. http://127.0.0.1:18500
$modelId = $readyJson.model_id

$cfgDir = "$env:USERPROFILE\.strata\data\native-instances"
$cfg = Get-ChildItem "$cfgDir\*.json" -ErrorAction SilentlyContinue |
    Where-Object { (Get-Content $_.FullName -Raw | ConvertFrom-Json).model_name -eq $modelId } |
    Select-Object -First 1
if (-not $cfg) { throw "No Strata instance config for model '$modelId' in $cfgDir." }
$apiKey = (Get-Content $cfg.FullName -Raw | ConvertFrom-Json).api_key

$serverLog = "$env:LOCALAPPDATA\Strata\runtime\app-1.server.log"
$logStart = if (Test-Path $serverLog) { (Get-Item $serverLog).Length } else { 0 }

Write-Host "API:     $apiUrl"
Write-Host "Model:   $modelId"
Write-Host "Max tok: $MaxTokens per run, $Runs run(s)`n"

# --- GPU state stamp + pre-run idle check (makes logs self-describing) -------
$teleDir0 = Join-Path $PSScriptRoot "telemetry"
if (-not (Test-Path $teleDir0)) { New-Item -ItemType Directory $teleDir0 | Out-Null }
try {
    $gpuQuery = "name,driver_version,power.limit,enforced.power.limit,clocks.gr,clocks.mem,temperature.gpu"
    $gpuState = (nvidia-smi --query-gpu=$gpuQuery --format=csv,noheader | Out-String).Trim()
    Write-Host "GPU state: $gpuState"
    Set-Content -LiteralPath (Join-Path $teleDir0 "gpu-state_$(Get-Date -Format 'yyyyMMdd-HHmmss').txt") -Value $gpuState -Encoding ascii
    $busy = @()
    for ($k = 0; $k -lt 5; $k++) {
        $raw = (nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits | Out-String).Trim()
        $first = ($raw -split "`n")[0].Trim()
        $u = 0
        if ([int]::TryParse($first, [ref]$u)) { $busy += $u }
        if ($k -lt 4) { Start-Sleep -Seconds 1 }
    }
    if ($busy.Count -and ($busy | Measure-Object -Maximum).Maximum -gt 10) {
        Write-Host ("WARNING: GPU busy before the benchmark (util {0}%) - close other GPU apps for clean numbers" -f ($busy -join ','))
    }
} catch { Write-Host "GPU state/idle check unavailable: $_" }

$bodyFile = Join-Path $env:TEMP "strata-bench-body-$([guid]::NewGuid().ToString('N')).json"

function Invoke-BenchRun {
    param([string]$Prompt, [int]$MaxTok)

    $body = @{
        model      = $modelId
        messages   = @(@{ role = 'user'; content = $Prompt })
        max_tokens = $MaxTok
        temperature = 0
        stream     = $true
        stream_options = @{ include_usage = $true }
    } | ConvertTo-Json -Depth 6 -Compress
    [System.IO.File]::WriteAllText($bodyFile, $body)

    # Stream via curl so each SSE chunk arrives as it is produced
    $t0 = [DateTime]::UtcNow
    $tFirst = $null
    $chunks = 0
    $completionTokens = 0
    $text = New-Object System.Text.StringBuilder

    curl.exe -N -s -H "Authorization: Bearer $apiKey" -H "Content-Type: application/json" `
        -d "@$bodyFile" "$apiUrl/v1/chat/completions" |
        ForEach-Object {
            if ($_ -match '^data:\s*(.+)$') {
                $payload = $Matches[1]
                if ($payload -eq '[DONE]') { return }
                try { $j = $payload | ConvertFrom-Json } catch { return }
                $delta = $j.choices[0].delta
                if ($null -ne $delta) {
                    # thinking models emit reasoning_content first; count both
                    $piece = $delta.content
                    if ([string]::IsNullOrEmpty($piece)) { $piece = $delta.reasoning_content }
                    if ($null -ne $piece -and $piece.Length -gt 0) {
                        if ($null -eq $tFirst) { $tFirst = [DateTime]::UtcNow }
                        $chunks++
                        [void]$text.Append($piece)
                    }
                }
                if ($null -ne $j.usage -and $j.usage.completion_tokens) {
                    $completionTokens = $j.usage.completion_tokens
                }
            }
        }
    $tEnd = [DateTime]::UtcNow

    if ($null -eq $tFirst) { throw "No tokens received - check API key / model name." }
    if ($completionTokens -eq 0) { $completionTokens = $chunks }  # fallback: count chunks

    $ttft = ($tFirst - $t0).TotalSeconds
    $genSec = ($tEnd - $tFirst).TotalSeconds
    $tps = $completionTokens / $genSec
    [pscustomobject]@{
        CompletionTokens = $completionTokens
        TTFT_s           = [math]::Round($ttft, 2)
        GenSeconds       = [math]::Round($genSec, 2)
        TokPerSec        = [math]::Round($tps, 1)
        Sample           = $text.ToString().Substring(0, [Math]::Min(80, $text.Length))
    }
}

# Non-streaming run: the API returns an official `timings` block (prefill + decode)
# With -Cold, prepend a unique nonce so the prompt-prefix cache cannot hit, giving
# a genuine cold-prefill rate (cache_n should come back ~0).
function Invoke-TimingsRun {
    param([string]$Prompt, [int]$MaxTok, [switch]$Cold)
    $effectivePrompt = $Prompt
    if ($Cold) { $effectivePrompt = "$([guid]::NewGuid().ToString('N'))`n$Prompt" }
    $body = @{
        model = $modelId
        messages = @(@{ role = 'user'; content = $effectivePrompt })
        max_tokens = $MaxTok
        temperature = 0
        stream = $false
    } | ConvertTo-Json -Depth 6 -Compress
    [System.IO.File]::WriteAllText($bodyFile, $body)
    $raw = curl.exe -s -H "Authorization: Bearer $apiKey" -H "Content-Type: application/json" `
        -d "@$bodyFile" "$apiUrl/v1/chat/completions" | Out-String
    $j = $raw | ConvertFrom-Json
    $t = $j.timings
    [pscustomobject]@{
        PromptTokens      = $j.usage.prompt_tokens
        PrefillTokPerSec  = [math]::Round($t.prompt_per_second, 1)
        CompletionTokens  = $t.predicted_n
        DecodeTokPerSec   = [math]::Round($t.predicted_per_second, 1)
        CacheHitTokens    = $t.cache_n
    }
}

$shortPrompt = 'Write a short poem about the ocean at dusk.'

# If a prompt file is supplied, use it instead of the short built-in prompt
$prompt = $shortPrompt
if ($PromptFile) {
    $prompt = Get-Content -LiteralPath $PromptFile -Raw
    if ([string]::IsNullOrWhiteSpace($prompt)) { throw "Prompt file '$PromptFile' is empty." }
    Write-Host "Prompt:    $PromptFile ($($prompt.Length) chars)"
}

# --- HWiNFO64 telemetry: start background collector (never fatal) -----------
# Auto-extend the capture window so long soaks are not silently truncated.
$needSec = [int](($Runs + 3) * ($MaxTokens / 100.0 + 12) + 30)
if ($TeleDuration -lt $needSec) {
    Write-Host "Telemetry auto-extended: $TeleDuration s -> $needSec s (estimated need for $Runs run(s) at $MaxTokens tokens)"
    $TeleDuration = $needSec
}
$hwCsv = $hwTagFile = $hwStopFile = $hwSummary = $hwProc = $null
if (-not $NoHwinfo) {
    try {
        $teleDir = Join-Path $PSScriptRoot "telemetry"
        if (-not (Test-Path $teleDir)) { New-Item -ItemType Directory $teleDir | Out-Null }
        $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
        $hwCsv      = Join-Path $teleDir "hw_$stamp.csv"
        $hwTagFile  = Join-Path $teleDir "hw_$stamp.phase.txt"
        $hwStopFile = Join-Path $teleDir "hw_$stamp.stop"
        $hwSummary  = Join-Path $teleDir "hw_$stamp.summary.json"

        if (-not (Get-Process HWiNFO64 -ErrorAction SilentlyContinue)) {
            $hwExe = "C:\Program Files\HWiNFO64\HWiNFO64.EXE"
            if (Test-Path $hwExe) { Start-Process -FilePath $hwExe | Out-Null }
            else { Write-Host "HWiNFO64 not found - telemetry skipped." }
        }
        $py = "C:\Users\ME\AppData\Local\Programs\Python\Python311\python.exe"
        if (-not (Test-Path $py)) { $py = "py" }
        $collect = Join-Path $PSScriptRoot "hwinfo-bench-collect.py"
        if (Test-Path $collect) {
            $hwProc = Start-Process -FilePath $py -WindowStyle Hidden -PassThru -ArgumentList @(
                $collect, "--out", $hwCsv, "--summary", $hwSummary,
                "--interval", $HwinfoInterval, "--duration", [string]$TeleDuration,
                "--wait", "60", "--tag-file", $hwTagFile, "--stop-file", $hwStopFile)
            Write-Host "HWiNFO:    $hwCsv"
        }
    } catch { Write-Host "HWiNFO telemetry disabled: $_" }
}
function Set-Phase { param([string]$Name) if ($hwTagFile) { Set-Content -LiteralPath $hwTagFile -Value $Name -Encoding ascii } }

# --- Optional mixed workload: concurrent iGPU work via the npu-hybrid-lab
# sidecar (embeddings + rerank), so each run exercises dGPU AND iGPU.
$sidecarUrl = "http://127.0.0.1:8090"
$sidecarUp = $false
if ($SidecarRounds -gt 0) {
    try {
        $h = Invoke-RestMethod "$sidecarUrl/health" -TimeoutSec 5
        $sidecarUp = $true
        Write-Host "Sidecar:  up (v$($h.version)) - $SidecarRounds round(s) of embeddings+rerank per run"
    } catch { Write-Host "Sidecar:  NOT reachable - runs proceed LLM-only" }
}
function Start-SidecarLoad {
    param([string]$Url, [int]$Rounds, [string]$OutFile, [int]$SpanSec = 0)
    Start-Job -ArgumentList $Url, $Rounds, $OutFile, $SpanSec -ScriptBlock {
        param($Url, $Rounds, $OutFile, $SpanSec)
        # spread the rounds over SpanSec seconds so the iGPU work overlaps the run
        $gap = if ($SpanSec -gt 0 -and $Rounds -gt 1) { $SpanSec / ($Rounds - 1) } else { 0 }
        $texts = @(
            'The scheduler picks the highest priority ready task.',
            'Retries use exponential backoff with jitter.',
            'Dead letters park tasks that exhausted their attempts.',
            'Workers drain the queue gracefully on shutdown.',
            'Type hints and docstrings cover every public function.'
        )
        $docs = @(
            'A task queue schedules work by priority.',
            'Failed tasks retry with exponential backoff.',
            'Dead letter handling parks exhausted tasks.',
            'Graceful shutdown drains running workers.'
        )
        $ok = 0; $err = 0; $t0 = Get-Date
        for ($i = 0; $i -lt $Rounds; $i++) {
            try {
                $b = @{ input = $texts } | ConvertTo-Json -Compress
                $null = Invoke-RestMethod -Method Post -Uri "$Url/v1/embeddings" `
                    -ContentType 'application/json' -Body $b -TimeoutSec 60
                $ok++
            } catch { $err++ }
            try {
                $b = @{ query = 'how does the queue schedule work?'; documents = $docs } | ConvertTo-Json -Compress
                $null = Invoke-RestMethod -Method Post -Uri "$Url/v1/rerank" `
                    -ContentType 'application/json' -Body $b -TimeoutSec 60
                $ok++
            } catch { $err++ }
            # write after every round so a stopped job still leaves partial counts
            [pscustomobject]@{ ok = $ok; err = $err;
                seconds = [math]::Round(((Get-Date) - $t0).TotalSeconds, 1) } |
                ConvertTo-Json -Compress | Set-Content -LiteralPath $OutFile
            if ($gap -gt 0 -and $i -lt ($Rounds - 1)) { Start-Sleep -Seconds $gap }
        }
    }
}

# Warm-up run (excluded from results) so first-touch caches don't skew run 1
Set-Phase "warmup"
Write-Host "Warming up..."
$null = Invoke-BenchRun -Prompt 'Say OK.' -MaxTok 8

$results = for ($i = 1; $i -le $Runs; $i++) {
    Set-Phase "run-$i"
    Write-Host "Run $i / $Runs ..."
    $scJob = $scOut = $null
    if ($SidecarRounds -gt 0 -and $sidecarUp) {
        $scOut = Join-Path $env:TEMP "sidecar-load-$i.json"
        if (Test-Path $scOut) { Remove-Item $scOut -Force }
        $scJob = Start-SidecarLoad -Url $sidecarUrl -Rounds $SidecarRounds -OutFile $scOut -SpanSec $SidecarSpanSec
    }
    $r = Invoke-BenchRun -Prompt $prompt -MaxTok $MaxTokens
    if ($scJob) {
        $null = Wait-Job $scJob -Timeout 240
        Stop-Job $scJob -ErrorAction SilentlyContinue
        Receive-Job $scJob -ErrorAction SilentlyContinue | Out-Null
        Remove-Job $scJob -Force
        if (Test-Path $scOut) {
            $sc = Get-Content $scOut -Raw | ConvertFrom-Json
            Write-Host ("Sidecar:  {0} ok / {1} failed calls in {2} s" -f $sc.ok, $sc.err, $sc.seconds)
        } else { Write-Host "Sidecar:  no result (job produced nothing)" }
    }
    $r
}

$results | Format-Table -AutoSize
$m = $results | Measure-Object TokPerSec -Average -Minimum -Maximum
$avg = [math]::Round($m.Average, 1)
$spread = ""
if ($m.Count -gt 1) {
    $var = ($results | ForEach-Object { ([double]$_.TokPerSec - $m.Average) * ([double]$_.TokPerSec - $m.Average) } | Measure-Object -Sum).Sum / ($m.Count - 1)
    $sd = [math]::Round([math]::Sqrt($var), 1)
    $spread = "   (min $($m.Minimum) / max $($m.Maximum), sd $sd, n=$($m.Count))"
}
Write-Host "Average decode speed: $avg tok/s$spread"
Write-Host "Note: with n=1-2 runs, single-digit-% differences are within noise; use -Runs 5+ and compare min/max overlap."

# Engine-reported timings (prefill + decode), measured inside the engine.
# WARM: reuses the streaming runs' prompt, so the prefix cache serves most of it.
if (-not $SkipTimings) {
    Set-Phase "warm-timings"
    Write-Host "`nEngine-reported timings (WARM - prompt already cached):"
    Invoke-TimingsRun -Prompt $prompt -MaxTok $MaxTokens | Format-List

    # COLD: same prompt with a unique nonce prepended so the prefix cache can't hit.
    # This is the true cold-prefill rate; CacheHitTokens should be ~0.
    Set-Phase "cold-timings"
    Write-Host "Engine-reported timings (COLD - nonce defeats prompt cache):"
    Invoke-TimingsRun -Prompt $prompt -MaxTok $MaxTokens -Cold | Format-List
}

# Show the engine's own per-request lines from this benchmark window
if (Test-Path $serverLog) {
    $fs = [System.IO.File]::Open($serverLog, 'Open', 'Read', 'ReadWrite')
    try {
        [void]$fs.Seek($logStart, 'Begin')
        $reader = New-Object System.IO.StreamReader($fs)
        $new = $reader.ReadToEnd()
        $lines = $new -split "`n" | Where-Object { $_ -match 'reading the prompt|done:' } | Select-Object -Last 12
        if ($lines) { Write-Host "`nEngine log for this benchmark:`n"; $lines | ForEach-Object { Write-Host "  $_" } }
    } finally { $fs.Close() }
}

# --- Stop HWiNFO collection, report summary ----------------------------------
if ($hwProc) {
    try {
        if ($hwStopFile) { Set-Content -LiteralPath $hwStopFile -Value "stop" -Encoding ascii }
        if (-not $hwProc.WaitForExit(90000)) { $hwProc.Kill() }
        if (Test-Path $hwSummary) {
            $s = Get-Content $hwSummary -Raw | ConvertFrom-Json
            if ($s.ok) {
                Write-Host "`nHWiNFO telemetry: $($s.rows) samples over $($s.duration_s) s -> $hwCsv"
                Write-Host "  Derived:"
                $s.derived.PSObject.Properties | ForEach-Object {
                    Write-Host ("    {0,-30} {1}" -f $_.Name, $_.Value)
                }
                if ($s.by_tag) {
                    Write-Host "  Per phase (means):"
                    foreach ($p in $s.by_tag.PSObject.Properties) {
                        $bits = $p.Value.mean.PSObject.Properties |
                            ForEach-Object { "{0}={1}" -f $_.Name, $_.Value }
                        Write-Host ("    {0,-14} n={1,-5} {2}" -f $p.Name, $p.Value.samples, ($bits -join ", "))
                    }
                }
            } else {
                Write-Host "`nHWiNFO telemetry degraded: $($s.reason)"
            }
        } else {
            Write-Host "`nHWiNFO: no summary produced (HWiNFO may need its Sensors window open)"
        }
    } catch { Write-Host "HWiNFO summary failed: $_" }
}
