import socket
from unittest.mock import patch

import pytest
from skill_fixtures import _local_bind_denied, loopback_test


@pytest.mark.parametrize("denied", [True, False])
def test_loopback_group_and_skip_condition(denied: bool) -> None:
    def example() -> None:
        pass

    with patch("skill_fixtures._local_bind_denied", return_value=denied):
        sample = loopback_test(example)
    marks = {mark.name: mark for mark in sample.pytestmark}
    assert set(marks) == {"loopback", "skipif"}
    assert marks["skipif"].args == (denied,)


def test_only_local_permission_denial_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _local_bind_denied.__wrapped__  # Exercise both policies without the session cache.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with patch.object(socket.socket, "bind", side_effect=PermissionError):
        assert probe()
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        assert not probe()
    monkeypatch.delenv("GITHUB_ACTIONS")
    with patch.object(socket.socket, "bind", side_effect=OSError("unexpected")):
        with pytest.raises(OSError, match="unexpected"):
            probe()
