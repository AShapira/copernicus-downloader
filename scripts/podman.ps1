# SPDX-FileCopyrightText: 2026 Alex Shapira
# SPDX-License-Identifier: GPL-2.0-or-later

$ErrorActionPreference = "Stop"
$Command = if ($args.Count -ge 1) { [string]$args[0] } else { "help" }
$CommandArguments = @(
    if ($args.Count -ge 2) {
        $args[1..($args.Count - 1)]
    }
)
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$LocalImage = if ($env:COPERNICUS_IMAGE) { $env:COPERNICUS_IMAGE } else { "localhost/copernicus-downloader:dev" }
$TestImage = if ($env:COPERNICUS_TEST_IMAGE) { $env:COPERNICUS_TEST_IMAGE } else { "localhost/copernicus-downloader:test" }
$RegistryImage = if ($env:COPERNICUS_REGISTRY_IMAGE) { $env:COPERNICUS_REGISTRY_IMAGE } else { "ghcr.io/ashapira/copernicus-downloader" }
$UsernameSecret = "copernicus-downloader-cdse-username"
$PasswordSecret = "copernicus-downloader-cdse-password"
$ProductionStateDir = Join-Path $RepoDir ".podman"
$ProductionImageFile = Join-Path $ProductionStateDir "production-image"

function Show-Usage {
    @"
Usage: scripts/podman.ps1 COMMAND [ARGUMENTS]

Commands:
  build                         Build the local runtime image.
  setup-secrets [USER] [PASS]  Import/replace native Podman secrets. Defaults
                                to .secrets/cdse_username and cdse_password.
  verify                        Verify rootless runtime hardening and mounts.
  test                          Build the test target and run unit tests.
  run [APP_ARGS...]             Run the local image and force /downloads output.
  process [PROCESSOR_ARGS...]   Inspect/extract visible images with the local image.
  promote VERSION               Pull a vMAJOR.MINOR.PATCH tag and save its
                                immutable digest after validating OCI labels.
  run-production [APP_ARGS...] Run only the saved digest-qualified image.
  process-production [ARGS...] Process products with the saved production image.
  help                          Show this help.

Environment:
  COPERNICUS_DOWNLOADS_DIR      Host output directory (default: .\downloads).
  COPERNICUS_IMAGE              Local development image override.
  COPERNICUS_TEST_IMAGE         Local test image override.
  COPERNICUS_REGISTRY_IMAGE     Registry repository override.
"@
}

function Invoke-Podman {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    & podman @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Podman failed with exit code $LASTEXITCODE."
    }
}

function Assert-Podman {
    if (-not (Get-Command podman -ErrorAction SilentlyContinue)) {
        throw "Podman is not installed or not on PATH."
    }

    $VersionText = (& podman version --format "{{.Client.Version}}").Trim()
    if ($LASTEXITCODE -ne 0 -or $VersionText -notmatch "^(\d+)\.") {
        throw "Cannot determine the Podman client version."
    }
    if ([int]$Matches[1] -lt 5) {
        throw "Podman 5 or newer is required."
    }

    $Rootless = (& podman info --format "{{.Host.Security.Rootless}}").Trim()
    if ($LASTEXITCODE -ne 0 -or $Rootless -ne "true") {
        throw "This project supports rootless Podman only."
    }

    $Architecture = (& podman info --format "{{.Host.Arch}}").Trim()
    if ($LASTEXITCODE -ne 0 -or $Architecture -notin @("amd64", "x86_64")) {
        throw "The pinned QGIS image supports x86-64/amd64 only (detected: $Architecture)."
    }
}

function Get-DownloadsDirectory {
    $Directory = if ($env:COPERNICUS_DOWNLOADS_DIR) {
        $env:COPERNICUS_DOWNLOADS_DIR
    } else {
        Join-Path $RepoDir "downloads"
    }
    New-Item -ItemType Directory -Force -Path $Directory | Out-Null
    return (Resolve-Path $Directory).Path
}

function Test-PodmanSecret {
    param([Parameter(Mandatory = $true)][string]$Name)
    & podman secret inspect $Name *> $null
    return $LASTEXITCODE -eq 0
}

function Assert-Secrets {
    if (-not (Test-PodmanSecret $UsernameSecret)) {
        throw "Missing Podman secret $UsernameSecret; run setup-secrets first."
    }
    if (-not (Test-PodmanSecret $PasswordSecret)) {
        throw "Missing Podman secret $PasswordSecret; run setup-secrets first."
    }
}

function Get-BaseRuntimeOptions {
    $Downloads = Get-DownloadsDirectory
    return @(
        "run", "--rm",
        "--user", "10001:10001",
        "--userns", "keep-id:uid=10001,gid=10001",
        "--read-only",
        "--read-only-tmpfs=false",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--volume", "${Downloads}:/downloads"
    )
}

