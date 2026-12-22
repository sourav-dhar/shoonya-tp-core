import json
import random
import re
from copy import deepcopy
from collections import OrderedDict
from urllib.parse import parse_qsl

from celery import shared_task
from celery.utils.log import get_task_logger
from dataset import models as dataset_models
from django.forms.models import model_to_dict
from filters import filter
from filters.lookups import LookupRefused, parse_filter_string
from users.models import User

from tasks.models import Annotation as Annotation_model
from tasks.models import *
from tasks.models import Task
from utils.monolingual.sentence_splitter import split_sentences
from dataset.models import DatasetInstance
from . import custom_export
from .label_config_source import (
    CUSTOM_PROJECT_TYPE,
    schema_write_lock,
    served_label_config,
)
from .models import *
from .registry_helper import ProjectRegistry
from .utils import (
    conversation_wordcount,
    no_of_words,
    conversation_sentence_count,
    ann_result_for_ste,
)
from .annotation_registry import *

# Celery logger settings
logger = get_task_logger(__name__)


## Utility functions for the tasks
def stringify_json(json):
    string = ""
    for key, value in json.items():
        string += f"{key}: {value}, "
    return string[0:-1]


def create_automatic_annotations(tasks, automatic_annotation_creation_mode):
    user = User.objects.get(id=1)
    project = tasks[0].project_id
    project.annotators.add(user)
    project.annotation_reviewers.add(user)
    project.review_supercheckers.add(user)
    project.is_published = True
    project.save()
    project_annotation_fields_list = list(
        ANNOTATION_REGISTRY_DICT[project.project_type].keys()
    )
    if automatic_annotation_creation_mode in ["annotation", "review", "supercheck"]:
        for task in tasks:
            if task.input_data.draft_data_json != None:
                draft_data_json_fields_list = list(
                    task.input_data.draft_data_json.keys()
                )
                if set(project_annotation_fields_list).issubset(
                    set(draft_data_json_fields_list)
                ):
                    task.annotation_users.add(user)
                    task.task_status = ANNOTATED
                    task.save()
                    base_annotation_obj = Annotation_model(
                        result=draft_data_json_to_annotation_result(
                            task.input_data.draft_data_json,
                            task.project_id.project_type,
                            task.input_data.id,
                        ),
                        task=task,
                        completed_by=user,
                        annotation_status=LABELED,
                        annotation_type=ANNOTATOR_ANNOTATION,
                        annotation_source=AUTOMATIC_ANNOTATION,
                    )
                    base_annotation_obj.save()
                    if task.project_id.project_stage == ANNOTATION_STAGE:
                        task.correct_annotation = base_annotation_obj
                        task.save()

    if automatic_annotation_creation_mode in ["review", "supercheck"]:
        for task in tasks:
            if task.input_data.draft_data_json != None:
                ann_type = task.input_data.draft_data_json.get("annotation_type", 3)
                if ann_type < 2:
                    continue
                draft_data_json_fields_list = list(
                    task.input_data.draft_data_json.keys()
                )
                if set(project_annotation_fields_list).issubset(
                    set(draft_data_json_fields_list)
                ):
                    task.review_user = user
                    task.task_status = REVIEWED
                    task.save()
                    annotator_anno = Annotation_model.objects.filter(
                        task=task, annotation_type=ANNOTATOR_ANNOTATION
                    )[0]
                    base_annotation_obj = Annotation_model(
                        result=annotator_anno.result,
                        task=task,
                        completed_by=user,
                        annotation_status=ACCEPTED,
                        parent_annotation=annotator_anno,
                        annotation_type=REVIEWER_ANNOTATION,
                        annotation_source=AUTOMATIC_ANNOTATION,
                    )
                    base_annotation_obj.save()
                    if task.project_id.project_stage == REVIEW_STAGE:
                        task.correct_annotation = base_annotation_obj
                        task.save()

    if automatic_annotation_creation_mode in ["supercheck"]:
        for task in tasks:
            if task.input_data.draft_data_json != None:
                ann_type = task.input_data.draft_data_json.get("annotation_type", 3)
                if ann_type < 3:
                    continue
                draft_data_json_fields_list = list(
                    task.input_data.draft_data_json.keys()
                )
                if set(project_annotation_fields_list).issubset(
                    set(draft_data_json_fields_list)
                ):
                    task.super_check_user = user
                    task.task_status = SUPER_CHECKED
                    task.save()
                    reviewer_anno = Annotation_model.objects.filter(
                        task=task, annotation_type=REVIEWER_ANNOTATION
                    )[0]
                    base_annotation_obj = Annotation_model(
                        result=reviewer_anno.result,
                        task=task,
                        completed_by=user,
                        annotation_status=VALIDATED,
                        parent_annotation=reviewer_anno,
                        annotation_type=SUPER_CHECKER_ANNOTATION,
                        annotation_source=AUTOMATIC_ANNOTATION,
                    )
                    base_annotation_obj.save()
                    if task.project_id.project_stage == SUPERCHECK_STAGE:
                        task.correct_annotation = base_annotation_obj
                        task.save()


