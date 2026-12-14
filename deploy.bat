@echo off
:: Family Agent Platform - deploy entry point.
:: Thin dispatcher to the per-unit deploy manager. Each stack (koko /
:: neuraltrader / volatilityhunter) deploys itself; no unit touches another.
::
::   deploy.bat                    -> deploy koko only (default, safe)
::   deploy.bat --unit neuraltrader
::   deploy.bat --unit all          -> each unit independently, in turn
::   deploy.bat --list
::   deploy.bat --unit koko --dry-run
::
:: DEPLOY_NEURALTRADER / DEPLOY_VOLATILITYHUNTER are deprecated - choose the
:: unit explicitly via --unit. DEPLOY_QA_MOCK=0 still skips the Koko QA gate.
python "%~dp0scripts\deploy_manager.py" %*
set "RC=%ERRORLEVEL%"
if %RC% NEQ 0 (
    echo [ERROR] Deploy failed with code %RC%
    :: Pause keeps a double-clicked console open; reads EOF instantly under automation.
    pause
)
exit /b %RC%
