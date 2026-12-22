"""The save-time check of an annotation result of a custom project (design spec B.7).

The check itself is ``projects.annotation_schema.results``; here it meets a request. Every way a client's result
reaches ``Annotation.result`` goes through here: the create and update routes of ``/annotation/`` and the Django
admin. Find and replace refuses custom projects instead. Projects of the fixed types are not touched.
"""

import logging

from django.http import QueryDict
from rest_framework import status
from rest_framework.response import Response

from projects.annotation_schema.advice import advise
from projects.annotation_schema.results import (
    ResultRefused,
    check_result,
    is_submission,
)
from projects.label_config_source import active_schema, is_custom_project_type

logger = logging.getLogger(__name__)

#: the two ways of sending work back copy the result of the row onto the row below it
_SENDING_BACK = ("to_be_revised", "rejected")


def checked_result(task, result, submitting):
    """What to store for ``result`` on ``task``, a task of a custom project; ``ResultRefused`` otherwise."""
    schema = active_schema(task.project_id)
    if schema is None:
        raise ResultRefused("no_schema", "This project has no questions yet.")
    return check_result(schema, result, task.data or {}, submitting)


def _refusal(message):
    return Response({"message": message}, status=status.HTTP_400_BAD_REQUEST)


def refuse_or_clean_result(request, task, annotation=None):
    """For a write of an annotation of ``task``: a 400 response that refuses it, or None to go on, after
    ``request.data["result"]`` has been replaced by what is to be stored. ``annotation`` is the row an update is
    about, None for a create. Call it after the permission checks and before anything is written."""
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
        result = data["result"]
    elif (
        partial
        and "auto_save" not in data
        and (submitting or data.get("annotation_status") in _SENDING_BACK)
    ):
        # the stored result is what gets handed in, or copied: empty as a pull made it, or never checked
        result = annotation.result or []
    else:
        # nothing about the result changes (a create without one is refused by the serializer)
        return None
    try:
        data["result"] = checked_result(task, result, submitting)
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
        advice = advise(
            active_schema(project),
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
