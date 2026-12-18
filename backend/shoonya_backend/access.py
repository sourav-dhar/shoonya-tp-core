"""Per-action access control for ViewSets.

DRF ignores a ``@permission_classes(...)`` decorator placed on a ViewSet method (only a class attribute or
``@action(permission_classes=...)`` is honoured), which silently left such routes open to anyone. The global
default is now ``IsAuthenticated``; a ViewSet opts specific actions out through this mixin, which also works for
routes wired by hand with ``as_view({"post": "login"})`` (where action kwargs are not applied).
"""
from rest_framework.permissions import AllowAny


class ActionAccessMixin:
    #: Actions callable by anyone. No credentials are even looked at, so a stale or invalid
    #: Authorization header cannot turn a public call (login, password reset) into a 401.
    public_actions = ()
    #: action name -> throttle classes (tuple) applied to that action only.
    throttles_by_action = {}

    def _action_name(self):
        # DRF builds the authenticators before it sets self.action, so derive the action from the
        # request method and the route's action map when needed.
        name = getattr(self, "action", None)
        if name is None:
            request = getattr(self, "request", None)
            action_map = getattr(self, "action_map", None)
            if request is not None and action_map:
                name = action_map.get(request.method.lower())
        return name

    def get_authenticators(self):
        if self._action_name() in self.public_actions:
            return []
        return super().get_authenticators()

    def get_permissions(self):
        if self._action_name() in self.public_actions:
            return [AllowAny()]
        return super().get_permissions()

    def get_throttles(self):
        classes = self.throttles_by_action.get(self._action_name())
        if classes:
            return [throttle() for throttle in classes]
        return super().get_throttles()