def create_custom_tasks(items, project):
    """Tasks of a custom project for ``items``, made while the project's row is locked: a new schema version
    published at the same time either waits and rewrites these tasks too, or is the one they are made from."""
    with schema_write_lock(project):
        return _build_custom_tasks(items, project)


def _build_custom_tasks(items, project):
    """Tasks of a custom project (design spec B.6): ``{record_id, language, f_<name>}`` for the fields of the
    project's active schema and nothing else, so no unused column, provenance or fingerprint of the record reaches
    an annotator's browser. ``items`` are what ``filter_data_items`` returns (``id``, ``language``,
    ``fields_json``, ``external_id``). No prediction, no automatic annotation: neither needs a user or a registry
    entry here."""
    from .annotation_schema.task_data import task_data_for
    from .label_config_source import active_schema

    schema = active_schema(project)
    if schema is None:
        raise ValueError("The custom project has no schema version.")
    already_tasked = set()
    if project.sampling_mode == BATCH:
        # a record that already has a task in another batch project of this type is skipped, as for the fixed types
        already_tasked = set(
            Task.objects.filter(
                input_data_id__in=[item["id"] for item in items],
                project_id__project_type=project.project_type,
                project_id__sampling_mode=BATCH,
            ).values_list("input_data_id", flat=True)
        )
    tasks = []
    unreadable = []
    for item in items:
        if item["id"] in already_tasked:
            continue
        try:
            data = task_data_for(schema, item["fields_json"], item["language"], item["id"])
        except (TypeError, ValueError):
            # a record whose fields_json is not an object (only possible if it was written around the model's checks):
            # it gets no task, the others do
            unreadable.append(item["id"])
            continue
        tasks.append(Task(data=data, project_id=project, input_data_id=item["id"]))
    if unreadable:
        logger.warning(
            "Project %s: %d of %d records could not be read and got no task (record ids: %s)",
            project.pk,
            len(unreadable),
            len(items),
            unreadable[:50],
        )
    Task.objects.bulk_create(tasks)
    return tasks


