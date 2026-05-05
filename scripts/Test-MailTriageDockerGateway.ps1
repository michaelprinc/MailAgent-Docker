<#
.SYNOPSIS
    Verifies Dockerized mail triage gateway readiness.

.DESCRIPTION
    Validates that the mail triage container is running, that the runtime config
    was generated, and that the health and workflow endpoints respond.

.EXAMPLE
    .\mail-triage-docker\scripts\Test-MailTriageDockerGateway.ps1 -Verbose
#>

[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory = $false)]
    [int]$LogTail = 200,

    [Parameter(Mandatory = $false)]
    [switch]$SendDiscordTest,

    [Parameter(Mandatory = $false)]
    [switch]$TestLocalModel,

    [Parameter(Mandatory = $false)]
    [switch]$TestGmail,

    [Parameter(Mandatory = $false)]
    [switch]$TestEmailTriage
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

function Test-ObjectProperty {
    param(
        [Parameter(Mandatory = $true)]
        [object]$Object,

        [Parameter(Mandatory = $true)]
        [string]$Name
    )

    return ($null -ne $Object) -and ($Object.PSObject.Properties.Name -contains $Name)
}

function Get-MailTriageDockerDotEnv {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    $values = @{}
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if ([string]::IsNullOrWhiteSpace($trimmed) -or $trimmed.StartsWith('#')) {
            continue
        }

        $parts = $trimmed -split '=', 2
        if ($parts.Count -eq 2) {
            $values[$parts[0].Trim()] = $parts[1].Trim()
        }
    }

    return $values
}

