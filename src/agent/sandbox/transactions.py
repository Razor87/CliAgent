from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from agent.security.resource_guard import ResourceGuard
from agent.utils.exceptions import SandboxError
from agent.utils.logger import get_logger

from .types import WorkspaceChange, WorkspaceChangeType


@dataclass(frozen=True, slots=True)
class ChangeBackup:
    relative_path: str
    existed: bool
    data: bytes | None


class PreparedTransaction:
    def __init__(
        self,
        manager: "TransactionManager",
        directory: Path,
        journal: dict,
        resource_guard: ResourceGuard,
    ) -> None:
        self.manager = manager
        self.directory = directory
        self.journal = journal
        self.resource_guard = resource_guard

    def commit(self) -> None:
        self.manager.logger.debug(
            "file_transaction_commit_started",
            transaction_id=self.journal.get("transaction_id"),
            task_key=self.journal.get("task_key"),
            entry_count=len(self.journal.get("entries", ())),
        )
        self.journal["status"] = "committed"
        self.manager._write_journal(self.directory, self.journal)
        try:
            self.manager._remove_directory(self.directory)
        except OSError:
            pass
        self.manager.logger.debug(
            "file_transaction_commit_finished",
            transaction_id=self.journal.get("transaction_id"),
            task_key=self.journal.get("task_key"),
        )

    def rollback(self) -> None:
        self.manager.logger.debug(
            "file_transaction_rollback_started",
            transaction_id=self.journal.get("transaction_id"),
            task_key=self.journal.get("task_key"),
            entry_count=len(self.journal.get("entries", ())),
        )
        try:
            _rollback_journal(
                self.journal,
                transaction_dir=self.directory,
                resource_guard=self.resource_guard,
            )
        except Exception as exc:
            self.journal["status"] = "rollback_failed"
            self.journal["rollback_error"] = str(exc)
            self.manager._write_journal(self.directory, self.journal)
            self.manager.logger.debug(
                "file_transaction_rollback_failed",
                transaction_id=self.journal.get("transaction_id"),
                task_key=self.journal.get("task_key"),
                error_type=type(exc).__name__,
            )
            raise SandboxError(f"回滚失败: {exc}") from exc
        self.journal["status"] = "rolled_back"
        self.manager._write_journal(self.directory, self.journal)
        try:
            self.manager._remove_directory(self.directory)
        except OSError:
            pass
        self.manager.logger.debug(
            "file_transaction_rollback_finished",
            transaction_id=self.journal.get("transaction_id"),
            task_key=self.journal.get("task_key"),
        )


