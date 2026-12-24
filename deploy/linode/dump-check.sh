#!/bin/bash
# Sourced by restore.sh and restore-test.sh, before anything is loaded.
#
# check_dump <dump.sql.gz>: prints the size of the unpacked dump in bytes, or says why it will not be loaded and fails.
# Refused:
#   - a dump that names databases or roles, or has psql commands (pg_dump --create, pg_dumpall): its \connect leads psql
#     out of the database it is meant for, and it drops and creates the LIVE one;
#   - a dump that was cut short: psql loads it and says nothing, so pg_dump's closing line must be there.
# Rows (between COPY ... FROM stdin and \.) are data and are not read as statements. This catches the wrong kind of
# dump; it is no defence against a file made to do harm, so load only your own backups.
check_dump() {
  local dump="$1" found bad complete bytes
  gzip -t "$dump" || { echo "not a complete gzip file: $dump" >&2; return 1; }
  found="$(gunzip -c "$dump" | LC_ALL=C awk '
    { bytes += length($0) + 1 }
    rows { if ($0 == "\\.") rows = 0; next }
    /^COPY .* FROM stdin;$/ { rows = 1; next }
    /^[[:space:]]*\\/ && !/^\\(restrict|unrestrict) / { bad++; next }
    toupper($0) ~ /^[[:space:]]*(DROP|CREATE|ALTER)[[:space:]]+(DATABASE|ROLE|TABLESPACE)[[:space:]]/ { bad++ }
    $0 == "-- PostgreSQL database dump complete" { complete = 1 }
    END { printf "%d %d %.0f\n", bad, (complete && !rows), bytes }')" || return 1
  read -r bad complete bytes <<<"$found"
  if [ "$bad" != 0 ]; then
    echo "this dump reaches outside the database it is loaded into ($bad lines such as \\connect or DROP DATABASE:" \
      "pg_dump --create or pg_dumpall). Make it with pg_dump --clean --if-exists --no-owner, as backup.sh does: $dump" >&2
    return 1
  fi
  [ "$complete" = 1 ] || { echo "the dump does not end as a pg_dump does (cut short?): $dump" >&2; return 1; }
  echo "$bytes"
}
