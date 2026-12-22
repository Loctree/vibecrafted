<#
.SYNOPSIS
    Authenticode-sign a staging directory of Windows release payloads with a
    hardware-backed code-signing certificate (Certum smartcard), fail-closed.

.DESCRIPTION
    Host-side half of the operator signing path documented in
    docs/release/WINDOWS_CERTUM_SIGNING.md. Usually driven by
    scripts/windows_signing.py (--mode local or --mode ssh); it can also be run
    directly on the signing host.

    Discovery is non-recursive: every top-level *.exe and *.msi in -StagingDir.
    Signing order is deterministic and nested-first:
      1. inner  - *.exe that is NOT an installer (no sibling *.msi with the same stem)
      2. msi    - *.msi installer packages
      3. outer  - installer *.exe (a sibling *.msi with the same stem exists,
                  e.g. the WiX Burn bundle Vibecrafted_<v>-windows-x64.exe)
    Within one class, files sort by ordinal name.

    Every artifact is signed with SHA-256 + RFC 3161 SHA-256 timestamp and then
    verified with `signtool verify /pa /tw /v` immediately. Any failure aborts the
    whole run before checksums are rewritten. Sibling <artifact>.sha256 files
    (`<hex>  <name>`) and SHA256SUMS.windows are written only after every
    artifact passed verification, followed by the host receipt JSON.

    Exit codes: 0 ok, 2 invalid input / missing tool, 3 sign failure,
    4 verify failure, 5 smartcard PIN / non-interactive session failure.

    This file is intentionally pure ASCII and Windows PowerShell 5.1 compatible.

.PARAMETER StagingDir
    Directory with the unsigned *.exe / *.msi payloads (signed in place).

.PARAMETER Thumbprint
    SHA-1 thumbprint (40 hex) of the code-signing certificate. Default:
    $env:VC_WIN_CERT_THUMBPRINT. There is no built-in default.

.PARAMETER TimestampUrl
    RFC 3161 timestamp server. Default: $env:VC_WIN_TIMESTAMP_URL, then
    http://time.certum.pl.

.PARAMETER SignToolPath
    Explicit signtool.exe. Default: $env:VC_WIN_SIGNTOOL_PATH, then the newest
    Windows Kits 10 x64 signtool.exe.

.PARAMETER ReceiptPath
    Host receipt JSON. Default: <StagingDir>\windows-signing-host-receipt.json.

.PARAMETER PlanOnly
    Validate inputs, print the ordered plan as JSON, sign nothing.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$StagingDir,
    [string]$Thumbprint = $env:VC_WIN_CERT_THUMBPRINT,
    [string]$TimestampUrl = $env:VC_WIN_TIMESTAMP_URL,
    [string]$SignToolPath = $env:VC_WIN_SIGNTOOL_PATH,
    [string]$ReceiptPath = "",
    [switch]$PlanOnly
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Stop"

$HostReceiptSchema = "io.vetcoders.vibecrafted.windows-signing-host-receipt.v1"
$DefaultTimestampUrl = "http://time.certum.pl"
$ExitInput = 2
$ExitSign = 3
$ExitVerify = 4
$ExitSmartcard = 5

# SCARD_W_CANCELLED_BY_USER, NTE_... "cancelled by user" and friends.
$SmartcardMarkers = @(
    "0x8010006E",
    "SCARD_W_CANCELLED_BY_USER",
    "0x80092006",
    "0x8010001F",
    "0x80100069",
    "0x8010000C",
    "The operation was canceled by the user",
    "cancelled by the user",
    "No certificates were found that met all the given criteria",
    "smart card"
)

function Fail([int]$Code, [string]$Message) {
    [Console]::Error.WriteLine("sign-windows-release: $Message")
    exit $Code
}

