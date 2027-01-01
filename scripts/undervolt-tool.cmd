@echo off
rem undervolt-tool.cmd - wrapper for simple-nvidia-undervolt.exe
rem ============================================================================
rem  WHY: calling the exe directly from PowerShell can hang waiting on input.
rem  Invoke it through cmd instead. This wrapper forwards every argument to the
rem  tool and returns its exit code. Run it from an ELEVATED terminal, e.g.:
rem
rem     cmd /c scripts\undervolt-tool.cmd --mv 995 --mhz 2050 --mem-offset 700 --no-persist
rem     cmd /c scripts\undervolt-tool.cmd status
rem     cmd /c scripts\undervolt-tool.cmd clear
rem
rem  If you are not elevated the tool itself prompts for UAC. Declining the UAC
rem  prompt means the tuning was NOT applied - re-run and accept it.
rem  Edit TOOL below to your install path (or put the exe on PATH).
rem ============================================================================

set "TOOL=C:\LocalAI\Hardware-Lab\simple-nvidia-undervolt.exe"

if not exist "%TOOL%" (
    echo ERROR: simple-nvidia-undervolt not found at "%TOOL%".
    echo Edit the TOOL path in this file, or install the tool / add it to PATH.
    exit /b 1
)

"%TOOL%" %*
exit /b %errorlevel%