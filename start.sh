#!/bin/bash
# Start the auto-DJ helper (if it isn't running already) and open the page.
#   ./start.sh        start and open http://localhost:8765
#   ./start.sh stop   stop the helper
# The helper keeps running after you close the terminal; its log is helper/helper.log.
cd "$(dirname "$0")"
PORT=8765 URL=http://localhost:8765

if [ "$1" = stop ]; then
  pid=$(lsof -ti tcp:$PORT -sTCP:LISTEN)
  [ -n "$pid" ] && kill $pid && echo "Helper stopped." || echo "Helper wasn't running."
  exit
fi

if curl -s -o /dev/null $URL; then
  echo "Helper already running."
else
  echo "Starting the helper…"
  nohup helper/.venv/bin/uvicorn server:app --app-dir helper --port $PORT >> helper/helper.log 2>&1 &
  for _ in $(seq 1 120); do curl -s -o /dev/null $URL && break; sleep 0.5; done
  curl -s -o /dev/null $URL || { echo "Helper didn't start; see helper/helper.log"; exit 1; }
  echo "Helper running."
fi
open $URL
