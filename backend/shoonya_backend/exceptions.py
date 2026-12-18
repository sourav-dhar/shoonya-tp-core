from rest_framework.exceptions import Throttled
from rest_framework.views import exception_handler


def api_exception_handler(exc, context):
    """DRF's handler, plus a ``message`` on rate-limit answers: the frontend shows the ``message`` field
    of an error body and would otherwise fall back to a generic text."""
    response = exception_handler(exc, context)
    if response is not None and isinstance(exc, Throttled):
        wait = int(exc.wait) if exc.wait else 60
        response.data["message"] = (
            "Too many attempts. Please wait %d seconds and try again." % wait
        )
    return response
