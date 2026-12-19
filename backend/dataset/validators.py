"""Field validators of the dataset models. Migrations name these functions: do not move or rename them."""

from django.core.exceptions import ValidationError

from . import document_records


def validate_fields_json(value):
    """Validator of ``DocumentRecord.fields_json`` (the rules are in ``dataset.document_records``)."""
    problems = document_records.fields_problems(value)
    if problems:
        raise ValidationError(problems)
