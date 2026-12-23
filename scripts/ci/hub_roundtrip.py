"""The Django half of `hub_roundtrip.sh`: run in the `web` container of the test stack, against its Postgres.

    python /usr/src/scripts/ci/hub_roundtrip.py <step>

Never run it against a real database: it makes an organisation, an owner and datasets.
"""

import datetime
import os
import sys
import time

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "shoonya_backend.settings")

from unittest import mock  # noqa: E402

import django  # noqa: E402

django.setup()

from django.utils import timezone  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from dataset.models import DatasetInstance, DocumentRecord  # noqa: E402
from hub import export_bundle, import_tasks  # noqa: E402
from hub.models import HubExportJob, HubImportJob  # noqa: E402
from organizations.models import Organization  # noqa: E402
from projects.models import Project  # noqa: E402
from projects.tasks import create_parameters_for_task_creation  # noqa: E402
from tasks.models import Annotation, Task  # noqa: E402
from users.authentication import tokens_for  # noqa: E402
from users.models import User  # noqa: E402
from workspaces.models import Workspace  # noqa: E402

EMAIL = "roundtrip@example.org"
REPO = "fake/kokborok"
DATASETS = {"files": "Round trip files", "sample": "Round trip sample", "command": "Round trip command", "resume": "Round trip resume", "cancel": "Round trip cancel"}


def owner():
    user = User.objects.filter(email=EMAIL).first()
    if user:
        return user
    org = Organization.objects.create(title="Round trip")
    return User.objects.create_user(
        email=EMAIL, password="Correct-Horse-Battery-9", username="roundtrip", role=User.ORGANIZATION_OWNER,
        organization=org, is_approved=True, has_accepted_invite=True, invited_by=None,
    )


def dataset(step):
    found = DatasetInstance.objects.filter(instance_name=DATASETS[step]).first()
    return found or DatasetInstance.objects.create(
        instance_name=DATASETS[step], organisation_id=owner().organization, dataset_type="DocumentRecord"
    )


def client():
    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION="JWT " + str(tokens_for(owner()).access_token))
    return api


def post(url, body=None, expect=201):
    response = client().post(url, body or {}, format="json", secure=True)
    assert response.status_code == expect, (url, response.status_code, response.content)
    return response.data


def get(job_id):
    response = client().get("/hub/imports/%d/" % job_id, secure=True)
    assert response.status_code == 200, response.content
    return response.data


def wait(job_id, until, what, seconds=90):
    end = time.monotonic() + seconds
    while True:
        job = get(job_id)
        if until(job):
            return job
        assert time.monotonic() < end, "no %s after %ds: %s %s" % (what, seconds, job["state"], job["progress"])
        time.sleep(0.3)


def ended(job_id, state):
    job = wait(job_id, lambda job: job["state"] in ("done", "failed", "cancelled"), state)
    assert job["state"] == state, (job["state"], job["error_message"], job["progress"])
    return job


def body(step, kind, **extra):
    return dict({"dataset_instance_id": dataset(step).pk, "kind": kind, "repo_id": REPO}, **extra)


def import_body(step):
    return body(
        step, "import", config="trp_Latn", split="train",
        mapping={
            "columns": {"translation_trp": "text", "translation_en": "english", "kind": "kind"},
            "text_column": "translation_trp", "external_id_column": "id", "language": "Kokborok",
        },
        options={"row_cap": 1200, "mode": "head", "seed": 7, "license_acknowledged": True},
    )


def check(step):
    """Inspect and preview through the routes."""
    job = ended(post("/hub/imports/", body(step, "inspect"))["id"], "done")
    assert job["inspect"]["splits"] == [{"config": "trp_Latn", "split": "train", "num_rows": 1300}], job["inspect"]
    preview = ended(post("/hub/imports/", body(step, "preview", config="trp_Latn", split="train"))["id"], "done")
    names = [column["name"] for column in preview["preview"]["columns"]]
    assert names == ["id", "translation_en", "translation_trp", "kind", "language_score"], names
    assert preview["preview"]["rows"][0]["kind"] == "bad"


def records(step):
    return DocumentRecord.objects.filter(instance_id=dataset(step)).order_by("pk")


def prepare_command():
    print("%d %d" % (owner().pk, dataset("command").pk))


def command_done():
    saved = records("command")
    assert saved.count() == 50, saved.count()
    assert saved[0].source_json["repo_id"] == REPO and saved[0].source_json["license"] == "odc-by"
    print("ok: hub_import saved 50 records")


def prepare_files():
    print(dataset("files").pk)


def files_done():
    saved = list(records("files"))
    assert len(saved) == 900, len(saved)
    assert saved[0].source_json["file"] == "data/first.jsonl" and saved[0].source_json["row_index"] == 0
    assert saved[700].source_json["file"] == "data/second.csv.gz" and saved[700].source_json["row_index"] == 0
    assert saved[700].fields_json == {"text": "raw row, 700", "english": "english 700"}, saved[700].fields_json
    assert saved[699].external_id == "raw-699" and "config" not in saved[0].source_json
    assert saved[800].source_json["file"] == "data/third.parquet" and saved[800].source_json["row_index"] == 0
    assert saved[899].external_id == "raw-899" and saved[899].fields_json["text"] == "raw row 899"
    print("ok: 900 records from three raw files, one of them Parquet")


def prepare_sample():
    print(dataset("sample").pk)


