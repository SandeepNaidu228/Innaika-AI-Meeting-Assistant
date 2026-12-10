$ErrorActionPreference = 'Stop'
Start-Process -FilePath 'npm.cmd' `
  -ArgumentList 'run','dev' `
  -WorkingDirectory 'C:\Users\PreethamAReddy\Downloads\ai-meeting-assistant\ai-meeting-assistant\frontend' `
  -RedirectStandardOutput 'C:\Users\PreethamAReddy\Downloads\ai-meeting-assistant\ai-meeting-assistant\frontend\frontend.out' `
  -RedirectStandardError 'C:\Users\PreethamAReddy\Downloads\ai-meeting-assistant\ai-meeting-assistant\frontend\frontend.err' `
  -WindowStyle Hidden
Write-Output 'started'
