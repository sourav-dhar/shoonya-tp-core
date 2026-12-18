#!/bin/sh
# Celery interop check for the hub-io idea (spec C.2): a Python 3.7 / Celery 5.2.2 process (the Django image) sends a
# named task to a Python 3.12 / Celery 5.7 worker, and the other way round, through one Redis broker, no result backend.
# Needs the images shoonya-test:latest (docker compose -f docker-compose-test.yml build web) and p0-2-spike:local (Dockerfile here).
HERE=$(cd "$(dirname "$0")" && pwd)
docker network create p02net >/dev/null 2>&1
docker rm -f p02redis p02worker p02old >/dev/null 2>&1
docker run -d --rm --name p02redis --network p02net redis:7-alpine >/dev/null
sleep 2
docker run -d --rm --name p02worker --network p02net -v "$HERE/hubio_app:/app:ro" -w /app p0-2-spike:local \
  celery -A app_lazy worker -Q hubio --concurrency=1 --loglevel=INFO >/dev/null
sleep 12
echo "== Python 3.7 / Celery 5.2.2 sender -> Python 3.12 / Celery 5.7 worker (queue hubio)"
docker run --rm --network p02net shoonya-test:latest python -c "
from celery import Celery
print(Celery(broker='redis://p02redis:6379/0').send_task('app_lazy.ping', queue='hubio').id)"
sleep 4
docker logs p02worker 2>&1 | grep -E "succeeded|ERROR|Unregistered|Traceback"
echo "== Python 3.12 / Celery 5.7 sender -> Python 3.7 / Celery 5.2.2 worker (queue default)"
docker run -d --rm --name p02old --network p02net shoonya-test:latest python -c "
from celery import Celery
a = Celery('probe', broker='redis://p02redis:6379/0')
@a.task(name='hub.tasks.ping')
def ping(x): return x
a.worker_main(['worker', '-Q', 'default', '--concurrency=1', '--loglevel=INFO'])" >/dev/null
sleep 10
docker run --rm --network p02net p0-2-spike:local python -c "
from celery import Celery
print(Celery(broker='redis://p02redis:6379/0').send_task('hub.tasks.ping', queue='default', args=['from-hubio']).id)"
sleep 4
docker logs p02old 2>&1 | grep -E "succeeded|ERROR|Unregistered|Traceback"
docker rm -f p02worker p02old p02redis >/dev/null 2>&1
