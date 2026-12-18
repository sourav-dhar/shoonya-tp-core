"""Send one alert mail through the application's SMTP settings. Executed by backup-alert.sh via
`compose.sh exec -T web python manage.py shell` with _T, _S, _B (base64 recipient, subject, body) prepended.
Prints no address and no exception text, only whether the mail was handed to the SMTP server."""
import base64
import sys

from django.conf import settings
from django.core.mail import send_mail

if not settings.EMAIL_HOST or "console" in settings.EMAIL_BACKEND:
    print("ALERT NOT SENT: SMTP is not configured (no EMAIL_HOST)")
    sys.exit(2)

try:
    sent = send_mail(
        base64.b64decode(_S).decode(),
        base64.b64decode(_B).decode(),
        settings.DEFAULT_FROM_EMAIL,
        [base64.b64decode(_T).decode()],
        fail_silently=False,
    )
except Exception as exc:  # noqa: BLE001 - report the class only; the message may contain the address
    print("ALERT NOT SENT: %s" % type(exc).__name__)
    sys.exit(1)

if not sent:
    print("ALERT NOT SENT: the mail backend accepted 0 messages")
    sys.exit(1)
print("alert mail sent")
