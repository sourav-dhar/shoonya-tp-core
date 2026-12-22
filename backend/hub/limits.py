"""How much may be imported (owner decision D6, design spec C.5).

* one import holds at most ``HUB_IMPORT_MAX_ROWS`` rows: 20,000, and a server can only lower it;
* an organisation imports at most ``HUB_IMPORT_DAILY_ROWS`` rows (100,000) in any 24 hours. The rows of a job count
  until 24 hours after it ended (none of them was saved later), and as long as it has not ended;
* an organisation has one import at a time (checks and previews of a repository are not imports).

Who the caller is does not matter: a superuser's import counts for the organisation that owns the dataset. Everything
is counted by the job's organisation, so deleting a dataset gives nothing back.
"""

import datetime

from django.conf import settings
from django.db.models import Q

from .models import HubImportJob

#: the most rows of one import, also the maximum in hub-contract.json
ROWS_PER_IMPORT = 20000
DEFAULT_ROWS = 1000
DAY = datetime.timedelta(hours=24)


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
