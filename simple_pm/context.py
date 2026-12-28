"""Authenticate a message against service-owned profiles and bind deferred work."""

import json
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


class CredentialsUnavailable(PermissionError):
    """Delivery must wait for the original initiator's access."""


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.-]{1,128}", value):
        raise ValueError("Invalid context identifier")
    return value


def _identifiers(values):
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("Expected a nonempty list of identifiers")
    return tuple(sorted({_identifier(value) for value in values}))


_PUBLIC = (
    "GITEA_URL", "GITEA_USER", "GITEA_REPOSITORY", "GITEA_REMOTE", "GITEA_APPROVAL_REF", "GITEA_AUTH",
    "PLANE_URL", "PLANE_USER", "PLANE_WORKSPACE", "PLANE_PROJECT", "PLANE_ITEM",
)


def _destination(settings):
    result = {}
    if settings.get("SIMPLE_PM_GITEA_AUTH", "token") not in ("token", "basic"):
        raise ValueError("Invalid Gitea authentication mode")
    for name in _PUBLIC:
        value = settings.get("SIMPLE_PM_" + name)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
            raise ValueError("Invalid profile destination")
        if name.endswith(("_URL", "_REMOTE")):
            url = urlsplit(value)
            if not url.hostname or url.username is not None or url.query or url.fragment:
                raise ValueError("Expected a service address without credentials")
        result["SIMPLE_PM_" + name] = value
    return result


@dataclass(frozen=True)
class RequestContext:
    profile: str
    user: str
    agent: str
    session: str
    roles: tuple[str, ...]
    operation_id: str
    task: str
    _destination: tuple[tuple[str, str], ...]

    @property
    def actor(self):
        return self.agent

    def authorize(self, action, actor, task, role=None):
        from .lifecycle import Lifecycle
        required = Lifecycle.roles.get(action)
        if (actor != self.agent or task != self.task or not required
                or role is not None and role != required
                or required not in self.roles):
            raise PermissionError("Unauthorized operation")

    def binding(self, action=None):
        role = list(self.roles)
        if action is not None:
            from .lifecycle import Lifecycle
            self.authorize(action, self.actor, self.task)
            role = Lifecycle.roles[action]
        return dict(profile=self.profile, user=self.user, agent=self.agent,
                    session=self.session, role=role, operation_id=self.operation_id,
                    task=self.task, destination=dict(self._destination))

class ContextRegistry:
    """Only a trusted host supplies profiles. Messages carry an opaque token."""

    def __init__(self, profiles):
        if not isinstance(profiles, dict) or not profiles:
            raise ValueError("Expected service profiles")
        self._profiles = profiles

    def _context(self, key, profile, operation_id, task):
        if profile.get("enabled", True) is not True or task not in _identifiers(profile["tasks"]):
            raise PermissionError("Task access denied")
        settings = profile["settings"]
        if not isinstance(settings, dict):
            raise ValueError("Invalid profile settings")
        for service in ("PLANE", "GITEA"):
            prefix = "SIMPLE_PM_" + service
            if settings.get(prefix + "_TOKEN") and not settings.get(prefix + "_USER"):
                raise ValueError("Missing external account identifier")
        return RequestContext(_identifier(key), _identifier(profile["user"]),
                              _identifier(profile["agent"]), _identifier(profile["session"]),
                              _identifiers(profile["roles"]), _identifier(operation_id),
                              _identifier(task), tuple(_destination(settings).items()))

    def authenticate(self, token, operation_id, task):
        if not isinstance(token, str) or not token.strip():
            raise PermissionError("Missing message credentials")
        matches = [(key, profile) for key, profile in self._profiles.items()
                   if profile.get("token") == token]
        if len(matches) != 1:
            raise PermissionError("Invalid message credentials")
        return self._context(*matches[0], operation_id, task)

    def observers(self, session):
        """Match an observed client session without granting message credentials."""
        for key, profile in self._profiles.items():
            policy = profile.get("admission")
            if (isinstance(policy, dict) and profile.get("session") == session["id"]
                    and policy.get("client") == session["client"]
                    and (session["agent_id"] is None
                         or policy.get("agent_id", profile["agent"]) == session["agent_id"])):
                yield key, profile, policy

    def resolve(self, binding):
        """Read current credentials on each retry and verify the recorded destination."""
        try:
            profile = self._profiles[binding["profile"]]
            if profile.get("enabled", True) is not True or not profile.get("token"):
                raise CredentialsUnavailable("Profile unavailable")
            context = self._context(binding["profile"], profile, binding["operation_id"], binding["task"])
            expected = context.binding()
            if isinstance(binding["role"], str):
                if binding["role"] not in context.roles:
                    raise CredentialsUnavailable("Role revoked")
                expected["role"] = binding["role"]
            if binding != expected:
                raise CredentialsUnavailable("Profile or destination changed")
            return dict(profile["settings"])
        except (AttributeError, KeyError, TypeError, ValueError, PermissionError):
            raise CredentialsUnavailable("Original access unavailable") from None

    def reader_binding(self, task):
        """Choose once from trusted profiles with explicit task and read permissions."""
        readers = {}
        destinations = set()
        for key, profile in self._profiles.items():
            if (profile.get("enabled", True) is not True or not profile.get("token")
                    or task not in _identifiers(profile["tasks"]) or "read" not in _identifiers(profile["roles"])):
                continue
            settings = profile["settings"]
            if not settings.get("SIMPLE_PM_GITEA_TOKEN"):
                continue
            context = self._context(key, profile, "background-read", task)
            destination = dict(context._destination)
            destinations.add(tuple(destination["SIMPLE_PM_GITEA_" + name]
                                   for name in ("URL", "REPOSITORY", "REMOTE")))
            readers[key] = context.binding("status")
        if not readers or len(destinations) != 1:
            raise CredentialsUnavailable("Expected one trusted repository for background reading")
        return readers[min(readers)]

    def tasks(self):
        return sorted({task for profile in self._profiles.values()
                       for task in _identifiers(profile["tasks"])})


def registry_from_environment():
    return ContextRegistry(json.loads(os.environ.pop("SIMPLE_PM_PROFILES_JSON")))


def validate_binding(binding, task):
    """Reject unexpected fields and credentials in a persisted operation."""
    fields = {"profile", "user", "agent", "session", "role", "operation_id", "task", "destination"}
    if not isinstance(binding, dict) or binding.keys() != fields or binding["task"] != task:
        raise ValueError("Invalid context fields or task")
    for key in fields - {"role", "destination"}:
        _identifier(binding[key])
    if isinstance(binding["role"], str):
        _identifier(binding["role"])
    else:
        _identifiers(binding["role"])
    destination = binding["destination"]
    if not isinstance(destination, dict) or _destination(destination) != destination:
        raise ValueError("Invalid delivery destination")
