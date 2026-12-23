"""The save-time check of an annotation result of a custom project (design spec B.7).

The check itself is ``projects.annotation_schema.results``; here it meets a request. Every way a client's result
reaches ``Annotation.result`` goes through here: the create and update routes of ``/annotation/`` and the Django
admin. Find and replace refuses custom projects instead. Projects of the fixed types are not touched.

A row that is saved again also keeps what the screen could not show (``projects.annotation_schema.carry``): the
answers of retired questions, deprecated options and labels. The callers hold ``lock_answers`` while they read the
stored rows and write.
"""

import logging

from django.db import transaction
from django.http import QueryDict
from rest_framework import status
from rest_framework.response import Response

from projects.annotation_schema.advice import advise
from projects.annotation_schema.carry import carry_over, for_screen
from projects.annotation_schema.results import (
    ResultRefused,
    check_result,
    is_submission,
)
from projects.label_config_source import active_schema, is_custom_project_type
from tasks.models import (
    REJECTED,
    REVIEWER_ANNOTATION,
    SKIPPED,
    TO_BE_REVISED,
    UNREVIEWED,
)

logger = logging.getLogger(__name__)

#: the two ways of sending work back copy the result of the row onto the row below it
_SENDING_BACK = (TO_BE_REVISED, REJECTED)


def checked_result(task, result, submitting, keep=()):
    """What to store for ``result`` on ``task``, a task of a custom project; ``ResultRefused`` otherwise. ``keep``
    are stored results whose hidden answers go into it, the first one first."""
    schema = active_schema(task.project_id)
    if schema is None:
        raise ResultRefused("no_schema", "This project has no questions yet.")
    checked = check_result(schema, result, task.data or {}, submitting)
    for stored in keep:
        checked = carry_over(schema, stored, checked)
    return checked


def sent_back_result(task, below, result):
    """What the row below is given when work is sent back: ``result``, and what ``below``, its own result, holds that
    no screen shows. For a project of a fixed type, ``result`` as it is."""
    if not is_custom_project_type(task.project_id.project_type):
        return result
    schema = active_schema(task.project_id)
    if schema is None:
        return result
    return carry_over(schema, below, result if isinstance(result, list) else [])


def results_for_screen(project, annotations):
    """Take out of the (unsaved) rows what the annotation screen must not be given (``carry.for_screen``)."""
    if not is_custom_project_type(project.project_type):
        return
    schema = active_schema(project)
    if schema is None:
        return
    for annotation in annotations:
        annotation.result = for_screen(schema, annotation.result)


def _screen_shows_the_row_below(annotation):
    """Whether the review or super check screen loads the row below for this row, as the screens decide it."""
    if not annotation.result:
        return True
    status = annotation.annotation_status
    if annotation.annotation_type == REVIEWER_ANNOTATION:
        if status in (SKIPPED, TO_BE_REVISED):
            return True
        loops = annotation.task.revision_loop_count or {}
        return status == UNREVIEWED and bool(loops.get("review_count"))
    return status in (SKIPPED, REJECTED)


def _only_hidden(task, result):
    """Whether a row has answers, and none that the screen is given: it then loads the row below."""
    schema = active_schema(task.project_id) if result else None
    return schema is not None and not for_screen(schema, result)


def _sources(task, annotation, parent):
    """The stored results whose hidden answers a write of ``annotation`` (None: a new row) keeps, the one whose
    answers count most first."""
    if annotation is None:
        return [] if parent is None else [parent.result]
    own, parent = annotation.result, annotation.parent_annotation
    if parent is None:
        return [own]
    if _only_hidden(task, own):
        # the screen shows the row below; what this row says about the hidden questions is the newer
        return [own, parent.result]
    if _screen_shows_the_row_below(annotation):
        return [parent.result, own]
    return [own]


def _refusal(message):
    return Response({"message": message}, status=status.HTTP_400_BAD_REQUEST)


def refuse_or_clean_result(request, task, annotation=None, parent=None):
    """For a write of an annotation of ``task``: a 400 response that refuses it, or None to go on, after
    ``request.data["result"]`` has been replaced by what is to be stored. ``annotation`` is the row an update is
    about, None for a create; ``parent`` the row a new review is of. Call it after the permission checks and before
    anything is written, under ``lock_answers``."""
    if not is_custom_project_type(task.project_id.project_type):
        return None
    data = request.data
    # a form or multipart body would make the result a string (and cannot be changed here)
    if isinstance(data, QueryDict):
        return _refusal("Send the answers as JSON.")
    if "cl_format" in request.query_params:
        return _refusal("This project does not take converted results.")
    partial = annotation is not None
    submitting = is_submission(data, partial)
    if "result" in data:
        result, keep = data["result"], _sources(task, annotation, parent)
    elif (
        partial
        and "auto_save" not in data
        and (submitting or data.get("annotation_status") in _SENDING_BACK)
    ):
        # the stored result is what gets handed in, or copied: empty as a pull made it, or never checked
        result = annotation.result or []
        below = annotation.parent_annotation
        keep = [result] if result or below is None else [below.result]
    else:
        # nothing about the result changes (a create without one is refused by the serializer)
        return None
    try:
        data["result"] = checked_result(task, result, submitting, keep)
    except ResultRefused as refused:
        return _refusal(refused.message)
    return None


def add_advice(request, task, response, partial):
    """For a write of an annotation of ``task`` that has been stored: where it hands work in, put the advice on its
    answers (card P8-3) into ``response.data["advice"]``; no key when there is nothing to say. It is advice: nothing
    that goes wrong here fails the request, whose answer is saved by now."""
    try:
        project = task.project_id
        if not is_custom_project_type(project.project_type) or not is_submission(
            request.data, partial
        ):
            return
        # the write is not committed yet: a failed read must not take the transaction, and the answer, with it
        with transaction.atomic():
            schema = active_schema(project)
        advice = advise(
            schema,
            request.data.get("result"),
            task.data or {},
            project.tgt_language,
        )
        if advice:
            response.data["advice"] = advice
    except Exception as error:
        # the type only: a message or a traceback could quote a record or an answer
        logger.error(
            "No advice for an annotation of task %s: %s", task.pk, type(error).__name__
        )