def create_tasks_from_dataitems(items, project):
    if project.project_type == CUSTOM_PROJECT_TYPE:
        return create_custom_tasks(items, project)
    project_type = project.project_type
    registry_helper = ProjectRegistry.get_instance()
    input_dataset_info = registry_helper.get_input_dataset_and_fields(project_type)
    output_dataset_info = registry_helper.get_output_dataset_and_fields(project_type)
    variable_parameters = project.variable_parameters
    project_type_lower = project_type.lower()
    is_translation_project = "translation" in project_type_lower
    is_conversation_project = "conversation" in project_type_lower
    is_editing_project = "editing" in project_type_lower
    is_audio_project = "audio" in project_type_lower or project_type == "VerbatimTranscriptionCharacterTagging"

    data_object = dataset_models.DatasetBase.objects.get(pk=items[0]["id"])
    insta_id = data_object.instance_id_id
    dataset_type1 = ""
    dsi = DatasetInstance.objects.filter(instance_id=insta_id)
    dataset_type1 = dsi[0].dataset_type

    # Create task objects
    tasks = []
    for item in items:
        data_id = item["id"]
        if "variable_parameters" in output_dataset_info["fields"]:
            for var_param in output_dataset_info["fields"]["variable_parameters"]:
                item[var_param] = variable_parameters[var_param]
        if "copy_from_input" in output_dataset_info["fields"]:
            for input_field, output_field in output_dataset_info["fields"][
                "copy_from_input"
            ].items():
                if output_field == input_field:
                    continue
                item[output_field] = item[input_field]
                del item[input_field]
        if "copy_from_parent" in input_dataset_info:
            if not item.get("parent_data"):
                raise Exception("Item does not have a parent")
            try:
                # get the parent class from the registry and get the parent object
                parent_class = input_dataset_info["parent_class"]
                parent_data = model_to_dict(
                    getattr(dataset_models, parent_class).objects.get(
                        id=item["parent_data"]
                    )
                )
                for input_field, output_field in input_dataset_info[
                    "copy_from_parent"
                ].items():
                    item[output_field] = parent_data[input_field]
            except dataset_models.DatasetBase.DoesNotExist:
                raise Exception("Parent data not found")
        data = dataset_models.DatasetBase.objects.get(pk=data_id)

        # Remove data id because it's not needed in task.data
        del item["id"]
        task = Task(data=item, project_id=project, input_data=data)
        if is_translation_project or dataset_type1 == "TranslationPair":
            if is_conversation_project:
                field_name = (
                    "source_conversation_json"
                    if is_editing_project
                    else "conversation_json"
                )
                task.data["word_count"] = conversation_wordcount(task.data[field_name])
                task.data["sentence_count"] = conversation_sentence_count(
                    task.data[field_name]
                )
            else:
                task.data["word_count"] = no_of_words(task.data["input_text"])
        if is_audio_project:
            indx = 0
            for speaker in task.data["speakers_json"]:
                field_name = "speaker_" + str(indx) + "_details"
                task.data[field_name] = stringify_json(task.data["speakers_json"][indx])
                indx += 1
        # checking if a task for the data item already exists for batch mode
        if project.sampling_mode == BATCH:
            existing_task = Task.objects.filter(
                input_data=data,
                project_id__project_type=project.project_type,
                project_id__sampling_mode=BATCH,
            )
            if existing_task:
                continue
        tasks.append(task)
    # Bulk create the tasks
    Task.objects.bulk_create(tasks)

    if (
        project.metadata_json is not None
        and "automatic_annotation_creation_mode" in project.metadata_json
    ):
        create_automatic_annotations(
            tasks, project.metadata_json["automatic_annotation_creation_mode"]
        )
    if input_dataset_info["prediction"] is not None:
        user_object = User.objects.get(email="prediction@ai4bharat.org")

        predictions = []
        prediction_field = input_dataset_info["prediction"]
        for task, item in zip(tasks, items):
            if project_type == "SentenceSplitting":
                item[prediction_field] = [
                    {
                        "value": {
                            "text": [
                                "\n".join(
                                    split_sentences(item["text"], item["language"])
                                )
                            ]
                        },
                        "id": "0",
                        "from_name": "splitted_text",
                        "to_name": "text",
                        "type": "textarea",
                    }
                ]
                prediction = Annotation_model(
                    result=item[prediction_field], task=task, completed_by=user_object
                )
                predictions.append(prediction)
        #
        # Prediction.objects.bulk_create(predictions)
        Annotation_model.objects.bulk_create(predictions)
    return tasks


#: Largest sampling seed (an integer) the create-project route accepts; a text seed is at most 64 characters.
MAX_SAMPLING_SEED = 2**63 - 1


def valid_sampling_seed(seed):
    """True for an integer 0..2**63-1 (not a bool) or a non-empty text of at most 64 characters."""
    if isinstance(seed, bool):
        return False
    if isinstance(seed, int):
        return 0 <= seed <= MAX_SAMPLING_SEED
    return isinstance(seed, str) and 0 < len(seed) <= 64


def check_filter_string(project_type, filter_string):
    """Raise ``LookupRefused`` unless ``filter_string`` only uses whitelisted lookups on the item model of
    ``project_type`` (the model itself when the type is unknown to the registry: key syntax only)."""
    model = None
    try:
        info = ProjectRegistry.get_instance().get_input_dataset_and_fields(project_type)
        model = getattr(dataset_models, info["dataset_type"])
    except Exception:
        model = None
    parse_filter_string(filter_string, model, keep_blank_values=True)
    if project_type == CUSTOM_PROJECT_TYPE:
        refuse_numeric_json_lookups(filter_string)


#: operators that compare numbers; on a key inside a JSON column the database compares the text (a JSON number is
#: not ordered like a number there), so they would select the wrong records without saying so (P1-3 finding)
NUMERIC_LOOKUPS = ("gt", "gte", "lt", "lte", "range")


def refuse_numeric_json_lookups(filter_string):
    """Raise ``LookupRefused`` for ``fields_json__<key>__gt|gte|lt|lte=...`` until the lookup module can compare
    the numbers in a JSON column."""
    for key, _ in parse_qsl(filter_string or "", keep_blank_values=True):
        parts = key.split("__")
        if parts[0] == "fields_json" and len(parts) > 2 and parts[-1] in NUMERIC_LOOKUPS:
            raise LookupRefused(
                "a number comparison (%s) on a key of fields_json is not supported yet; use the text lookups "
                "(exact, icontains, startswith...) or a real column such as language" % parts[-1]
            )


