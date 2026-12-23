"""
Module to store Django REST Framework Serializers for dataset related models
"""
from django_celery_results.models import TaskResult
from rest_framework import serializers

from shoonya_backend.scope import dataset_ids_in_scope, same_organization

from .models import *


class DatasetInstanceSerializer(serializers.ModelSerializer):
    class Meta:
        model = DatasetInstance
        fields = "__all__"

    def validate(self, attrs):
        """A dataset belongs to one organisation, chosen when it is created (only inside the caller's own
        one), never changed afterwards; the people attached to it belong to that organisation."""
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None:
            return attrs
        if self.instance is None:
            org = attrs.get("organisation_id")
            if org is not None and not same_organization(user, org.pk):
                raise serializers.ValidationError(
                    {"organisation_id": "You do not belong to this organisation."}
                )
        else:
            org = self.instance.organisation_id
            if "organisation_id" in attrs and attrs["organisation_id"].pk != org.pk:
                raise serializers.ValidationError(
                    {"organisation_id": "A dataset cannot move to another organisation."}
                )
        if org is not None:
            for person in attrs.get("users") or []:
                if person.organization_id != org.pk:
                    raise serializers.ValidationError(
                        {"users": "People of another organisation cannot use this dataset."}
                    )
        parent = attrs.get("parent_instance_id")
        if parent is not None and parent not in dataset_ids_in_scope(user, [parent]):
            raise serializers.ValidationError(
                {"parent_instance_id": "Source dataset not found."}
            )
        return attrs


class DatasetInstanceUploadSerializer(serializers.Serializer):
    dataset = serializers.FileField()

    class Meta:
        fields = ["dataset"]


class DatasetItemsSerializer(serializers.ModelSerializer):
    class Meta:
        model = DatasetBase
        fields = ["instance_id"]

    def validate_instance_id(self, value):
        """An item is created inside a dataset the caller may use, and never moves to another one."""
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if self.instance is not None and value.pk != self.instance.instance_id_id:
            raise serializers.ValidationError("A data item cannot move to another dataset.")
        if user is not None and value.pk not in dataset_ids_in_scope(user, [value.pk]):
            raise serializers.ValidationError("Dataset not found.")
        return value


class SentenceTextSerializer(serializers.ModelSerializer):
    """
    Serializer for SentenceText data
    """

    metadata_json = serializers.JSONField()

    class Meta:
        model = SentenceText
        fields = "__all__"


class TranslationPairSerializer(serializers.ModelSerializer):
    """
    Serializer for TranslationPair data
    """

    metadata_json = serializers.JSONField()

    class Meta:
        model = TranslationPair
        fields = "__all__"


class QuestionAnswerSerializer(serializers.ModelSerializer):
    """
    Serializer for QuestionAnswer data
    """

    class Meta:
        model = QuestionAnswer
        fields = "__all__"


class SummarizationSerializer(serializers.ModelSerializer):
    """
    Serializer for Summarization data
    """

    class Meta:
        model = Summarization
        fields = "__all__"


class TextAuditSerializer(serializers.ModelSerializer):
    """
    Serializer for TextAudit data
    """

    class Meta:
        model = TextAudit
        fields = "__all__"


class OCRDocumentSerializer(serializers.ModelSerializer):
    """
    Serializer for OCRDocument data
    """

    class Meta:
        model = OCRDocument
        fields = "__all__"


class BlockTextSerializer(serializers.ModelSerializer):
    """
    Serializer for BlockText data
    """

    class Meta:
        model = BlockText
        fields = "__all__"


class TaskResultSerializer(serializers.ModelSerializer):
    """
    Serializer for TaskResult data
    """

    class Meta:
        model = TaskResult
        fields = "__all__"


class ConversationSerializer(serializers.ModelSerializer):
    """
    Serializer for Conversation data
    """

    metadata_json = serializers.JSONField()

    class Meta:
        model = Conversation
        fields = "__all__"


class SpeechConversationSerializer(serializers.ModelSerializer):
    """
    Serializer for Speech Conversation
    """

    metadata_json = serializers.JSONField()

    class Meta:
        model = SpeechConversation
        fields = "__all__"


class DocumentRecordSerializer(serializers.ModelSerializer):
    """
    Serializer for DocumentRecord data

    Every column, including ``answers_json``, the hashes and the provenance: for the items table of those who run the
    organisation only (``get_data_items`` is for its owner, its Admins and superusers). NEVER use it for annotator-facing task data (P1-4a, P3 build their own
    minimal data); a test fails when anything but ``get_data_items`` reaches it through ``SERIALIZER_MAP``.
    """

    class Meta:
        model = DocumentRecord
        fields = "__all__"


# Define a mapping between dataset instance type and serializer
SERIALIZER_MAP = {
    "SentenceText": SentenceTextSerializer,
    "TranslationPair": TranslationPairSerializer,
    "QuestionAnswer": QuestionAnswerSerializer,
    "Summarization": SummarizationSerializer,
    "TextAudit": TextAuditSerializer,
    "OCRDocument": OCRDocumentSerializer,
    "BlockText": BlockTextSerializer,
    "Conversation": ConversationSerializer,
    "SpeechConversation": SpeechConversationSerializer,
    "DocumentRecord": DocumentRecordSerializer,
}

# class CollectionDatasetSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = CollectionDataset
#         fields = '__all__'

# class SpeechCollectionSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = SpeechCollection
#         fields = '__all__'

# class SpeechRecognitionSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = SpeechRecognition
#         fields = '__all__'

# class MonolingualSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = Monolingual
#         fields = '__all__'

# class TranslationSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = Translation
#         fields = '__all__'

# class OCRSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = OCR
#         fields = '__all__'

# class VideoSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = Video
#         fields = '__all__'

# class VideoChunkSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = VideoChunk
#         fields = '__all__'