def sample_done():
    saved = list(records("sample"))
    rows = [record.source_json["row_index"] for record in saved]
    assert len(saved) == 30 and len(set(rows)) == 30 and rows != list(range(30)), rows
    assert all(record.external_id == "raw-%d" % (800 + record.source_json["row_index"]) for record in saved)
    print("ok: a spread sample of 30 records from a Parquet file")


def start_resume():
    check("resume")
    job = post("/hub/imports/", import_body("resume"))
    # the first chunk is saved, then the made-up viewer hangs at row 700
    wait(job["id"], lambda job: job["progress"].get("chunks_done") == 1, "first chunk")
    print("ok: chunk 0 of job %d saved" % job["id"])


def finish_resume():
    job = HubImportJob.objects.get(dataset_instance=dataset("resume"), kind="import")
    # as after ten minutes without a sign of life: the reaper sends the job again
    then = timezone.now() - datetime.timedelta(minutes=11)
    HubImportJob.objects.filter(pk=job.pk).update(created_at=then, heartbeat_at=then)
    import_tasks.reap_stale_jobs()
    done = ended(job.pk, "done")
    progress = done["progress"]
    assert progress["requeued"] == 1 and progress["chunk_numbers"] == [0, 1, 2], progress
    assert (progress["accepted"], progress["found"], progress["requested"]) == (1200, 1200, 1200), progress
    assert progress["already_imported"] == 0 and progress["errors"] == 0, progress
    saved = list(records("resume"))
    assert [record.source_json["row_index"] for record in saved] == list(range(1200))
    assert len({record.source_key for record in saved}) == 1200
    assert saved[0].language == "Kokborok" and saved[0].external_id == "doc-0"
    assert saved[0].fields_json["kind"] == "bad" and saved[0].fields_json["english"] == "english 0"
    assert saved[1].fields_json["text"].startswith("<script>alert(1)</script> a\ufffdb\ufffdc ")
    assert progress["replaced_characters"] == 2, progress
    print("ok: resumed after the worker was killed: 1200 records, none twice")


def cancel():
    check("cancel")
    job = post("/hub/imports/", import_body("cancel"))
    wait(job["id"], lambda job: job["progress"].get("chunks_done") == 1, "first chunk")
    post("/hub/imports/%d/cancel/" % job["id"], expect=200)
    done = ended(job["id"], "cancelled")
    assert records("cancel").count() == 500 == done["progress"]["accepted"], done["progress"]
    print("ok: cancelled after 500 records")


def build_export():
    """A custom project over the records `hub_import` saved, three finished tasks, and its export built by
    ``celery-hub``. Prints the id of the export."""
    user = owner()
    workspace = Workspace.objects.create(workspace_name="Round trip", organization=user.organization, created_by=user)
    data = dataset("command")
    data.users.add(user)
    body = {
        "title": "Round trip export", "description": "d", "organization_id": user.organization.pk,
        "workspace_id": workspace.pk, "project_type": "CustomAnnotation", "project_mode": "Annotation",
        "dataset_id": [data.pk], "required_annotators_per_task": 1, "label_config": "string", "sampling_mode": "f",
        "sampling_parameters_json": {}, "variable_parameters": {}, "filter_string": "",
        "annotation_schema": {
            "format": 1, "title": "Keep or drop",
            "fields": [{"name": "text", "title": "Document", "type": "long_text", "source": "text", "primary": True}],
            "questions": [{"name": "decision", "title": "Keep?", "type": "single_choice",
                           "options": [{"code": "keep", "label": "Keep"}, {"code": "drop", "label": "Drop"}]}],
        },
    }
    # the platform's Celery worker is not part of this stack: make the tasks here, when the request is committed
    with mock.patch(
        "projects.views.create_parameters_for_task_creation.delay",
        side_effect=lambda **arguments: create_parameters_for_task_creation.run(**arguments),
    ):
        made = post("/projects/", body)
    project = Project.objects.get(pk=made.get("id") or made["project_id"])
    for task in Task.objects.filter(project_id=project).order_by("pk")[:3]:
        answer = Annotation.objects.create(
            task=task, completed_by=user, annotation_type=1, annotation_status="labeled",
            result=[{"from_name": "q_decision", "to_name": "f_text", "type": "choices",
                     "value": {"choices": ["keep"]}}],
        )
        task.task_status, task.correct_annotation = "annotated", answer
        task.save()
    job_id = post("/hub/exports/", {
        "project_id": project.pk, "repo_name": "round-trip",
        "consent": {"confirmed": True, "statement_version": export_bundle.CONSENT_VERSION}, "options": {},
    })["id"]
    end = time.monotonic() + 90
    while HubExportJob.objects.get(pk=job_id).state in ("queued", "building"):
        assert time.monotonic() < end, "the export was not built"
        time.sleep(0.3)
    job = HubExportJob.objects.get(pk=job_id)
    assert job.state == "built", job.error_message
    print("%d %d" % (owner().pk, job.pk))


def export_done():
    job = HubExportJob.objects.select_related("target").get()
    assert job.state == "pushed" and job.version == 1 and len(job.commit_sha) == 40, (job.state, job.error_message)
    paths = sorted(entry["path"] for entry in job.pushed_files)
    assert paths == ["README.md", "data/train-00000-of-00001.parquet", "export_manifest.json", "schema.json"], paths
    assert job.target.repo_id == "test-space/round-trip" and not job.may_be_on_hub
    print("ok: an export of 3 records pushed to a private repository")


if __name__ == "__main__":
    {step.__name__: step for step in (
        prepare_command, command_done, prepare_files, files_done, prepare_sample, sample_done, start_resume, finish_resume, cancel, build_export, export_done
    )}[
        sys.argv[1]
    ]()
