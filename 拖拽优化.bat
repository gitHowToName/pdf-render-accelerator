@echo off
setlocal
cd /d "%~dp0"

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
if "%~1"=="" (
    echo Usage: drag and drop PDF files or folders onto this .bat icon.
    echo Or run:  drag_optimize.bat "input.pdf" -o "out"
    pause
    exit /b 0
)
%PY% -m pdfspeedup.cli --skip-clean %*
echo.
pause
endlocal
