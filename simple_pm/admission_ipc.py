"""Private per-clone observation endpoint. No pickle, TCP or service command dispatch."""

from contextlib import contextmanager
from hashlib import sha256
import hmac
import json
from multiprocessing.connection import Client
import os
from pathlib import Path
from secrets import token_bytes, token_hex
from threading import BoundedSemaphore, Event, Thread

from .admission_client import MAX_INPUT, MAX_OUTPUT, decode


def _directory():
    return Path.home() / ".simple-pm" / "admission"


def _pointer(path, prefix=""):
    with path.open("rb") as source:
        value = source.read(32769).decode("utf-8").strip()
    if len(value) > 32768 or not value.startswith(prefix) or "\n" in value:
        raise ValueError("Invalid worktree metadata")
    target = value[len(prefix):]
    if not target or target.startswith(("//", "\\\\")):
        raise ValueError("Expected local Git data")
    return (path.parent / target).resolve(strict=True)


def _registration(root):
    """Route by Git's shared directory only. The service independently checks ownership."""
    path = Path(root)
    if not path.is_absolute() or str(path).startswith(("//", "\\\\")):
        raise ValueError("Expected a local root")
    common = path / ".git"
    if common.is_file():
        common = _pointer(common, "gitdir: ")
        if (common / "commondir").is_file():
            common = _pointer(common / "commondir")
    identity = os.path.normcase(str(common.resolve(strict=True)))
    return _directory() / (sha256(identity.encode("utf-8")).hexdigest() + ".json")


def _route(root):
    try:
        target = _registration(root)
        if target.is_file():
            return target
    except (ValueError, OSError):
        pass
    # Let a single local host record an unknown path or a foreign clone.
    candidates = list(_directory().glob("*.json"))
    if len(candidates) != 1:
        raise ValueError("No unique local service")
    return candidates[0]


def _address(name):
    if len(name) != 32 or any(c not in "0123456789abcdef" for c in name):
        raise ValueError("Invalid channel name")
    if os.name == "nt":
        return "\\\\.\\pipe\\SimplePM-" + name
    return str(_directory() / (name + ".sock"))


def _signed(key, nonce, data):
    return hmac.digest(key, nonce + data, "sha256") + data


def _read(connection, key, nonce, limit):
    if not connection.poll(20):
        raise TimeoutError("Observation channel unavailable")
    packet = connection.recv_bytes(limit + 32)
    data = packet[32:]
    if not hmac.compare_digest(packet[:32], hmac.digest(key, nonce + data, "sha256")):
        raise ValueError("Invalid local peer")
    return data


def query(root, data):
    """One connection and one fresh challenge for this invocation only."""
    path = _route(root)
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Unexpected registration path")
    config = json.loads(path.read_text(encoding="utf-8"))
    key = bytes.fromhex(config["key"])
    if len(key) != 32:
        raise ValueError("Invalid registration")
    with Client(_address(config["name"])) as connection:
        if not connection.poll(5):
            raise TimeoutError("Missing local challenge")
        nonce = connection.recv_bytes(32)
        if len(nonce) != 32:
            raise ValueError("Invalid challenge")
        connection.send_bytes(_signed(key, b"request" + nonce, data))
        return _read(connection, key, b"answer" + nonce, MAX_OUTPUT)


if os.name == "nt":
    import _winapi
    from multiprocessing.connection import PipeListener

    class _LocalPipe(PipeListener):
        def _new_handle(self, first=False):
            reject_remote_clients = 0x8
            flags = _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_OVERLAPPED
            if first:
                flags |= _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE
            return _winapi.CreateNamedPipe(
                self._address, flags, _winapi.PIPE_TYPE_MESSAGE | _winapi.PIPE_READMODE_MESSAGE
                | _winapi.PIPE_WAIT | reject_remote_clients, _winapi.PIPE_UNLIMITED_INSTANCES,
                MAX_INPUT + 32, MAX_INPUT + 32, _winapi.NMPWAIT_WAIT_FOREVER, _winapi.NULL)


def _serve(service, connection, key, slots):
    try:
        with connection:
            nonce = token_bytes(32)
            connection.send_bytes(nonce)
            request = decode(_read(connection, key, b"request" + nonce, MAX_INPUT))
            result = service.observe(request)
            answer = json.dumps(result, separators=(",", ":")).encode("utf-8")
            connection.send_bytes(_signed(key, b"answer" + nonce, answer))
    except (EOFError, OSError, ValueError, TypeError, RecursionError):
        pass  # A client may cancel at any point. It cannot affect other requests.
    finally:
        slots.release()


@contextmanager
def observe_channel(service):
    """Publish a fresh channel only after local recovery, leaving status unchanged."""
    from multiprocessing.connection import Listener

    path = _registration(service.root)
    directory = path.parent
    if directory.resolve().is_relative_to(service.root) or directory.resolve() != directory:
        raise ValueError("Expected a private user directory outside the repository")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt" and (directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077):
        raise PermissionError("Expected an owner-private directory")
    name, key = token_hex(16), token_bytes(32)
    address = _address(name)
    listener = _LocalPipe(address) if os.name == "nt" else Listener(address, family="AF_UNIX", backlog=8)
    closed, slots = Event(), BoundedSemaphore(8)

    def receive():
        while not closed.is_set():
            try:
                connection = listener.accept()
            except OSError:
                return
            if closed.is_set() or not slots.acquire(blocking=False):
                connection.close()
                continue
            Thread(target=_serve, args=(service, connection, key, slots), daemon=True).start()

    accepting = Thread(target=receive, name="simple-pm-observe", daemon=True)
    temporary = directory / (name + ".tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            json.dump(dict(name=name, key=key.hex()), stream)
        accepting.start()
        temporary.replace(path)
        yield
    finally:
        closed.set()
        temporary.unlink(missing_ok=True)
        if path.exists() and json.loads(path.read_text(encoding="utf-8"))["name"] == name:
            path.unlink(missing_ok=True)
        if accepting.is_alive():
            try:
                with Client(address):
                    pass
            except OSError:
                pass
            accepting.join(timeout=1)
        listener.close()
