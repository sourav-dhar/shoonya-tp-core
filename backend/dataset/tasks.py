import csv
from base64 import b64decode

from celery import shared_task
from tablib import Dataset

from .resources import RESOURCE_MAP
from . import document_records

from dataset.models import DatasetInstance, DatasetUploadLog, DocumentRecord
from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
from django.db import connection, transaction
from django.db.models import JSONField
from users.models import User
from tasks.models import Task, Annotation

#: At most this many bad rows are listed in the failure report of an upload.
MAX_REPORTED_ROWS = 200
#: At most this many characters of a message (which may quote a cell) are shown.
MAX_CELL_ECHO = 200
#: Python's own limit for one CSV/TSV cell: a longer one cannot even be read. A DocumentRecord upload sets it
#: explicitly (a CSV export leaves a huge limit behind in the worker), so the rule is the same on every run.
CSV_CELL_READ_LIMIT = 131072
#: Namespace of the per-instance advisory lock that serialises uploads into one dataset instance.
UPLOAD_LOCK_NAMESPACE = 7301

JSON_CELL_MESSAGE = (
    "this column holds JSON and must be a text cell. A JSON or YAML upload passes an object here and fails: "
    "upload datasets with a metadata_json column as CSV"
)


class DatasetUploadError(Exception):
    """An upload that was refused or failed; ``str()`` is the report shown on the dataset's task history.

    ``errors`` is the same report as a list of ``{"row", "column", "message"}`` dicts (row 0: the file itself)."""

    def __init__(self, message, errors=None):
        super().__init__(message)
        self.errors = errors or []


class _ImportFailed(Exception):
    """Raised inside the import's transaction so that it is rolled back."""


def _clip(text, limit=MAX_CELL_ECHO):
    # Characters above U+FFFF and lone surrogates become "?": JSON stores the first as surrogate pairs, and a
    # message that cannot be encoded as UTF-8 must never reach the task history or the instance pages.
    text = "".join(
        "?" if (ord(c) > 0xFFFF or 0xD800 <= ord(c) <= 0xDFFF) else c for c in str(text)
    )
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _is_json_column(model, column):
    try:
        return isinstance(model._meta.get_field(column), JSONField)
    except FieldDoesNotExist:
        return False


def _missing_required_columns(resource, headers):
    model = resource._meta.model
    missing = []
    for field in resource.get_import_fields():
        if not field.attribute or field.column_name in headers:
            continue
        try:
            model_field = model._meta.get_field(field.attribute)
        except FieldDoesNotExist:
            continue
        if model_field.primary_key or model_field.auto_created:
            continue
        if not model_field.blank and not model_field.has_default():
            missing.append(field.column_name)
    return missing


def _problems_of_row(resource, result, row):
    """``[(column, message)]`` for one dry-run import result of one row."""
    problems = []
    model = resource._meta.model
    # a JSON column that holds an object instead of text (a JSON/YAML upload, or a numeric spreadsheet cell)
    for column, value in row.items():
        if value is not None and not isinstance(value, str) and _is_json_column(model, column):
            problems.append((column, _clip(JSON_CELL_MESSAGE)))
    if problems:
        return problems
    for invalid in result.invalid_rows:
        for column, messages in invalid.error_dict.items():
            column = "(row)" if column == "__all__" else column
            for message in messages:
                problems.append((column, _clip(message)))
    for _number, errors in result.row_errors():
        for error in errors:
            problems.append(("(row)", _clip("%s: %s" % (type(error.error).__name__, error.error))))
    for error in result.base_errors:
        problems.append(("(row)", _clip("%s: %s" % (type(error.error).__name__, error.error))))
    return problems or [("(row)", "the row could not be imported")]


def build_failure_report(errors, limit_reached):
    """The text of a failed upload: bounded, one line per problem."""
    shown = errors[:MAX_REPORTED_ROWS]
    if len(shown) == 1 and shown[0]["row"] == 0:
        return "Upload failed, no rows were imported. %s" % shown[0]["message"]
    rows = sorted({e["row"] for e in shown})
    head = "Upload failed, no rows were imported. %d problem(s) found in %d row(s)%s. " % (
        len(shown),
        len(rows),
        " (the first %d; there may be more)" % MAX_REPORTED_ROWS if limit_reached else "",
    )
    head += "Row 1 is the first data row below the header."
    lines = [
        "row %d, column %s: %s" % (e["row"], e["column"], e["message"]) for e in shown
    ]
    return "\n".join([head] + lines)


