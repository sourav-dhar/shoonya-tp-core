#!/bin/sh
# The whole way of an import on the throwaway test stack, with only Hugging Face made up: the Django routes, hub-io's
# Redis, a hub-io worker (hubio/tests/fake_hub_worker.py), `celery -A hub.worker`, Postgres, and DocumentRecords at the
# end. Also: the `hub_import` command, an import of raw files of a dataset without a viewer, a killed worker whose job
# is resumed, and a cancel.
#
# Then an export of the imported records: built by celery-hub and pushed by hub-io into a made-up private repository
# (`manage.py hub_push`), with a made-up write token.
#
#   sh scripts/ci/hub_roundtrip.sh            # from the repository root; `down -v` afterwards is the caller's job
#
# COMPOSE overrides the compose command (another project name or extra files).
set -eu
# the namespace of the made-up repositories, for Django and hub-io alike
export HUB_EXPORT_NAMESPACES=test-space
COMPOSE=${COMPOSE:-docker compose -f docker-compose-test.yml}
worker=

step() { $COMPOSE run --rm -T web python /usr/src/scripts/ci/hub_roundtrip.py "$@"; }

start_hubio() { # environment settings for the made-up worker
    worker=$($COMPOSE run -d -T "$@" hubio python tests/fake_hub_worker.py | tail -n 1)
}

stop_hubio() {
    docker kill "$worker" >/dev/null
    docker rm "$worker" >/dev/null
    worker=
}

finish() {
    status=$?
    if [ "$status" != 0 ]; then
        echo "--- hub-io (made-up Hugging Face) ---"
        [ -z "$worker" ] || docker logs --tail 60 "$worker" 2>&1 || true
        echo "--- celery-hub ---"
        $COMPOSE logs --tail 60 celery-hub || true
    fi
    [ -z "$worker" ] || stop_hubio
    exit "$status"
}
trap finish EXIT

$COMPOSE up -d --wait db redis hubredis
$COMPOSE run --rm -T web python manage.py migrate --noinput -v 0
$COMPOSE up -d celery-hub

start_hubio -e FAKE_HANG_AT=700
ids=$(step prepare_command | tail -n 1)
owner=${ids% *}
dataset=${ids#* }
# one block of 100 (not the default for so few rows): hub-io is still the one that hangs from row 700 on
$COMPOSE run --rm -T web python manage.py hub_import --as-user "$owner" --dataset "$dataset" --repo fake/kokborok \
    --config trp_Latn --split train --rows 50 --block-size 100 --seed 7 --language Kokborok \
    --text-column translation_trp --external-id-column id --accept-license --timeout 90
step command_done

# a dataset the viewer cannot show: the same command, with data files instead of a config and split
files_dataset=$(step prepare_files | tail -n 1)
$COMPOSE run --rm -T web python manage.py hub_import --as-user "$owner" --dataset "$files_dataset" \
    --repo fake/rawfiles --files data/first.jsonl data/second.csv.gz data/third.parquet --rows 1000 --language Kokborok \
    --text-column translation_trp --external-id-column id --column translation_en=english --accept-license --timeout 90
step files_done

# a sample of a Parquet file: only its ranges are downloaded, its rows are picked by number
sample_dataset=$(step prepare_sample | tail -n 1)
$COMPOSE run --rm -T web python manage.py hub_import --as-user "$owner" --dataset "$sample_dataset" \
    --repo fake/rawfiles --files data/third.parquet --mode spread --block-size 10 --rows 30 --language Kokborok \
    --text-column translation_trp --external-id-column id --accept-license --timeout 90
step sample_done

step start_resume
stop_hubio
start_hubio -e FAKE_PACE_SECONDS=0.2
step finish_resume
# rows of the chunk that was saved before the kill are not read again
if docker logs "$worker" 2>&1 | grep -E 'rows offset=(0|100|200|300|400) length=100'; then
    echo "the resumed job read saved rows again" >&2
    exit 1
fi
stop_hubio

start_hubio -e FAKE_PACE_SECONDS=1
step cancel
stop_hubio

# an export of the records hub_import saved, pushed into a made-up private repository
start_hubio -e HUB_WRITE_TOKEN=made-up-write-token-for-the-round-trip -e HUB_EXPORT_NAMESPACES=test-space
ids=$(step build_export | tail -n 1)
exporter=${ids% *}
export_id=${ids#* }
$COMPOSE run --rm -T web python manage.py hub_push "$export_id" --as-user "$exporter" --timeout 120
step export_done
echo "hub round trip: ok"
