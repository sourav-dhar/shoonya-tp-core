from rest_framework import routers

from .views import HubImportJobViewSet

router = routers.SimpleRouter()
router.register(r"imports", HubImportJobViewSet, basename="hub-import")

urlpatterns = router.urls
