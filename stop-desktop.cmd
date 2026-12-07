@echo off
if not exist "%~dp0.local\." exit /b 1
type nul > "%~dp0.local\stop-desktop.request"
