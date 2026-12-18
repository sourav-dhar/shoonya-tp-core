import ast
import json
from collections import OrderedDict
from typing import Tuple
from dateutil.parser import parse as date_parse
import re
import nltk
from rest_framework.response import Response
from rest_framework import status
from tasks.models import Annotation, Task
from .models import Project
from tasks.models import Annotation as Annotation_model
from users.models import User
from django.forms import model_to_dict

from dataset.models import Conversation, SpeechConversation
from tasks.models import (
    Annotation,
    ANNOTATED,
    ANNOTATOR_ANNOTATION,
    REVIEWED,
    REVIEWER_ANNOTATION,
)
import datetime
import yaml
from yaml.loader import SafeLoader
from jiwer import wer
from users.utils import generate_random_string
from utils.convert_result_to_chitralekha_format import (
    create_memory,
    convert_fractional_time_to_formatted,
)


try:
    # Only fetch the tokenizer when it is missing, and never let a failed or read-only download stop
    # the app from starting (the Docker image ships punkt, so normally nothing is downloaded).
    nltk.data.find("tokenizers/punkt")
except LookupError:
    try:
        nltk.download("punkt")
    except Exception as e:
        print(f"Could not download the nltk punkt tokenizer: {e}")


def get_audio_project_types():
    with open("projects/project_registry.yaml") as f:
        project_registry_details = yaml.load(f, Loader=SafeLoader)

    audio_project_types = project_registry_details["Audio"]["project_types"].keys()
    return audio_project_types


def get_ocr_project_types():
    with open("projects/project_registry.yaml") as f:
        project_registry_details = yaml.load(f, Loader=SafeLoader)

    audio_project_types = project_registry_details["OCR"]["project_types"].keys()
    return audio_project_types


def get_translation_dataset_project_types():
    with open("projects/project_registry.yaml") as f:
        project_registry_details = yaml.load(f, Loader=SafeLoader)

    translation_project_types = project_registry_details["Translation"][
        "project_types"
    ].keys()
    return translation_project_types


def convert_seconds_to_hours(seconds):
    hour = seconds // 3600
    seconds %= 3600
    minutes = seconds // 60
    seconds %= 60
    return "%d:%02d:%02d" % (hour, minutes, seconds)


# here this function  take input param  as string and  in   hh:mm:ss format (ex : 54:12:45)
def convert_hours_to_seconds(str1):
    hours_in_sec = int(str1.split(":")[0]) * 60 * 60
    min_in_sec = int(str1.split(":")[1]) * 60
    sec = int(str1.split(":")[2])
    return hours_in_sec + min_in_sec + sec


def no_of_words(string):
    if string == None:
        return 0
    list_words = nltk.tokenize.word_tokenize(string)
    list_tokens = [word for word in list_words if len(word) > 1]
    length_of_sent = len(list_tokens)
    return length_of_sent


def is_valid_date(s: str) -> Tuple[bool, str]:
    try:
        d = date_parse(s)
    except ValueError:
        return (
            False,
            "Invalid Date Format",
        )

    if d.date() > d.today().date():
        return (False, "Please select dates upto Today")

    return (True, "")


def conversation_wordcount(conversations: list) -> int:
    """
    Returns the total word count of the Conversation DatasetInstance type
    """
    word_count = 0
    if conversations == None:
        return word_count

    # Iterate through the list of dictionaries
    for conversation in conversations:
        for sentence in conversation["sentences"]:
            word_count += no_of_words(sentence)
    return word_count


def conversation_sentence_count(conversations: list) -> int:
    """
    Returns the total sentence count of the Conversation DatasetInstance type
    """
    if conversations == None:
        return 0
    return sum(len(conversation["sentences"]) for conversation in conversations)


