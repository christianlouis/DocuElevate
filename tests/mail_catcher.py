"""A mail server for tests that keeps every mail instead of delivering it."""

import socketserver
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from email import message_from_bytes, policy
from email.message import EmailMessage


class MailCatcher:
    """The mails that arrived, newest last."""

    def __init__(self) -> None:
        self.port = 0
        self.mails: list[EmailMessage] = []

    def wait_for(self, recipient: str, seconds: float = 20) -> EmailMessage:
        """Return the newest mail to *recipient*, waiting for it if needed."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for mail in reversed(self.mails):
                if recipient in str(mail["To"]):
                    return mail
            time.sleep(0.1)
        raise AssertionError(f"No mail to {recipient}")


@contextmanager
def mail_catcher() -> Iterator[MailCatcher]:
    """Yield a mail server on a local port."""
    catcher = MailCatcher()

    class Conversation(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.wfile.write(b"220 test\r\n")
            while line := self.rfile.readline():
                command = line.strip().upper()
                if command == b"DATA":
                    self.wfile.write(b"354 go on\r\n")
                    lines = []
                    while (part := self.rfile.readline()) not in (b".\r\n", b""):
                        lines.append(part[1:] if part.startswith(b"..") else part)
                    catcher.mails.append(message_from_bytes(b"".join(lines), policy=policy.default))  # type: ignore[arg-type]
                self.wfile.write(b"221 bye\r\n" if command == b"QUIT" else b"250 ok\r\n")
                if command == b"QUIT":
                    return

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Conversation) as server:
        server.daemon_threads = True
        catcher.port = int(server.server_address[1])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield catcher
        finally:
            server.shutdown()