def filter_data_items(
    project_type, dataset_instance_ids, filter_string, ids_to_exclude=None
):
    """Function to apply filtering for tasks.

    Args:
        project_type (str): Describes the type of project passed by the user
        dataset_instance_ids (int): ID of the dataset that has been provided for the annotation task
        filter_string (str): _description_
        ids_to_exclude(list): List of ids that need to be filtered(excluded) from the result
    """

    # Load the dataset model from the instance id using the project registry
    registry_helper = ProjectRegistry.get_instance()
    input_dataset_info = registry_helper.get_input_dataset_and_fields(project_type)

    dataset_model = getattr(dataset_models, input_dataset_info["dataset_type"])

    # Get items corresponding to the instance id
    data_items = dataset_model.objects.filter(
        instance_id__in=dataset_instance_ids
    ).order_by("id")
    if dataset_model is dataset_models.DocumentRecord:
        # a withdrawn record never becomes a task (design spec D.8; it is also left out of every export)
        data_items = data_items.filter(withdrawn_at__isnull=True)

    # Apply filtering
    query_params = parse_filter_string(
        filter_string, dataset_model, keep_blank_values=True
    )
    query_params = filter.fix_booleans_in_dict(query_params)
    filtered_items = filter.filter_using_dict_and_queryset(query_params, data_items)

    # Create tasks from the filtered items
    if ids_to_exclude is not None:
        filtered_items = filtered_items.exclude(
            id__in=ids_to_exclude.values("input_data")
        )
    # Get the input dataset fields from the filtered items
    if input_dataset_info["prediction"] is not None:
        filtered_items = list(
            filtered_items.values(
                "id", *input_dataset_info["fields"], input_dataset_info["prediction"]
            )
        )
    else:
        filtered_items = list(
            filtered_items.values("id", *input_dataset_info["fields"])
        )
    return filtered_items


#### CELERY SHARED TASKS


@shared_task(queue="default")
def create_parameters_for_task_creation(
    project_type,
    dataset_instance_ids,
    filter_string,
    sampling_mode,
    sampling_parameters,
    variable_parameters,
    project_id,
    automatic_annotation_creation_mode,
) -> None:
    """Function to create the paramters for the task creation process. The function is passed arguments from the frontend which decide how the sentences have to be filtered and sampled.

    Args:
        project_type (str): Describes the type of project passed by the user
        dataset_instance_ids (int): ID of the dataset that has been provided for the annotation task
        filter_string (str): _description_
        sampling_mode (str): Method of sampling
        sampling_parameters (dict): Parameters for sampling
        variable_parameters (dict): _description_
        project_id (int): ID of the project object created in this iteration
        automatic_annotation_creation_mode: Creation mode for tasks
    """

    filtered_items = filter_data_items(
        project_type, dataset_instance_ids, filter_string
    )

    # Apply sampling
    if sampling_mode == RANDOM:
        try:
            sampling_count = sampling_parameters["count"]
        except KeyError:
            sampling_fraction = sampling_parameters["fraction"]
            sampling_count = int(sampling_fraction * len(filtered_items))
        # Seeded, so that the sample can be drawn again: the seed is the one the caller gave, else the project id,
        # and it is stored in the project's sampling parameters either way. The global random state is not touched.
        sampling_seed = (sampling_parameters or {}).get("sampling_seed")
        if sampling_seed is None:
            sampling_seed = project_id
        elif isinstance(sampling_seed, str) and re.fullmatch(r"[0-9]{1,18}", sampling_seed):
            sampling_seed = int(sampling_seed)  # the text "5" and the integer 5 are one seed
        sampled_items = random.Random(sampling_seed).sample(
            filtered_items, k=sampling_count
        )
    elif sampling_mode == BATCH:
        batch_size = sampling_parameters["batch_size"]
        try:
            batch_number = sampling_parameters["batch_number"]
            if len(batch_number) == 0:
                batch_number = [1]
        except KeyError:
            batch_number = [1]
        sampled_items = []
        for batch_num in batch_number:
            sampled_items += filtered_items[
                batch_size * (batch_num - 1) : batch_size * batch_num
            ]
    else:
        sampled_items = filtered_items
    # Load the project object using the project id
    project = Project.objects.get(pk=project_id)
    if sampling_mode == RANDOM:
        stored = dict(project.sampling_parameters_json or {})
        stored["sampling_seed"] = sampling_seed
        project.sampling_parameters_json = stored

    # Set the labelstudio label config
    registry_helper = ProjectRegistry.get_instance()
    if project.project_type == CUSTOM_PROJECT_TYPE:
        # generated from the project's schema version, never from the registry or a request
        label_config = served_label_config(project)
    else:
        label_config = registry_helper.get_label_studio_jsx_payload(project_type)

    project.label_config = label_config
    project.save()

    # Create Tasks from Parameters
    tasks = create_tasks_from_dataitems(sampled_items, project)


