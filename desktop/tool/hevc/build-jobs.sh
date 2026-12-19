#!/usr/bin/env bash
# Linux and MSYS2 provide nproc. macOS exposes logical CPUs via sysctl.
jobs=$(nproc 2>/dev/null || sysctl -n hw.logicalcpu 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null)
[[ "$jobs" =~ ^[1-9][0-9]*$ ]] || jobs=1
echo "$jobs"