def _without_identical_rows(data, row_numbers):
    """``data`` without repeated rows (the first of each stays) and the file row number of every row kept."""
    kept = Dataset(headers=data.headers)
    kept_numbers = []
    seen = set()
    for number, row in zip(row_numbers, data):
        key = repr(tuple(row))
        if key in seen:
            continue
        seen.add(key)
        kept.append(tuple(row))
        kept_numbers.append(number)
    return kept, kept_numbers


def _find_bad_rows(resource, imported_data, headers, row_numbers):
    """Dry-run every row on its own (nothing is saved); stops after MAX_REPORTED_ROWS problems."""
    errors = []
    limit_reached = False
    for number, row in zip(row_numbers, imported_data.dict):
        row_dataset = Dataset()
        row_dataset.headers = headers
        row_dataset.append(tuple(row[h] for h in headers))
        result = resource.import_data(row_dataset, raise_errors=False, dry_run=True)
        if result.has_errors() or result.has_validation_errors():
            for column, message in _problems_of_row(resource, result, row):
                errors.append({"row": number, "column": column, "message": message})
            if len(errors) >= MAX_REPORTED_ROWS:
                limit_reached = True
                break
    return errors[:MAX_REPORTED_ROWS], limit_reached


def _lock_instance_uploads(pk):
    """One upload at a time per dataset instance (released when the transaction ends)."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)", [UPLOAD_LOCK_NAMESPACE, int(pk)]
            )


#### CELERY SHARED TASKS


@shared_task(bind=True, queue="default")
def upload_data_to_data_instance(
    self,
    dataset_string,
    pk,
    dataset_type,
    content_type,
    deduplicate=False,
    file_sha256=None,
    filename=None,
    uploaded_by=None,
    force_duplicate=False,
):
    """Celery background task to upload the data to the dataset instance through file upload.
    The whole file is imported in one transaction. If that fails, nothing is saved and the rows with problems are
    found one by one; the task then fails with a ``DatasetUploadError`` whose message lists them (row, column,
    message; at most 200 lines, each message cut to 200 characters).

    Args:
        dataset_string (str): The data to be uploaded in string format
        pk (int): Primary key of the dataset instance
        dataset_type (str): The type of the dataset instance
        content_type (str): The file format of the uploaded file
        deduplicate (bool): Whether to deduplicate the data or not
        file_sha256 (str): SHA-256 of the uploaded bytes; when given, the upload is logged on success and a file
            that was already imported into this instance is refused
        filename (str): Sanitised name of the file, for the upload log
        uploaded_by (int): ID of the user who uploaded, for the upload log
        force_duplicate (bool): Import although the same content was imported before
    """

    # Create a new tablib Dataset and load the data into this dataset
    try:
        if content_type in ["xls", "xlsx"]:
            imported_data = Dataset().load(b64decode(dataset_string), format=content_type)
        else:
            dataset_string = dataset_string.lstrip("\ufeff")
            if dataset_type == "DocumentRecord":
                # Web text may hold NUL characters; the CSV reader refuses them and the database cannot store them
                dataset_string = dataset_string.replace("\x00", document_records.REPLACEMENT)
                previous_limit = csv.field_size_limit(CSV_CELL_READ_LIMIT)
                try:
                    imported_data = Dataset().load(dataset_string, format=content_type)
                finally:
                    csv.field_size_limit(previous_limit)
            else:
                imported_data = Dataset().load(dataset_string, format=content_type)
    except Exception as e:
        message = "The file could not be read as %s: %s" % (
            content_type,
            _clip("%s: %s" % (type(e).__name__, e)),
        )
        if dataset_type == "DocumentRecord" and "field larger than field limit" in str(e):
            message = (
                "The file could not be read as %s: a cell is longer than %s characters. A cell may hold at most "
                "%s characters: a longer cell up to %s characters is truncated (and noted in the record's source), "
                "a cell above %s characters is refused. Split the text or shorten it."
                % (
                    content_type,
                    "{:,}".format(CSV_CELL_READ_LIMIT),
                    "{:,}".format(document_records.MAX_CELL_CHARS),
                    "{:,}".format(CSV_CELL_READ_LIMIT),
                    "{:,}".format(CSV_CELL_READ_LIMIT),
                )
            )
        raise DatasetUploadError(
            build_failure_report([{"row": 0, "column": "(file)", "message": message}], False),
            [{"row": 0, "column": "(file)", "message": message}],
        )

    # Row numbers in the report are the rows of the file, also after identical rows were removed
    row_numbers = list(range(1, len(imported_data) + 1))
    if deduplicate:
        imported_data, row_numbers = _without_identical_rows(imported_data, row_numbers)

    if len(imported_data) == 0:
        message = "The file has no data rows."
        raise DatasetUploadError(
            build_failure_report([{"row": 0, "column": "(file)", "message": message}], False),
            [{"row": 0, "column": "(file)", "message": message}],
        )

    # A column name used twice would lose the first column silently (tablib builds each row as a dict)
    if dataset_type == "DocumentRecord":
        seen = set()
        repeated = []
        for name in imported_data.headers or []:
            if name in seen and name not in repeated:
                repeated.append(name)
            seen.add(name)
        if repeated:
            message = (
                "These column names are used more than once: %s. Rename them so that no column is lost."
                % ", ".join(_clip(name, 60) for name in repeated[:10])
            )
            errors = [{"row": 0, "column": "(header)", "message": message}]
            raise DatasetUploadError(build_failure_report(errors, False), errors)

    # Add the instance_id column to all rows in the dataset
    imported_data.append_col([pk] * len(imported_data), header="instance_id")
    data_headers = list(imported_data.headers)

    # Declare the appropriate resource map based on dataset type
    resource = RESOURCE_MAP[dataset_type]()
    if hasattr(resource, "set_upload_context"):
        resource.set_upload_context(filename=filename)

    missing = _missing_required_columns(resource, data_headers)
    if missing:
        message = "Missing required column(s): %s." % ", ".join(missing)
        errors = [{"row": 0, "column": "(header)", "message": message}]
        raise DatasetUploadError(build_failure_report(errors, False), errors)

    # One upload at a time into an instance: the second of two identical files finds the first one's log
    with transaction.atomic():
        _lock_instance_uploads(pk)
        previous = None
        if file_sha256:
            previous = DatasetUploadLog.objects.filter(
                instance_id=pk, sha256=file_sha256
            ).first()
            if previous is not None and not force_duplicate:
                message = previous.already_uploaded_message()
                errors = [{"row": 0, "column": "(file)", "message": message}]
                raise DatasetUploadError(message, errors)

        # Perform a full batch upload of the data and return success if all checks are passed
        try:
            with transaction.atomic():
                result = resource.import_data(imported_data, raise_errors=True)
                if result.has_errors() or result.has_validation_errors():
                    raise _ImportFailed()
        except Exception:
            imported = False
        else:
            imported = True
            if file_sha256:
                if previous is not None:
                    previous.repeat_count += 1
                    previous.save(update_fields=["repeat_count"])
                else:
                    DatasetUploadLog.objects.create(
                        instance_id=pk,
                        sha256=file_sha256,
                        filename=(filename or "upload")[:100],
                        rows_imported=len(imported_data),
                        uploaded_by=User.objects.filter(pk=uploaded_by).first()
                        if uploaded_by
                        else None,
                    )
    if imported:
        return f"All {len(imported_data)} rows uploaded together."

    # Nothing was saved. Find the rows with a problem
    errors, limit_reached = _find_bad_rows(
        resource, imported_data, data_headers, row_numbers
    )
    if not errors:
        errors = [
            {
                "row": 0,
                "column": "(file)",
                "message": "the import failed but no single row could be blamed",
            }
        ]
    raise DatasetUploadError(build_failure_report(errors, limit_reached), errors)


@shared_task(queue="default")
def deduplicate_dataset_instance_items(pk, deduplicate_field_list):
    if len(deduplicate_field_list) == 0:
        return "Field list cannot be empty"
    try:
        dataset_instance = DatasetInstance.objects.get(pk=pk)
    except Exception as error:
        return error
    dataset_type = dataset_instance.dataset_type
    dataset_model = apps.get_model("dataset", dataset_type)
    dataset_items = dataset_model.objects.filter(instance_id=dataset_instance)
    duplicate_data_tracking_dict = {}
    tasks_count = 0
    annotations_count = 0
    dataset_items_count = 0
    for dataset_item in dataset_items:
        dataset_item_field_value = []
        for field in deduplicate_field_list:
            dataset_item_field_value.append(getattr(dataset_item, field))
        dict_key = tuple(dataset_item_field_value)
        if dict_key not in duplicate_data_tracking_dict:
            related_tasks = Task.objects.filter(input_data__id=dataset_item.id)
            related_tasks_ids = [task.id for task in related_tasks]
            related_annos = Annotation.objects.filter(
                task__id__in=related_tasks_ids
            ).order_by("-id")
            duplicate_data_tracking_dict[dict_key] = [
                related_annos,
                dataset_item,
                len(related_tasks_ids),
            ]
        else:
            print(duplicate_data_tracking_dict[dict_key])
            related_tasks = Task.objects.filter(input_data=dataset_item.id)
            related_tasks_ids = [task.id for task in related_tasks]
            related_annos1 = Annotation.objects.filter(
                task__id__in=related_tasks_ids
            ).order_by("-id")
            related_annos2 = duplicate_data_tracking_dict[dict_key][0]
            if related_annos1.count() <= related_annos2.count():
                annotations_count += related_annos1.count()
                tasks_count += len(related_tasks_ids)
                for anno in related_annos1:
                    anno.delete()
                dataset_item.delete()
                dataset_items_count += 1
            else:
                dataset_item2 = duplicate_data_tracking_dict[dict_key][1]
                annotations_count += related_annos2.count()
                tasks_count += duplicate_data_tracking_dict[dict_key][2]
                for anno in related_annos2:
                    anno.delete()
                dataset_item2.delete()
                dataset_items_count += 1
                duplicate_data_tracking_dict[dict_key] = [
                    related_annos1,
                    dataset_item,
                    len(related_tasks_ids),
                ]

    return f"Deleted {dataset_items_count} duplicate dataset items and {tasks_count} related tasks and {annotations_count} related annotations"


#: The copy job saves items in transactions of this many (a record of a multi-table model is two rows, saved one by
#: one: ``bulk_create`` refuses it).
COPY_CHUNK = 500
#: At most this many ids of items that could not be copied are named in the job's result.
COPY_REPORTED_IDS = 20


@shared_task(queue="default")
def copy_instance_to_document_records(pk, source_pk):
    """Copy every item of dataset instance ``source_pk`` into the DocumentRecord dataset instance ``pk``, so custom
    questions can be used on old data (design spec B.1).

    Every column of the item that belongs to the item's own type (not the shared bookkeeping columns, not links)
    goes into ``fields_json`` under its column name; the ``language`` column (``input_language`` for a translation
    pair) becomes the record's language. Each record notes where it came from in ``source_json``. Running the job
    again does not duplicate anything. An item that cannot be stored (more than 512 KB of text) is skipped and
    named in the result. The first argument is the target, called ``pk`` like the upload task's, so the dataset's
    task history finds this job.

    Raises ``ValueError`` for a target that is not a DocumentRecord dataset, a source that is one, or two datasets
    of different organisations."""
    target = DatasetInstance.objects.get(pk=pk)
    source = DatasetInstance.objects.get(pk=source_pk)
    if target.dataset_type != "DocumentRecord":
        raise ValueError("The target dataset is not a DocumentRecord dataset.")
    if source.dataset_type == "DocumentRecord":
        raise ValueError("The source dataset is already a DocumentRecord dataset.")
    if source.organisation_id_id != target.organisation_id_id:
        raise ValueError("The two datasets belong to different organisations.")

    model = apps.get_model("dataset", source.dataset_type)
    columns = [
        field
        for field in model._meta.local_concrete_fields
        if not field.primary_key and not field.is_relation
    ]
    items = model.objects.filter(instance_id=source).order_by("pk")
    copied = 0
    already = 0
    total = 0
    skipped = []

    def copy_chunk(chunk):
        nonlocal copied, already
        keys = {
            item.pk: document_records.copy_source_key(target.pk, source.pk, item.pk)
            for item in chunk
        }
        present = set(
            DocumentRecord.objects.filter(source_key__in=list(keys.values())).values_list(
                "source_key", flat=True
            )
        )
        with transaction.atomic():
            for item in chunk:
                if keys[item.pk] in present:
                    already += 1
                    continue
                pairs = [
                    (field.name, getattr(item, field.attname))
                    for field in columns
                    if field.name != "language"
                ]
                try:
                    fields, cleaned = document_records.pack_fields(pairs)
                except document_records.RecordTooLarge:
                    skipped.append(item.pk)
                    continue
                provenance = {"kind": "copy", "from_instance": source.pk, "from_item": item.pk}
                if cleaned:
                    provenance["cleaned"] = cleaned
                DocumentRecord.objects.create(
                    instance_id=target,
                    language=getattr(item, "language", None)
                    or getattr(item, "input_language", None)
                    or "",
                    fields_json=fields,
                    source_json=provenance,
                    source_key=keys[item.pk],
                )
                copied += 1

    chunk = []
    for item in items.iterator(chunk_size=COPY_CHUNK):
        total += 1
        chunk.append(item)
        if len(chunk) >= COPY_CHUNK:
            copy_chunk(chunk)
            chunk = []
    if chunk:
        copy_chunk(chunk)

    message = "Copied %d of %d items into dataset %d." % (copied, total, target.pk)
    if already:
        message += " %d were already there." % already
    if skipped:
        message += " Skipped %d that were too large (item ids: %s)." % (
            len(skipped),
            ", ".join(str(i) for i in skipped[:COPY_REPORTED_IDS]),
        )
    return message
