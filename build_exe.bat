@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo   VRChat Fish^&Ships AutoFish Tool - 打包成單一 exe
echo ============================================================
echo.

REM 檢查 Python
where python >nul 2>nul
if errorlevel 1 (
    echo [錯誤] 找不到 python，請先安裝 Python 3.9+ 並勾選 Add to PATH。
    pause
    exit /b 1
)

echo [1/4] 安裝 / 更新相依套件...
python -m pip install --upgrade pip >nul 2>nul
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo [錯誤] 相依套件安裝失敗。
    pause
    exit /b 1
)

echo [2/4] 安裝 PyInstaller...
python -m pip install --upgrade pyinstaller
if errorlevel 1 (
    echo [錯誤] PyInstaller 安裝失敗。
    pause
    exit /b 1
)

echo [3/4] 開始打包（第一次約需 1-3 分鐘）...
python -m PyInstaller ^
  --noconfirm ^
  --clean ^
  --onefile ^
  --windowed ^
  --name "VRChat_AutoFish" ^
  --add-data "exclamation.png;." ^
  --hidden-import "win32gui" ^
  --hidden-import "win32process" ^
  --hidden-import "win32ui" ^
  --hidden-import "psutil" ^
  --hidden-import "mss" ^
  --hidden-import "pythonosc" ^
  --hidden-import "cv2" ^
  --collect-submodules "pythonosc" ^
  "n0VAFT4FNS.py"
if errorlevel 1 (
    echo [錯誤] 打包失敗。
    pause
    exit /b 1
)

echo [4/4] 複製範本與設定到輸出目錄...
if exist "dist\exclamation.png" del "dist\exclamation.png" >nul 2>nul
copy /y "exclamation.png" "dist\exclamation.png" >nul

echo.
echo ============================================================
echo   完成！產物在 dist\VRChat_AutoFish.exe
echo   這是單一檔案，複製到任何電腦都能直接執行，
echo   不需事先安裝 Python 或任何套件。
echo ============================================================
echo.
pause
