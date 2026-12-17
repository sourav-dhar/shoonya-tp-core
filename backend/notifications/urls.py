from django.urls import include, path
from .views import *


urlpatterns = [
    path("", viewNotifications, name="view_notification"),
    # "create" used to be routed to createNotification, an internal helper (not a view) that any
    # anonymous request could hit; it is only called from Python code, so the route is gone.
    path("changeState", mark_seen, name="mark_seen"),
]