function Get-Sha256Hex([string]$Path) {
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $bytes = $sha.ComputeHash($stream)
        } finally {
            $sha.Dispose()
        }
    } finally {
        $stream.Dispose()
    }
    return ([BitConverter]::ToString($bytes) -replace "-", "").ToLowerInvariant()
}

function Write-AsciiFile([string]$Path, [string]$Content) {
    $encoding = New-Object System.Text.ASCIIEncoding
    [System.IO.File]::WriteAllText($Path, $Content, $encoding)
}

function Resolve-SignTool([string]$Explicit) {
    if (-not [string]::IsNullOrWhiteSpace($Explicit)) {
        if (-not (Test-Path -LiteralPath $Explicit -PathType Leaf)) {
            Fail $ExitInput "signtool.exe not found at VC_WIN_SIGNTOOL_PATH/-SignToolPath: $Explicit"
        }
        return (Resolve-Path -LiteralPath $Explicit).Path
    }
    $kitsRoot = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin"
    $candidates = @()
    if (Test-Path -LiteralPath $kitsRoot -PathType Container) {
        foreach ($dir in (Get-ChildItem -LiteralPath $kitsRoot -Directory)) {
            $parsed = $null
            if (-not [version]::TryParse($dir.Name, [ref]$parsed)) { continue }
            $tool = Join-Path $dir.FullName "x64\signtool.exe"
            if (Test-Path -LiteralPath $tool -PathType Leaf) {
                $candidates += New-Object PSObject -Property @{ Version = $parsed; Path = $tool }
            }
        }
    }
    if ($candidates.Count -eq 0) {
        Fail $ExitInput ("signtool.exe not found under '$kitsRoot\<version>\x64'. Install the " +
            "Windows 10/11 SDK signing tools or set VC_WIN_SIGNTOOL_PATH.")
    }
    $newest = $candidates | Sort-Object -Property Version -Descending | Select-Object -First 1
    return $newest.Path
}

function Get-ArtifactPlan([string]$Directory) {
    $files = @(Get-ChildItem -LiteralPath $Directory -File |
        Where-Object { $_.Extension -ieq ".exe" -or $_.Extension -ieq ".msi" })
    $msiStems = @{}
    foreach ($file in $files) {
        if ($file.Extension -ieq ".msi") { $msiStems[$file.BaseName.ToLowerInvariant()] = $true }
    }
    $byRole = @{ inner = @(); msi = @(); outer = @() }
    $paths = @{}
    foreach ($file in $files) {
        if ($file.Extension -ieq ".msi") {
            $role = "msi"
        } elseif ($msiStems.ContainsKey($file.BaseName.ToLowerInvariant())) {
            $role = "outer"
        } else {
            $role = "inner"
        }
        $byRole[$role] += $file.Name
        $paths[$file.Name] = $file.FullName
    }
    $plan = @()
    foreach ($role in @("inner", "msi", "outer")) {
        # Ordinal sort inside each class so the order is host-locale independent
        # and identical to scripts/windows_signing.py.
        [string[]]$names = $byRole[$role]
        [Array]::Sort($names, [System.StringComparer]::Ordinal)
        foreach ($name in $names) {
            $plan += New-Object PSObject -Property @{ Name = $name; Path = $paths[$name]; Role = $role }
        }
    }
    return , $plan
}

function Invoke-SignTool([string]$Tool, [string[]]$Arguments) {
    # System.Diagnostics.Process instead of `& tool 2>&1`: under
    # ErrorActionPreference=Stop, Windows PowerShell 5.1 turns native stderr into
    # a terminating error and would hide the smartcard diagnostics below.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Tool
    $quoted = @()
    foreach ($arg in $Arguments) {
        if ($arg -match '[\s"]') { $quoted += '"' + ($arg -replace '"', '\"') + '"' } else { $quoted += $arg }
    }
    $psi.Arguments = ($quoted -join " ")
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    $process = [System.Diagnostics.Process]::Start($psi)
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $stdout = $process.StandardOutput.ReadToEnd()
    $process.WaitForExit()
    $stderr = $stderrTask.Result
    return New-Object PSObject -Property @{
        ExitCode = $process.ExitCode; Output = ($stdout + "`n" + $stderr)
    }
}

