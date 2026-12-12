$python=Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
$stage=Join-Path $PSScriptRoot 'stage.py'
& $python $stage park
if ($LASTEXITCODE) {throw 'Unable to stage siren scene'}
try {
$ErrorActionPreference='Stop'
$port=New-Object System.Net.Sockets.UdpClient
try {
    $port.Connect('127.0.0.1', 19816)
    $port.Client.ReceiveTimeout=3000
    $bytes=[Text.Encoding]::ASCII.GetBytes('siren')
    $null=$port.Send($bytes,$bytes.Length)
    $ep=[Net.IPEndPoint]::new([Net.IPAddress]::Loopback,0)
    [Text.Encoding]::ASCII.GetString($port.Receive([ref]$ep))
} catch {throw 'No reply. Check Connect-Local.ps1 in the first terminal.'} finally {$port.Dispose()}

Start-Sleep -Seconds 9
} finally { & $python $stage release }
