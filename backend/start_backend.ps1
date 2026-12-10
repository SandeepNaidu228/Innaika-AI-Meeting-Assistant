$ErrorActionPreference = 'Stop'
Start-Process -FilePath 'C:\Users\PreethamAReddy\AppData\Local\Programs\Python\Python311\python.exe' `
  -ArgumentList '-m','uvicorn','app.main:app','--host','0.0.0.0','--port','8000','--reload' `
  -WorkingDirectory 'C:\Users\PreethamAReddy\Downloads\ai-meeting-assistant\ai-meeting-assistant\backend' `
  -RedirectStandardOutput 'C:\Users\PreethamAReddy\Downloads\ai-meeting-assistant\ai-meeting-assistant\backend\backend.out' `
  -RedirectStandardError 'C:\Users\PreethamAReddy\Downloads\ai-meeting-assistant\ai-meeting-assistant\backend\backend.err' `
  -WindowStyle Hidden
Write-Output 'started'
