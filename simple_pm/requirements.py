"""Immutable references to approved Git documents."""
from hashlib import sha256
from pathlib import Path
from typing import Protocol

from adapters.gitea import sha
from simple_pm.journal import _git, _required, _text


class RequirementsProvider(Protocol):
    def pin(self, project, artifact, version="HEAD", baseline_id=None) -> dict: ...

    def read(self, pin) -> bytes: ...


class GitRequirementsProvider:
    def __init__(self, root):
        self.root = Path(root)

    def _document(self, revision, artifact):
        if "\\" in _required(artifact) or any(part in {"", ".", ".."} for part in artifact.split("/")):
            raise ValueError("Expected a repository-relative document path")
        entry = _git(self.root, "ls-tree", "-z", sha(revision), "--", f":(literal){artifact}").stdout
        metadata, _, path = entry.partition(b"\t")
        if path != artifact.encode() + b"\0" or not metadata.startswith(b"100"):
            raise ValueError("Requirements must identify a tracked regular file")
        blob = sha(metadata.decode().split()[-1])
        return _git(self.root, "cat-file", "blob", blob).stdout

    def pin(self, project, artifact, version="HEAD", baseline_id=None):
        revision = _text(self.root, "rev-parse", "--verify", "--end-of-options",
                         f"{_required(version)}^{{commit}}")
        content = self._document(revision, artifact)
        pin = dict(source="git", project=_required(project), artifact=artifact,
                   version=revision, checksum=sha256(content).hexdigest())
        if baseline_id is not None:
            pin["baseline_id"] = _required(baseline_id)
        return pin

    def read(self, pin):
        if pin.get("source") != "git":
            raise ValueError("Expected a Git requirements reference")
        _required(pin.get("project"))
        content = self._document(pin["version"], pin["artifact"])
        if sha256(content).hexdigest() != pin.get("checksum"):
            raise ValueError("Requirements checksum mismatch")
        return content
