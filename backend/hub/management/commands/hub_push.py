"""Push a built export to its private Hugging Face repository from the command line.

    python manage.py hub_push 12 --as-user 1

It does what the push route of card P5-3b will do, with the same checks (``hub.export_push.request_push``), as the
given account: an organisation owner or Admin of the export's organisation. The repository stays private. The hub
worker (``celery-hub``) and hub-io must be running, hub-io with its write token.
"""

import time

from django.core.management.base import BaseCommand, CommandError

from hub import export_push
from hub.models import HubExportJob
from users.models import User

POLL_SECONDS = 1


class Command(BaseCommand):
    help = "Push a built export into its private Hugging Face repository."

    def add_arguments(self, parser):
        parser.add_argument("export", type=int, help="id of a built export")
        parser.add_argument("--as-user", type=int, required=True, help="id of an organisation owner or Admin")
        parser.add_argument("--timeout", type=int, default=1800, help="seconds to wait for the answer")

    def handle(self, *args, **options):
        user = User.objects.filter(pk=options["as_user"]).first()
        if user is None:
            raise CommandError("There is no such user.")
        try:
            export_push.request_push(options["export"], user)
        except export_push.PushRefused as error:
            raise CommandError(str(error))
        deadline = time.monotonic() + options["timeout"]
        while True:
            job = HubExportJob.objects.select_related("target").get(pk=options["export"])
            if job.state != HubExportJob.PUSHING:
                break
            if time.monotonic() > deadline:
                raise CommandError("No answer yet. The push goes on: look at the export again later.")
            time.sleep(POLL_SECONDS)
        if job.state != HubExportJob.PUSHED:
            raise CommandError(job.error_message)
        self.stdout.write(
            "Pushed to the private repository %s: commit %s, tag %s."
            % (job.target.repo_id, job.commit_sha, export_push.TAG % job.version)
        )
