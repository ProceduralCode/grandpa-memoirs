@echo off
rem Sign Claude in on this laptop, or switch it to a different account. Run
rem this when the app says Claude isn't signed in.
pushd "%~dp0"
echo.
echo ============================================================
echo   SIGN IN TO CLAUDE
echo ============================================================
echo.
rem Not "where py && (py ...) || python ...": that reruns the script with
rem python whenever it exits with an error
where py >nul 2>&1
if %errorlevel%==0 (
	py scripts\login_claude.py
) else (
	python scripts\login_claude.py
)
echo.
echo ============================================================
echo   When it says "Signed in as ..." above, you can close this
echo   window and go back to the app.
echo ============================================================
echo.
pause
popd