function Get-DownloaderRuntimeOptions {
    return (Get-BaseRuntimeOptions) + @(
        "--secret", "$UsernameSecret,target=cdse_username,type=mount,uid=10001,gid=10001,mode=0400",
        "--secret", "$PasswordSecret,target=cdse_password,type=mount,uid=10001,gid=10001,mode=0400",
        "--env", "CDSE_USERNAME_FILE=/run/secrets/cdse_username",
        "--env", "CDSE_PASSWORD_FILE=/run/secrets/cdse_password"
    )
}

function Build-Image {
    $Revision = (& git -C $RepoDir rev-parse HEAD 2>$null)
    if ($LASTEXITCODE -ne 0) { $Revision = "unknown" }
    $BuildDate = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
    $Version = if ($env:COPERNICUS_BUILD_VERSION) { $env:COPERNICUS_BUILD_VERSION } else { "dev" }
    Invoke-Podman @(
        "build", "--target", "runtime", "--tag", $LocalImage,
        "--build-arg", "BUILD_DATE=$BuildDate",
        "--build-arg", "VERSION=$Version",
        "--build-arg", "VCS_REF=$Revision",
        $RepoDir
    )
}

function Set-Secrets {
    if ($CommandArguments.Count -gt 2) {
        throw "setup-secrets accepts at most USER_FILE and PASSWORD_FILE."
    }
    $UsernameFile = if ($CommandArguments.Count -ge 1) {
        $CommandArguments[0]
    } else {
        Join-Path $RepoDir ".secrets\cdse_username"
    }
    $PasswordFile = if ($CommandArguments.Count -ge 2) {
        $CommandArguments[1]
    } else {
        Join-Path $RepoDir ".secrets\cdse_password"
    }

    foreach ($Path in @($UsernameFile, $PasswordFile)) {
        if (-not (Test-Path -PathType Leaf $Path)) { throw "Credential file not found: $Path" }
        if ((Get-Item $Path).Length -eq 0) { throw "Credential file is empty: $Path" }
    }

    Invoke-Podman @("secret", "create", "--replace", $UsernameSecret, $UsernameFile)
    Invoke-Podman @("secret", "create", "--replace", $PasswordSecret, $PasswordFile)
    Write-Host "Imported Podman secrets $UsernameSecret and $PasswordSecret."
}

function Test-Runtime {
    Assert-Secrets
    & podman image exists $LocalImage
    if ($LASTEXITCODE -ne 0) { throw "Local image not found; run build first." }
    $Options = Get-DownloaderRuntimeOptions
    $Check = @'
set -eu
test "$(id -u)" = 10001
test "$(id -g)" = 10001
test -r /run/secrets/cdse_username
test -r /run/secrets/cdse_password
test "$(stat -c %a /run/secrets/cdse_username)" = 400
test "$(stat -c %a /run/secrets/cdse_password)" = 400
test -w /downloads
test ! -w /app/copernicus_downloader.py
test ! -w /app/copernicus_visible_vrt.py
touch /downloads/.podman-write-test
rm /downloads/.podman-write-test
printf "Runtime verification passed: uid=10001 gid=10001, secrets=0400, downloads=writable, rootfs=read-only\n"
'@
    Invoke-Podman ($Options + @("--entrypoint", "/bin/sh", $LocalImage, "-eu", "-c", $Check))
}

function Invoke-Tests {
    $Revision = (& git -C $RepoDir rev-parse HEAD 2>$null)
    if ($LASTEXITCODE -ne 0) { $Revision = "unknown" }
    $BuildDate = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
    Invoke-Podman @(
        "build", "--target", "test", "--tag", $TestImage,
        "--build-arg", "BUILD_DATE=$BuildDate",
        "--build-arg", "VERSION=test",
        "--build-arg", "VCS_REF=$Revision",
        $RepoDir
    )
    Invoke-Podman @(
        "run", "--rm",
        "--user", "10001:10001",
        "--userns", "keep-id:uid=10001,gid=10001",
        "--read-only",
        "--read-only-tmpfs=false",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--entrypoint", "python",
        $TestImage,
        "-m", "unittest", "discover", "-s", "/app/tests", "-v"
    )
}

function Start-Image {
    param(
        [Parameter(Mandatory = $true)][string]$Image,
        [string[]]$ApplicationArguments
    )
    Assert-Secrets
    $Options = Get-DownloaderRuntimeOptions
    Invoke-Podman ($Options + @($Image) + $ApplicationArguments + @("--output-dir", "/downloads"))
}