@shared_task(queue="default")
def export_project_in_place(
    annotation_fields, project_id, project_type, get_request_data
) -> None:
    """Function to export the output texts for a task into the dataset instance

    Args:
        annotation_fields (list): List of annotated fields to be exported
        project_id (int): ID of the project to which the tasks belong
        project_type (str): Type of project
        get_request_data (dict): Dictionary of the GET request data
    """

    # the answers of a custom project are not the label-studio-converter columns the code below writes
    project = Project.objects.get(pk=project_id)
    if project.project_type == CUSTOM_PROJECT_TYPE:
        report = custom_export.export_in_place(project)
        message = "Exported %d items (%d changed). %s" % (
            report["exported"],
            report["changed"],
            custom_export.describe(report),
        )
        logger.info("Project %s: %s", project.pk, message)
        return message.strip()

    # Read registry to get output dataset model, and output fields
    registry_helper = ProjectRegistry.get_instance()
    output_dataset_info = registry_helper.get_output_dataset_and_fields(project_type)

    dataset_model = getattr(dataset_models, output_dataset_info["dataset_type"])

    # Get all the accepted tasks for the project
    if project.project_stage == REVIEW_STAGE:
        tasks = Task.objects.filter(
            project_id__exact=project, task_status__in=[REVIEWED]
        )
    elif project.project_stage == SUPERCHECK_STAGE:
        tasks = Task.objects.filter(
            project_id__exact=project, task_status__in=[SUPER_CHECKED]
        )
    else:
        tasks = Task.objects.filter(
            project_id__exact=project, task_status__in=[ANNOTATED]
        )

    data_items = []

    # List for storing tasks fetched with modified data to the task_dict
    tasks_list = []

    # List for storing the annotated tasks that have been accepted as correct annotation
    annotated_tasks = []
    for task in tasks:
        task_dict = model_to_dict(task)
        # Rename keys to match label studio converter
        # task_dict['id'] = task_dict['task_id']
        # del task_dict['task_id']
        if task.correct_annotation is not None:
            annotated_tasks.append(task)
            annotation_dict = model_to_dict(task.correct_annotation)
            # annotation_dict['result'] = annotation_dict['result_json']
            # del annotation_dict['result_json']
            task_dict["annotations"] = [OrderedDict(annotation_dict)]

        del task_dict["annotation_users"]
        del task_dict["review_user"]
        tasks_list.append(OrderedDict(task_dict))
    if output_dataset_info["dataset_type"] == "Conversation":
        tasks_annotations = tasks_list
    else:
        download_resources = True
        tasks_df = DataExport.export_csv_file(
            project, tasks_list, download_resources, get_request_data
        )
        tasks_annotations = json.loads(tasks_df.to_json(orient="records"))

    export_excluded_task_ids = []

    is_SpeechConversation = output_dataset_info["dataset_type"] == "SpeechConversation"
    is_AcousticNormalisedTranscriptionEditing = project_type in (
        "AcousticNormalisedTranscriptionEditing",
        "VerbatimTranscriptionCharacterTagging",
    )    
    is_ConversationVerification = project.project_type == "ConversationVerification"
    bboxes_relation_json = []
    annotated_document_details_json = {}
    for ta, tl, task in zip(tasks_annotations, tasks_list, annotated_tasks):
        if is_SpeechConversation:
            try:
                ta_labels = json.loads(ta["labels"])
            except Exception as error:
                print(task.id)
                print(error)
                export_excluded_task_ids.append(task.id)
                continue
            if is_AcousticNormalisedTranscriptionEditing:
                try:
                    ta_transcribed_json = json.loads(ta["verbatim_transcribed_json"])
                except json.JSONDecodeError:
                    ta_transcribed_json = [ta["verbatim_transcribed_json"]]
                except KeyError:
                    ta_transcribed_json = len(ta_labels) * [""]
                if len(ta_labels) != len(ta_transcribed_json):
                    export_excluded_task_ids.append(task.id)
                    continue
                try:
                    ta_acoustic_transcribed_json = json.loads(
                        ta["acoustic_normalised_transcribed_json"]
                    )
                except json.JSONDecodeError:
                    ta_acoustic_transcribed_json = [
                        ta["acoustic_normalised_transcribed_json"]
                    ]
                except KeyError:
                    ta_acoustic_transcribed_json = len(ta_labels) * [""]
                if len(ta_labels) != len(ta_acoustic_transcribed_json):
                    export_excluded_task_ids.append(task.id)
                    continue
            else:
                try:
                    ta_transcribed_json = json.loads(ta["transcribed_json"])
                except json.JSONDecodeError:
                    ta_transcribed_json = [ta["transcribed_json"]]
                except KeyError:
                    ta_transcribed_json = len(ta_labels) * [""]
                if len(ta_labels) != len(ta_transcribed_json):
                    export_excluded_task_ids.append(task.id)
                    continue

        task.output_data = task.input_data
        task.save()
        data_item = dataset_model.objects.get(id__exact=tl["input_data"])
        try:
            for field in annotation_fields:
                # Check being done for rating as Label studio stores all the data in string format
                # We need to store the rating in integer format
                if field == "rating":
                    setattr(data_item, field, int(ta[field]))
                elif field == "transcribed_json" or field == "prediction_json":
                    speakers_details = data_item.speakers_json
                    for idx in range(len(ta_transcribed_json)):
                        ta_labels[idx]["text"] = ta_transcribed_json[idx]
                        speaker_id = next(
                            speaker
                            for speaker in speakers_details
                            if speaker["name"] == ta_labels[idx]["labels"][0]
                        )["speaker_id"]
                        ta_labels[idx]["speaker_id"] = speaker_id
                        del ta_labels[idx]["labels"]
                        if is_AcousticNormalisedTranscriptionEditing:
                            temp = deepcopy(ta_labels[idx])
                            temp["text"] = ta_acoustic_transcribed_json[idx]
                            ta_acoustic_transcribed_json[idx] = temp
                    if is_AcousticNormalisedTranscriptionEditing:
                        ta_transcribed_json = {
                            "verbatim_transcribed_json": ta_labels,
                            "acoustic_normalised_transcribed_json": ta_acoustic_transcribed_json,
                            "standardised_transcription": "",
                        }
                        setattr(data_item, field, ta_transcribed_json)
                    else:
                        setattr(data_item, field, ta_labels)
                elif field == "conversation_json":
                    if is_ConversationVerification:
                        conversation_json = data_item.unverified_conversation_json
                    else:
                        conversation_json = (
                            data_item.machine_translated_conversation_json
                        )
                    for idx1 in range(len(conversation_json)):
                        for idx2 in range(len(conversation_json[idx1]["sentences"])):
                            conversation_json[idx1]["sentences"][idx2] = ""
                    for result in tl["annotations"][0]["result"]:
                        if result["to_name"] != "quality_status":
                            to_name_list = result["to_name"].split("_")
                            idx1 = int(to_name_list[1])
                            idx2 = int(to_name_list[2])
                            conversation_json[idx1]["sentences"][idx2] = ".".join(
                                map(str, result["value"]["text"])
                            )
                    setattr(data_item, field, conversation_json)
                elif field == "domain":
                    setattr(
                        data_item,
                        field,
                        ",".join(json.loads(ta[field])[0]["taxonomy"][0]),
                    )
                elif field == "conversation_quality_status":
                    conversation_quality_status = ""
                    for result in tl["annotations"][0]["result"]:
                        if result["to_name"] == "quality_status":
                            conversation_quality_status = result["value"]["choices"][0]
                            break
                    setattr(data_item, field, conversation_quality_status)
                elif field == "ocr_transcribed_json":
                    ta_ocr_transcribed_json = []
                    ann = (
                        json.loads(tl["annotations"])
                        if isinstance(tl["annotations"], str)
                        else tl["annotations"]
                    )
                    for idx in range(len(json.loads(ta["annotation_bboxes"]))):
                        if ta["annotation_labels"] is not None and isinstance(
                            json.loads(ta["annotation_labels"]), list
                        ):
                            ta_ocr_transcribed_json.append(
                                json.loads(ta["annotation_labels"])[idx]
                            )
                        else:
                            ta_ocr_transcribed_json.append(
                                json.loads(ta["annotation_bboxes"])[idx]
                            )
                        # QUICKFIX for adjusting tasks_annotations
                        ta["annotation_transcripts"] = (
                            ta["ocr_transcribed_json"]
                            if "ocr_transcribed_json" in ta
                            else ""
                        )
                        if (
                            len(json.loads(ta["annotation_bboxes"])) > 1
                            and ta["annotation_transcripts"]
                            and type(json.loads(ta["annotation_transcripts"])) == list
                        ):
                            try:
                                ta_ocr_transcribed_json[-1]["text"] = json.loads(
                                    ta["annotation_transcripts"]
                                )[idx]
                            except:
                                ta_ocr_transcribed_json[-1]["text"] = ""
                            ta_ocr_transcribed_json[-1]["id"] = (
                                ann[0]["result"][idx * 2]["id"]
                                if "id" in ann[0]["result"][idx * 2]
                                else ""
                            )
                        else:
                            try:
                                ta_ocr_transcribed_json[-1]["text"] = ta[
                                    "annotation_transcripts"
                                ]
                            except:
                                ta_ocr_transcribed_json[-1]["text"] = ""
                            ta_ocr_transcribed_json[-1]["id"] = (
                                ann[0]["result"][idx * 2]["id"]
                                if "id" in ann[0]["result"][idx * 2]
                                else ""
                            )
                            ta_ocr_transcribed_json[-1]["parentID"] = (
                                ann[0]["result"][idx * 2]["parentID"]
                                if "parentID" in ann[0]["result"][idx * 2]
                                else ""
                            )
                    bboxes_relation_json, annotated_document_details_json = [], []
                    for r in ann[0]["result"]:
                        if "type" in r and r["type"] == "relation":
                            bboxes_relation_json.append(r)
                    task_data = (
                        json.loads(task.data)
                        if isinstance(task.data, str)
                        else task.data
                    )
                    if "language" in task_data or "ocr_domain" in task_data:
                        language = (
                            task_data["language"] if "language" in task_data else []
                        )
                        ocr_domain = (
                            task_data["ocr_domain"] if "ocr_domain" in task_data else ""
                        )
                        annotated_document_details_json = {
                            "language": language,
                            "ocr_domain": ocr_domain,
                        }
                        setattr(
                            data_item,
                            "annotated_document_details_json",
                            annotated_document_details_json,
                        )
                    if bboxes_relation_json:
                        setattr(data_item, "bboxes_relation_json", bboxes_relation_json)
                    setattr(data_item, field, ta_ocr_transcribed_json)
                elif field == "final_transcribed_json":
                    ta_transcribed_json = ann_result_for_ste(
                        task.correct_annotation.result
                    )
                    setattr(data_item, field, ta_transcribed_json)
                elif field == "issues":
                    # Multi-select choices are exported as {"choices": [...]}; store a plain
                    # comma-separated list instead (empty when the auditor ticked nothing).
                    raw_issues = ta.get(field)
                    try:
                        issues = json.loads(raw_issues)["choices"] if raw_issues else []
                    except (TypeError, ValueError, KeyError):
                        issues = []
                    setattr(data_item, field, ", ".join(issues))
                else:
                    setattr(data_item, field, ta[field])
            data_items.append(data_item)
        except Exception as e:
            export_excluded_task_ids.append(task.id)
    # Write json to dataset columns
    if bboxes_relation_json:
        annotation_fields.append("bboxes_relation_json")
    if annotated_document_details_json:
        annotation_fields.append("annotated_document_details_json")
    dataset_model.objects.bulk_update(data_items, annotation_fields)

    tasks = tasks.exclude(id__in=export_excluded_task_ids)
    tasks.update(task_status=EXPORTED)

    return f"Exported {len(data_items)} items."


