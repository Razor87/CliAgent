from __future__ import annotations

import os

import pytest

from agent.security.output_guard import OutputGuard
from agent.security.resource_guard import ResourceAccessError, ResourceGuard


def test_resource_guard_reads_regular_file_and_blocks_escape(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    file_path = workspace / "hello.txt"
    file_path.write_text("hello", encoding="utf-8")
    outside_file = outside / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")
    os.symlink(outside_file, workspace / "link.txt")

    guard = ResourceGuard((workspace,))
    resource = guard.normalize_relative("hello.txt", workspace_root=workspace)
    with guard.open_regular_file(resource) as stream:
        assert stream.read().decode() == "hello"

    with pytest.raises(ResourceAccessError):
        guard.normalize_relative("../outside/secret.txt", workspace_root=workspace)
    with pytest.raises(ResourceAccessError):
        guard.normalize_relative(str(file_path), workspace_root=workspace)
    with pytest.raises(ResourceAccessError):
        guard.normalize_relative("link.txt", workspace_root=workspace)

    target = guard.normalize_write_target(
        "new.txt",
        workspace_root=workspace,
    )
    guard.write_bytes(target, b"created")
    assert (workspace / "new.txt").read_text(encoding="utf-8") == "created"

    overwrite = guard.normalize_write_target(
        "new.txt",
        workspace_root=workspace,
    )
    guard.write_bytes(overwrite, b"updated")
    assert (workspace / "new.txt").read_text(encoding="utf-8") == "updated"

    guard.delete_file(overwrite)
    assert not (workspace / "new.txt").exists()

    with pytest.raises(ResourceAccessError):
        guard.normalize_write_target("link.txt", workspace_root=workspace)

    race_target = workspace / "race.txt"
    race_target.write_text("original", encoding="utf-8")
    race_resource = guard.normalize_relative(
        "race.txt",
        workspace_root=workspace,
    )
    race_target.unlink()
    os.link(outside_file, race_target)
    with pytest.raises(ResourceAccessError, match="硬链接"):
        guard.normalize_relative("race.txt", workspace_root=workspace)
    with pytest.raises(ResourceAccessError, match="硬链接"):
        guard.open_regular_file(race_resource)


def test_output_guard_redacts_and_truncates() -> None:
    guard = OutputGuard(max_chars=80)
    value = "api_key=supersecretvalue\nsk-1234567890abcdef\n" + "x" * 200
    sanitized = guard.sanitize(value)

    assert "supersecretvalue" not in sanitized
    assert "sk-1234567890abcdef" not in sanitized
    assert "[REDACTED]" in sanitized
    assert sanitized.endswith("\n...[truncated]")
    assert len(sanitized) == 80


def test_output_guard_redacts_secrets_cut_at_output_boundary() -> None:
    guard = OutputGuard()

    bearer = guard.sanitize("Authorization: Bearer abc")
    sk_prefix = guard.sanitize("credential sk-short")
    password = guard.sanitize("password=cut-off")
    file_boundary = guard.sanitize(
        "token sk-cut\n...[file truncated at 65536 bytes]"
    )

    assert "abc" not in bearer
    assert "sk-short" not in sk_prefix
    assert "cut-off" not in password
    assert "sk-cut" not in file_boundary
    assert bearer == "Authorization: Bearer [REDACTED]"
    assert sk_prefix == "credential [REDACTED]"
    assert password == "password=[REDACTED]"


def test_output_guard_redacts_complete_and_truncated_private_keys() -> None:
    guard = OutputGuard()
    complete = (
        "before\n"
        "-----BEGIN PRIVATE KEY-----\n"
        "c2VjcmV0\n"
        "-----END PRIVATE KEY-----\n"
        "after"
    )
    truncated = (
        "before\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "c2VjcmV0"
    )

    complete_sanitized = guard.sanitize(complete)
    truncated_sanitized = guard.sanitize(truncated)

    assert "c2VjcmV0" not in complete_sanitized
    assert complete_sanitized.endswith("after")
    assert "c2VjcmV0" not in truncated_sanitized
    assert "BEGIN RSA PRIVATE KEY" not in truncated_sanitized
