<#
.SYNOPSIS
    Generates Docker runtime config for the mail triage agent module.

.DESCRIPTION
    Reads the module .env file, resolves model and integration settings, and
    writes generated runtime files for the Dockerized mail triage agent.

.EXAMPLE
    .\mail-triage-docker\scripts\Sync-MailTriageDockerConfig.ps1 -Verbose
#>

[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'Low')]
param(
    [Parameter(Mandatory = $false)]
    [ValidateSet('Configured', 'Codex', 'Local')]
    [string]$ModelMode = '',

    [Parameter(Mandatory = $false)]
    [string]$ConfiguredModelProvider = '',

    [Parameter(Mandatory = $false)]
    [string]$ConfiguredModelDefault = '',

    [Parameter(Mandatory = $false)]
    [string]$ConfiguredModelBaseUrl = '',

    [Parameter(Mandatory = $false)]
    [string]$ConfiguredModelApiKey = '',

    [Parameter(Mandatory = $false)]
    [string]$CodexModel = '',

    [Parameter(Mandatory = $false)]
    [string]$LocalModelBaseUrl = '',

    [Parameter(Mandatory = $false)]
    [string]$LocalModelId = '',

    [Parameter(Mandatory = $false)]
    [string]$LocalModelApiKey = ''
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
        if ($parts.Count -ne 2) {
            continue
        }

        $values[$parts[0].Trim()] = $parts[1].Trim()
    }

    return $values
}

function Resolve-MailTriageValue {
    param(
        [Parameter(Mandatory = $false)]
        [string]$ExplicitValue = '',

        [Parameter(Mandatory = $true)]
        [string]$EnvironmentName,

        [Parameter(Mandatory = $true)]
        [hashtable]$DotEnv,

        [Parameter(Mandatory = $false)]
        [string]$DefaultValue = ''
    )

    if (-not [string]::IsNullOrWhiteSpace($ExplicitValue)) {
        return $ExplicitValue
    }

    $processValue = [Environment]::GetEnvironmentVariable($EnvironmentName, 'Process')
    if (-not [string]::IsNullOrWhiteSpace($processValue)) {
        return $processValue
    }

    if ($DotEnv.ContainsKey($EnvironmentName)) {
        return [string]$DotEnv[$EnvironmentName]
    }

    return $DefaultValue
}

function ConvertTo-MailTriageBool {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Value,

        [Parameter(Mandatory = $false)]
        [bool]$DefaultValue = $false
    )

    if ([string]::IsNullOrWhiteSpace($Value)) {
        return $DefaultValue
    }

    return [System.Convert]::ToBoolean($Value)
}

function ConvertTo-MailTriageBoolString {
    param(
        [Parameter(Mandatory = $true)]
        [bool]$Value
    )

    if ($Value) {
        return 'true'
    }

    return 'false'
}

function ConvertTo-MailTriageYamlString {
    param(
        [Parameter(Mandatory = $false)]
        [AllowEmptyString()]
        [string]$Value = ''
    )

    return ($Value -replace '"', '\"')
}

