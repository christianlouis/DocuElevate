"""Upload-only SFTP server for scanners (#1707).

Design
------
* Runs as its own process (``python -m app.sftp_intake``), next to the API and workers. It only needs the database
  (to check logins) and the spool folder it shares with the workers.
* Each login sees an empty, private, virtual folder. It can create files and folders, write, rename and delete what
  it uploaded in the same session, and nothing else: no reading, no listing of other uploads, no shell, no
  port forwarding, no symlinks. Nothing a client sends is used as a path on disk.
* An upload is written to ``incoming/<random>.part``. Only an explicit SFTP CLOSE moves it to ``ready/``; when the
  connection drops before that, the partial file is deleted. The Celery task :mod:`app.tasks.sftp_intake` turns
  ready uploads into documents of the uploader.
* Failed logins are limited per client address and per user name. Passwords and keys are never logged.
"""

from __future__ import annotations

import errno
import logging
import os
import posixpath
import socket
import stat
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import paramiko
from paramiko.sftp import SFTP_FAILURE, SFTP_NO_SUCH_FILE, SFTP_OK, SFTP_OP_UNSUPPORTED, SFTP_PERMISSION_DENIED

from app.config import settings
from app.database import SessionLocal
from app.services import sftp_credentials
from app.utils import sftp_spool
from app.utils.filename_utils import sanitize_filename
from app.utils.workdir_capacity import workdir_capacity

if TYPE_CHECKING:
    from typing_extensions import Buffer

logger = logging.getLogger(__name__)

MAX_FAILED_LOGINS = 5
FAILED_LOGIN_WINDOW_SECONDS = 15 * 60
MAX_UPLOADS_PER_HOUR = 600
MAX_OPEN_FILES = 8
MAX_CONNECTIONS = 32
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR


# ---------------------------------------------------------------------------
# Limits shared by all connections of this process
# ---------------------------------------------------------------------------


