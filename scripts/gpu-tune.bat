@echo off
rem gpu-tune.bat - reapply RTX 3060 tuning at logon (no MSI Afterburner)
rem ============================================================================
rem  BEFORE YOU REUSE THIS ON ANOTHER CARD: every number below is THIS 3060's.
rem  Replace --pl 187, --peak-mv 1081, --mhz 2050 and --mem-offset 700 with YOUR
rem  card's measured values (run undervolt_sweep.py, or gpu-tune.py status, first).
rem  Applying this card's voltage cap to a different card can OVERCLOCK it at that
rem  voltage and crash the driver. Also edit the PY / TOOL / LOG paths below.
rem ============================================================================
rem Config: power limit 187 W (NVML), then -8% voltage-cap undervolt:
rem   cap 993 mV (of 1081 mV peak ref), 2050 MHz at cap, memory +700 -> 8201 MHz
rem   target (~8001 MHz running; the card lands ~200 MHz below the offset target).
rem Order matters: clear NVML offsets + set PL first, then flatten the curve.
rem Needs admin for NVML calls - self-elevates if not already.
rem NOTE: --silent does exist in the tested release (1.0.11 --help: 'no output -
rem   and no message box - unless the run fails'), but is dropped here so every
rem   logon apply stays traceable in %LOG% and the script survives older releases.

net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting administrator rights...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs -Wait"
    exit /b
)

set "PY=C:\Users\ME\AppData\Local\Programs\Python\Python311\python.exe"
set "TOOL=C:\LocalAI\Hardware-Lab\simple-nvidia-undervolt.exe"
set "LOG=C:\Users\ME\Documents\Strata\Workspace\gpu-tune-boot.log"

"%PY%" "C:\Users\ME\Documents\Strata\Workspace\gpu-tune.py" apply --pl 187 >> "%LOG%" 2>&1
if not exist "%TOOL%" (
    echo ERROR: undervolt tool not found at "%TOOL%" - edit the TOOL path in this file. >> "%LOG%"
    exit /b 1
)
"%TOOL%" --mv-pct -8 --peak-mv 1081 --mhz 2050 --mem-offset 700 --no-persist >> "%LOG%" 2>&1
echo tool exit %errorlevel% >> "%LOG%"