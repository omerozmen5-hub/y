@echo off
rem ===========================================================================
rem  ytauto kurulum baslaticisi (Windows). Bu dosyaya cift tiklayin.
rem  Python 3.10+, Git ve GitHub CLI'yi bulur; eksikse winget ile kurmayi
rem  teklif eder, sonra kurulum sihirbazini (scripts\kurulum.py) baslatir.
rem  Not: bu dosya CRLF satir sonlariyla saklanmalidir (.gitattributes) ve
rem  yalnizca ASCII karakterler icermelidir.
rem ===========================================================================
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
rem pushd also works when the folder is on a network share (cd /d does not).
cd /d "%~dp0" 2>nul
if errorlevel 1 pushd "%~dp0"
title ytauto kurulum
set "PYTHONUTF8=1"

echo.
echo   ytauto - otomatik YouTube kanali kurulumu
echo   =========================================
echo.

if exist "scripts\kurulum.py" goto :find_python
echo   scripts\kurulum.py bulunamadi.
echo   ZIP dosyasini once bir klasore cikarin: sag tik - Tumunu ayikla / Extract All.
echo   Sonra o klasordeki KURULUM.bat dosyasina cift tiklayin.
echo.
pause
exit /b 1

:find_python
set "PY="
set "NEED_PYTHON="
set "NEED_GIT="
set "NEED_GH="

rem 1. The Python launcher "py" starts the newest installed Python 3.
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if %ERRORLEVEL% EQU 0 set "PY=py -3"
if defined PY goto :check_tools

rem 2. "python" - this may be the Microsoft Store stub, which fails this check.
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if %ERRORLEVEL% EQU 0 set "PY=python"
if defined PY goto :check_tools
set "NEED_PYTHON=1"

:check_tools
where git >nul 2>&1
if %ERRORLEVEL% NEQ 0 set "NEED_GIT=1"
where gh >nul 2>&1
if %ERRORLEVEL% NEQ 0 set "NEED_GH=1"

if defined NEED_PYTHON goto :missing
if defined NEED_GIT goto :missing
if defined NEED_GH goto :missing
goto :run_wizard

:missing
echo   Kurulum icin su programlar gerekli ama bu bilgisayarda bulunamadi:
if defined NEED_PYTHON echo     - Python 3.10 veya daha yenisi
if defined NEED_GIT echo     - Git
if defined NEED_GH echo     - GitHub CLI - gh
echo.
where winget >nul 2>&1
if %ERRORLEVEL% NEQ 0 goto :manual_install

choice /C EH /N /M "  Bunlari simdi otomatik kurayim mi? E = Evet, H = Hayir: "
if errorlevel 2 goto :manual_install
echo.
echo   Windows izin isterse - Bu uygulamanin cihazinizda degisiklik yapmasina
echo   izin veriyor musunuz? - sorusuna Evet deyin.

if not defined NEED_PYTHON goto :install_git
echo.
echo   Python kuruluyor...
winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements

:install_git
if not defined NEED_GIT goto :install_gh
echo.
echo   Git kuruluyor...
winget install -e --id Git.Git --accept-source-agreements --accept-package-agreements

:install_gh
if not defined NEED_GH goto :installed
echo.
echo   GitHub CLI kuruluyor...
winget install -e --id GitHub.cli --accept-source-agreements --accept-package-agreements

:installed
echo.
echo   Kurulum adimlari bitti. Yeni programlarin bulunabilmesi icin
echo   BU PENCEREYI KAPATIN ve KURULUM.bat dosyasina TEKRAR cift tiklayin.
echo   Yine bulunamazsa bilgisayari yeniden baslatip tekrar deneyin.
echo   Bir hata mesaji gorduyseniz asagidaki baglantilardan elle kurabilirsiniz.
echo.
goto :links

:manual_install
echo   Lutfen eksik programlari asagidaki adreslerden kurun, sonra bu pencereyi
echo   kapatip KURULUM.bat dosyasina tekrar cift tiklayin.
echo.

:links
if defined NEED_PYTHON echo     Python: https://www.python.org/downloads/
if defined NEED_PYTHON echo             Kurulumun ilk ekraninda "Add python.exe to PATH" kutusunu isaretleyin.
if defined NEED_GIT echo     Git: https://git-scm.com/download/win
if defined NEED_GH echo     GitHub CLI: https://cli.github.com
echo.
pause
exit /b 1

:run_wizard
%PY% scripts\kurulum.py %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" echo   Kurulum sihirbazi bitti.
if not "%RC%"=="0" echo   Kurulum tamamlanmadi - hata kodu %RC%. Yukaridaki mesaji okuyun.
pause
exit /b %RC%