def minor_major_accepted_task(annotation_objs):
    from tasks.views import SentenceOperationViewSet

    sentence_operation = SentenceOperationViewSet()

    minor, major = [], []
    for annot in annotation_objs:
        try:
            annotator_obj = Annotation.objects.get(
                task_id=annot.task_id, parent_annotation_id=None
            )
            reviewer_obj = Annotation.objects.filter(
                task_id=annot.task_id, parent_annotation_id__isnull=False
            )

            str1 = annotator_obj.result[0]["value"]["text"]
            str2 = reviewer_obj[0].result[0]["value"]["text"]
            data = {"sentence1": str1[0], "sentence2": str2[0]}

            char_level_distance = (
                sentence_operation.calculate_normalized_character_level_edit_distance(
                    data
                )
            )
            char_score = char_level_distance.data[
                "normalized_character_level_edit_distance"
            ]
            if char_score > 0.3:
                major.append(annot)
            else:
                minor.append(annot)
        except:
            pass

    return len(minor), len(major)


def get_audio_transcription_duration(annotation_result):
    audio_duration = 0
    for result in annotation_result:
        if result["type"] == "labels":
            start = result["value"]["start"]
            end = result["value"]["end"]
            audio_duration += abs(end - start)

    return audio_duration


def get_not_null_audio_transcription_duration(annotation_result, ann_id):
    audio_duration = 0
    memory = create_memory(annotation_result)
    for key, indexes in memory.items():
        if indexes["labels_dict_idx"] != -1 and indexes["text_dict_idx"] != -1:
            text_dict = annotation_result[indexes["text_dict_idx"]]
            label_dict = annotation_result[indexes["labels_dict_idx"]]
            if indexes["acoustic_text_dict_idx"] != -1:
                acoustic_dict = annotation_result[indexes["acoustic_text_dict_idx"]]
                if (
                    acoustic_dict["value"]["text"]
                    and len(acoustic_dict["value"]["text"][0]) <= 1
                ):
                    continue
            if text_dict["value"]["text"] and len(text_dict["value"]["text"][0]) <= 1:
                continue
            audio_duration += get_audio_transcription_duration([label_dict])
    return audio_duration


def get_audio_segments_count(annotation_result):
    count = 0
    for result in annotation_result:
        if result["type"] == "labels":
            count += 1

    return count


def audio_word_count(annotation_result):
    word_count = 0

    for result in annotation_result:
        if result["type"] == "textarea":
            try:
                word_count += no_of_words(result["value"]["text"][0])
            except:
                pass

    return word_count


def calculate_word_error_rate_between_two_audio_transcription_annotation(
    annotation_result1, annotation_result2, project_type
):
    if "end" in annotation_result1[0]["value"]:
        annotation_result1 = sorted(
            annotation_result1, key=lambda i: (i["value"]["end"])
        )
        annotation_result2 = sorted(
            annotation_result2, key=lambda i: (i["value"]["end"])
        )

    annotation_result1_text = ""
    annotation_result2_text = ""

    for result in annotation_result1:
        if "type" in result and result["type"] == "textarea":
            if (
                "from_name" in result
                and result["from_name"] != "acoustic_normalised_transcribed_json"
            ):
                try:
                    for s in result["value"]["text"]:
                        annotation_result1_text += s
                except:
                    pass

    for result in annotation_result2:
        if "type" in result and result["type"] == "textarea":
            if (
                "from_name" in result
                and result["from_name"] != "acoustic_normalised_transcribed_json"
            ):
                try:
                    for s in result["value"]["text"]:
                        annotation_result2_text += s
                except:
                    pass
    if len(annotation_result1_text) == 0 or len(annotation_result2_text) == 0:
        return 0
    return wer(annotation_result1_text, annotation_result2_text)


def ocr_word_count(annotation_result):
    word_count = 0

    for result in annotation_result:
        if result["type"] == "textarea":
            try:
                word_count += no_of_words(result["value"]["text"][0])
            except:
                pass

    return word_count


#: for each unassign route: the project member list the person must be on, and the Task field that
#: links the person to a task ("annotation_users" is many-to-many, the others are foreign keys)
UNASSIGN_ROLES = {
    "annotator": ("annotators", "annotation_users"),
    "reviewer": ("annotation_reviewers", "review_user"),
    "superchecker": ("review_supercheckers", "super_check_user"),
}


