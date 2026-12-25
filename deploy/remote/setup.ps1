# Run in PowerShell as the intended SSH user. Windows administrators must elevate.
param([Parameter(Mandatory)][string]$Token)
$ErrorActionPreference = 'Stop'
$endpoint = 'https://wendy.monster/api/ssh'
function Invoke-WendyPairing([string]$Operation, [string]$Payload) {
    $params = @{
        Uri = "$endpoint/$Operation"
        Method = 'Post'
        ContentType = 'text/plain'
        Body = [Text.Encoding]::UTF8.GetBytes($Payload)
        TimeoutSec = 48
        MaximumRedirection = 0
        UseBasicParsing = $true
    }
    $response = Invoke-WebRequest @params
    return $response.Content.Trim()
}
if ((Get-Service -Name sshd -ErrorAction SilentlyContinue).Status -ne 'Running') {
    throw 'OpenSSH Server is not running. Start it first, then retry.'
}
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
$admin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
# A filtered UAC token omits deny-only group SIDs from WindowsIdentity.Groups.
if (-not $admin) {
    $groups = & "$env:SystemRoot\System32\whoami.exe" /groups /fo csv /nh
    if ($LASTEXITCODE -ne 0) { throw 'Could not check Windows account permissions.' }
    if ($groups -match '"S-1-5-32-544"') {
        throw 'Reopen PowerShell with Run as administrator under the same account and paste this command again.'
    }
}
$serverKey = Join-Path $env:ProgramData 'ssh\ssh_host_ed25519_key.pub'
$parts = (Get-Content -LiteralPath $serverKey -Raw).Trim() -split '\s+'
if ($parts[0] -cne 'ssh-ed25519' -or $parts[1] -cnotmatch '^[A-Za-z0-9+/]{68}$') {
    throw 'Missing public Ed25519 server key.'
}
if ($admin) {
    $file = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
    Write-Host 'This Windows SSH configuration uses a shared administrators key file.'
} else {
    $file = Join-Path $HOME '.ssh\authorized_keys'
}
$dir = Split-Path -Parent $file
foreach ($entry in @($dir,$file)) {
    if ((Test-Path -LiteralPath $entry) -and ((Get-Item -Force -LiteralPath $entry).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Linked SSH paths require manual setup.'
    }
}
$machine = $env:COMPUTERNAME
$tailscale = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
if (Test-Path -LiteralPath $tailscale) {
    $ip = & $tailscale ip -4 2>$null | Select-Object -First 1
    if ($ip -match '^100\.\d+\.\d+\.\d+$') { $machine = $ip }
}
Write-Host "Requesting Wendy access for $env:USERNAME on $machine"
$payload = @($Token,$env:USERNAME,$machine,$parts[0],$parts[1]) -join "`n"
$response = Invoke-WendyPairing 'prepare' $payload
if ($response.StartsWith('ERROR ')) { throw $response }
$receipt,$public = $response -split '\r?\n'
if ($receipt -cnotmatch '^[0-9a-f]{64}$' -or $public -isnot [string] -or
    $public -cnotmatch '^ssh-ed25519 [A-Za-z0-9+/]{68} wendy-s-[0-9a-f]{10}$') {
    throw 'Invalid setup response.'
}
[void][IO.Directory]::CreateDirectory($dir)
$existed = [IO.File]::Exists($file)
if (-not $existed) { [IO.File]::Open($file, 'CreateNew', 'Write').Dispose() }
if ($admin) {
    if (-not $existed) {
        & "$env:SystemRoot\System32\icacls.exe" $file '/inheritance:r' '/grant:r' '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Cannot secure the administrators key file.' }
    }
    $acl = Get-Acl -LiteralPath $file
    foreach ($rule in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin @('S-1-5-32-544','S-1-5-18')) {
            throw 'Unexpected permissions on the administrators key file. Check it before retrying.'
        }
    }
}
$before = [IO.File]::ReadAllBytes($file)
$after = [byte[]]($before + [Text.Encoding]::ASCII.GetBytes("`r`n$public`r`n"))
[IO.File]::AppendAllText($file, "`r`n$public`r`n", [Text.Encoding]::ASCII)
$confirmed = $false
try {
    try { $answer = Invoke-WendyPairing 'finish' $receipt }
    catch { $answer = Invoke-WendyPairing 'finish' $receipt }
    if ($answer -cne 'OK') {
        if ($answer.StartsWith('ERROR ')) { throw $answer }
        throw 'Unexpected SSH verification response.'
    }
    $confirmed = $true
    Write-Host 'Connected. Wendy will continue in chat.'
} finally {
    if (-not $confirmed) {
        if ([Linq.Enumerable]::SequenceEqual([IO.File]::ReadAllBytes($file), $after)) {
            [IO.File]::WriteAllBytes($file, $before)
        } else {
            Write-Warning "SSH key file changed during setup. Remove this entry manually: $public"
        }
    }
}