function Test-SmartcardFailure([string]$Output) {
    foreach ($marker in $SmartcardMarkers) {
        if ($Output.IndexOf($marker, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) { return $true }
    }
    return $false
}

function Fail-Smartcard([string]$Name, [string]$Output) {
    [Console]::Error.WriteLine($Output)
    Fail $ExitSmartcard (
        "smartcard signing failed for $Name (PIN prompt cancelled or no interactive session). " +
        "The Certum card's private key needs a PIN entered in an interactive desktop session: " +
        "a non-interactive SSH session cannot show the proCertum CardManager PIN dialog. " +
        "Fix: (1) run this script from an interactive console on the signing host with the card " +
        "inserted and proCertum CardManager running (Smart Card service SCardSvr started), or " +
        "(2) unlock the card in proCertum CardManager in the logged-in desktop session and keep " +
        "that session active before driving the run over SSH, or (3) use a PKCS#11 signing path " +
        "that accepts the PIN non-interactively. Nothing was skipped: the run aborted and no " +
        "checksums were rewritten. If signtool reports that no certificate met the criteria, the " +
        "card is not inserted/readable or VC_WIN_CERT_THUMBPRINT does not match its certificate.")
}

# --- input validation -------------------------------------------------------

if (-not (Test-Path -LiteralPath $StagingDir -PathType Container)) {
    Fail $ExitInput "staging directory does not exist: $StagingDir"
}
$StagingDir = (Resolve-Path -LiteralPath $StagingDir).Path

if ([string]::IsNullOrWhiteSpace($Thumbprint)) {
    Fail $ExitInput "no certificate thumbprint: pass -Thumbprint or set VC_WIN_CERT_THUMBPRINT"
}
$Thumbprint = ($Thumbprint -replace "\s", "").ToUpperInvariant()
if ($Thumbprint -notmatch "^[0-9A-F]{40}$") {
    Fail $ExitInput "certificate thumbprint must be exactly 40 hex characters (SHA-1)"
}
if ([string]::IsNullOrWhiteSpace($TimestampUrl)) { $TimestampUrl = $DefaultTimestampUrl }
if ($TimestampUrl -notmatch "^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$") {
    Fail $ExitInput "timestamp URL must be a plain http:// or https:// RFC 3161 endpoint: $TimestampUrl"
}
if ([string]::IsNullOrWhiteSpace($ReceiptPath)) {
    $ReceiptPath = Join-Path $StagingDir "windows-signing-host-receipt.json"
}

$plan = Get-ArtifactPlan $StagingDir
if ($plan.Count -eq 0) {
    Fail $ExitInput "no *.exe or *.msi payloads in $StagingDir"
}

if ($PlanOnly) {
    $rows = @()
    $index = 0
    foreach ($item in $plan) {
        $index += 1
        $rows += [ordered]@{ order = $index; name = $item.Name; role = $item.Role }
    }
    $planDoc = [ordered]@{
        schema = "io.vetcoders.vibecrafted.windows-signing-plan.v1"
        thumbprint = $Thumbprint
        timestamp_url = $TimestampUrl
        artifacts = $rows
    }
    Write-Output ($planDoc | ConvertTo-Json -Depth 5)
    exit 0
}

# Mixed or pre-signed input is refused: a release directory is signed exactly once.
foreach ($item in $plan) {
    $existing = Get-AuthenticodeSignature -LiteralPath $item.Path
    if ($existing.Status -ne "NotSigned") {
        Fail $ExitInput ("refusing mixed signed/unsigned input: $($item.Name) already carries an " +
            "Authenticode signature (status $($existing.Status)). Start from the unsigned CI drafts.")
    }
}

$signTool = Resolve-SignTool $SignToolPath
Write-Host "signtool: $signTool"
Write-Host "thumbprint: $Thumbprint"
Write-Host "timestamp: $TimestampUrl"

# --- sign + verify, strictly in order ----------------------------------------

$records = @()
$index = 0
foreach ($item in $plan) {
    $index += 1
    $before = Get-Sha256Hex $item.Path
    Write-Host "[$index/$($plan.Count)] sign ($($item.Role)) $($item.Name)"
    $sign = Invoke-SignTool $signTool @(
        "sign", "/sha1", $Thumbprint, "/fd", "sha256",
        "/tr", $TimestampUrl, "/td", "sha256", "/v", $item.Path
    )
    Write-Host $sign.Output
    if ($sign.ExitCode -ne 0) {
        if (Test-SmartcardFailure $sign.Output) { Fail-Smartcard $item.Name $sign.Output }
        Fail $ExitSign "signtool sign failed for $($item.Name) (exit $($sign.ExitCode))"
    }
    $verify = Invoke-SignTool $signTool @("verify", "/pa", "/tw", "/v", $item.Path)
    Write-Host $verify.Output
    if ($verify.ExitCode -ne 0) {
        Fail $ExitVerify "signtool verify /pa failed for $($item.Name) (exit $($verify.ExitCode))"
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $item.Path
    if ($signature.Status -ne "Valid" -or
        $signature.SignatureType -ne "Authenticode" -or
        -not $signature.SignerCertificate -or
        $signature.SignerCertificate.Thumbprint -ne $Thumbprint -or
        -not $signature.SignerCertificate.Subject -or
        -not $signature.TimeStamperCertificate -or
        -not $signature.TimeStamperCertificate.Subject) {
        Fail $ExitVerify "$($item.Name) lacks a valid timestamped Authenticode signature from the requested certificate"
    }
    $after = Get-Sha256Hex $item.Path
    if ($after -eq $before) {
        Fail $ExitVerify "$($item.Name) bytes did not change after signing"
    }
    $records += [ordered]@{
        order = $index
        name = $item.Name
        role = $item.Role
        sha256_before = $before
        sha256_after = $after
        size_after = (Get-Item -LiteralPath $item.Path).Length
        verified = $true
        authenticode = [ordered]@{
            status = [string]$signature.Status
            subject = $signature.SignerCertificate.Subject
            thumbprint = $signature.SignerCertificate.Thumbprint
            timestamp = [ordered]@{
                protocol = "RFC3161"
                authority = $signature.TimeStamperCertificate.Subject
            }
        }
    }
}

# --- checksums only after every artifact verified ----------------------------

$afterByName = @{}
foreach ($record in $records) { $afterByName[$record.name] = $record.sha256_after }
[string[]]$sumNames = @($afterByName.Keys)
[Array]::Sort($sumNames, [System.StringComparer]::Ordinal)
$sumsLines = @()
foreach ($name in $sumNames) {
    $line = "$($afterByName[$name])  $name"
    Write-AsciiFile (Join-Path $StagingDir "$name.sha256") ($line + "`n")
    $sumsLines += $line
}
Write-AsciiFile (Join-Path $StagingDir "SHA256SUMS.windows") (($sumsLines -join "`n") + "`n")

$receipt = [ordered]@{
    schema = $HostReceiptSchema
    thumbprint = $Thumbprint
    timestamp_url = $TimestampUrl
    digest = "sha256"
    timestamp_digest = "sha256"
    signtool = [System.IO.Path]::GetFileName($signTool)
    checksums_file = "SHA256SUMS.windows"
    verified = $true
    artifacts = $records
}
[System.IO.File]::WriteAllText($ReceiptPath, (($receipt | ConvertTo-Json -Depth 6) + "`n"))
Write-Host "signed and verified $($records.Count) artifact(s); receipt: $ReceiptPath"
exit 0
