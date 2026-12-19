"""
Module to store Import-Export resource classes
"""
import datetime
import json

from django.core.exceptions import ValidationError
from import_export.fields import Field
from import_export.resources import ModelResource
from import_export.widgets import Widget
from .models import *
from .mixins import ResourceMixin
from . import document_records


class DatasetInstanceResource(ModelResource):
    """
    Import/Export Resource for DatasetInstance
    """

    class Meta:
        import_id_fields = ("id",)
        model = DatasetInstance
        skip_diff = True
        force_init_instance = True


class TranslationPairResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for TranslationPair
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = TranslationPair
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class SentenceTextResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for SentenceText
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = SentenceText
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class OCRResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for OCRDocument
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = OCRDocument
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class BlockTextResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for BlockText
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = BlockText
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class ConversationResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for Conversation
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = Conversation
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class SpeechConversationResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for SpeechConversation
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = SpeechConversation
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class QuestionAnswerResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for QuestionAnswer
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = QuestionAnswer
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class SummarizationResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for Summarization
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = Summarization
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class TextAuditResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for TextAudit
    """

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = TextAudit
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


class RecordJSONWidget(Widget):
    """A JSON column as text in a file: Unicode is written as it is (the default widget escapes every Bengali letter
    as ``\\uXXXX``), and an empty cell is an empty object, never ``None`` (the column cannot be null)."""

    def clean(self, value, row=None, **kwargs):
        if isinstance(value, (dict, list)):
            return value
        if value is None or value == "":
            return {}
        return json.loads(value)

    def render(self, value, obj=None):
        if value is None:
            return ""
        return json.dumps(value, ensure_ascii=False)


class DocumentRecordResource(ModelResource, ResourceMixin):
    """
    Import/Export Resource for DocumentRecord (design spec B.1, card P1-3)

    A file may set only ``language`` and ``external_id`` of the record itself (and the task adds ``instance_id``).
    Every other column of the file, whatever it is called (``id``, ``content_hash``, ``source_json``...), is a
    column of the *document* and is packed into ``fields_json`` under a slugged key, so a file can never write the
    provenance, the hashes, the answers or the parent link. The fingerprints are computed when the record is saved.
    """

    fields_json = Field(attribute="fields_json", column_name="fields_json", widget=RecordJSONWidget())
    source_json = Field(attribute="source_json", column_name="source_json", widget=RecordJSONWidget())
    answers_json = Field(attribute="answers_json", column_name="answers_json", widget=RecordJSONWidget())

    #: the columns of the file that are columns of the record
    OWN_COLUMNS = ("language", "external_id", "instance_id")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.file_name = None
        self.uploaded_at = None

    def set_upload_context(self, filename=None):
        """Called by the upload task: the file name and time go into every record's ``source_json``."""
        self.file_name = filename
        self.uploaded_at = datetime.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

    def before_import_row(self, row, row_number=None, **kwargs):
        pairs = [(name, value) for name, value in row.items() if name not in self.OWN_COLUMNS]
        try:
            fields, cleaned = document_records.pack_fields(pairs)
        except document_records.RecordTooLarge as error:
            raise ValidationError({"fields_json": str(error)})
        provenance = {
            "kind": "upload",
            "file_name": self.file_name,
            "uploaded_at": self.uploaded_at,
        }
        if cleaned:
            provenance["cleaned"] = cleaned
        for name, _ in pairs:
            del row[name]
        row["fields_json"] = fields
        row["source_json"] = provenance

    class Meta:
        import_id_fields = ("id",)
        exclude = ("datasetbase_ptr",)
        model = DocumentRecord
        clean_model_instances = True
        skip_diff = True
        force_init_instance = True


# Define a mapping between dataset instance type and resource
RESOURCE_MAP = {
    "TranslationPair": TranslationPairResource,
    "QuestionAnswer": QuestionAnswerResource,
    "Summarization": SummarizationResource,
    "TextAudit": TextAuditResource,
    "SentenceText": SentenceTextResource,
    "OCRDocument": OCRResource,
    "BlockText": BlockTextResource,
    "Conversation": ConversationResource,
    "SpeechConversation": SpeechConversationResource,
    "DocumentRecord": DocumentRecordResource,
}
