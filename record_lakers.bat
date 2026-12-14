@echo off
REM Lakers Game Recorder - nightly entry point (called by Task Scheduler).
REM Self-updates record_lakers.py from GitHub first, then runs it.
cd /d C:\LakersRecorder
powershell -NoProfile -Command "try { Invoke-WebRequest 'https://raw.githubusercontent.com/kiranpeace/lakers-recorder/main/record_lakers.py' -OutFile 'record_lakers.py.new' -TimeoutSec 30; if ((Get-Item 'record_lakers.py.new').Length -gt 1000) { Move-Item -Force 'record_lakers.py.new' 'record_lakers.py' } } catch { }"
python record_lakers.py %*
