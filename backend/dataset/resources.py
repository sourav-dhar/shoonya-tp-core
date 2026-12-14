"""
Module to store Import-Export resource classes
"""
from import_export.resources import ModelResource
from .models import *
from .mixins import ResourceMixin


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
}
