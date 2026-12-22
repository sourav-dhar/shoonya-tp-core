from django.apps import AppConfig


class HubConfig(AppConfig):
    """The Django side of the Hugging Face connection; all traffic to the Hub is in the hub-io container (hubio/)."""

    name = "hub"
    default_auto_field = "django.db.models.AutoField"
