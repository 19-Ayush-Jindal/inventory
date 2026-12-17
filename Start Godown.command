#!/bin/bash
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is needed. A window will ask to install Apple's command line tools - click Install, then open this file again."
  xcode-select --install 2>/dev/null
  read -p "Press Enter to close."
  exit 1
fi
python3 server.py
