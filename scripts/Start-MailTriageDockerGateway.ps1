<#
.SYNOPSIS
    Starts the Dockerized mail triage gateway runtime.

.DESCRIPTION
    Synchronizes runtime files and starts the mail triage container through
    docker compose.

.EXAMPLE
    .\mail-triage-docker\scripts\Start-MailTriageDockerGateway.ps1 -Verbose
#>

[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'Low')]
param(
    [Parameter(Mandatory = $false)]
    [switch]$SkipSync,

    [Parameter(Mandatory = $false)]
    [switch]$NoBuild,

    [Parameter(Mandatory = $false)]
    [ValidateSet('Configured', 'Codex', 'Local')]
    [string]$ModelMode = '',

    [Parameter(Mandatory = $false)]
    [string]$LocalModelBaseUrl = '',

    [Parameter(Mandatory = $false)]
    [string]$LocalModelId = '',

    [Parameter(Mandatory = $false)]
    [string]$LocalModelApiKey = '',

    [Parameter(Mandatory = $false)]
    [string]$CodexModel = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$moduleRoot = Split-Path -Parent $PSScriptRoot
$repoRoot = $moduleRoot
while ($repoRoot -and -not (Test-Path -LiteralPath (Join-Path $repoRoot '.github\scripts\Common-Functions.ps1'))) {
    $parent = Split-Path -Parent $repoRoot
    if ($parent -eq $repoRoot) {
        break
    }
    $repoRoot = $parent
}

. (Join-Path $repoRoot '.github\scripts\Common-Functions.ps1')

try {
    $syncScriptPath = Join-Path $PSScriptRoot 'Sync-MailTriageDockerConfig.ps1'
    $composePath = Join-Path $moduleRoot 'docker-compose.yml'
    $composeEnvPath = Join-Path $moduleRoot '.env'

    if (-not (Test-Path -LiteralPath $composeEnvPath)) {
        throw "Docker env file was not found at '$composeEnvPath'. Copy .env.example to .env first."
    }

    if (-not $SkipSync) {
        $syncArgs = @{}
        if (-not [string]::IsNullOrWhiteSpace($ModelMode)) {
            $syncArgs['ModelMode'] = $ModelMode
        }
        if (-not [string]::IsNullOrWhiteSpace($LocalModelBaseUrl)) {
            $syncArgs['LocalModelBaseUrl'] = $LocalModelBaseUrl
        }
        if (-not [string]::IsNullOrWhiteSpace($LocalModelId)) {
            $syncArgs['LocalModelId'] = $LocalModelId
        }
        if (-not [string]::IsNullOrWhiteSpace($LocalModelApiKey)) {
            $syncArgs['LocalModelApiKey'] = $LocalModelApiKey
        }
        if (-not [string]::IsNullOrWhiteSpace($CodexModel)) {
            $syncArgs['CodexModel'] = $CodexModel
        }
        if ($VerbosePreference -ne 'SilentlyContinue') {
            $syncArgs['Verbose'] = $true
        }

        & $syncScriptPath @syncArgs
    }

    $arguments = @('compose', '--env-file', $composeEnvPath, '-f', $composePath, 'up', '-d')
    if (-not $NoBuild) {
        $arguments += '--build'
    }

    if ($PSCmdlet.ShouldProcess($composePath, 'Start mail triage Docker gateway container')) {
        & docker @arguments
        if ($LASTEXITCODE -ne 0) {
            throw "docker compose up failed with exit code $LASTEXITCODE"
        }

        Write-AuditLog -Action 'MailTriage:DockerGatewayStart' -Result 'Success' -Details @{
            ComposePath = $composePath
            ComposeEnvPath = $composeEnvPath
            NoBuild = $NoBuild.IsPresent
            SkipSync = $SkipSync.IsPresent
            ModelMode = if ([string]::IsNullOrWhiteSpace($ModelMode)) { 'FromEnv' } else { $ModelMode }
        }
    }
} catch {
    Write-AuditLog -Action 'MailTriage:DockerGatewayStart' -Result 'Failed' -Details @{
        Error = $_.Exception.Message
    }
    throw
}
