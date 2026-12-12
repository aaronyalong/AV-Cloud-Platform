$ErrorActionPreference='Stop'
$base='http://127.0.0.1:8000/api/v1/alerts'
$headers=@{'X-Tenant-Id'='t-acme'}
$alerts=(Invoke-RestMethod "${base}?vehicle_id=carla-01" -Headers $headers).alerts
foreach ($a in $alerts) {
 if ($a.vehicle_id -eq 'carla-01' -and $a.status -in 'ACTIVE','ACKNOWLEDGED' -and $a.scenario -in 'Collision with a stopped car','Emergency vehicle approaching','Parked vehicle break-in') {
  $body=@{version=$a.version;status='RESOLVED';note='Local CARLA rehearsal complete. Prerecorded audio illustration.'} | ConvertTo-Json
  Invoke-RestMethod "$base/$($a.alert_id)" -Headers $headers -Method Patch -ContentType 'application/json' -Body $body | Select-Object alert_type,status
 }
}
