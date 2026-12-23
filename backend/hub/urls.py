from rest_framework import routers

from .export_views import ContributionExclusionViewSet, HubExportViewSet
from .views import HubImportJobViewSet

router = routers.SimpleRouter()
router.register(r"imports", HubImportJobViewSet, basename="hub-import")
router.register(r"exports", HubExportViewSet, basename="hub-export")
router.register(r"exclusions", ContributionExclusionViewSet, basename="hub-exclusion")

urlpatterns = router.urls
