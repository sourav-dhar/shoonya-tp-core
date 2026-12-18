from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import status
from rest_framework.exceptions import Throttled
from rest_framework.response import Response
from rest_framework.views import exception_handler


def api_exception_handler(exc, context):
    """DRF's handler, plus

    * a ``message`` on rate-limit answers: the frontend shows the ``message`` field of an error body and would
      otherwise fall back to a generic text;
    * a 400 instead of a 500 when a value from the request (an id written as a dict or list, a date that is not
      a date) is refused by the database layer while it is turned into a query (review 5, M6). Only the errors
      Django raises for a bad lookup VALUE are translated; any other error stays a 500.
    """
    response = exception_handler(exc, context)
    if response is not None and isinstance(exc, Throttled):
        wait = int(exc.wait) if exc.wait else 60
        response.data["message"] = (
            "Too many attempts. Please wait %d seconds and try again." % wait
        )
    if response is None and _is_bad_lookup_value(exc):
        return Response(
            {"message": "Invalid value in the request."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return response


def _is_bad_lookup_value(exc):
    if isinstance(exc, DjangoValidationError):
        return True
    if isinstance(exc, (TypeError, ValueError)):
        # raised by Field.get_prep_value: "Field 'id' expected a number but got {...}."
        return str(exc).startswith("Field '") and " expected " in str(exc)
    return False
