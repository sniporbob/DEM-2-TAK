#Requires -Version 5.1
<#
.SYNOPSIS
Downloads USGS TIFF URLs from a text file, one URL per line.
.DESCRIPTION
Works with Windows PowerShell 5.1 and PowerShell 7. No extra tools/modules.
Downloads sequentially, streams to disk, retries failures, and skips existing
nonempty TIFFs with a recognizable TIFF/BigTIFF header. Existing files are
assumed complete; they are not compared against the remote object.

Files download as <filename>.part and receive their final name only after
the response length (when supplied) and TIFF header have been checked.
An interrupted file starts over on the next attempt/run; partial downloads
are NOT resumed. Successfully completed files are retained and skipped.

Failed URLs are saved immediately to a timestamped failed-downloads TXT in
the destination. It can be used as the input list for another run.
Exit code: 0 = everything downloaded/skipped; 1 = one or more failures.
.EXAMPLE
.\Download_USGS_TIFFs.ps1 -UrlList "C:\TAK\urls.txt" -DestinationFolder "D:\USGS\DEM"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$UrlList,

    [Parameter(Mandatory = $true, Position = 1)]
    [string]$DestinationFolder,

    [ValidateRange(0, 20)]
    [int]$MaxRetries = 4,

    [ValidateRange(0, 300)]
    [int]$RetryDelaySeconds = 5,

    # Time allowed for headers, or for an individual read to make progress.
    # This is NOT a limit on the total download duration.
    [ValidateRange(1, 3600)]
    [int]$TimeoutSeconds = 120
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Test-TiffHeader {
    param([string]$Path)
    $reader = $null
    try {
        $reader = [System.IO.File]::OpenRead($Path)
        if ($reader.Length -lt 8) { return $false }
        $header = New-Object byte[] 4
        if ($reader.Read($header, 0, 4) -ne 4) { return $false }
        # Standard TIFF (42) and BigTIFF (43), either byte order.
        return (($header[0] -eq 73 -and $header[1] -eq 73 -and
                 ($header[2] -eq 42 -or $header[2] -eq 43) -and $header[3] -eq 0) -or
                ($header[0] -eq 77 -and $header[1] -eq 77 -and $header[2] -eq 0 -and
                 ($header[3] -eq 42 -or $header[3] -eq 43)))
    }
    finally {
        if ($null -ne $reader) { $reader.Dispose() }
    }
}

