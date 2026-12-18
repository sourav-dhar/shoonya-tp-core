#!/bin/sh
# usage: m9_idle.sh <app module>
APP=$1
docker network create p02net >/dev/null 2>&1
docker rm -f p02redis p02worker >/dev/null 2>&1
docker run -d --rm --name p02redis --network p02net redis:7-alpine >/dev/null
sleep 2
docker run -d --rm --name p02worker --network p02net --memory 512m --memory-swap 512m -v "$(cd "$(dirname "$0")" && pwd)/hubio_app:/app:ro" -w /app p0-2-spike:local celery -A $APP worker -Q celery --concurrency=1 --loglevel=WARNING >/dev/null
sleep 25
echo "== $APP: processes inside the worker container (RSS MB)"
docker exec p02worker sh -c 'for p in /proc/[0-9]*; do pid=${p#/proc/}; rss=$(awk "/VmRSS/{print \$2}" $p/status 2>/dev/null); cmd=$(tr "\0" " " < $p/cmdline | cut -c1-70); [ -n "$rss" ] && echo "$pid $((rss/1024)) MB $cmd"; done'
echo "== docker stats (cgroup memory incl. page cache)"
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' p02worker
docker exec p02worker sh -c 'cat /sys/fs/cgroup/memory.current 2>/dev/null | awk "{printf \"cgroup memory.current %.0f MB\n\", \$1/1048576}"; grep -E "^(anon|file) " /sys/fs/cgroup/memory.stat'
docker rm -f p02worker p02redis >/dev/null 2>&1
