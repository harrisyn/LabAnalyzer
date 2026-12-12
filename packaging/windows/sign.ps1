<#
Authenticode-sign LabSync's Windows files. Used by release.yml for LabSync.exe and labsync-cli.exe,
and by Inno Setup (through /Slabsync=...) for the setup and the uninstaller.

    sign.ps1 -Check          print the signing method that is configured ("none" if nothing is)
    sign.ps1 FILE [FILE...]  sign the files; does nothing when no method is configured

The method comes from environment variables (GitHub secrets in release.yml). The first complete set wins:

  Azure Artifact Signing (formerly Trusted Signing), with an app registration's client secret:
    AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET,
    ARTIFACT_SIGNING_ENDPOINT (e.g. https://weu.codesigning.azure.net), ARTIFACT_SIGNING_ACCOUNT,
    ARTIFACT_SIGNING_PROFILE

  SSL.com eSigner (an OV or EV certificate kept in SSL.com's cloud HSM):
    ESIGNER_USERNAME, ESIGNER_PASSWORD, ESIGNER_TOTP_SECRET, and ESIGNER_CREDENTIAL_ID
    (only needed when the account holds more than one certificate)

  A .pfx file (only older certificates: CAs have issued new ones on hardware tokens only since 2023):
    WINDOWS_CERTIFICATE_PFX (base64 of the .pfx), WINDOWS_CERTIFICATE_PASSWORD
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Files
)
$ErrorActionPreference = 'Stop'

function Get-Method {
    if ($env:AZURE_TENANT_ID -and $env:AZURE_CLIENT_ID -and $env:AZURE_CLIENT_SECRET -and
        $env:ARTIFACT_SIGNING_ENDPOINT -and $env:ARTIFACT_SIGNING_ACCOUNT -and $env:ARTIFACT_SIGNING_PROFILE) { return 'artifact-signing' }
    if ($env:ESIGNER_USERNAME -and $env:ESIGNER_PASSWORD -and $env:ESIGNER_TOTP_SECRET) { return 'esigner' }
    if ($env:WINDOWS_CERTIFICATE_PFX) { return 'pfx' }
    return 'none'
}

$method = Get-Method
if ($Check) { Write-Output $method; exit 0 }
if ($method -eq 'none') { Write-Host 'Code signing is not configured; leaving files unsigned.'; exit 0 }
if (-not $Files) { throw 'no files to sign' }

$cache = Join-Path ($(if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { $env:TEMP })) 'labsync-signing'
New-Item -ItemType Directory -Force -Path $cache | Out-Null

function Find-One([string]$Root, [string]$Name, [string]$Under = '') {
    $hit = Get-ChildItem -Path $Root -Recurse -Filter $Name -ErrorAction SilentlyContinue |
        Where-Object { -not $Under -or $_.FullName -match $Under } |
        Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $hit) { throw "$Name not found under $Root" }
    return $hit.FullName
}

function Get-SignTool([switch]$Recent) {
    if ($Recent) {  # Artifact Signing's dlib needs signtool 10.0.2261.755 or later: take it from NuGet
        $dir = Join-Path $cache 'sdk'
        if (-not (Test-Path $dir)) { nuget install Microsoft.Windows.SDK.BuildTools -x -OutputDirectory $dir -NonInteractive | Out-Null }
        return Find-One $dir 'signtool.exe' '\\x64\\'
    }
    return Find-One "${env:ProgramFiles(x86)}\Windows Kits\10\bin" 'signtool.exe' '\\x64\\'
}

function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$([IO.Path]::GetFileName($Exe)) failed with exit code $LASTEXITCODE" }
}

foreach ($file in $Files) {
    $file = (Resolve-Path $file).Path
    Write-Host "Signing $file ($method)"
    switch ($method) {
        'artifact-signing' {
            $signtool = Get-SignTool -Recent
            $clientDir = Join-Path $cache 'client'
            if (-not (Test-Path $clientDir)) { nuget install Microsoft.ArtifactSigning.Client -x -OutputDirectory $clientDir -NonInteractive | Out-Null }
            $dlib = Find-One $clientDir 'Azure.CodeSigning.Dlib.dll' '\\x64\\'
            $meta = Join-Path $cache 'metadata.json'
            @{
                Endpoint               = $env:ARTIFACT_SIGNING_ENDPOINT
                CodeSigningAccountName = $env:ARTIFACT_SIGNING_ACCOUNT
                CertificateProfileName = $env:ARTIFACT_SIGNING_PROFILE
                # Only the client secret in AZURE_TENANT_ID/AZURE_CLIENT_ID/AZURE_CLIENT_SECRET.
                ExcludeCredentials     = @('ManagedIdentityCredential', 'WorkloadIdentityCredential',
                    'SharedTokenCacheCredential', 'VisualStudioCredential', 'VisualStudioCodeCredential',
                    'AzureCliCredential', 'AzurePowerShellCredential', 'AzureDeveloperCliCredential',
                    'InteractiveBrowserCredential')
            } | ConvertTo-Json | Set-Content -Path $meta -Encoding utf8
            Invoke-Checked $signtool @('sign', '/v', '/fd', 'SHA256', '/tr', 'http://timestamp.acs.microsoft.com',
                '/td', 'SHA256', '/dlib', $dlib, '/dmdf', $meta, $file)
        }
        'esigner' {
            $toolDir = Join-Path $cache 'CodeSignTool'
            if (-not (Test-Path $toolDir)) {
                $zip = Join-Path $cache 'CodeSignTool.zip'
                Invoke-WebRequest -Uri 'https://www.ssl.com/download/codesigntool-for-windows/' -OutFile $zip
                Expand-Archive -Path $zip -DestinationPath $toolDir -Force
            }
            $bat = Find-One $toolDir 'CodeSignTool.bat'
            $arguments = @('sign', "-username=$env:ESIGNER_USERNAME", "-password=$env:ESIGNER_PASSWORD",
                "-totp_secret=$env:ESIGNER_TOTP_SECRET", "-input_file_path=$file", '-override=true')
            if ($env:ESIGNER_CREDENTIAL_ID) { $arguments += "-credential_id=$env:ESIGNER_CREDENTIAL_ID" }
            Push-Location (Split-Path $bat)  # the tool looks for its bundled Java and config next to itself
            try { Invoke-Checked $bat $arguments } finally { Pop-Location }
        }
        'pfx' {
            $pfx = Join-Path $cache 'cert.pfx'
            if (-not (Test-Path $pfx)) { [IO.File]::WriteAllBytes($pfx, [Convert]::FromBase64String($env:WINDOWS_CERTIFICATE_PFX)) }
            Invoke-Checked (Get-SignTool) @('sign', '/fd', 'SHA256', '/tr', 'http://timestamp.digicert.com', '/td', 'SHA256',
                '/f', $pfx, '/p', "$env:WINDOWS_CERTIFICATE_PASSWORD", $file)
        }
    }
    $sig = Get-AuthenticodeSignature -FilePath $file
    if ($sig.Status -ne 'Valid') { throw "$file is not validly signed after signing: $($sig.Status) $($sig.StatusMessage)" }
    Write-Host "Signed by $($sig.SignerCertificate.Subject)"
}
