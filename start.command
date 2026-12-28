#!/bin/bash
# Double-click to start One Minute. The first start may take a few minutes.
cd "$(dirname "$0")" || exit 1
URL="http://127.0.0.1:${PORT:-8632}"
# If the app is already running, leave it alone and just show it.
if curl -s -o /dev/null --max-time 3 --noproxy 127.0.0.1 "$URL/"; then
  echo "One Minute is already running at $URL"; open "$URL" 2>/dev/null; exit 0
fi
# A new version waits in the "update" folder until the app is started again.
if [ -f update/server.py ] && [ -f update/index.html ]; then
  mkdir -p previous-version && cp server.py index.html previous-version/ &&
    mv -f update/* . && rmdir update && echo "Installed the new version."
fi
if ! command -v python3 >/dev/null; then
  echo "Python 3 is missing. Install it from python.org, then start again."; read -r; exit 1
fi
# Packages for subtitles and cover pictures, kept inside this folder. Without them the rest still works.
if ! cmp -s requirements.txt .venv/installed.txt || ! .venv/bin/python -c "" 2>/dev/null; then
  echo "Getting the parts needed for subtitles and cover pictures. This takes a few minutes, once..."
  if python3 -m venv --clear .venv && .venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt; then
    cp requirements.txt .venv/installed.txt
  else
    echo "Could not get them all. The app still starts, and tries again next time."
  fi
fi
PY=python3
.venv/bin/python -c "" 2>/dev/null && PY=.venv/bin/python
(sleep 1.5; open "$URL" 2>/dev/null) &
exec "$PY" server.py