@shared_task(queue="default")
def export_project_new_record(
    annotation_fields,
    project_id,
    project_type,
    export_dataset_instance_id,
    task_annotation_fields,
    get_request_data,
) -> None:
    """_summary_

    Args:
        annotation_fields (list): List of annotated fields to be exported
        project_id (int): ID of the project to which the tasks belong
        project_type (str): Type of project
        export_dataset_instance_id (int):ID of the dataset where the export is happening
        task_annotation_fields (list): List of annotated task
        get_request_data (dict): Dictionary of the GET request data
    """

    # Read registry to get output dataset model, and output fields
    registry_helper = ProjectRegistry.get_instance()
    output_dataset_info = registry_helper.get_output_dataset_and_fields(project_type)

    dataset_model = getattr(dataset_models, output_dataset_info["dataset_type"])

    # Get the export dataset instance
    export_dataset_instance = dataset_models.DatasetInstance.objects.get(
        instance_id__exact=export_dataset_instance_id
    )

    # Get project object
    project = Project.objects.get(pk=project_id)

    # Get all the accepted tasks for the project

    if project.project_stage == REVIEW_STAGE:
        tasks = Task.objects.filter(
            project_id__exact=project, task_status__in=[REVIEWED]
        )
    elif project.project_stage == SUPERCHECK_STAGE:
        tasks = Task.objects.filter(
            project_id__exact=project, task_status__in=[SUPER_CHECKED]
        )
    else:
        tasks = Task.objects.filter(
            project_id__exact=project, task_status__in=[ANNOTATED]
        )

    tasks_list = []
    annotated_tasks = []
    for task in tasks:
        task_dict = model_to_dict(task)
        # Rename keys to match label studio converter
        # task_dict['id'] = task_dict['task_id']
        # del task_dict['task_id']
        if project.project_mode == Annotation:
            if task.correct_annotation is not None:
                annotated_tasks.append(task)
                annotation_dict = model_to_dict(task.correct_annotation)
                # annotation_dict['result'] = annotation_dict['result_json']
                # del annotation_dict['result_json']
                task_dict["annotations"] = [OrderedDict(annotation_dict)]
        elif project.project_mode == Collection:
            annotated_tasks.append(task)
        del task_dict["annotation_users"]
        del task_dict["review_user"]
        tasks_list.append(OrderedDict(task_dict))
    if project.project_mode == Collection:
        for tl, task in zip(tasks_list, annotated_tasks):
            if task.output_data is not None:
                data_item = dataset_model.objects.get(id__exact=task.output_data.id)
            else:
                data_item = dataset_model()
                data_item.instance_id = export_dataset_instance
            for field in annotation_fields:
                setattr(data_item, field, tl["data"][field])
            for field in task_annotation_fields:
                setattr(data_item, field, tl["data"][field])
            data_item.save()
            task.output_data = data_item
            task.save()
    elif project.project_mode == Annotation:
        download_resources = True
        # export_stream, content_type, filename = DataExport.generate_export_file(
        #     project, tasks_list, 'CSV', download_resources, request.GET
        # )
        if dataset_model == getattr(dataset_models, "Conversation"):
            for task in tasks_list:
                if task["output_data"] is not None:
                    data_item = dataset_model.objects.get(id__exact=task["output_data"])
                else:
                    data_item = dataset_model()
                    data_item.instance_id = export_dataset_instance
                    data_item.parent_data = dataset_model.objects.get(
                        id__exact=task["input_data"]
                    )
                for field in annotation_fields:
                    if field == "conversation_json":
                        conversation_json = dataset_model.objects.get(
                            id__exact=task["input_data"]
                        ).conversation_json
                        for idx1 in range(len(conversation_json)):
                            for idx2 in range(
                                len(conversation_json[idx1]["sentences"])
                            ):
                                conversation_json[idx1]["sentences"][idx2] = ""
                        for result in task["annotations"][0]["result"]:
                            to_name_list = result["to_name"].split("_")
                            idx1 = int(to_name_list[1])
                            idx2 = int(to_name_list[2])
                            conversation_json[idx1]["sentences"][idx2] = ".".join(
                                map(str, result["value"]["text"])
                            )
                        setattr(data_item, field, conversation_json)

                for field in task_annotation_fields:
                    setattr(data_item, field, task["data"][field])

                task_instance = Task.objects.get(id=task["id"])
                data_item.save()
                task_instance.output_data = data_item
                task_instance.save()

        else:
            tasks_df = DataExport.export_csv_file(
                project, tasks_list, download_resources, get_request_data
            )
            tasks_annotations = json.loads(tasks_df.to_json(orient="records"))
            for ta, task in zip(tasks_annotations, annotated_tasks):
                # data_item = dataset_model.objects.get(id__exact=task.id.id)
                if task.output_data is not None:
                    data_item = dataset_model.objects.get(id__exact=task.output_data.id)
                else:
                    data_item = dataset_model()
                    data_item.instance_id = export_dataset_instance
                    data_item.parent_data = task.input_data
                for field in annotation_fields:
                    setattr(data_item, field, ta[field])
                for field in task_annotation_fields:
                    setattr(data_item, field, ta[field])
                data_item.save()
                task.output_data = data_item
                task.save()
    tasks.update(task_status=EXPORTED)


@shared_task(queue="default")
def add_new_data_items_into_project(project_id, items):
    """Function to pull the dataitems into the project

    Args:
        project_id (int): ID of the project where the new data items have to be pulled
        items (list) : List of items to be pulled into the project
    """

    # Get project instance
    project = Project.objects.get(pk=project_id)
    new_tasks = create_tasks_from_dataitems(items, project)

    return f"Pulled {len(new_tasks)} new data items into project {project.title}"