class _SlidingWindow:
    """Count events per key within a time window (thread-safe, in memory)."""

    def __init__(self, limit: int, window_seconds: float) -> None:
        self.limit = limit
        self.window = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> deque[float]:
        events = self._events[key]
        while events and now - events[0] > self.window:
            events.popleft()
        return events

    def blocked(self, *keys: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return any(len(self._trim(key, now)) >= self.limit for key in keys if key)

    def add(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            for key in keys:
                if key:
                    self._trim(key, now).append(now)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


FAILED_LOGINS = _SlidingWindow(MAX_FAILED_LOGINS, FAILED_LOGIN_WINDOW_SECONDS)
UPLOADS = _SlidingWindow(MAX_UPLOADS_PER_HOUR, 3600)


# ---------------------------------------------------------------------------
# SSH layer: authentication only, no shell or forwarding
# ---------------------------------------------------------------------------


class IntakeSSHServer(paramiko.ServerInterface):
    """Accepts password or public-key logins and only the ``sftp`` subsystem."""

    def __init__(self, client_ip: str) -> None:
        self.client_ip = client_ip
        self.owner_id: str | None = None

    def _limit_keys(self, username: str) -> tuple[str, str]:
        return f"ip:{self.client_ip}", f"user:{(username or '')[:64].lower()}"

    def get_allowed_auths(self, username: str) -> str:
        return "password,publickey"

    def check_auth_password(self, username: str, password: str) -> int:
        keys = self._limit_keys(username)
        if FAILED_LOGINS.blocked(*keys):
            logger.warning("SFTP login refused: too many failed attempts from %s", self.client_ip)
            return paramiko.AUTH_FAILED
        with SessionLocal() as db:
            owner = sftp_credentials.check_password(db, username, password)
        return self._result(owner, keys)

    def check_auth_publickey(self, username: str, key: paramiko.PKey) -> int:
        keys = self._limit_keys(username)
        if FAILED_LOGINS.blocked(*keys):
            return paramiko.AUTH_FAILED
        with SessionLocal() as db:
            owner = sftp_credentials.check_public_key(db, username, key)
        # A client offers several keys in turn; an unknown key is not a failed login on its own.
        if owner is None:
            return paramiko.AUTH_FAILED
        return self._result(owner, keys)

    def _result(self, owner: str | None, keys: tuple[str, str]) -> int:
        if owner is None:
            FAILED_LOGINS.add(*keys)
            logger.info("SFTP login failed from %s", self.client_ip)
            return paramiko.AUTH_FAILED
        self.owner_id = owner
        logger.info("SFTP login for an account from %s", self.client_ip)
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind: str, chanid: int) -> int:
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


# ---------------------------------------------------------------------------
# SFTP layer: a private, write-only virtual folder per session
# ---------------------------------------------------------------------------


class _Upload:
    def __init__(self, upload_id: str, filename: str) -> None:
        self.upload_id = upload_id
        self.filename = filename
        self.size = 0
        self.finished = False


def _attrs(*, directory: bool, size: int = 0) -> paramiko.SFTPAttributes:
    attr = paramiko.SFTPAttributes()
    attr.st_mode = (stat.S_IFDIR | 0o700) if directory else (stat.S_IFREG | 0o600)
    attr.st_size = size
    now = int(time.time())
    attr.st_atime = attr.st_mtime = now
    return attr


class _UploadHandle(paramiko.SFTPHandle):
    def __init__(self, session: IntakeSFTPServer, path: str, upload: _Upload, fd: int) -> None:
        super().__init__(os.O_WRONLY)
        self.session = session
        self.path = path
        self.upload = upload
        self.fd = fd
        self.too_big = False
        self.closed = False

    def write(self, offset: int, data: Buffer) -> int:
        if self.too_big:
            return SFTP_FAILURE
        chunk = bytes(memoryview(data))
        end = offset + len(chunk)
        if end > self.session.max_bytes:
            self.too_big = True
            logger.warning("SFTP upload cut off: larger than SFTP_INTAKE_MAX_FILE_MB")
            return SFTP_FAILURE
        try:
            os.pwrite(self.fd, chunk, offset)
        except OSError:
            return SFTP_FAILURE
        self.upload.size = max(self.upload.size, end)
        return SFTP_OK

    def read(self, offset: int, length: int) -> int:
        return SFTP_PERMISSION_DENIED

    def stat(self) -> paramiko.SFTPAttributes:
        return _attrs(directory=False, size=self.upload.size)

    def chattr(self, attr: paramiko.SFTPAttributes) -> int:
        return SFTP_OK

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.session.finish(self)


class IntakeSFTPServer(paramiko.SFTPServerInterface):
    """Write-only view for one authenticated session."""

    def __init__(self, server: IntakeSSHServer, *args: Any, **kwargs: Any) -> None:
        super().__init__(server, *args, **kwargs)
        self.owner_id = server.owner_id or ""
        self.dirs: set[str] = {"/"}
        self.files: dict[str, _Upload] = {}
        self.open_handles = 0
        self.ended = False
        self.max_bytes = int(settings.sftp_intake_max_file_mb) * 1024 * 1024
        self.lock = threading.Lock()

    # -- session --------------------------------------------------------

    def session_ended(self) -> None:
        # Paramiko closes still-open handles right after this; those uploads were cut off.
        self.ended = True

    # -- helpers --------------------------------------------------------

    @staticmethod
    def canonicalize(path: str) -> str:
        cleaned = posixpath.normpath("/" + (path or "").replace("\\", "/"))
        return "/" if cleaned in ("", ".", "//") else cleaned

    def _known_dir(self, path: str) -> bool:
        return self.canonicalize(path) in self.dirs

    def finish(self, handle: _UploadHandle) -> None:
        """Called on CLOSE (complete) and when the session ends (cut off)."""
        with self.lock:
            self.open_handles = max(0, self.open_handles - 1)
        upload = handle.upload
        if self.ended or handle.too_big or not self.owner_id:
            sftp_spool.discard(upload.upload_id)
            self.files.pop(handle.path, None)
            logger.info("SFTP upload discarded (incomplete)")
            return
        try:
            sftp_spool.finish_upload(
                upload.upload_id, owner_id=self.owner_id, filename=upload.filename, size=upload.size
            )
        except OSError as exc:
            logger.error("Could not move a finished SFTP upload into the spool: %s", exc)
            sftp_spool.discard(upload.upload_id)
            self.files.pop(handle.path, None)
            return
        upload.finished = True
        UPLOADS.add(self.owner_id)
        logger.info("SFTP upload received (%d bytes)", upload.size)

    # -- files ----------------------------------------------------------

    def open(self, path: str, flags: int, attr: paramiko.SFTPAttributes) -> Any:
        if not flags & _WRITE_FLAGS:
            return SFTP_PERMISSION_DENIED
        path = self.canonicalize(path)
        if path in self.dirs or path == "/":
            return SFTP_FAILURE
        if UPLOADS.blocked(self.owner_id):
            logger.warning("SFTP upload refused: hourly upload limit reached")
            return SFTP_PERMISSION_DENIED
        if not workdir_capacity(sftp_spool.spool_dir()).ok:
            logger.warning("SFTP upload refused: not enough free disk space")
            return SFTP_FAILURE
        with self.lock:
            if self.open_handles >= MAX_OPEN_FILES:
                return SFTP_FAILURE
            self.open_handles += 1
        previous = self.files.get(path)
        if previous is not None:
            if not previous.finished:
                with self.lock:
                    self.open_handles -= 1
                return SFTP_PERMISSION_DENIED
            sftp_spool.discard(previous.upload_id)  # overwrite of a file uploaded earlier in this session
        upload = _Upload(sftp_spool.new_upload_id(), sanitize_filename(posixpath.basename(path)) or "scan.pdf")
        try:
            sftp_spool.ensure_dirs()
            fd = os.open(sftp_spool.part_path(upload.upload_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError as exc:
            logger.error("Could not create an SFTP spool file: %s", exc)
            with self.lock:
                self.open_handles -= 1
            return SFTP_FAILURE
        self.files[path] = upload
        return _UploadHandle(self, path, upload, fd)

    def stat(self, path: str) -> Any:
        path = self.canonicalize(path)
        if path in self.dirs:
            return _attrs(directory=True)
        upload = self.files.get(path)
        if upload is not None:
            return _attrs(directory=False, size=upload.size)
        return SFTP_NO_SUCH_FILE

    lstat = stat

    def list_folder(self, path: str) -> Any:
        path = self.canonicalize(path)
        if path not in self.dirs:
            return SFTP_NO_SUCH_FILE
        entries = []
        for name, is_dir, size in self._children(path):
            attr = _attrs(directory=is_dir, size=size)
            attr.filename = name
            entries.append(attr)
        return entries

    def _children(self, path: str) -> list[tuple[str, bool, int]]:
        children = [(posixpath.basename(d), True, 0) for d in self.dirs if d != "/" and posixpath.dirname(d) == path]
        children += [
            (posixpath.basename(f), False, u.size) for f, u in self.files.items() if posixpath.dirname(f) == path
        ]
        return children

    def remove(self, path: str) -> int:
        upload = self.files.get(self.canonicalize(path))
        if upload is None:
            return SFTP_NO_SUCH_FILE
        if not upload.finished:
            return SFTP_PERMISSION_DENIED
        sftp_spool.discard(upload.upload_id)
        self.files.pop(self.canonicalize(path), None)
        return SFTP_OK

    def rename(self, oldpath: str, newpath: str) -> int:
        old, new = self.canonicalize(oldpath), self.canonicalize(newpath)
        upload = self.files.get(old)
        if upload is None:
            return SFTP_NO_SUCH_FILE
        if new in self.dirs or (new in self.files and new != old):
            return SFTP_FAILURE
        name = sanitize_filename(posixpath.basename(new)) or upload.filename
        if upload.finished and not sftp_spool.rename_ready(upload.upload_id, name):
            return SFTP_NO_SUCH_FILE  # already ingested
        upload.filename = name
        self.files[new] = self.files.pop(old)
        return SFTP_OK

    posix_rename = rename

    def mkdir(self, path: str, attr: paramiko.SFTPAttributes) -> int:
        path = self.canonicalize(path)
        if path in self.files:
            return SFTP_FAILURE
        if len(self.dirs) >= 256:
            return SFTP_FAILURE
        self.dirs.add(path)
        return SFTP_OK

    def rmdir(self, path: str) -> int:
        path = self.canonicalize(path)
        if path == "/" or path not in self.dirs:
            return SFTP_NO_SUCH_FILE
        if self._children(path):
            return SFTP_FAILURE
        self.dirs.discard(path)
        return SFTP_OK

    def chattr(self, path: str, attr: paramiko.SFTPAttributes) -> int:
        path = self.canonicalize(path)
        return SFTP_OK if path in self.dirs or path in self.files else SFTP_NO_SUCH_FILE

    def readlink(self, path: str) -> int:
        return SFTP_OP_UNSUPPORTED

    def symlink(self, target_path: str, path: str) -> int:
        return SFTP_OP_UNSUPPORTED


# ---------------------------------------------------------------------------
# Process
# ---------------------------------------------------------------------------


def host_key_path() -> str:
    """Path of the server's private host key."""
    return settings.sftp_intake_host_key_path or os.path.join(settings.workdir, "sftp-intake-host-key")


def load_or_create_host_key(path: str | None = None) -> paramiko.PKey:
    """Load the host key, or create a 3072-bit RSA key (owner-only file) on first start."""
    path = path or host_key_path()
    if os.path.exists(path):
        for key_class in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
            try:
                return key_class.from_private_key_file(path)
            except (paramiko.SSHException, ValueError):
                continue
        raise RuntimeError(f"Cannot read the SFTP host key at {path}")
    key = paramiko.RSAKey.generate(3072)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        key.write_private_key(fh)
    logger.info("Created SFTP host key %s (fingerprint %s)", path, key.fingerprint)
    return key


def handle_connection(
    sock: socket.socket,
    address: tuple[str, int],
    host_key: paramiko.PKey,
    stop: threading.Event | None = None,
) -> None:
    """Serve one client until it disconnects or the server stops."""
    stop = stop or threading.Event()
    transport = paramiko.Transport(sock)
    transport.banner_timeout = 30
    transport.auth_timeout = 30
    transport.handshake_timeout = 30
    transport.local_version = "SSH-2.0-DocuElevate"
    transport.add_server_key(host_key)
    transport.set_subsystem_handler("sftp", paramiko.SFTPServer, IntakeSFTPServer)
    try:
        transport.start_server(server=IntakeSSHServer(address[0]))
        # Event.wait instead of time.sleep: wakes at once when the server stops.
        while transport.is_active() and not stop.wait(1):
            pass
    except (paramiko.SSHException, EOFError, OSError) as exc:
        logger.debug("SFTP connection from %s ended: %s", address[0], type(exc).__name__)
    finally:
        transport.close()


def serve(stop: threading.Event | None = None, on_ready: Callable[[int], None] | None = None) -> None:
    """Listen and hand each client to a thread. Returns when *stop* is set; *on_ready* gets the bound port."""
    stop = stop or threading.Event()
    host_key = load_or_create_host_key()
    sftp_spool.ensure_dirs()
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
    with socket.socket(socket.AF_INET6 if ":" in settings.sftp_intake_bind else socket.AF_INET) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((settings.sftp_intake_bind, settings.sftp_intake_port))
        listener.listen(64)
        listener.settimeout(1.0)
        logger.info(
            "SFTP intake listening on %s:%s (host key %s)",
            settings.sftp_intake_bind,
            listener.getsockname()[1],
            host_key.fingerprint,
        )
        if on_ready is not None:
            on_ready(listener.getsockname()[1])
        while not stop.is_set():
            try:
                sock, address = listener.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EINTR, errno.EAGAIN):
                    continue
                raise
            if not slots.acquire(blocking=False):
                sock.close()
                continue

            def _run(s: socket.socket = sock, a: tuple[str, int] = address) -> None:
                try:
                    handle_connection(s, a, host_key, stop)
                finally:
                    slots.release()

            threading.Thread(target=_run, name="sftp-intake-conn", daemon=True).start()


def main() -> None:
    """Entry point for ``python -m app.sftp_intake``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    if not settings.sftp_intake_enabled:
        logger.error("SFTP intake is switched off. Set SFTP_INTAKE_ENABLED=true to start it.")
        raise SystemExit(1)
    serve()
