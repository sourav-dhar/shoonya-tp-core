"""Keeps signed addresses and tokens out of logs and error messages.

The Hub library writes whole URLs (a CDN address carries its signature in the query) into its log lines and
exceptions, and an HTTP library may quote a header. `install` rewrites every log record when it is created, so it
holds for every logger and handler, including the ones Celery adds later. `print` does not pass through it.
"""

import logging
import re

# a query string: a "?" followed, without a space, by something holding "="
QUERY = re.compile(r"\?(?=[^\s'\"<>]*=)[^\s'\"<>]*")
BEARER = re.compile(r"(?i)\b(bearer)\s+[^\s'\"]+")
HUB_TOKEN = re.compile(r"\bhf_[A-Za-z0-9]{10,}")
USER_IN_ADDRESS = re.compile(r"(://)[^/\s'\"]+@")


def redact(text):
    text = QUERY.sub("?<redacted>", text)
    text = BEARER.sub(r"\1 <redacted>", text)
    text = HUB_TOKEN.sub("<redacted>", text)
    return USER_IN_ADDRESS.sub(r"\1<redacted>@", text)


def install():
    make = logging.getLogRecordFactory()
    if getattr(make, "redacts", False):
        return

    def make_redacted(*args, **kwargs):
        record = make(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:  # wrong arguments for the format: still redact what there is
            message = f"{record.msg} {record.args}"
        record.msg, record.args = redact(message), None
        if record.exc_info:
            # render the traceback here and drop the exception, so that no formatter renders it again
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return record

    make_redacted.redacts = True
    logging.setLogRecordFactory(make_redacted)
