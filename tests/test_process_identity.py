"""进程与线程显示名称的单元测试。"""

from agent.entrypoints import cli
from agent.utils import process


def test_cli_parser_uses_razor_agent_program_name() -> None:
    """命令行帮助和错误信息应显示 razor-agent。"""
    assert cli._build_parser().prog == "razor-agent"


def test_cli_sets_process_title_and_thread_name(monkeypatch) -> None:
    """CLI 入口必须显式设置进程标题和主线程名。"""
    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        cli,
        "set_process_title",
        lambda title: calls.append(("process", title)) or True,
    )
    monkeypatch.setattr(
        cli,
        "set_thread_name",
        lambda title: calls.append(("thread", title)) or True,
    )

    cli._set_cli_process_identity()

    assert calls == [
        ("process", "razor-agent"),
        ("thread", "razor-agent"),
    ]


def test_process_identity_sets_process_and_thread_names(monkeypatch) -> None:
    """组合入口应同时调用进程标题和线程名设置。"""
    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        process,
        "set_process_title",
        lambda title: calls.append(("process", title)) or True,
    )
    monkeypatch.setattr(
        process,
        "set_thread_name",
        lambda title: calls.append(("thread", title)) or True,
    )

    assert process.set_process_identity() == (True, True)
    assert calls == [
        ("process", "razor-agent"),
        ("thread", "razor-agent"),
    ]


def test_truncate_utf8_does_not_split_multibyte_character() -> None:
    """内核长度限制按字节截断时不能留下非法 UTF-8。"""
    truncated = process._truncate_utf8("中文名称", max_bytes=4)

    assert truncated == "中".encode("utf-8")
    assert len(truncated) <= 4
