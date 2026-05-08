<#
.SYNOPSIS
    Obtains a Gmail OAuth refresh token for the mail triage runtime.

.DESCRIPTION
    Starts a local loopback OAuth callback listener, opens the Google consent
    screen, exchanges the authorization code, and optionally updates the
    module .env file with MAIL_TRIAGE_GMAIL_REFRESH_TOKEN.

.PARAMETER CallbackPort
    Local loopback port used for the OAuth redirect URI.

.PARAMETER UpdateEnv
    Writes the refresh token into the module .env file.

.EXAMPLE
    .\Get-GmailOAuthRefreshToken.ps1 -UpdateEnv -Verbose
#>

[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'Low')]
param(
    [Parameter(Mandatory = $false)]
    [ValidateRange(1024, 65535)]
    [int]$CallbackPort = 8765,

    [Parameter(Mandatory = $false)]
    [switch]$UpdateEnv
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
        if ($parts.Count -eq 2) {
            $values[$parts[0].Trim()] = $parts[1].Trim()
        }
    }

    return $values
}

function Set-MailTriageDotEnvValue {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [string]$Name,

        [Parameter(Mandatory = $true)]
        [string]$Value
    )

    $lines = Get-Content -LiteralPath $Path -Encoding UTF8
    if ($lines -match "^$([regex]::Escape($Name))=") {
        $lines = $lines | ForEach-Object {
            if ($_ -match "^$([regex]::Escape($Name))=") {
                "$Name=$Value"
            } else {
                $_
            }
        }
    } else {
        $lines += "$Name=$Value"
    }

    Set-Content -LiteralPath $Path -Value $lines -Encoding UTF8
}

function New-Base64UrlString {
    param(
        [Parameter(Mandatory = $true)]
        [byte[]]$Bytes
    )

    return [Convert]::ToBase64String($Bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

function New-RandomBytes {
    param(
        [Parameter(Mandatory = $true)]
        [ValidateRange(1, 4096)]
        [int]$Length
    )

    $bytes = New-Object byte[] $Length
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }

    return $bytes
}

function New-CodeVerifier {
    return New-Base64UrlString -Bytes (New-RandomBytes -Length 32)
}

function New-CodeChallenge {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Verifier
    )

    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [System.Text.Encoding]::ASCII.GetBytes($Verifier)
        return New-Base64UrlString -Bytes ($sha.ComputeHash($bytes))
    } finally {
        $sha.Dispose()
    }
}

try {
    $envPath = Join-Path $moduleRoot '.env'
    if (-not (Test-Path -LiteralPath $envPath)) {
        throw "Docker env file was not found at '$envPath'. Copy .env.example to .env first."
    }

    $dotEnv = Get-MailTriageDockerDotEnv -Path $envPath
    $clientId = [string]$dotEnv['MAIL_TRIAGE_GMAIL_CLIENT_ID']
    $clientSecret = [string]$dotEnv['MAIL_TRIAGE_GMAIL_CLIENT_SECRET']

    if ([string]::IsNullOrWhiteSpace($clientId)) {
        throw 'MAIL_TRIAGE_GMAIL_CLIENT_ID is not configured in .env.'
    }
    if ([string]::IsNullOrWhiteSpace($clientSecret)) {
        throw 'MAIL_TRIAGE_GMAIL_CLIENT_SECRET is not configured in .env.'
    }

    $redirectUri = "http://127.0.0.1:$CallbackPort/oauth2callback/"
    $listener = [System.Net.HttpListener]::new()
    $listener.Prefixes.Add($redirectUri)

    $scope = @(
        'https://www.googleapis.com/auth/gmail.modify',
        'https://www.googleapis.com/auth/gmail.compose',
        'https://www.googleapis.com/auth/spreadsheets.readonly'
    ) -join ' '

    $state = New-Base64UrlString -Bytes (New-RandomBytes -Length 24)
    $codeVerifier = New-CodeVerifier
    $codeChallenge = New-CodeChallenge -Verifier $codeVerifier

    $authParams = @{
        client_id = $clientId
        redirect_uri = $redirectUri
        response_type = 'code'
        scope = $scope
        access_type = 'offline'
        prompt = 'consent'
        state = $state
        code_challenge = $codeChallenge
        code_challenge_method = 'S256'
    }

    $query = ($authParams.GetEnumerator() | ForEach-Object {
        '{0}={1}' -f [System.Uri]::EscapeDataString([string]$_.Key), [System.Uri]::EscapeDataString([string]$_.Value)
    }) -join '&'
    $authorizationUrl = "https://accounts.google.com/o/oauth2/v2/auth?$query"

    $listener.Start()
    Write-Verbose "Listening for OAuth callback on $redirectUri"
    Start-Process $authorizationUrl | Out-Null

    Write-Host "Google consent page was opened in your browser. Complete consent, then return here."
    $context = $listener.GetContext()
    $request = $context.Request
    $response = $context.Response

    $html = '<html><body><h1>Gmail OAuth completed</h1><p>You can close this browser tab and return to PowerShell.</p></body></html>'
    $buffer = [System.Text.Encoding]::UTF8.GetBytes($html)
    $response.ContentType = 'text/html; charset=utf-8'
    $response.ContentLength64 = $buffer.Length
    $response.OutputStream.Write($buffer, 0, $buffer.Length)
    $response.OutputStream.Close()

    $returnedState = $request.QueryString['state']
    if ($returnedState -ne $state) {
        throw 'OAuth state validation failed.'
    }

    $errorValue = $request.QueryString['error']
    if (-not [string]::IsNullOrWhiteSpace($errorValue)) {
        throw "OAuth authorization failed: $errorValue"
    }

    $code = $request.QueryString['code']
    if ([string]::IsNullOrWhiteSpace($code)) {
        throw 'OAuth callback did not include an authorization code.'
    }

    $tokenResponse = Invoke-RestMethod -Method Post -Uri 'https://oauth2.googleapis.com/token' -Body @{
        code = $code
        client_id = $clientId
        client_secret = $clientSecret
        redirect_uri = $redirectUri
        grant_type = 'authorization_code'
        code_verifier = $codeVerifier
    } -ContentType 'application/x-www-form-urlencoded'

    if ([string]::IsNullOrWhiteSpace([string]$tokenResponse.refresh_token)) {
        throw 'Google token response did not include refresh_token. Revoke the app grant and retry with prompt=consent.'
    }

    if ($UpdateEnv) {
        if ($PSCmdlet.ShouldProcess($envPath, 'Write MAIL_TRIAGE_GMAIL_REFRESH_TOKEN')) {
            Set-MailTriageDotEnvValue -Path $envPath -Name 'MAIL_TRIAGE_GMAIL_REFRESH_TOKEN' -Value ([string]$tokenResponse.refresh_token)
        }
    }

    Write-AuditLog -Action 'MailTriage:GmailOAuthRefreshToken' -Result 'Success' -Details @{
        RefreshTokenWritten = $UpdateEnv.IsPresent
        Scope = $scope
        CallbackPort = $CallbackPort
    }

    [pscustomobject]@{
        RefreshTokenReceived = $true
        RefreshTokenWritten = $UpdateEnv.IsPresent
        Scope = $scope
        CallbackPort = $CallbackPort
    }
} catch {
    Write-AuditLog -Action 'MailTriage:GmailOAuthRefreshToken' -Result 'Failed' -Details @{
        Error = $_.Exception.Message
    }
    throw
} finally {
    if ($null -ne $listener -and $listener.IsListening) {
        $listener.Stop()
    }
}
