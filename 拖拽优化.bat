@echo off
setlocal
cd /d "%~dp0"

for %%V in (3.15 3.14 3.13 3.12 3.11 3.10) do (
    py -%%V -c "import pikepdf,pymupdf,numpy,PIL,tkinterdnd2" >nul 2>nul && (
        set "PY=py -%%V"
        goto :found
    )
)
python -c "import pikepdf,pymupdf,numpy,PIL,tkinterdnd2" >nul 2>nul && (
    set "PY=python"
    goto :found
)
echo Dependencies not found. Run: pip install -r requirements.txt
pause
exit /b 1

:found
if "%~1"=="" (
    echo Usage: drag and drop PDF files or folders onto this file's icon.
    echo Or run this .bat with arguments: "input.pdf" -o "out"
    pause
    exit /b 0
)
%PY% -m pdfspeedup.cli --skip-clean %*
set "RC=%errorlevel%"
echo.
pause
endlocal & exit /b %RC%
