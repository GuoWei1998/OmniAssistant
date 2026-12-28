"""CLI catalog inspection and explicit Skill selection through the real application router."""

import asyncio
import json

import pytest
from helpers import FakeProvider, response
from test_skills import skill_file

from omniassistant.entrypoints import cli


def arguments(root, task, *extra):
    return cli.parser().parse_args(
        [
            task,
            "--workspace",
            str(root),
            "--execution",
            "local",
            "--json",
            "--env-file",
            str(root / "missing"),
            *extra,
        ]
    )


def test_skills_query_needs_no_model_and_exposes_metadata_only(tmp_path, monkeypatch, capsys):
    skill_file(tmp_path, body="PRIVATE_BODY")
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: pytest.fail("Unexpected client"))
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "/skills"))) == 0
    result = json.loads(capsys.readouterr().err)
    assert result["data"]["skills"][0]["id"] == "project:style"
    assert "PRIVATE_BODY" not in json.dumps(result)
    assert not (tmp_path / ".omniassistant").exists()


def test_cli_selected_skill_reaches_model_and_context_query(tmp_path, monkeypatch, capsys):
    skill_file(tmp_path, body="APPLY_CLI_GUIDANCE")

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(response(text="done"))
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: provider)
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "/context", "--skill", "style"))) == 0
    report = json.loads(capsys.readouterr().err)
    assert report["data"]["skills"] == ["project:style"] and not provider.requests
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "task", "--skill", "project:style"))) == 0
    assert "APPLY_CLI_GUIDANCE" in provider.requests[0].messages[0].content
    assert json.loads(capsys.readouterr().out)["status"] == "completed"


def test_bad_selection_errors_before_credential_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: pytest.fail("Unexpected client"))
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "task", "--skill", "missing"))) == 1
    result = json.loads(capsys.readouterr().err)
    assert result["kind"] == "error" and result["reason"] == "skill_not_found"


def test_cli_default_selection_is_reasserted_per_submission(tmp_path, monkeypatch, capsys):
    skill_file(tmp_path, body="EVERY_EXPLICIT_SUBMISSION")

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(response(text="one"), response(text="two"))
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: provider)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    inputs = iter(["one", "two", "/exit"])

    async def read_line(prompt):
        return next(inputs)

    monkeypatch.setattr(cli, "read_line", read_line)
    args = cli.parser().parse_args(
        [
            "--workspace",
            str(tmp_path),
            "--execution",
            "local",
            "--skill",
            "style",
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    assert all("EVERY_EXPLICIT_SUBMISSION" in r.messages[0].content for r in provider.requests)
    assert len(provider.requests) == 2
    capsys.readouterr()


@pytest.mark.parametrize("host", ["web", "evaluation"])
def test_skill_command_is_not_implicitly_opened_to_other_hosts(host):
    from omniassistant.commands.builtins import BUILTIN_COMMANDS
    from omniassistant.contracts.commands import CommandError

    with pytest.raises(CommandError) as caught:
        BUILTIN_COMMANDS.parse("/skills", host=host)
    assert caught.value.code == "unsupported_host"