def get_user_from_query_params(
    request,
    user_type,
    pk,
):
    """The person whose work the unassign routes act on, or an error response.

    * without ``<user_type>_id``: the caller themselves, who must be a member of the project in that role
      (annotators unassign their own annotator work, reviewers their own reviews, and so on);
    * with ``<user_type>_id``: somebody else; the caller must be allowed to edit the project (workspace
      manager of its workspace, organisation owner/Admin, superuser) and the person must be a member of
      the project in that role.
    """
    from shoonya_backend.scope import can_edit_project, parse_plain_id

    member_field = UNASSIGN_ROLES[user_type][0]
    project = Project.objects.get(pk=pk)
    user_id_key = user_type + "_id"
    if user_id_key in dict(request.query_params).keys():
        is_manager = can_edit_project(request.user, project)
        if not is_manager:
            return None, Response(
                {
                    "message": f"Only workspace managers can unassign tasks from other {user_type}s."
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        user_id = parse_plain_id(request.query_params[user_id_key])
        user = getattr(project, member_field).filter(pk=user_id).first()
        if user is None:
            return None, Response(
                {"message": f"No such {user_type} in this project."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return user, None
    if not getattr(project, member_field).filter(pk=request.user.pk).exists():
        return None, Response(
            {"message": f"You are not a {user_type} of this project."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return request.user, None


def editor_deallocation_users(request, user_type, pk, status_type):
    """``(users, response)`` for "deallocate by task ids" as a project editor does it from the Advanced Operation
    screen: the body names tasks, the query names nobody (no ``<user_type>_id``, no ``<status_type>_status``).
    Then the people who hold those tasks in that role (in this project only) are the ones whose work is given
    back. ``(None, None)`` for every other request, which the ordinary rules handle (the caller's own work, or the
    person named by ``<user_type>_id``). Callers who do not run the project never get here: they act on their
    own tasks only."""
    if (
        user_type + "_id" in request.query_params
        or status_type + "_status" in request.query_params
    ):
        return None, None
    project = Project.objects.get(pk=pk)
    if not caller_edits_project(request, project):
        return None, None
    task_ids, response = get_task_ids(request)
    if response is not None:
        return None, response
    if task_ids is None:
        return None, None
    link = UNASSIGN_ROLES[user_type][1]
    holders = Task.objects.filter(project_id=pk, id__in=task_ids).values_list(
        link, flat=True
    )
    return list(User.objects.filter(pk__in=set(i for i in holders if i is not None))), None


def unassign_for_callers(unassign_one, request, pk, user_type, status_type):
    """Runs ``unassign_one(request, pk, user)`` for the person the request is about: the caller or the named
    person (``get_user_from_query_params``), or, for an editor who gives task ids and names nobody, for each
    person who holds those tasks."""
    users, response = editor_deallocation_users(request, user_type, pk, status_type)
    if response is not None:
        return response
    if users is None:
        user, response = get_user_from_query_params(request, user_type, pk)
        if response is not None:
            return response
        return unassign_one(request, pk, user)
    done = False
    for user in users:
        response = unassign_one(request, pk, user)
        if response.status_code >= 400:
            return response
        done = done or response.data.get("message") == "Tasks unassigned"
    return Response(
        {"message": "Tasks unassigned" if done else "No tasks to unassign"},
        status=status.HTTP_200_OK,
    )


def get_status_from_query_params(request, status_type):
    status_key = status_type + "_status"
    if status_key in dict(request.query_params).keys():
        status_value = request.query_params[status_key]
        try:
            parsed = ast.literal_eval(status_value)
        except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
            parsed = None
        if not isinstance(parsed, (list, tuple)) or not all(
            isinstance(item, str) for item in parsed
        ):
            return []
        return list(parsed)
    return None


def get_task_ids(request):
    """The ``task_ids`` of the body as a list of plain integers (None when absent). Whether the person
    may touch those tasks is decided later by ``assigned_task_ids``."""
    from shoonya_backend.scope import parse_plain_id

    try:
        task_ids = request.data.get("task_ids", None)
    except Exception as e:
        return None, Response(
            {"message": f"Failed to get the task ids : {e}"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if task_ids is None:
        return None, None
    if not isinstance(task_ids, (list, tuple)) or len(task_ids) > 100000:
        return None, Response(
            {"message": "task_ids must be a list of task ids"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    clean = [parse_plain_id(i) for i in task_ids]
    return [i for i in clean if i is not None], None


def assigned_task_ids(project_pk, user, user_type, task_ids):
    """Of ``task_ids`` only the tasks of THIS project that ``user`` is assigned to in that role; ids of
    other projects or organisations, and tasks of other people, are dropped."""
    link = UNASSIGN_ROLES[user_type][1]
    return list(
        Task.objects.filter(project_id=project_pk, id__in=task_ids, **{link: user})
        .values_list("id", flat=True)
        .distinct()
    )


#: Statuses of work that has not been submitted: only these may be given back by the person who did
#: them (the frontend offers de-allocation for ``unlabeled``, ``unreviewed`` and ``unvalidated`` only).
SELF_UNASSIGN_STATUSES = frozenset(
    ["unlabeled", "draft", "skipped", "unreviewed", "unvalidated"]
)
#: Task statuses past which a person may no longer withdraw their own work, per unassign route.
SELF_UNASSIGN_BLOCKED_TASK_STATUS = {
    "annotator": frozenset(["reviewed", "super_checked", "exported", "freezed"]),
    "reviewer": frozenset(["super_checked", "exported", "freezed"]),
    "superchecker": frozenset(["exported", "freezed"]),
}


def caller_edits_project(request, project):
    """True for the people who may unassign other people's (and finished) work: workspace manager (by role,
    not just by the ``managers`` list), organisation owner/Admin, superuser. A manager who was demoted but is
    still listed in the workspace is none of those (review 6)."""
    from shoonya_backend.scope import can_edit_project

    return can_edit_project(request.user, project)


#: Task statuses in which a super check is being worked on or done: a super checker writes on a task that has reached
#: the super check (review 7, M-1), not on one still with the annotator or the reviewer.
SUPERCHECK_OPEN_TASK_STATUS = frozenset(["reviewed", "super_checked"])

#: Annotation type -> the key of ``SELF_UNASSIGN_BLOCKED_TASK_STATUS`` (the stage that annotation belongs to).
ANNOTATION_TYPE_STAGE = {1: "annotator", 2: "reviewer", 3: "superchecker"}


def refuse_rewriting_finished_work(request, project, annotation, task):
    """A response (403) when a person who is NOT a project editor would rewrite an annotation of theirs (PATCH,
    find and replace) after the task moved past its stage, or work the next stage has been built on (an annotator's
    annotation with a review that is not ``to_be_revised``, a review with a super check that is not ``rejected``), or,
    for a super checker, on a task that has not reached the super check; None otherwise. The loops that exist on purpose (revising after
    ``to_be_revised``, re-reviewing after a super check rejection, autosave while working) never meet these
    conditions. Project editors are not limited."""
    if caller_edits_project(request, project):
        return None
    refusal = Response(
        {
            "message": "This work is finished and later stages are built on it; ask a project manager "
            "to reset it."
        },
        status=status.HTTP_403_FORBIDDEN,
    )
    stage = ANNOTATION_TYPE_STAGE.get(annotation.annotation_type)
    if stage is None or task.task_status in SELF_UNASSIGN_BLOCKED_TASK_STATUS[stage]:
        return refusal
    if stage == "superchecker" and task.task_status not in SUPERCHECK_OPEN_TASK_STATUS:
        return refusal
    # work built on this one: a review under an annotation (it is given back by ``to_be_revised``), a super check under
    # a review (it is given back by ``rejected``)
    given_back = {"annotator": "to_be_revised", "reviewer": "rejected"}.get(stage)
    if (
        given_back is not None
        and Annotation_model.objects.filter(parent_annotation=annotation)
        .exclude(annotation_status=given_back)
        .exists()
    ):
        return refusal
    return None


def refuse_destroying_downstream_work(
    request, project, user_type, flag, status_value, ann, held_task_ids=None
):
    """A response (403) when a person who is NOT a project editor would give back submitted work, work
    that has child annotations (the reviewer's / super checker's work built on it) or a task that is
    already past their stage; None when the request is a legitimate withdrawal of unsubmitted work.
    ``held_task_ids`` are the tasks the caller holds (``assigned_task_ids``) and the route resets whether or not the
    caller has an annotation on them: they must not be past the caller's stage either (review 7, M-3: a task held
    without an annotation, e.g. after a project manager deleted the super check, was sent back from ``exported``).
    Project editors are not limited (they may reset finished work, which also removes what depends on it)."""
    if caller_edits_project(request, project):
        return None
    refusal = Response(
        {
            "message": "Only unsubmitted work (unlabeled, draft or skipped) that nobody has built on can be "
            "unassigned by the person who did it; ask a project manager to reset finished work."
        },
        status=status.HTTP_403_FORBIDDEN,
    )
    if flag and any(s not in SELF_UNASSIGN_STATUSES for s in (status_value or [])):
        return refusal
    if ann.exclude(annotation_status__in=SELF_UNASSIGN_STATUSES).exists():
        return refusal
    if Annotation_model.objects.filter(parent_annotation__in=ann).exists():
        return refusal
    blocked = SELF_UNASSIGN_BLOCKED_TASK_STATUS[user_type]
    if Task.objects.filter(
        id__in=ann.values_list("task_id", flat=True), task_status__in=blocked
    ).exists():
        return refusal
    if held_task_ids and Task.objects.filter(
        project_id=project.pk, id__in=held_task_ids, task_status__in=blocked
    ).exists():
        return refusal
    return None


def get_annotations_for_project(
    flag, pk, user, status_value, task_ids, annotation_type
):
    """Annotations of the given type that ``user`` wrote in project ``pk``: those with the given status
    (``flag``) or on the given tasks. Never anybody else's annotations."""
    project_id = pk
    if project_id:
        try:
            project_obj = Project.objects.get(pk=project_id)
        except Project.DoesNotExist:
            final_result = {"message": "Project does not exist!"}
            ret_status = status.HTTP_404_NOT_FOUND
            return None, Response(final_result, status=ret_status)
        if project_obj:
            ann = Annotation_model.objects.filter(
                task__project_id=project_id,
                annotation_type=annotation_type,
                completed_by=user.id,
            )
            if flag == True:
                ann = ann.filter(annotation_status__in=status_value)
            elif task_ids != None:
                ann = ann.filter(task__id__in=task_ids)

            return ann, None
    return None, Response(
        {"message": "Project id not provided"}, status=status.HTTP_400_BAD_REQUEST
    )


def process_conversation_tasks(task, is_translation, is_verification):
    conversation_json = get_conversation_json(
        task["input_data"], is_translation, is_verification
    )
    conversation_json = process_conversation_results(
        task, conversation_json, is_verification
    )
    update_task_data(task, conversation_json, is_verification)


def process_speech_tasks(task, is_audio_segmentation, project_type):
    annotation_result = process_annotation_result(task)
    speakers_json = task["data"]["speakers_json"]
    process_speech_results(
        task, annotation_result, speakers_json, is_audio_segmentation, project_type
    )


def process_ocr_tasks(
    task,
    is_OCRSegmentCategorization,
    is_OCRSegmentCategorizationEditing,
    is_OCRSegmentCategorisationRelationMappingEditing,
):
    annotation_result = process_annotation_result(task)
    process_ocr_results(
        task,
        annotation_result,
        is_OCRSegmentCategorization,
        is_OCRSegmentCategorizationEditing,
        is_OCRSegmentCategorisationRelationMappingEditing,
    )


def get_conversation_json(input_data, is_translation, is_verification):
    if is_translation:
        return Conversation.objects.get(id__exact=input_data).conversation_json
    elif is_verification:
        return Conversation.objects.get(
            id__exact=input_data
        ).unverified_conversation_json
    else:
        return Conversation.objects.get(
            id__exact=input_data
        ).machine_translated_conversation_json


def process_conversation_results(task, conversation_json, is_ConversationVerification):
    if isinstance(conversation_json, str):
        conversation_json = json.loads(conversation_json)
    for idx1 in range(len(conversation_json)):
        for idx2 in range(len(conversation_json[idx1]["sentences"])):
            conversation_json[idx1]["sentences"][idx2] = ""
    for result in task["annotations"][0]["result"]:
        if isinstance(result, str):
            text_dict = result
        else:
            text_dict = json.dumps(result, ensure_ascii=False)
        result_formatted = json.loads(text_dict)
        if result["to_name"] != "quality_status":
            to_name_list = result["to_name"].split("_")
            idx1 = int(to_name_list[1])
            idx2 = int(to_name_list[2])
            conversation_json[idx1]["sentences"][idx2] = ".".join(
                map(str, result_formatted["value"]["text"])
            )
        else:
            task["data"]["conversation_quality_status"] = result_formatted["value"][
                "choices"
            ][0]
    return conversation_json


def update_task_data(task, conversation_json, is_verification):
    if is_verification:
        task["data"]["verified_conversation_json"] = conversation_json
    else:
        task["data"]["translated_conversation_json"] = conversation_json


def process_annotation_result(task):
    annotation_result = task["annotations"][0]["result"]
    return (
        json.loads(annotation_result)
        if isinstance(annotation_result, str)
        else annotation_result
    )


def process_speech_results(
    task, annotation_result, speakers_json, is_audio_segmentation, project_type
):
    from projects.views import convert_annotation_result_to_formatted_json

    is_StandardizedTranscriptionEditing = (
        project_type == "StandardizedTranscriptionEditing"
    )

    if is_audio_segmentation:
        task["data"]["prediction_json"] = convert_annotation_result_to_formatted_json(
            annotation_result, speakers_json, True, False, False
        )
    elif is_StandardizedTranscriptionEditing:
        task["data"][
            "final_transcribed_json"
        ] = convert_annotation_result_to_formatted_json(
            annotation_result,
            speakers_json,
            True,
            False,
            False,
            True,
        )
        task["data"]["transcribed_json"] = task["data"]["final_transcribed_json"]
    else:
        task["data"]["transcribed_json"] = convert_annotation_result_to_formatted_json(
            annotation_result,
            speakers_json,
            True,
            False,
            project_type
            in (
                "AcousticNormalisedTranscriptionEditing",
                "VerbatimTranscriptionCharacterTagging",
            ),
        )


def process_ocr_results(
    task,
    annotation_result,
    is_OCRSegmentCategorization,
    is_OCRSegmentCategorizationEditing,
    is_OCRSegmentCategorisationRelationMappingEditing,
):
    from projects.views import convert_annotation_result_to_formatted_json

    task["data"]["ocr_transcribed_json"] = convert_annotation_result_to_formatted_json(
        annotation_result,
        None,
        False,
        is_OCRSegmentCategorization or is_OCRSegmentCategorizationEditing,
        False,
    )
    if (
        is_OCRSegmentCategorization
        or is_OCRSegmentCategorizationEditing
        or is_OCRSegmentCategorisationRelationMappingEditing
    ):
        bboxes_relation_json = []
        for ann in annotation_result:
            if "type" in ann and ann["type"] == "relation":
                bboxes_relation_json.append(ann)
        task["data"]["bboxes_relation_json"] = bboxes_relation_json
        task_data = (
            json.loads(task["data"]) if isinstance(task["data"], str) else task["data"]
        )
        if "language" in task_data or "ocr_domain" in task_data:
            language = task_data["language"] if "language" in task_data else []
            ocr_domain = task_data["ocr_domain"] if "ocr_domain" in task_data else ""
            task["data"]["annotated_document_details_json"] = {
                "language": language,
                "ocr_domain": ocr_domain,
            }


def process_task(
    task,
    export_type,
    include_input_data_metadata_json,
    dataset_model,
    is_audio_project_type,
):
    task_dict = model_to_dict(task)
    if export_type != "JSON":
        task_dict["data"]["task_status"] = task.task_status

    correct_annotation = task.correct_annotation
    if correct_annotation is None and task.task_status in [ANNOTATED]:
        correct_annotation = task.annotations.all().filter(
            annotation_type=ANNOTATOR_ANNOTATION
        )[0]
    if correct_annotation is None and task.task_status in [REVIEWED]:
        correct_annotation = task.annotations.all().filter(
            annotation_type=REVIEWER_ANNOTATION
        )[0]

    annotator_email = ""
    if correct_annotation is not None:
        try:
            annotator_email = correct_annotation.completed_by.email
        except:
            pass
        annotation_dict = model_to_dict(correct_annotation)
        annotation_dict["created_at"] = str(correct_annotation.created_at)
        annotation_dict["updated_at"] = str(correct_annotation.updated_at)
        task_dict["annotations"] = [OrderedDict(annotation_dict)]
    else:
        task_dict["annotations"] = [OrderedDict({"result": {}})]

    task_dict["data"]["annotator_email"] = annotator_email

    if include_input_data_metadata_json and dataset_model:
        task_dict["data"]["input_data_metadata_json"] = dataset_model.objects.get(
            pk=task_dict["input_data"]
        ).metadata_json

    del task_dict["annotation_users"]
    del task_dict["review_user"]

    if is_audio_project_type:
        data = task_dict["data"]
        del data["audio_url"]
        task_dict["data"] = data

    return OrderedDict(task_dict)


def convert_time_to_seconds(time_str):
    # Split the time string into hours, minutes, seconds, and milliseconds
    hours, minutes, seconds_milliseconds = time_str.split(":")
    seconds, milliseconds = seconds_milliseconds.split(".")

    # Convert each component to integers
    hours = int(hours)
    minutes = int(minutes)
    seconds = int(seconds)
    milliseconds = int(milliseconds)

    # Calculate the total time in seconds
    total_seconds = (hours * 3600) + (minutes * 60) + seconds + (milliseconds / 1000.0)

    return total_seconds


def parse_json_for_ste(input_data_id):
    data_item = SpeechConversation.objects.get(pk=input_data_id)
    data = (
        json.loads(data_item.transcribed_json)
        if isinstance(data_item.transcribed_json, str)
        else data_item.transcribed_json
    )
    if not data:
        return []
    matched_items = {}
    total_duration = data_item.audio_duration
    for item in data["verbatim_transcribed_json"]:
        start_end = (item["start"], item["end"])
        if start_end not in matched_items:
            matched_items[start_end] = {
                "verbatim_transcribed_json": [],
                "vSpeaker_id": [],
                "standardised_transcription": [],
                "sSpeaker_id": [],
                "acoustic_normalised_transcribed_json": [],
            }
        if "text" in item:
            matched_items[start_end]["verbatim_transcribed_json"].append(item["text"])
        if "speaker_id" in item:
            matched_items[start_end]["vSpeaker_id"].append(item["speaker_id"])

    for item in data["standardised_transcription"]:
        start_end = (item["start"], item["end"])
        if start_end not in matched_items:
            matched_items[start_end] = {
                "verbatim_transcribed_json": [],
                "vSpeaker_id": [],
                "standardised_transcription": [],
                "sSpeaker_id": [],
                "acoustic_normalised_transcribed_json": [],
            }
        if "text" in item:
            matched_items[start_end]["standardised_transcription"].append(item["text"])
        if "speaker_id" in item:
            matched_items[start_end]["sSpeaker_id"].append(item["speaker_id"])

    for item in data["acoustic_normalised_transcribed_json"]:
        start_end = (item["start"], item["end"])
        if start_end not in matched_items:
            matched_items[start_end] = {
                "verbatim_transcribed_json": [],
                "vSpeaker_id": [],
                "standardised_transcription": [],
                "sSpeaker_id": [],
                "acoustic_normalised_transcribed_json": [],
            }
        matched_items[start_end]["acoustic_normalised_transcribed_json"].append(
            item["text"]
        )

    output = []
    idx = 1
    for start_end, item in matched_items.items():
        start, end = start_end
        tempId_vb = f"shoonya_{idx}s{generate_random_string(13 - len(str(idx)))}"
        tempId_st = f"shoonya_{idx}s{generate_random_string(13 - len(str(idx)))}"
        if (
            item["acoustic_normalised_transcribed_json"]
            and item["verbatim_transcribed_json"]
        ):
            output.append(
                {
                    "id": tempId_vb,
                    "type": "textarea",
                    "value": {
                        "end": end,
                        "text": item["acoustic_normalised_transcribed_json"],
                        "start": start,
                    },
                    "origin": "manual",
                    "to_name": "audio_url",
                    "from_name": "acoustic_normalised_transcribed_json",
                    "original_length": total_duration,
                }
            )
            output.append(
                {
                    "id": tempId_vb,
                    "type": "labels",
                    "value": {
                        "end": end,
                        "start": start,
                        "labels": item["vSpeaker_id"],
                    },
                    "origin": "manual",
                    "to_name": "audio_url",
                    "from_name": "labels",
                    "original_length": total_duration,
                }
            )
            output.append(
                {
                    "id": tempId_vb,
                    "type": "textarea",
                    "value": {
                        "end": end,
                        "text": item["verbatim_transcribed_json"],
                        "start": start,
                    },
                    "origin": "manual",
                    "to_name": "audio_url",
                    "from_name": "verbatim_transcribed_json",
                    "original_length": total_duration,
                }
            )
        if item["standardised_transcription"]:
            output.append(
                {
                    "id": tempId_st,
                    "type": "labels",
                    "value": {
                        "end": end,
                        "start": start,
                        "labels": item["sSpeaker_id"],
                    },
                    "origin": "manual",
                    "to_name": "audio_url",
                    "from_name": "labels",
                    "original_length": total_duration,
                }
            )
            output.append(
                {
                    "id": tempId_st,
                    "type": "textarea",
                    "value": {
                        "end": end,
                        "text": item["standardised_transcription"],
                        "start": start,
                    },
                    "origin": "manual",
                    "to_name": "audio_url",
                    "from_name": "acoustic_standardised_transcribed_json",
                    "original_length": total_duration,
                }
            )
        idx += 1
    return output


def ann_result_for_ste(ann_result):
    vb_list = []
    ac_list = []
    st_list = []
    sId = "Speaker 0"
    for i, a in enumerate(ann_result):
        if a["from_name"] == "labels":
            continue
        elif a["from_name"] == "acoustic_normalised_transcribed_json":
            text = a["value"]["text"][0]
            if i + 1 < len(ann_result) and ann_result[i + 1]["from_name"] == "labels":
                try:
                    sId = ann_result[i + 1]["value"]["labels"][0]
                except Exception as e:
                    sId = "Speaker 0"
            ac_list.append(
                {
                    "speaker_id": sId,
                    "start": a["value"]["start"],
                    "end": a["value"]["end"],
                    "text": text,
                }
            )
        elif a["from_name"] == "verbatim_transcribed_json":
            text = a["value"]["text"][0]
            if i - 1 > 0 and ann_result[i - 1]["from_name"] == "labels":
                try:
                    sId = ann_result[i - 1]["value"]["labels"][0]
                except Exception as e:
                    sId = "Speaker 0"
            vb_list.append(
                {
                    "speaker_id": sId,
                    "start": a["value"]["start"],
                    "end": a["value"]["end"],
                    "text": text,
                }
            )
        elif a["from_name"] == "acoustic_standardised_transcribed_json":
            text = a["value"]["text"][0]
            if i - 1 > 0 and ann_result[i - 1]["from_name"] == "labels":
                try:
                    sId = ann_result[i - 1]["value"]["labels"][0]
                except Exception as e:
                    sId = "Speaker 0"
            st_list.append(
                {
                    "speaker_id": sId,
                    "start": a["value"]["start"],
                    "end": a["value"]["end"],
                    "text": text,
                }
            )
    return {
        "verbatim_transcribed_json": vb_list,
        "acoustic_normalised_transcribed_json": ac_list,
        "standardised_transcription": st_list,
    }
