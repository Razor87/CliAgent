"""SQLite 审批请求持久化和原子一次性消费。

审批记录绑定 execution_id 与 approval_fingerprint；consume 使用带条件的
单条 UPDATE，确保并发或异常重试时同一个 APPROVED 只能被消费一次。
"""

from __future__ import annotations

from datetime import datetime, timezone

from agent.security.types import ApprovalRequest, ApprovalStatus
from agent.storage.database import Database
from agent.utils.logger import get_logger


class SQLiteApprovalRepository:
    """审批请求的持久化实现。"""

    def __init__(self, database: Database) -> None:
        """注入数据库并创建审批审计日志器。"""
        self.database = database
        self.logger = get_logger("agent.storage.approval")

    def create(self, request: ApprovalRequest) -> ApprovalRequest:
        """持久化一条 PENDING 审批请求。"""
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO approval_requests(
                    approval_id,
                    execution_id,
                    approval_fingerprint,
                    status,
                    approved_by,
                    approved_at,
                    expires_at,
                    consumed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.approval_id,
                    request.execution_id,
                    request.approval_fingerprint,
                    request.status.value,
                    request.approved_by,
                    _iso(request.approved_at),
                    _iso(request.expires_at),
                    _iso(request.consumed_at),
                ),
            )
        self.logger.debug(
            "approval_request_persisted",
            approval_id=request.approval_id,
            execution_id=request.execution_id,
            status=request.status.value,
            expires_at=(
                request.expires_at.isoformat()
                if request.expires_at is not None
                else None
            ),
        )
        return request

    def get_by_execution(
        self, execution_id: str
    ) -> ApprovalRequest | None:
        """查询绑定指定执行的审批记录。"""
        connection = self.database.connect()
        try:
            row = connection.execute(
                """
                SELECT *
                FROM approval_requests
                WHERE execution_id = ?
                """,
                (execution_id,),
            ).fetchone()
        finally:
            connection.close()
        return None if row is None else _row_to_request(row)

    def update_status(
        self,
        approval_id: str,
        *,
        expected: ApprovalStatus,
        target: ApprovalStatus,
        approved_by: str | None = None,
    ) -> ApprovalRequest:
        """按白名单状态机更新审批状态。"""
        allowed = {
            ApprovalStatus.PENDING: {
                ApprovalStatus.APPROVED,
                ApprovalStatus.REJECTED,
                ApprovalStatus.EXPIRED,
            },
            ApprovalStatus.APPROVED: {ApprovalStatus.EXPIRED},
        }
        if target not in allowed.get(expected, set()):
            raise ValueError(
                f"非法审批状态转换: {expected.value} -> {target.value}"
            )
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"未知 approval_id: {approval_id}")
            current = ApprovalStatus(row["status"])
            if current is not expected:
                raise ValueError(
                    f"审批状态冲突: expected={expected.value}, current={current.value}"
                )
            if target is ApprovalStatus.APPROVED:
                cursor = connection.execute(
                    """
                    UPDATE approval_requests
                    SET status = ?, approved_by = ?, approved_at = ?
                    WHERE approval_id = ? AND status = ?
                    """,
                    (
                        target.value,
                        approved_by,
                        now,
                        approval_id,
                        expected.value,
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE approval_requests
                    SET status = ?
                    WHERE approval_id = ? AND status = ?
                    """,
                    (
                        target.value,
                        approval_id,
                        expected.value,
                    ),
                )
            if cursor.rowcount != 1:
                # 行数不为 1 表示另一事务已改动状态，必须放弃本次更新。
                raise RuntimeError("并发审批状态更新冲突")
            updated = connection.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        assert updated is not None
        result = _row_to_request(updated)
        self.logger.debug(
            "approval_status_updated",
            approval_id=approval_id,
            previous_status=expected.value,
            target_status=result.status.value,
            approved_by=result.approved_by,
        )
        return result

    def consume(
        self,
        approval_id: str,
        *,
        execution_id: str,
        approval_fingerprint: str,
    ) -> ApprovalRequest:
        """原子消费审批，并校验 execution_id、指纹和过期时间。"""
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expired = False
        with self.database.transaction() as connection:
            # 所有校验放进 UPDATE 的 WHERE，避免检查与消费之间的竞争窗口。
            cursor = connection.execute(
                """
                UPDATE approval_requests
                SET status = ?, consumed_at = ?
                WHERE approval_id = ?
                  AND execution_id = ?
                  AND approval_fingerprint = ?
                  AND status = ?
                  AND (expires_at IS NULL OR expires_at > ?)
                """,
                (
                    ApprovalStatus.CONSUMED.value,
                    now,
                    approval_id,
                    execution_id,
                    approval_fingerprint,
                    ApprovalStatus.APPROVED.value,
                    now,
                ),
            )
            if cursor.rowcount != 1:
                row = connection.execute(
                    """
                    SELECT *
                    FROM approval_requests
                    WHERE approval_id = ?
                    """,
                    (approval_id,),
                ).fetchone()
                if (
                    row is not None
                    and row["status"] == ApprovalStatus.APPROVED.value
                    and row["expires_at"] is not None
                    and _from_iso(row["expires_at"]) <= now_dt
                ):
                    # 已批准但过期的记录在拒绝同一次事务中转为 EXPIRED。
                    connection.execute(
                        """
                        UPDATE approval_requests
                        SET status = ?
                        WHERE approval_id = ? AND status = ?
                        """,
                        (
                            ApprovalStatus.EXPIRED.value,
                            approval_id,
                            ApprovalStatus.APPROVED.value,
                        ),
                    )
                    expired = True
                else:
                    raise ValueError("审批不可消费或绑定信息不匹配")
            else:
                row = connection.execute(
                    "SELECT * FROM approval_requests WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
        if expired:
            self.logger.debug(
                "approval_consume_rejected_expired",
                approval_id=approval_id,
                execution_id=execution_id,
            )
            raise ValueError("审批已过期")
        assert row is not None
        result = _row_to_request(row)
        self.logger.debug(
            "approval_consumed",
            approval_id=approval_id,
            execution_id=execution_id,
            consumed_at=(
                result.consumed_at.isoformat()
                if result.consumed_at is not None
                else None
            ),
        )
        return result


def _row_to_request(row) -> ApprovalRequest:
    """还原完整审批对象；新表若扩展字段可在此集中处理。"""
    return ApprovalRequest(
        approval_id=row["approval_id"],
        execution_id=row["execution_id"],
        approval_fingerprint=row["approval_fingerprint"],
        status=ApprovalStatus(row["status"]),
        approved_by=row["approved_by"],
        approved_at=_from_iso(row["approved_at"]),
        expires_at=_from_iso(row["expires_at"]),
        consumed_at=_from_iso(row["consumed_at"]),
    )


def _iso(value: datetime | None) -> str | None:
    """把可选 datetime 序列化为 ISO 字符串。"""
    return None if value is None else value.isoformat()


def _from_iso(value: str | None) -> datetime | None:
    """解析可空 ISO 时间字符串。"""
    return None if not value else datetime.fromisoformat(value)
