@echo off
rem Manual rescue: kill a stuck backend that's holding port 8000.
rem launch.bat already does this automatically; this is a manual fallback
rem if anything ever feels weird.
pushd "%~dp0"
rem Not "where py && (py ...) || python ...": that reruns the script with
rem python whenever it exits with an error
where py >nul 2>&1
if %errorlevel%==0 (
	py scripts\cleanup_server.py
) else (
	python scripts\cleanup_server.py
)
echo.
pause
popd