function Start-Processor {
    param(
        [Parameter(Mandatory = $true)][string]$Image,
        [string[]]$ProcessorArguments
    )
    $Options = Get-BaseRuntimeOptions
    Invoke-Podman (
        $Options +
        @("--entrypoint", "python", $Image, "/app/copernicus_visible_vrt.py", "--input-dir", "/downloads") +
        $ProcessorArguments
    )
}

function Save-ProductionImage {
    if ($CommandArguments.Count -ne 1 -or $CommandArguments[0] -notmatch "^v\d+\.\d+\.\d+$") {
        throw "VERSION must match vMAJOR.MINOR.PATCH."
    }
    $Version = $CommandArguments[0]
    $TaggedReference = "${RegistryImage}:$Version"
    Invoke-Podman @("pull", $TaggedReference)

    $Inspection = (& podman image inspect $TaggedReference | ConvertFrom-Json)[0]
    if ($LASTEXITCODE -ne 0) { throw "Cannot inspect $TaggedReference." }
    $Digest = ""
    foreach ($Candidate in @($Inspection.RepoDigests)) {
        if ([string]$Candidate -notlike "$RegistryImage@sha256:*") { continue }
        & podman manifest inspect ([string]$Candidate) *> $null
        if ($LASTEXITCODE -eq 0) {
            $Digest = ([string]$Candidate).Split("@", 2)[1]
            break
        }
    }
    if (-not $Digest) {
        $Digest = [string]$Inspection.Digest
    }
    $License = [string]$Inspection.Config.Labels."org.opencontainers.image.licenses"
    $Source = [string]$Inspection.Config.Labels."org.opencontainers.image.source"
    $Revision = [string]$Inspection.Config.Labels."org.opencontainers.image.revision"

    if ($Digest -notmatch "^sha256:[0-9a-f]{64}$") { throw "Registry image has no valid sha256 digest." }
    if ($License -ne "GPL-2.0-or-later") { throw "Unexpected OCI license label: $License" }
    if ($Source -ne "https://github.com/AShapira/copernicus-downloader") { throw "Unexpected OCI source label: $Source" }
    if ($Revision -notmatch "^[0-9a-f]{40}$") { throw "OCI revision label is not a full Git commit." }

    $ImmutableReference = "${RegistryImage}@$Digest"
    New-Item -ItemType Directory -Force -Path $ProductionStateDir | Out-Null
    Set-Content -Path $ProductionImageFile -Value $ImmutableReference -Encoding ascii
    Write-Host "Promoted $Version"
    Write-Host "Digest: $Digest"
    Write-Host "Revision: $Revision"
}

function Start-Production {
    if (-not (Test-Path -PathType Leaf $ProductionImageFile)) {
        throw "No promoted image; run promote VERSION first."
    }
    $ImmutableReference = (Get-Content -Raw $ProductionImageFile).Trim()
    $ApprovedReferencePattern = "^$([regex]::Escape($RegistryImage))@sha256:[0-9a-f]{64}$"
    if ($ImmutableReference -notmatch $ApprovedReferencePattern) {
        throw "Saved production image is not an approved digest-qualified GHCR reference."
    }
    Start-Image -Image $ImmutableReference -ApplicationArguments $CommandArguments
}

function Start-ProductionProcessor {
    if (-not (Test-Path -PathType Leaf $ProductionImageFile)) {
        throw "No promoted image; run promote VERSION first."
    }
    $ImmutableReference = (Get-Content -Raw $ProductionImageFile).Trim()
    $ApprovedReferencePattern = "^$([regex]::Escape($RegistryImage))@sha256:[0-9a-f]{64}$"
    if ($ImmutableReference -notmatch $ApprovedReferencePattern) {
        throw "Saved production image is not an approved digest-qualified GHCR reference."
    }
    Start-Processor -Image $ImmutableReference -ProcessorArguments $CommandArguments
}

switch ($Command.ToLowerInvariant()) {
    { $_ -in @("help", "-h", "--help") } { Show-Usage }
    "build"          { Assert-Podman; Build-Image }
    "setup-secrets"  { Assert-Podman; Set-Secrets }
    "verify"         { Assert-Podman; Test-Runtime }
    "test"           { Assert-Podman; Invoke-Tests }
    "run"            { Assert-Podman; Start-Image -Image $LocalImage -ApplicationArguments $CommandArguments }
    "process"        { Assert-Podman; Start-Processor -Image $LocalImage -ProcessorArguments $CommandArguments }
    "promote"        { Assert-Podman; Save-ProductionImage }
    "run-production" { Assert-Podman; Start-Production }
    "process-production" { Assert-Podman; Start-ProductionProcessor }
    default          { Show-Usage; throw "Unknown command: $Command" }
}
