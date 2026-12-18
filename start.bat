@echo off
chcp 65001 >nul
rem ============================================================
rem  kindle2pdf  ダブルクリック起動ランチャー (Windows)
rem  このファイルをダブルクリックするだけでアプリが起動します。
rem  初回のみ必要なパッケージを自動インストールします。
rem ============================================================
cd /d "%~dp0"
title kindle2pdf

rem --- Python を探す (py ランチャー優先) ---
where py >nul 2>nul && (set "PY=py") || (set "PY=python")

%PY% --version >nul 2>nul
if errorlevel 1 (
  echo.
  echo [エラー] Python が見つかりませんでした。
  echo   https://www.python.org/downloads/ からインストールし、
  echo   最初の画面で "Add python.exe to PATH" に必ずチェックを入れてください。
  echo.
  pause
  exit /b 1
)

rem --- 必要パッケージの有無を確認し、無ければインストール ---
%PY% -c "import numpy, PIL, img2pdf, mss, pyautogui" >nul 2>nul
if errorlevel 1 (
  echo.
  echo 初回セットアップ中: 必要なパッケージをインストールします。少しお待ちください...
  echo.
  %PY% -m pip install -r requirements.txt
  if errorlevel 1 (
    echo.
    echo [エラー] パッケージのインストールに失敗しました。上の表示を確認してください。
    pause
    exit /b 1
  )
)

rem --- アプリ起動 (GUI) ---
%PY% -m kindle2pdf
if errorlevel 1 (
  echo.
  echo アプリが異常終了しました。上のエラー表示を確認してください。
  pause
)
