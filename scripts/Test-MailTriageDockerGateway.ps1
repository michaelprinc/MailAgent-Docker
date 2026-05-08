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
    [switch]$TestGoogleSheetsInstructions,

    [Parameter(Mandatory = $false)]
    [switch]$TestEmailTriage,

    [Parameter(Mandatory = $false)]
    [switch]$TestFeedbackUpdate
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

    $googleSheetsInstructionsTested = $false
    $googleSheetsInstructionCount = 0
    if ($TestGoogleSheetsInstructions) {
        $sheetsResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/integrations/google-sheets/instructions/test" -TimeoutSec 60 -UseBasicParsing
        if ($sheetsResponse.StatusCode -ne 200) {
            throw "Google Sheets instructions test endpoint returned status code $($sheetsResponse.StatusCode)."
        }

        $sheetsPayload = $sheetsResponse.Content | ConvertFrom-Json
        if (-not (@('loaded', 'cached') -contains [string]$sheetsPayload.status)) {
            throw "Google Sheets instructions test returned status '$($sheetsPayload.status)'."
        }

        if ([int]$sheetsPayload.instruction_count -lt 1) {
            throw 'Google Sheets instructions test did not load any active instructions.'
        }

        $googleSheetsInstructionsTested = $true
        $googleSheetsInstructionCount = [int]$sheetsPayload.instruction_count
    }

    $emailTriageTested = $false
    $emailTriageDiscordSent = $false
    $emailTriageStatus = ''
    $emailTriageApprovalStatus = ''
    $feedbackUpdateTested = $false
    if ($TestEmailTriage -and $PSCmdlet.ShouldProcess("http://127.0.0.1:$port/triage/gmail/test-email", 'Run email triage smoke test')) {
        Write-Verbose 'Spoustim email triage smoke test a overuji strukturovany kontrakt.'
        $triageResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/triage/gmail/test-email" -Method Post -TimeoutSec 120 -UseBasicParsing
        if ($triageResponse.StatusCode -ne 200) {
            throw "Email triage test endpoint returned status code $($triageResponse.StatusCode)."
        }

        $triagePayload = $triageResponse.Content | ConvertFrom-Json
        if ($triagePayload.status -eq 'no_messages') {
            Write-Verbose 'Email triage smoke test nenasel zadnou zpravu pro test query; kontrakt nebyl overen nad realnym emailem.'
            $emailTriageStatus = 'no_messages'
        }

        $allowedStatuses = @('processed', 'needs_data')
        if (($triagePayload.status -ne 'no_messages') -and -not ($allowedStatuses -contains [string]$triagePayload.status)) {
            throw "Email triage test endpoint returned status '$($triagePayload.status)'."
        }

        if ($triagePayload.status -ne 'no_messages') {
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

            if ([string]$triagePayload.approval_status.status -eq 'failed') {
                throw 'Email triage fell back to failed approval status; expected recovered or fallback draft output.'
            }

            if ([string]::IsNullOrWhiteSpace([string]$triagePayload.analysis.summary_cz)) {
                throw 'Email triage payload does not expose analysis.summary_cz.'
            }

            if ([string]$triagePayload.analysis.summary_cz -match 'Model did not return valid JSON') {
                throw 'Email triage returned the generic invalid-JSON fallback summary.'
            }

            if ([string]$triagePayload.analysis.summary_cz -notmatch '[áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]') {
                throw 'Email triage analysis.summary_cz must use Czech diacritics.'
            }

            $allowedRoutes = @('urgent_agent', 'semi_urgent_agent', 'other_agent')
            if (-not ($allowedRoutes -contains [string]$triagePayload.action.route_to)) {
                throw "Email triage returned unsupported route_to '$($triagePayload.action.route_to)'."
            }

            if ([string]::IsNullOrWhiteSpace([string]$triagePayload.response_draft.body_plain)) {
                throw 'Email triage payload does not expose a usable response_draft.body_plain.'
            }

            if (([string]$triagePayload.language -eq 'cs') -and ([string]$triagePayload.response_draft.body_plain -notmatch '[áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]')) {
                throw 'Czech response_draft.body_plain must use Czech diacritics.'
            }

            if (([string]$triagePayload.language -eq 'cs') -and ([string]$triagePayload.response_draft.body_plain -match '\b(Dobry den|dekuji|odpoved|odpovedi|navrh|schvaleni)\b')) {
                throw 'Czech response_draft.body_plain contains ASCII-only Czech wording.'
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

            if ($TestFeedbackUpdate) {
                Write-Verbose 'Overuji feedback schema a update flow nad zpracovanou polozkou.'
                $feedbackUri = "http://127.0.0.1:$port/triage/feedback/$($triagePayload.message_id)"

                if (-not $PSCmdlet.ShouldProcess($feedbackUri, 'Run mutating feedback smoke test')) {
                    throw 'Feedback smoke test requires confirmation because it mutates runtime backups and instructions.'
                }

                try {
                    Invoke-WebRequest -Uri $feedbackUri -Method Post -ContentType 'application/json' -Body '{}' -TimeoutSec 30 -UseBasicParsing | Out-Null
                    throw 'Invalid feedback payload unexpectedly succeeded.'
                } catch {
                    $statusCode = $null
                    if ($_.Exception.PSObject.Properties.Name -contains 'Response' -and $null -ne $_.Exception.Response) {
                        $statusCode = [int]$_.Exception.Response.StatusCode
                    }

                    if ($statusCode -ne 422) {
                        throw
                    }
                }

                $correctedCategory = [string]$triagePayload.analysis.category
                if ([string]::IsNullOrWhiteSpace($correctedCategory)) {
                    $correctedCategory = 'relevant_other'
                }

                $feedbackPayload = @{
                    contract_version = '1.0'
                    decision = 'revise_draft'
                    corrected_category = $correctedCategory
                    operator_notes = 'Smoke test: uprav draft a uloz feedback do backupu.'
                    reviewed_by = 'smoke-test'
                    draft_edits = @{
                        subject_line = 'Re: Mail triage test - smoke update'
                        body_plain = "Dobrý den,`n`nprosím doplňte konkrétní další krok a termín.`n`nS pozdravem,`nAsistent"
                        tone = 'profesionální'
                    }
                } | ConvertTo-Json -Depth 6

                $feedbackResponse = Invoke-WebRequest -Uri $feedbackUri -Method Post -ContentType 'application/json' -Body $feedbackPayload -TimeoutSec 30 -UseBasicParsing
                if ($feedbackResponse.StatusCode -ne 200) {
                    throw "Feedback endpoint returned status code $($feedbackResponse.StatusCode)."
                }

                $feedbackResult = $feedbackResponse.Content | ConvertFrom-Json
                if ($feedbackResult.status -ne 'recorded') {
                    throw 'Feedback endpoint did not confirm recorded status.'
                }

                if ([string]$feedbackResult.approval_status.status -ne 'pending') {
                    throw "Feedback update returned unexpected approval status '$($feedbackResult.approval_status.status)'."
                }

                if ([string]$feedbackResult.response_draft.subject_line -ne 'Re: Mail triage test - smoke update') {
                    throw 'Feedback update did not persist the edited draft subject.'
                }

                $pendingAfterFeedbackResponse = Invoke-WebRequest -Uri "http://127.0.0.1:$port/triage/pending" -TimeoutSec 30 -UseBasicParsing
                if ($pendingAfterFeedbackResponse.StatusCode -ne 200) {
                    throw "Pending endpoint after feedback returned status code $($pendingAfterFeedbackResponse.StatusCode)."
                }

                $pendingAfterFeedback = $pendingAfterFeedbackResponse.Content | ConvertFrom-Json
                $updatedPendingItem = $pendingAfterFeedback.pending | Where-Object { $_.message_id -eq $triagePayload.message_id } | Select-Object -First 1
                if (-not $updatedPendingItem) {
                    throw 'Pending endpoint does not expose the feedback-updated item.'
                }

                if ([string]$updatedPendingItem.draft_subject -ne 'Re: Mail triage test - smoke update') {
                    throw 'Pending endpoint does not expose the updated draft subject.'
                }

                if (-not (Test-ObjectProperty -Object $updatedPendingItem -Name 'latest_feedback')) {
                    throw 'Pending endpoint item does not expose latest_feedback metadata.'
                }

                if ([string]$updatedPendingItem.latest_feedback.decision -ne 'revise_draft') {
                    throw 'Pending endpoint latest_feedback does not expose the expected decision.'
                }

                $feedbackUpdateTested = $true
            }
        }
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
        GoogleSheetsInstructionsTested = $googleSheetsInstructionsTested
        GoogleSheetsInstructionCount = $googleSheetsInstructionCount
        EmailTriageTested = $emailTriageTested
        EmailTriageDiscordSent = $emailTriageDiscordSent
        EmailTriageStatus = $emailTriageStatus
        EmailTriageApprovalStatus = $emailTriageApprovalStatus
        FeedbackUpdateTested = $feedbackUpdateTested
        TracebackDetected = $hasTraceback
    }

    [pscustomobject]@{
        RunningServices = $runningServices
        Port = $port
        ModelMode = $configSummary.model_mode
        DiscordTestSent = $discordTestSent
        LocalModelTested = $localModelTested
        GmailTested = $gmailTested
        GoogleSheetsInstructionsTested = $googleSheetsInstructionsTested
        GoogleSheetsInstructionCount = $googleSheetsInstructionCount
        EmailTriageTested = $emailTriageTested
        EmailTriageDiscordSent = $emailTriageDiscordSent
        EmailTriageStatus = $emailTriageStatus
        EmailTriageApprovalStatus = $emailTriageApprovalStatus
        FeedbackUpdateTested = $feedbackUpdateTested
        TracebackDetected = $hasTraceback
    }
} catch {
    Write-AuditLog -Action 'MailTriage:DockerGatewayTest' -Result 'Failed' -Details @{
        Error = $_.Exception.Message
    }
    throw
}
