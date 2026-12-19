import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from dataset.models import DatasetInstance, DocumentRecord
from projects.annotation_schema import presets
from projects.annotation_schema.demo_rows import demo_rows
from projects.label_config_source import CUSTOM_PROJECT_TYPE, publish_schema_version
from projects.models import FULL, Project
from projects.tasks import create_parameters_for_task_creation
from tasks.models import Task
from users.models import User
from workspaces.models import Workspace

#: the values of the ENV setting the demo accepts
ALLOWED_ENVS = ("dev", "ci")

#: the title of a project is at most 100 characters (``Project.title``)
MAX_NAME = 100


class Command(BaseCommand):
    """Create a demo of a custom-questions project on a LOCAL stack: a dataset of 20 made-up records, a project built
    from a preset, the tasks, and an annotator. Open the printed page and press "Start labelling".

        python manage.py pipeline_demo --preset web_text_keep_drop

    Without ``--workspace`` the oldest workspace is used; without ``--annotator`` the first organisation owner (else
    the first Admin) of that workspace's organisation. Refuses a second run with the same name, and refuses to run at
    all on a server that has ``PROD_SECURITY`` set (the live one) unless ``--allow-prod`` is given. Runs in-process (no
    HTTP, no queue): everything is created in one transaction or not at all."""

    help = "Create a demo custom-questions project with made-up records from a preset (local stack)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--preset", help="preset id: " + ", ".join(presets.preset_ids())
        )
        parser.add_argument(
            "--workspace", type=int, help="workspace id (default: the oldest)"
        )
        parser.add_argument(
            "--annotator",
            type=int,
            help="user id (default: the first organisation owner)",
        )
        parser.add_argument(
            "--name",
            help='project and dataset name (default: "Pipeline demo: <preset>")',
        )
        parser.add_argument(
            "--allow-prod",
            action="store_true",
            help="run although PROD_SECURITY is set (never do this on the live server)",
        )

    def handle(self, *args, **options):
        if getattr(settings, "PROD_SECURITY", False) and not options["allow_prod"]:
            raise CommandError(
                "This server has PROD_SECURITY set: the demo makes made-up data and is for a local stack. "
                "Use --allow-prod only if you really mean it."
            )
        if os.getenv("ENV") not in ALLOWED_ENVS and not options["allow_prod"]:
            raise CommandError(
                "The demo runs only where ENV is dev or ci (this is a second guard next to PROD_SECURITY: a live "
                "server that forgot one of the two settings is still refused). Use --allow-prod only if you "
                "really mean it."
            )
        preset_id = options["preset"]
        if preset_id not in presets.preset_ids():
            raise CommandError(
                "Give --preset with one of: " + ", ".join(presets.preset_ids())
            )
        schema = presets.preset_schema(preset_id)
        name = (
            options["name"]
            if options["name"] is not None
            else "Pipeline demo: %s" % preset_id
        )
        if not name.strip() or len(name) > MAX_NAME:
            raise CommandError("The name must have 1 to %d characters." % MAX_NAME)

        workspace = self.workspace(options["workspace"])
        organisation = workspace.organization
        annotator = self.annotator(options["annotator"], organisation)
        if (
            Project.objects.filter(title=name, organization_id=organisation).exists()
            or DatasetInstance.objects.filter(
                instance_name=name, organisation_id=organisation
            ).exists()
        ):
            raise CommandError(
                'A project or dataset called "%s" exists already: give another --name.'
                % name
            )

        with transaction.atomic():
            dataset = DatasetInstance.objects.create(
                instance_name=name,
                instance_description="Made-up records for the demo of custom questions (preset %s)."
                % preset_id,
                organisation_id=organisation,
                dataset_type="DocumentRecord",
            )
            dataset.users.add(annotator)
            for number, (language, fields) in enumerate(demo_rows(preset_id), start=1):
                DocumentRecord.objects.create(
                    instance_id=dataset,
                    language=language,
                    external_id="demo-%d" % number,
                    fields_json=fields,
                    source_json={"kind": "demo", "preset": preset_id},
                )
            project = Project.objects.create(
                title=name,
                description=schema.title,
                created_by=annotator,
                organization_id=organisation,
                workspace_id=workspace,
                project_type=CUSTOM_PROJECT_TYPE,
                project_mode="Annotation",
                sampling_mode=FULL,
                required_annotators_per_task=1,
                is_published=True,
                published_at=timezone.now(),
            )
            project.dataset_id.add(dataset)
            project.annotators.add(annotator)
            publish_schema_version(project, schema, annotator, preset_id=preset_id)
            # what the queue worker does after a project is created, run here so the command needs no worker
            create_parameters_for_task_creation(
                project_type=CUSTOM_PROJECT_TYPE,
                dataset_instance_ids=[dataset.pk],
                filter_string="",
                sampling_mode=FULL,
                sampling_parameters=None,
                variable_parameters=None,
                project_id=project.pk,
                automatic_annotation_creation_mode=None,
            )
        tasks = Task.objects.filter(project_id=project).count()
        self.stdout.write(
            'Created the project "%s" with %d tasks in workspace %d (annotator: user %d, %s).\n'
            % (name, tasks, workspace.pk, annotator.pk, annotator.email)
        )
        self.stdout.write(
            "Open the web app and go to  #/projects/%d  then press Start labelling.\n"
            % project.pk
        )

    def workspace(self, workspace_id):
        if workspace_id is None:
            workspace = Workspace.objects.order_by("id").first()
            if workspace is None:
                raise CommandError(
                    "There is no workspace yet: create one first, or pass --workspace."
                )
            return workspace
        workspace = Workspace.objects.filter(pk=workspace_id).first()
        if workspace is None:
            raise CommandError("There is no workspace with this id.")
        return workspace

    def annotator(self, user_id, organisation):
        if user_id is None:
            for role in (User.ORGANIZATION_OWNER, User.ADMIN):
                user = (
                    User.objects.filter(organization=organisation, role=role)
                    .order_by("id")
                    .first()
                )
                if user is not None:
                    return user
            raise CommandError(
                "The organisation of this workspace has no owner or Admin: pass --annotator."
            )
        user = User.objects.filter(pk=user_id).first()
        if user is None or user.organization_id != organisation.pk:
            raise CommandError(
                "There is no user with this id in the organisation of the workspace."
            )
        return user
