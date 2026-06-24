@echo off
REM Build KillerSpotsMask.dll for AviSynth+ (x64).
REM Run from "x64 Native Tools Command Prompt for VS 2022".
REM MSVC only — MinGW has a vtable layout incompatibility with AviSynth+.
cl /LD /EHsc /O2 KillerSpotsMask.cpp