try {
    $composeEnvPath = Join-Path $moduleRoot '.env'
    $runtimeDir = Join-Path $moduleRoot 'runtime'
    $bootstrapDir = Join-Path $runtimeDir 'bootstrap'
    $runtimeEnvPath = Join-Path $runtimeDir 'mail-triage.runtime.env'
    $runtimeConfigPath = Join-Path $bootstrapDir 'agent-config.yaml'
    $templateEnvPath = Join-Path $moduleRoot 'config\runtime.template.env'

    if (-not (Test-Path -LiteralPath $composeEnvPath)) {
        throw "Docker env file was not found at '$composeEnvPath'. Copy .env.example to .env first."
    }

    foreach ($path in @($runtimeDir, $bootstrapDir)) {
        if (-not (Test-Path -LiteralPath $path)) {
            New-Item -Path $path -ItemType Directory -Force | Out-Null
        }
    }

    $dotEnv = Get-MailTriageDockerDotEnv -Path $composeEnvPath

    $resolvedModelMode = Resolve-MailTriageValue -ExplicitValue $ModelMode -EnvironmentName 'MAIL_TRIAGE_AGENT_MODEL_MODE' -DotEnv $dotEnv -DefaultValue 'Configured'
    $resolvedConfiguredProvider = Resolve-MailTriageValue -ExplicitValue $ConfiguredModelProvider -EnvironmentName 'MAIL_TRIAGE_MODEL_PROVIDER' -DotEnv $dotEnv -DefaultValue 'openai'
    $resolvedConfiguredModel = Resolve-MailTriageValue -ExplicitValue $ConfiguredModelDefault -EnvironmentName 'MAIL_TRIAGE_MODEL_DEFAULT' -DotEnv $dotEnv -DefaultValue 'gpt-5.4'
    $resolvedConfiguredBaseUrl = Resolve-MailTriageValue -ExplicitValue $ConfiguredModelBaseUrl -EnvironmentName 'MAIL_TRIAGE_MODEL_BASE_URL' -DotEnv $dotEnv
    $resolvedConfiguredApiKey = Resolve-MailTriageValue -ExplicitValue $ConfiguredModelApiKey -EnvironmentName 'MAIL_TRIAGE_MODEL_API_KEY' -DotEnv $dotEnv
    $resolvedCodexModel = Resolve-MailTriageValue -ExplicitValue $CodexModel -EnvironmentName 'MAIL_TRIAGE_CODEX_MODEL' -DotEnv $dotEnv -DefaultValue 'gpt-5.4'
    $resolvedLocalBaseUrl = Resolve-MailTriageValue -ExplicitValue $LocalModelBaseUrl -EnvironmentName 'MAIL_TRIAGE_LOCAL_MODEL_BASE_URL' -DotEnv $dotEnv -DefaultValue 'http://host.docker.internal:8014/v1'
    $resolvedLocalModel = Resolve-MailTriageValue -ExplicitValue $LocalModelId -EnvironmentName 'MAIL_TRIAGE_LOCAL_MODEL_ID' -DotEnv $dotEnv -DefaultValue 'Gemma-4-26B-A4B-it-Q4_K_S'
    $resolvedLocalApiKey = Resolve-MailTriageValue -ExplicitValue $LocalModelApiKey -EnvironmentName 'MAIL_TRIAGE_LOCAL_MODEL_API_KEY' -DotEnv $dotEnv -DefaultValue 'local-gemma'

    $resolvedPort = Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_PORT' -DotEnv $dotEnv -DefaultValue '8742'
    $resolvedLogLevel = Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_LOG_LEVEL' -DotEnv $dotEnv -DefaultValue 'INFO'
    $resolvedTelegramEnabled = ConvertTo-MailTriageBoolString -Value (ConvertTo-MailTriageBool -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_TELEGRAM_ENABLED' -DotEnv $dotEnv -DefaultValue 'false'))
    $resolvedDiscordEnabled = ConvertTo-MailTriageBoolString -Value (ConvertTo-MailTriageBool -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_DISCORD_ENABLED' -DotEnv $dotEnv -DefaultValue 'false'))
    $resolvedAutoprocessEnabled = ConvertTo-MailTriageBoolString -Value (ConvertTo-MailTriageBool -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_AUTOPROCESS_ENABLED' -DotEnv $dotEnv -DefaultValue 'false'))

    $activeProvider = switch ($resolvedModelMode) {
        'Codex' { 'openai-codex' }
        'Local' { 'local_gemma' }
        default { 'configured' }
    }

    $activeModel = switch ($resolvedModelMode) {
        'Codex' { $resolvedCodexModel }
        'Local' { $resolvedLocalModel }
        default { $resolvedConfiguredModel }
    }

    $runtimeConfigContent = @"
version: 1
service:
  name: mail-triage-agent
  log_level: "$(ConvertTo-MailTriageYamlString -Value $resolvedLogLevel)"
  mode: dry-run

automation:
  enabled: $resolvedAutoprocessEnabled
  max_per_poll: $(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_AUTOPROCESS_MAX_PER_POLL' -DotEnv $dotEnv -DefaultValue '3'))
  backup_dir: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_BACKUP_DIR' -DotEnv $dotEnv -DefaultValue '/workspace/mail-triage-docker/runtime/backups'))"
  state_file: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_STATE_FILE' -DotEnv $dotEnv -DefaultValue '/workspace/mail-triage-docker/runtime/state/processed-mail.json'))"
  feedback_dir: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_FEEDBACK_DIR' -DotEnv $dotEnv -DefaultValue '/workspace/mail-triage-docker/runtime/feedback'))"
  instruction_profile_path: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_INSTRUCTION_PROFILE_PATH' -DotEnv $dotEnv -DefaultValue '/workspace/mail-triage-docker/runtime/instructions/profile.md'))"
  mempalace_market_dir: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_MEMPALACE_MARKET_DIR' -DotEnv $dotEnv -DefaultValue '/workspace/mempalace/job-market-analysis/import/mail-triage'))"
  min_day_rate_czk: $(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_MIN_DAY_RATE_CZK' -DotEnv $dotEnv -DefaultValue '8000'))

paths:
  workflow_profile: "/workspace/mail-triage-docker/config/workflow.profile.yaml"

models:
  active_mode: "$(ConvertTo-MailTriageYamlString -Value $resolvedModelMode)"
  active_provider: "$(ConvertTo-MailTriageYamlString -Value $activeProvider)"
  active_model: "$(ConvertTo-MailTriageYamlString -Value $activeModel)"
  configured:
    provider: "$(ConvertTo-MailTriageYamlString -Value $resolvedConfiguredProvider)"
    model: "$(ConvertTo-MailTriageYamlString -Value $resolvedConfiguredModel)"
    base_url: "$(ConvertTo-MailTriageYamlString -Value $resolvedConfiguredBaseUrl)"
    api_key: "$(ConvertTo-MailTriageYamlString -Value $resolvedConfiguredApiKey)"
  openai:
    model: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_OPENAI_MODEL' -DotEnv $dotEnv -DefaultValue 'gpt-5.4'))"
    api_key: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_OPENAI_API_KEY' -DotEnv $dotEnv))"
  gemini:
    model: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GEMINI_MODEL' -DotEnv $dotEnv -DefaultValue 'gemini-2.5-pro'))"
    api_key: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GEMINI_API_KEY' -DotEnv $dotEnv))"
  codex:
    provider: "openai-codex"
    model: "$(ConvertTo-MailTriageYamlString -Value $resolvedCodexModel)"
  local_gemma:
    provider: "openai-compatible"
    base_url: "$(ConvertTo-MailTriageYamlString -Value $resolvedLocalBaseUrl)"
    model: "$(ConvertTo-MailTriageYamlString -Value $resolvedLocalModel)"
    api_key: "$(ConvertTo-MailTriageYamlString -Value $resolvedLocalApiKey)"

integrations:
  gmail:
    poll_seconds: $(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_POLL_SECONDS' -DotEnv $dotEnv -DefaultValue '30'))
    process_query: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_PROCESS_QUERY' -DotEnv $dotEnv -DefaultValue 'in:inbox newer_than:14d -category:promotions -category:updates'))"
    auth:
      client_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_CLIENT_ID' -DotEnv $dotEnv))"
      client_secret: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_CLIENT_SECRET' -DotEnv $dotEnv))"
      refresh_token: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_REFRESH_TOKEN' -DotEnv $dotEnv))"
    test_query: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_TEST_QUERY' -DotEnv $dotEnv -DefaultValue 'subject:""Mail triage test"" newer_than:7d'))"
    labels:
      processed: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_LABEL_PROCESSED' -DotEnv $dotEnv -DefaultValue 'Zpracovano AI'))"
      action_required: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_LABEL_ACTION' -DotEnv $dotEnv -DefaultValue 'Vyžaduje akci'))"
      urgent: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GMAIL_LABEL_URGENT' -DotEnv $dotEnv -DefaultValue 'Urgentni'))"
  google_sheets:
    credentials_json: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_CREDENTIALS_JSON' -DotEnv $dotEnv))"
    instruction_enabled: $(ConvertTo-MailTriageBoolString -Value (ConvertTo-MailTriageBool -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_INSTRUCTIONS_ENABLED' -DotEnv $dotEnv -DefaultValue 'false')))
    instruction_spreadsheet_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_INSTRUCTIONS_SPREADSHEET_ID' -DotEnv $dotEnv))"
    instruction_range: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_INSTRUCTIONS_RANGE' -DotEnv $dotEnv -DefaultValue 'Instructions!A:F'))"
    instruction_cache_seconds: $(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_INSTRUCTIONS_CACHE_SECONDS' -DotEnv $dotEnv -DefaultValue '300'))
    rules_spreadsheet_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_RULES_SPREADSHEET_ID' -DotEnv $dotEnv))"
    rules_range: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_RULES_RANGE' -DotEnv $dotEnv -DefaultValue 'Urgence!A:F'))"
    qa_spreadsheet_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_QA_SPREADSHEET_ID' -DotEnv $dotEnv))"
    qa_range: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_QA_RANGE' -DotEnv $dotEnv -DefaultValue 'FAQ!A:F'))"
    log_spreadsheet_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_LOG_SPREADSHEET_ID' -DotEnv $dotEnv))"
    log_range: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_GOOGLE_SHEETS_LOG_RANGE' -DotEnv $dotEnv -DefaultValue 'Logy!A:H'))"
  telegram:
    enabled: $resolvedTelegramEnabled
    bot_token: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_TELEGRAM_BOT_TOKEN' -DotEnv $dotEnv))"
    chat_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_TELEGRAM_CHAT_ID' -DotEnv $dotEnv))"
  discord:
    enabled: $resolvedDiscordEnabled
    webhook_url: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_DISCORD_WEBHOOK_URL' -DotEnv $dotEnv))"
    username: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_DISCORD_USERNAME' -DotEnv $dotEnv -DefaultValue 'Mail Triage Agent'))"
    approvals_enabled: $(ConvertTo-MailTriageBoolString -Value (ConvertTo-MailTriageBool -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_DISCORD_APPROVALS_ENABLED' -DotEnv $dotEnv -DefaultValue 'false')))
    bot_token: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_DISCORD_BOT_TOKEN' -DotEnv $dotEnv))"
    channel_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_DISCORD_CHANNEL_ID' -DotEnv $dotEnv))"
  tasks:
    provider: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_TASK_PROVIDER' -DotEnv $dotEnv -DefaultValue 'ticktick'))"
    api_base_url: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_TASK_API_BASE_URL' -DotEnv $dotEnv))"
    api_token: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_TASK_API_TOKEN' -DotEnv $dotEnv))"
    project_id: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_TASK_PROJECT_ID' -DotEnv $dotEnv))"

routing:
  default_agent: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_ROUTER_DEFAULT_AGENT' -DotEnv $dotEnv -DefaultValue 'other'))"
  urgent_agent: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_ROUTER_URGENT_AGENT' -DotEnv $dotEnv -DefaultValue 'urgent'))"
  semi_urgent_agent: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_ROUTER_SEMI_AGENT' -DotEnv $dotEnv -DefaultValue 'semi-urgent'))"
  urgent_keywords: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_URGENT_KEYWORDS' -DotEnv $dotEnv -DefaultValue 'urgent,asap,ihned,co nejdrive'))"
  friend_senders: "$(ConvertTo-MailTriageYamlString -Value (Resolve-MailTriageValue -EnvironmentName 'MAIL_TRIAGE_FRIEND_SENDERS' -DotEnv $dotEnv))"

observability:
  log_to_google_sheets: true
  stdout_json: false
"@

    $templateLines = Get-Content -LiteralPath $templateEnvPath -Encoding UTF8
    $runtimeEnvContent = foreach ($line in $templateLines) {
        if ($line -match '^MAIL_TRIAGE_PORT=') {
            "MAIL_TRIAGE_PORT=$resolvedPort"
        } elseif ($line -match '^MAIL_TRIAGE_AGENT_MODEL_MODE=') {
            "MAIL_TRIAGE_AGENT_MODEL_MODE=$resolvedModelMode"
        } elseif ($line -match '^MAIL_TRIAGE_LOG_LEVEL=') {
            "MAIL_TRIAGE_LOG_LEVEL=$resolvedLogLevel"
        } else {
            $line
        }
    }

    if ($PSCmdlet.ShouldProcess($runtimeConfigPath, 'Write mail triage runtime config')) {
        Set-Content -LiteralPath $runtimeConfigPath -Value $runtimeConfigContent -Encoding UTF8
    }

    if ($PSCmdlet.ShouldProcess($runtimeEnvPath, 'Write mail triage runtime env file')) {
        Set-Content -LiteralPath $runtimeEnvPath -Value $runtimeEnvContent -Encoding UTF8
    }

    Write-AuditLog -Action 'MailTriage:DockerConfigSync' -Result 'Success' -Details @{
        ModelMode = $resolvedModelMode
        ActiveProvider = $activeProvider
        RuntimeConfigPath = $runtimeConfigPath
        RuntimeEnvPath = $runtimeEnvPath
    }
} catch {
    Write-AuditLog -Action 'MailTriage:DockerConfigSync' -Result 'Failed' -Details @{
        Error = $_.Exception.Message
    }
    throw
}
