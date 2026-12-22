@echo off
setlocal
cd /d "%~dp0"
title PDF Speedup Tool

for %%V in (3.14 3.13 3.12 3.11 3.10) do (
    py -%%V -c "import pikepdf,pymupdf,numpy,PIL,tkinterdnd2" >nul 2>nul
    if not errorlevel 1 (
        set "PY=py -%%V"
        goto :found
    )
)
python -c "import pikepdf,pymupdf,numpy,PIL,tkinterdnd2" >nul 2>nul
if not errorlevel 1 (
    set "PY=python"
    goto :found
)
echo Dependencies not found. Run: pip install -r requirements.txt
pause
exit /b 1

:found
echo Using Python: %PY%
%PY% -m pdfspeedup.gui
if errorlevel 1 pause
endlocal