function Save-TiffDownload {
    param($Client, [uri]$DownloadUri, [string]$PartPath, [string]$DisplayName)
    $response = $null
    $sourceStream = $null
    $fileStream = $null
    try {
        # ResponseHeadersRead avoids buffering a potentially huge TIFF in RAM.
        $response = $Client.GetAsync($DownloadUri,
            [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
        [void]$response.EnsureSuccessStatusCode()
        if ([int]$response.StatusCode -ne 200) {
            throw "Expected HTTP 200; received $([int]$response.StatusCode)."
        }
        $expectedLength = $response.Content.Headers.ContentLength
        $sourceStream = $response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
        $fileStream = [System.IO.File]::Open($PartPath, [System.IO.FileMode]::Create,
            [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
        $buffer = New-Object byte[] 1048576
        [long]$received = 0
        $clock = [System.Diagnostics.Stopwatch]::StartNew()
        [long]$nextUpdate = 0
        while ($true) {
            $readTask = $sourceStream.ReadAsync($buffer, 0, $buffer.Length)
            if (-not $readTask.Wait($TimeoutSeconds * 1000)) {
                throw "No download data received for $TimeoutSeconds seconds."
            }
            $count = $readTask.GetAwaiter().GetResult()
            if ($count -eq 0) { break }
            $fileStream.Write($buffer, 0, $count)
            $received += $count
            if ($clock.ElapsedMilliseconds -ge $nextUpdate) {
                $status = '{0:N1} MiB downloaded' -f ($received / 1MB)
                $percent = -1
                if ($null -ne $expectedLength -and $expectedLength -gt 0) {
                    $status = '{0:N1} / {1:N1} MiB' -f ($received / 1MB), ($expectedLength / 1MB)
                    $percent = [int][Math]::Min(100, 100.0 * $received / $expectedLength)
                }
                Write-Progress -Id 2 -ParentId 1 -Activity $DisplayName -Status $status -PercentComplete $percent
                $nextUpdate = $clock.ElapsedMilliseconds + 500
            }
        }
        if ($null -ne $expectedLength -and $received -ne $expectedLength) {
            throw "Incomplete response: received $received bytes; expected $expectedLength."
        }
    }
    finally {
        if ($null -ne $fileStream) { $fileStream.Dispose() }
        if ($null -ne $sourceStream) { $sourceStream.Dispose() }
        if ($null -ne $response) { $response.Dispose() }
        Write-Progress -Id 2 -Activity $DisplayName -Completed
    }
    if (-not (Test-TiffHeader -Path $PartPath)) {
        throw 'Downloaded response does not have a TIFF/BigTIFF header.'
    }
}

# Validate the whole list before creating/downloading files.
$listItem = Get-Item -LiteralPath $UrlList
if ($listItem.PSIsContainer) { throw 'UrlList must be a text file, not a folder.' }
$entries = New-Object 'System.Collections.Generic.List[object]'
$names = [System.Collections.Generic.Dictionary[string,string]]::new([System.StringComparer]::OrdinalIgnoreCase)
$lineNumber = 0
foreach ($line in [System.IO.File]::ReadAllLines($listItem.FullName)) {
    $lineNumber++
    $urlText = $line.Trim()
    if ($urlText.Length -eq 0 -or $urlText.StartsWith('#')) { continue }
    $downloadUri = $null
    if (-not [uri]::TryCreate($urlText, [System.UriKind]::Absolute, [ref]$downloadUri) -or
        $downloadUri.Scheme -notin @('http', 'https')) {
        throw "Invalid HTTP/HTTPS URL on line ${lineNumber}: $urlText"
    }
    $name = [uri]::UnescapeDataString(($downloadUri.AbsolutePath -split '/')[-1])
    if ([string]::IsNullOrWhiteSpace($name) -or $name -match '[<>:"/\\|?*\x00-\x1F]' -or
        $name -match '[. ]$' -or $name -match '^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])([.]|$)' -or
        $name -notmatch '\.tiff?$') {
        throw "Line $lineNumber has no usable Windows TIFF filename: $urlText"
    }
    if ($names.ContainsKey($name)) {
        if ($names[$name] -cne $downloadUri.AbsoluteUri) {
            throw "Different URLs use the same output filename '$name'. Split or rename those downloads."
        }
        continue # Repeated URL: download just once.
    }
    $names.Add($name, $downloadUri.AbsoluteUri)
    $entries.Add([pscustomobject]@{ Uri = $downloadUri; Name = $name })
}
if ($entries.Count -eq 0) { throw 'The input file contains no download URLs.' }

$destinationPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DestinationFolder)
[void][System.IO.Directory]::CreateDirectory($destinationPath)
$failureList = Join-Path $destinationPath ('failed-downloads-{0}-{1}.txt' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff'), $PID)
Add-Type -AssemblyName System.Net.Http
$originalTls = [System.Net.ServicePointManager]::SecurityProtocol
[System.Net.ServicePointManager]::SecurityProtocol = $originalTls -bor [System.Net.SecurityProtocolType]::Tls12
$client = [System.Net.Http.HttpClient]::new()
$client.Timeout = [TimeSpan]::FromSeconds($TimeoutSeconds)
$client.DefaultRequestHeaders.UserAgent.ParseAdd('USGS-TIFF-Downloader/1.0')
$downloaded = 0
$skipped = 0
$failed = 0
$index = 0
Write-Host "Downloading $($entries.Count) unique TIFFs to $destinationPath"
try {
    foreach ($entry in $entries) {
        $index++
        $finalPath = Join-Path $destinationPath $entry.Name
        $partPath = $finalPath + '.part'
        Write-Progress -Id 1 -Activity 'USGS TIFF downloads' -Status "$index / $($entries.Count): $($entry.Name)" -PercentComplete ([int](100 * ($index - 1) / $entries.Count))
        if (Test-Path -LiteralPath $finalPath) {
            if (Test-TiffHeader -Path $finalPath) {
                Write-Host "[$index/$($entries.Count)] SKIP $($entry.Name)"
                $skipped++
                continue
            }
            # Preserve an existing damaged/empty file for the user to inspect.
            Write-Warning "Existing file is empty or has no TIFF header. Move/delete it, then retry: $finalPath"
            Add-Content -LiteralPath $failureList -Value $entry.Uri.AbsoluteUri -Encoding UTF8
            $failed++
            continue
        }
        $success = $false
        for ($attempt = 1; $attempt -le ($MaxRetries + 1); $attempt++) {
            try {
                Write-Host "[$index/$($entries.Count)] GET  $($entry.Name) (attempt $attempt/$($MaxRetries + 1))"
                Save-TiffDownload -Client $client -DownloadUri $entry.Uri -PartPath $partPath -DisplayName $entry.Name
                # No overwrite: another process's completed file is preserved.
                [System.IO.File]::Move($partPath, $finalPath)
                $downloaded++
                $success = $true
                break
            }
            catch {
                Write-Warning $_.Exception.Message
                if ($attempt -le $MaxRetries) {
                    $delay = [int][Math]::Min(30, $RetryDelaySeconds * [Math]::Pow(2, $attempt - 1))
                    Write-Host "Retrying in $delay seconds..."
                    Start-Sleep -Seconds $delay
                }
            }
        }
        if (-not $success) {
            Add-Content -LiteralPath $failureList -Value $entry.Uri.AbsoluteUri -Encoding UTF8
            $failed++
            Write-Warning "FAILED $($entry.Name); continuing with the next URL."
        }
    }
}
finally {
    $client.Dispose()
    [System.Net.ServicePointManager]::SecurityProtocol = $originalTls
    Write-Progress -Id 2 -Activity 'Current download' -Completed
    Write-Progress -Id 1 -Activity 'USGS TIFF downloads' -Completed
}
Write-Host "Finished: $downloaded downloaded, $skipped skipped, $failed failed."
if ($failed -gt 0) {
    Write-Host "Failed URL list: $failureList"
    exit 1
}
exit 0
