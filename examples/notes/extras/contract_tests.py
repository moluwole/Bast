from pathlib import Path
from typing import Literal

import pytest

from bast.mail import Message, Transport
from bast.mail.testing import TransportContract
from bast.storage import Disk
from bast.storage.local import LocalDisk
from bast.storage.testing import DiskContract

from mailers.postmark import PostmarkTransport


class TestPostmark(TransportContract):
    def make_transport(self) -> Transport:
        return PostmarkTransport()

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        return PostmarkTransport(fail=kind)

    def delivered(self, transport: Transport) -> list[Message]:
        assert isinstance(transport, PostmarkTransport)
        return [message for message, _ in transport.sent]

    def delivered_senders(self, transport: Transport) -> list[str]:
        assert isinstance(transport, PostmarkTransport)
        return [sender for _, sender in transport.sent]


class TestLocalDiskContract(DiskContract):
    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        self.root = tmp_path / "disk"

    def make_disk(self) -> Disk:
        return LocalDisk("local", self.root, url="http://localhost:8000", signing_key=b"k" * 32)