class TransactionManager:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.logger = get_logger("agent.storage.transactions")

    def prepare(
        self,
        *,
        task_key: str,
        source_root: Path,
        changes: list[WorkspaceChange],
        backups: list[ChangeBackup],
        resource_guard: ResourceGuard,
    ) -> PreparedTransaction:
        self.logger.debug(
            "file_transaction_prepare_started",
            task_key=task_key,
            change_count=len(changes),
            backup_count=len(backups),
        )
        if len(changes) != len(backups):
            raise SandboxError("事务变更与备份数量不一致")
        self.root.mkdir(parents=True, exist_ok=True)
        transaction_id = str(uuid4())
        directory = self.root / transaction_id
        backups_dir = directory / "backups"
        backups_dir.mkdir(parents=True)
        entries: list[dict] = []
        try:
            for index, (change, backup) in enumerate(zip(changes, backups)):
                backup_name: str | None = None
                if backup.existed:
                    backup_name = f"backups/{index}.bin"
                    (directory / backup_name).write_bytes(backup.data or b"")
                entries.append(
                    {
                        "relative_path": change.relative_path,
                        "change_type": change.change_type.value,
                        "before_existed": backup.existed,
                        "before_sha256": change.previous_sha256,
                        "backup_file": backup_name,
                        "after_sha256": change.sha256,
                    }
                )
            journal = {
                "version": 1,
                "transaction_id": transaction_id,
                "task_key": task_key,
                "source_root": str(Path(source_root).resolve()),
                "status": "prepared",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "entries": entries,
            }
            self._write_journal(directory, journal)
        except Exception:
            self.logger.debug(
                "file_transaction_prepare_failed",
                task_key=task_key,
                change_count=len(changes),
            )
            self._remove_directory(directory)
            raise
        return PreparedTransaction(
            self,
            directory,
            journal,
            resource_guard,
        )

    def recover_all(self, resource_guard: ResourceGuard) -> int:
        if not self.root.exists():
            self.logger.debug("file_transaction_recovery_skipped")
            return 0
        self.logger.debug(
            "file_transaction_recovery_started",
            transaction_root_exists=True,
        )
        recovered = 0
        errors: list[str] = []
        for directory in sorted(
            (path for path in self.root.iterdir() if path.is_dir()),
            key=lambda path: path.name,
        ):
            journal_path = directory / "journal.json"
            if not journal_path.is_file():
                self._remove_directory(directory)
                continue
            try:
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
                if journal.get("version") != 1:
                    raise SandboxError("不支持的 transaction journal 版本")
                status = journal.get("status")
                if status in {"committed", "rolled_back"}:
                    self._remove_directory(directory)
                    continue
                _rollback_journal(
                    journal,
                    transaction_dir=directory,
                    resource_guard=resource_guard,
                )
                journal["status"] = "rolled_back"
                self._write_journal(directory, journal)
                self._remove_directory(directory)
                recovered += 1
                self.logger.debug(
                    "file_transaction_recovered",
                    transaction_id=journal.get("transaction_id"),
                    task_key=journal.get("task_key"),
                )
            except Exception as exc:
                errors.append(f"{directory.name}: {exc}")
        if errors:
            raise SandboxError(
                "恢复未完成文件事务失败: " + "; ".join(errors)
            )
        self.logger.debug(
            "file_transaction_recovery_finished",
            recovered_count=recovered,
            error_count=len(errors),
        )
        return recovered

    def _write_journal(self, directory: Path, journal: dict) -> None:
        path = directory / "journal.json"
        temp = directory / f".journal-{uuid4().hex}.tmp"
        temp.write_text(
            json.dumps(
                journal,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        os.replace(temp, path)

    def _remove_directory(self, directory: Path) -> None:
        target = Path(directory).resolve()
        if target.parent != self.root:
            raise SandboxError("拒绝清理事务根目录之外的路径")
        if target.exists():
            shutil.rmtree(target)


def _rollback_journal(
    journal: dict,
    *,
    transaction_dir: Path,
    resource_guard: ResourceGuard,
) -> None:
    source_root = Path(journal["source_root"]).resolve()
    entries = journal.get("entries")
    if not isinstance(entries, list):
        raise SandboxError("transaction journal entries 非法")
    errors: list[str] = []
    for entry in reversed(entries):
        try:
            _rollback_entry(
                entry,
                source_root=source_root,
                transaction_dir=transaction_dir,
                resource_guard=resource_guard,
            )
        except Exception as exc:
            errors.append(f"{entry.get('relative_path')}: {exc}")
    if errors:
        raise SandboxError("; ".join(errors))


def _rollback_entry(
    entry: dict,
    *,
    source_root: Path,
    transaction_dir: Path,
    resource_guard: ResourceGuard,
) -> None:
    relative_path = entry["relative_path"]
    change_type = WorkspaceChangeType(entry["change_type"])
    before_existed = bool(entry["before_existed"])
    before_hash = entry.get("before_sha256")
    after_hash = entry.get("after_sha256")
    target = source_root.joinpath(*Path(relative_path).parts)

    if target.is_symlink():
        raise SandboxError("目标已变为符号链接，拒绝自动恢复")
    if change_type is WorkspaceChangeType.ADDED:
        if not target.exists():
            return
        if not target.is_file():
            raise SandboxError("新增目标已变为非普通文件")
        if _sha256(target) != after_hash:
            raise SandboxError("新增目标被外部修改，拒绝删除")
        resource = resource_guard.normalize_write_target(
            relative_path,
            workspace_root=source_root,
        )
        resource_guard.delete_file(resource)
        return

    if target.exists():
        if not target.is_file():
            raise SandboxError("目标已变为非普通文件")
        current_hash = _sha256(target)
        if current_hash == before_hash:
            return
        if change_type is WorkspaceChangeType.DELETED:
            raise SandboxError("删除目标被外部重新创建")
        if current_hash != after_hash:
            raise SandboxError("修改目标被外部修改")

    if not before_existed:
        raise SandboxError("事务记录缺少原文件状态")
    backup_file = entry.get("backup_file")
    if not isinstance(backup_file, str):
        raise SandboxError("事务缺少备份文件")
    backup_path = transaction_dir.joinpath(*Path(backup_file).parts)
    if backup_path.is_symlink() or not backup_path.is_file():
        raise SandboxError("事务备份文件缺失")
    data = backup_path.read_bytes()
    resource_guard.create_parent_directories(
        relative_path,
        workspace_root=source_root,
    )
    resource = resource_guard.normalize_write_target(
        relative_path,
        workspace_root=source_root,
    )
    resource_guard.write_bytes(resource, data)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
