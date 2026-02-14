@echo off
title Sage Bot - Discord Bridge
cd /d "C:\Users\John\Desktop\Remote"

:start
echo ========================================
echo Starting Sage Bot...
echo Time: %date% %time%
echo ========================================
echo.

python sage.py

echo.
echo ========================================
echo Sage Bot stopped unexpectedly!
echo Time: %date% %time%
echo Restarting in 5 seconds...
echo Press Ctrl+C to cancel
echo ========================================
timeout /t 5 /nobreak

goto start
