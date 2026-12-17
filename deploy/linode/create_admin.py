"""Create the first organisation and its admin user. Idempotent; prints no secrets.

Run inside the web image (one-off, as the deploy user so it can read the mode-600 credentials file):

  deploy/linode/compose.sh run --rm --no-deps --user "$(id -u):$(id -g)" \
    -v /opt/shoonya/admin-credentials.txt:/run/admin-credentials:ro \
    web python manage.py shell < deploy/linode/create_admin.py

/run/admin-credentials holds KEY=value lines: ADMIN_EMAIL, ADMIN_PASSWORD (and optionally ORG_TITLE).
The user gets role 5 (Organization Owner, as in the local setup), staff/superuser rights, is approved,
and belongs to the organisation, which is what the frontend profile and project pages need.
"""
import os

from organizations.models import Organization
from users.models import User

creds = {}
with open("/run/admin-credentials") as fh:
    for line in fh:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            creds[key.strip()] = value.strip()

email = creds["ADMIN_EMAIL"]
password = creds["ADMIN_PASSWORD"]
org_title = creds.get("ORG_TITLE") or os.environ.get("ORG_TITLE") or "Shoonya TP"

user = User.objects.filter(email=email).first()
created = False
if user is None:
    user = User.objects.create_superuser(email=email, password=password, username="admin")
    created = True

org = Organization.objects.filter(title=org_title).first()
if org is None:
    org = Organization.objects.create(
        title=org_title, email_domain_name="", created_by=user
    )

user.role = User.ORGANIZATION_OWNER
user.organization = org
user.is_staff = True
user.is_superuser = True
user.is_active = True
user.is_approved = True
user.has_accepted_invite = True
user.save()

print(
    "admin user %s; organisation %r (id=%s); role=%s"
    % ("created" if created else "updated", org.title, org.pk, user.role)
)
