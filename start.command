#!/bin/bash
# Double-click to start One Minute. The first start may take a minute.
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
PY=python3
if ! command -v ffmpeg >/dev/null; then
  [ -x .venv/bin/python ] || python3 -m venv .venv
  .venv/bin/python -c "import imageio_ffmpeg" 2>/dev/null || .venv/bin/pip install -q imageio-ffmpeg || { read -r; exit 1; }
  PY=.venv/bin/python
fi
(sleep 1.5; open "$URL" 2>/dev/null) &
exec "$PY" server.py