try {
    Write-Verbose 'Kontroluji Mail Triage Docker runtime a zakladni endpointy.'

    $composePath = Join-Path $moduleRoot 'docker-compose.yml'
    $composeEnvPath = Join-Path $moduleRoot '.env'
    $runtimeConfigPath = Join-Path $moduleRoot 'runtime\bootstrap\agent-config.yaml'

    if (-not (Test-Path -LiteralPath $composeEnvPath)) {
        throw "Docker env file was not found at '$composeEnvPath'. Copy .env.example to .env first."
    }

    if (-not (Test-Path -LiteralPath $runtimeConfigPath)) {
        throw "Runtime config was not found at '$runtimeConfigPath'. Run Sync-MailTriageDockerConfig.ps1 first."
    }

    $dotEnv = Get-MailTriageDockerDotEnv -Path $composeEnvPath
    $port = if ($dotEnv.ContainsKey('MAIL_TRIAGE_PORT')) { [int]$dotEnv['MAIL_TRIAGE_PORT'] } else { 8742 }

    $baseArgs = @('compose', '--env-file', $composeEnvPath, '-f', $composePath)

    $runningServices = & docker @baseArgs 'ps' '--status' 'running' '--services'
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose ps failed with exit code $LASTEXITCODE"
    }

    if (-not ($runningServices -contains 'mail-triage-gateway')) {
        throw 'Mail triage gateway container is not running.'
    }

    & docker @baseArgs 'exec' '-T' 'mail-triage-gateway' 'python' '-c' 'import main, config' | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'Python module import check failed inside the container.'
    }

    $healthResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/healthz" -TimeoutSec 15 -UseBasicParsing
    if ($healthResponse.StatusCode -ne 200) {
        throw "Health endpoint returned status code $($healthResponse.StatusCode)."
    }

    $healthPayload = $healthResponse.Content | ConvertFrom-Json
    if ($healthPayload.status -ne 'ok') {
        throw 'Health endpoint did not return ok status.'
    }

    $workflowResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/workflow" -TimeoutSec 15 -UseBasicParsing
    if ($workflowResponse.StatusCode -ne 200) {
        throw "Workflow endpoint returned status code $($workflowResponse.StatusCode)."
    }

    $workflowText = [string]$workflowResponse.Content
    if (($workflowText -notmatch 'urgent') -or ($workflowText -notmatch 'semi-urgent') -or ($workflowText -notmatch 'other')) {
        throw 'Workflow endpoint does not expose the expected routing agents.'
    }

    $configSummaryResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/config-summary" -TimeoutSec 15 -UseBasicParsing
    if ($configSummaryResponse.StatusCode -ne 200) {
        throw "Config summary endpoint returned status code $($configSummaryResponse.StatusCode)."
    }

    $configSummary = $configSummaryResponse.Content | ConvertFrom-Json
    if ([string]::IsNullOrWhiteSpace([string]$configSummary.model_mode)) {
        throw 'Config summary does not expose the active model mode.'
    }

    if (($null -eq $configSummary.routing) -or ($configSummary.routing.agents.Count -lt 3)) {
        throw 'Config summary does not expose the expected routing agent metadata.'
    }

    $discordTestSent = $false
    if ($SendDiscordTest -and $PSCmdlet.ShouldProcess("http://127.0.0.1:$port/notifications/discord/test", 'Send Discord smoke notification')) {
        $discordResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/notifications/discord/test" -Method Post -TimeoutSec 20 -UseBasicParsing
        if ($discordResponse.StatusCode -ne 200) {
            throw "Discord test endpoint returned status code $($discordResponse.StatusCode)."
        }

        $discordPayload = $discordResponse.Content | ConvertFrom-Json
        if ($discordPayload.status -ne 'sent') {
            throw 'Discord test endpoint did not confirm sent status.'
        }

        $discordTestSent = $true
    }

    $localModelTested = $false
    if ($TestLocalModel) {
        $modelResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/models/local/test" -Method Post -TimeoutSec 90 -UseBasicParsing
        if ($modelResponse.StatusCode -ne 200) {
            throw "Local model test endpoint returned status code $($modelResponse.StatusCode)."
        }

        $modelPayload = $modelResponse.Content | ConvertFrom-Json
        if ($modelPayload.status -ne 'ok') {
            throw 'Local model test endpoint did not return ok status.'
        }

        $localModelTested = $true
    }

    $gmailTested = $false
    if ($TestGmail) {
        $gmailResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/integrations/gmail/test" -TimeoutSec 60 -UseBasicParsing
        if ($gmailResponse.StatusCode -ne 200) {
            throw "Gmail test endpoint returned status code $($gmailResponse.StatusCode)."
        }

        $gmailPayload = $gmailResponse.Content | ConvertFrom-Json
        if ($gmailPayload.status -ne 'ok') {
            throw 'Gmail test endpoint did not return ok status.'
        }

        $gmailTested = $true
    }

    $emailTriageTested = $false
    $emailTriageDiscordSent = $false
    $emailTriageStatus = ''
    $emailTriageApprovalStatus = ''
    if ($TestEmailTriage -and $PSCmdlet.ShouldProcess("http://127.0.0.1:$port/triage/gmail/test-email", 'Run email triage smoke test')) {
        Write-Verbose 'Spoustim email triage smoke test a overuji strukturovany kontrakt.'
        $triageResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/triage/gmail/test-email" -Method Post -TimeoutSec 120 -UseBasicParsing
        if ($triageResponse.StatusCode -ne 200) {
            throw "Email triage test endpoint returned status code $($triageResponse.StatusCode)."
        }

        $triagePayload = $triageResponse.Content | ConvertFrom-Json
        $allowedStatuses = @('processed', 'needs_data', 'failed')
        if (-not ($allowedStatuses -contains [string]$triagePayload.status)) {
            throw "Email triage test endpoint returned status '$($triagePayload.status)'."
        }

        if ([string]::IsNullOrWhiteSpace([string]$triagePayload.contract_version)) {
            throw 'Email triage payload does not expose contract_version.'
        }

        $requiredSections = @('email_metadata', 'analysis', 'action', 'response_draft', 'approval_status')
        foreach ($section in $requiredSections) {
            if (-not (Test-ObjectProperty -Object $triagePayload -Name $section)) {
                throw "Email triage payload is missing section '$section'."
            }
        }

        $requiredSectionFields = @{
            email_metadata = @('original_message_id', 'sender', 'subject')
            analysis = @('priority', 'category', 'sentiment', 'summary_cz', 'urgency_score')
            action = @('type', 'route_to', 'required_approval')
            response_draft = @('recipient', 'subject_line', 'body_html', 'body_plain', 'tone')
            approval_status = @('status', 'reviewed_by', 'last_updated')
        }

        foreach ($section in $requiredSectionFields.Keys) {
            $sectionValue = $triagePayload.$section
            foreach ($field in $requiredSectionFields[$section]) {
                if (-not (Test-ObjectProperty -Object $sectionValue -Name $field)) {
                    throw "Email triage payload section '$section' is missing field '$field'."
                }
            }
        }

        $allowedApprovalStatuses = @('pending', 'needs_data', 'approved', 'rejected', 'failed')
        if (-not ($allowedApprovalStatuses -contains [string]$triagePayload.approval_status.status)) {
            throw "Email triage approval status '$($triagePayload.approval_status.status)' is not supported."
        }

        if ([string]::IsNullOrWhiteSpace([string]$triagePayload.analysis.summary_cz)) {
            throw 'Email triage payload does not expose analysis.summary_cz.'
        }

        $pendingResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/triage/pending" -TimeoutSec 30 -UseBasicParsing
        if ($pendingResponse.StatusCode -ne 200) {
            throw "Pending endpoint returned status code $($pendingResponse.StatusCode)."
        }

        $pendingPayload = $pendingResponse.Content | ConvertFrom-Json
        if (-not (Test-ObjectProperty -Object $pendingPayload -Name 'pending')) {
            throw 'Pending endpoint response does not expose pending items.'
        }

        $matchingPendingItem = $pendingPayload.pending | Where-Object { $_.message_id -eq $triagePayload.message_id } | Select-Object -First 1
        if (-not $matchingPendingItem) {
            throw 'Pending endpoint does not expose the processed email triage item.'
        }

        if (-not (Test-ObjectProperty -Object $matchingPendingItem -Name 'approval_status')) {
            throw 'Pending endpoint item does not expose approval_status.'
        }

        if ([string]::IsNullOrWhiteSpace([string]$matchingPendingItem.summary_cz)) {
            throw 'Pending endpoint item does not expose summary_cz.'
        }

        $emailTriageTested = $true
        $emailTriageDiscordSent = [bool]$triagePayload.discord_sent
        $emailTriageStatus = [string]$triagePayload.status
        $emailTriageApprovalStatus = [string]$triagePayload.approval_status.status
    }

    $logOutput = & docker @baseArgs 'logs' '--tail' $LogTail 'mail-triage-gateway'
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose logs failed with exit code $LASTEXITCODE"
    }

    $logText = ($logOutput -join [Environment]::NewLine)
    $hasTraceback = $logText -match '(?i)traceback|fatal:|exception:'

    if ($hasTraceback) {
        throw 'Mail triage runtime logs contain an exception or traceback.'
    }

    Write-AuditLog -Action 'MailTriage:DockerGatewayTest' -Result 'Success' -Details @{
        ComposePath = $composePath
        LogTail = $LogTail
        RunningServices = @($runningServices)
        Port = $port
        ModelMode = $configSummary.model_mode
        DiscordTestSent = $discordTestSent
        LocalModelTested = $localModelTested
        GmailTested = $gmailTested
        EmailTriageTested = $emailTriageTested
        EmailTriageDiscordSent = $emailTriageDiscordSent
        EmailTriageStatus = $emailTriageStatus
        EmailTriageApprovalStatus = $emailTriageApprovalStatus
        TracebackDetected = $hasTraceback
    }

    [pscustomobject]@{
        RunningServices = $runningServices
        Port = $port
        ModelMode = $configSummary.model_mode
        DiscordTestSent = $discordTestSent
        LocalModelTested = $localModelTested
        GmailTested = $gmailTested
        EmailTriageTested = $emailTriageTested
        EmailTriageDiscordSent = $emailTriageDiscordSent
        EmailTriageStatus = $emailTriageStatus
        EmailTriageApprovalStatus = $emailTriageApprovalStatus
        TracebackDetected = $hasTraceback
    }
} catch {
    Write-AuditLog -Action 'MailTriage:DockerGatewayTest' -Result 'Failed' -Details @{
        Error = $_.Exception.Message
    }
    throw
}
