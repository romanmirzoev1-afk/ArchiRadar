@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Python environment not found. See docs\AI_WEB_PARSER.md.
    pause
    popd
    exit /b 1
)
if not defined PLAYWRIGHT_BROWSERS_PATH if exist ".venv\browsers" set "PLAYWRIGHT_BROWSERS_PATH=%CD%\.venv\browsers"
".venv\Scripts\python.exe" -X utf8 -m ai_web_parser --menu
set "parser_exit=%errorlevel%"
pause
popd
exit /b %parser_exit%
