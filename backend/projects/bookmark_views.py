from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Project, ProjectBookmark
from .serializers import ProjectSerializer


def _accessible_projects(user):
    """Projects a user may see/bookmark: their own organization's (all, for superusers)."""
    qs = Project.objects.all()
    if user.is_superuser:
        return qs
    return qs.filter(workspace_id__organization=user.organization_id)


class UserProjectListView(generics.ListAPIView):
    """Projects bookmarked by the requesting user, most recently bookmarked first."""

    serializer_class = ProjectSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        return _accessible_projects(user).filter(bookmarked_by__user=user).order_by(
            "-bookmarked_by__bookmarked_at"
        )


class BookmarkProjectView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, project_id):
        project = get_object_or_404(_accessible_projects(request.user), pk=project_id)
        _, created = ProjectBookmark.objects.get_or_create(
            user=request.user, project=project
        )
        if created:
            return Response({"detail": "Bookmarked"}, status=status.HTTP_201_CREATED)
        return Response({"detail": "Already bookmarked"}, status=status.HTTP_200_OK)


class UnbookmarkProjectView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, project_id):
        deleted, _ = ProjectBookmark.objects.filter(
            user=request.user, project_id=project_id
        ).delete()
        detail = "Unbookmarked" if deleted else "Not bookmarked"
        return Response({"detail": detail}, status=status.HTTP_200_OK)
