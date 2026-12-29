from __future__ import annotations

import pytest

from agent.storage.instance_lock import InstanceLock
from agent.utils.exceptions import StorageError


def test_instance_lock_rejects_second_holder_and_releases(tmp_path) -> None:
    path = tmp_path / "agent.lock"
    first = InstanceLock(path)

    with pytest.raises(StorageError, match="另一个 Agent 实例"):
        InstanceLock(path)

    first.release()
    second = InstanceLock(path)
    second.release()
