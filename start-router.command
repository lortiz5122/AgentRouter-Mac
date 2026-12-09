#!/bin/zsh -l
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
cd "${0:A:h}" || exit 1
exec python3 bin/routerctl.py start
