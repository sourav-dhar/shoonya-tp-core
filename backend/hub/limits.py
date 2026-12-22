"""How much may be imported (owner decision D6, design spec C.5).

* one import holds at most ``HUB_IMPORT_MAX_ROWS`` rows: 20,000, and a server can only lower it;
* an organisation imports at most ``HUB_IMPORT_DAILY_ROWS`` rows (100,000) in any 24 hours. The rows of a job count
  until 24 hours after it ended (none of them was saved later), and as long as it has not ended;
* an organisation has one import at a time (checks and previews of a repository are not imports);
* and asks for at most ``DAILY_IMPORTS`` of them in any 24 hours, whatever they save: one whose filters keep nothing
  uses no rows, but holds hub-io's only worker for as long as it searches.

Checks and previews of a repository are not imports and have caps of their own: an organisation has at most
``OPEN_CHECKS`` unfinished ones and asks for at most ``DAILY_CHECKS`` in 24 hours.

Who the caller is does not matter: a superuser's import counts for the organisation that owns the dataset. Everything
is counted by the job's organisation, so deleting a dataset gives nothing back.
"""

import datetime

from django.conf import settings
from django.db import connection
from django.db.models import Q

from .models import HubImportJob

#: the most rows of one import, also the maximum in hub-contract.json
ROWS_PER_IMPORT = 20000
DEFAULT_ROWS = 1000
DAY = datetime.timedelta(hours=24)
OPEN_CHECKS = 20
DAILY_CHECKS = 200
#: near de-duplication keeps the fingerprint of every record of the dataset in memory (about 0.4 GB for a million,
#: measured in the review of pull request 41), so it is only offered up to this many records
NEAR_DEDUP_MAX_ROWS = 200000
#: and a running import compares with no more than this many, the newest ones: its own rows come on top
NEAR_INDEX_MAX_ROWS = NEAR_DEDUP_MAX_ROWS + ROWS_PER_IMPORT
DAILY_IMPORTS = 20
#: the first key of the advisory locks of this module; the second is the organisation
CHECKS_LOCK = 0x68756231
IMPORTS_LOCK = 0x68756232


def max_rows():
    return min(settings.HUB_IMPORT_MAX_ROWS, ROWS_PER_IMPORT)


def default_rows():
    return min(DEFAULT_ROWS, max_rows())


def has_active_import(organization_id):
    return HubImportJob.objects.filter(
        organization_id=organization_id,
        kind=HubImportJob.IMPORT,
        state__in=HubImportJob.ACTIVE_STATES,
    ).exists()


def over_daily_limit(organization_id, rows, now):
    """None when ``rows`` more fit into the last 24 hours, else ``(rows left, when they will fit)``; the time is None
    when they never will."""
    rows_of = HubImportJob.objects.filter(
        Q(finished_at__isnull=True) | Q(finished_at__gt=now - DAY),
        organization_id=organization_id,
        kind=HubImportJob.IMPORT,
        rows_accepted__gt=0,
    ).values_list("finished_at", "rows_accepted")
    # (when the rows stop counting from, how many): a job that has not ended counts from now at the earliest
    counted = sorted(
        (finished_at or now, accepted) for finished_at, accepted in rows_of
    )
    used = sum(accepted for _, accepted in counted)
    limit = settings.HUB_IMPORT_DAILY_ROWS
    if used + rows <= limit:
        return None
    left = max(limit - used, 0)
    for ended_at, accepted in counted:
        used -= accepted
        if used + rows <= limit:
            return left, ended_at + DAY
    return left, None


def over_import_count(organization_id, now):
    """None when one more import may be asked for, else when the next one may. Call it in the transaction that saves
    the job, as ``over_check_limit``."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [IMPORTS_LOCK, organization_id])
    asked = (
        HubImportJob.objects.filter(
            organization_id=organization_id, kind=HubImportJob.IMPORT, created_at__gt=now - DAY
        )
        .order_by("-created_at")
        .values_list("created_at", flat=True)
    )
    # the oldest of the newest DAILY_IMPORTS: when it leaves the window there is room again
    last = list(asked[DAILY_IMPORTS - 1 : DAILY_IMPORTS])
    return last[0] + DAY if last else None


def over_check_limit(organization_id, now):
    """Why one more check or preview may not be asked for, or None. Call it in the transaction that saves the job:
    requests of one organisation take turns here until that transaction ends, so simultaneous ones cannot all pass."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [CHECKS_LOCK, organization_id])
    checks = HubImportJob.objects.filter(
        organization_id=organization_id, kind__in=(HubImportJob.INSPECT, HubImportJob.PREVIEW)
    )
    if checks.filter(state__in=HubImportJob.ACTIVE_STATES).count() >= OPEN_CHECKS:
        return "Your organisation has too many unfinished checks and previews. Wait for them to finish."
    if checks.filter(created_at__gt=now - DAY).count() >= DAILY_CHECKS:
        return "The daily limit of checks and previews of your organisation is reached."
    return None
