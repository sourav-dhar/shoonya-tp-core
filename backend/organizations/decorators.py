from users.models import User
from rest_framework.response import Response
from .models import Organization
from functools import wraps

PERMISSION_ERROR = {
    "message": "You do not have enough permissions to access this view!"
}
NO_ORGANIZATION_FOUND = {"message": "No matching organization found."}
NO_ORGANIZATION_OWNER_ERROR = {"message": "You do not belong to this organization!"}


# Allow view only if is a organization owner.
def is_organization_owner(f):
    @wraps(f)
    def wrapper(self, request, *args, **kwargs):
        if request.user.is_authenticated and (
            request.user.role == User.ORGANIZATION_OWNER or request.user.is_superuser
        ):
            return f(self, request, *args, **kwargs)
        return Response(PERMISSION_ERROR, status=403)

    return wrapper


# Allow view only if is a organization owner or Admin. For views that only read; the view limits them to their
# own organisation.
def is_organization_owner_or_admin(f):
    @wraps(f)
    def wrapper(self, request, *args, **kwargs):
        if request.user.is_authenticated and (
            request.user.role in (User.ORGANIZATION_OWNER, User.ADMIN)
            or request.user.is_superuser
        ):
            return f(self, request, *args, **kwargs)
        return Response(PERMISSION_ERROR, status=403)

    return wrapper


# Allow detail view only if user is a particular organization's owner.
def is_particular_organization_owner(f):
    @wraps(f)
    def wrapper(self, request, pk=None, *args, **kwargs):
        if request.user.role == User.ORGANIZATION_OWNER or request.user.is_superuser:
            # The organisation is the one in the URL. A body field must never override it.
            organization = Organization.objects.filter(pk=pk).first()
            if organization and "organization" in request.data:
                if str(request.data["organization"]) != str(organization.pk):
                    return Response(PERMISSION_ERROR, status=403)

            if not organization:
                return Response(NO_ORGANIZATION_FOUND, status=404)
            elif request.user.organization != organization:
                return Response(NO_ORGANIZATION_OWNER_ERROR, status=403)
            return f(self, request, pk, *args, **kwargs)
        else:
            return Response(PERMISSION_ERROR, status=403)

    return wrapper
