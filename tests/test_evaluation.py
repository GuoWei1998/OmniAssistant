import asyncio
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from helpers import FakeProvider, response
from test_agent_env import MANAGER, AgentEnvFixture

from omniassistant.adapters.agent_env import AgentEnvWorkspace
from omniassistant.evaluation.cases import CaseApproval, ScriptedProvider, load_cases
from omniassistant.evaluation.cli import main
from omniassistant.evaluation.grading import grade
from omniassistant.evaluation.report import compare, read_json, report, trial_rows
from omniassistant.evaluation.runner import Limits, run_trial
from omniassistant.models import ApprovalRequest, RunConfig, RunResult, Usage


def get_case(name):
    return next(case for case in load_cases() if case.id == name)


@pytest.mark.parametrize("name", ["fix-empty-input", "fix-client", "update-settings"])
def test_grader_rejects_original_and_accepts_reference(tmp_path, name):
    case = get_case(name)
    result = RunResult("r", "completed", "stop", 1, Usage(), "")
    source = case.directory / "inputs"
    checks = asyncio.run(grade(case, result, source, tmp_path / "before", None, 5))
    assert not all(checks.values())
    target = tmp_path / case.outputs[0]
    target.write_bytes((case.directory / "reference.txt").read_bytes())
    checks = asyncio.run(grade(case, result, tmp_path, tmp_path / "after", None, 5))
    assert checks and all(checks.values())


def test_offline_cli_archives_each_attempt_and_separates_scripted_permission(tmp_path, capsys):
    assert main(["run", "--output", str(tmp_path), "--repeat", "2", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    root = Path(printed["experiment"])
    rows = trial_rows(root)
    summary = read_json(root / "report.json")
    assert summary["counts"]["pass"] == 12
    assert summary["by_category"]["coding"]["attempted"] == 10
    assert summary["by_category"]["permission"]["counts"]["pass"] == 2
    assert len({row["run_id"] for row in rows}) == 12
    assert all((root / row["log"]).is_file() for row in rows)
    assert summary["per_case"]["fix-client"]["metrics"]["input_tokens"]["value"] is None
    assert report(read_json(root / "manifest.json"), rows) == summary
    assert main(["compare", str(root), str(root), "--json"]) == 0
    assert all(
        pair["outcome"] == "unchanged" for pair in json.loads(capsys.readouterr().out)["pairs"]
    )


def test_wrong_answer_can_complete_and_still_fail(tmp_path):
    row = asyncio.run(
        run_trial(
            get_case("cli-entry"),
            1,
            tmp_path,
            RunConfig(),
            Limits(),
            FakeProvider(response(text='{"file":"wrong.py"}')),
            None,
        )
    )
    assert (row["run_status"], row["verdict"]) == ("completed", "fail")


def test_fenced_answer_is_accepted(tmp_path):
    row = asyncio.run(
        run_trial(
            get_case("cli-entry"),
            1,
            tmp_path,
            RunConfig(),
            Limits(),
            FakeProvider(
                response(
                    text='**证据：**\n```json\n{"file": "launcher.py", "function": "start"}\n```'
                )
            ),
            None,
        )
    )
    assert (row["run_status"], row["verdict"]) == ("completed", "pass")


@pytest.mark.parametrize("grader_broken", [False, True])
def test_live_trial_grades_export_in_separate_worker(tmp_path, grader_broken):
    case = get_case("fix-empty-input")
    workers = []

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:

            def sandbox(work, events, inputs, outputs):
                workers.append(AgentEnvFixture())
                return AgentEnvWorkspace(
                    MANAGER,
                    work,
                    events,
                    inputs,
                    outputs,
                    manager_token="manager-secret",
                    client=client,
                )

            return await run_trial(
                case, 1, tmp_path, RunConfig(), Limits(), ScriptedProvider(case), sandbox
            )

    def reply(request):
        worker = workers[-1]
        if len(workers) == 2 and request.url.path.endswith("/events"):
            if grader_broken:
                return httpx.Response(410)
            import base64

            assert worker.files["normalize.py"] == (case.directory / "reference.txt").read_bytes()
            assert set(worker.files) == set(case.inputs)
            assert worker.submissions[-1]["argv"][-1] == json.dumps(["", "  \t", "  BLUE red"])
            output = b'probe-start\nprobe-result [{"value":""},{"value":""},{"value":"blue"}]\n'
            return httpx.Response(
                200,
                text=json.dumps(
                    {"seq": 1, "kind": "stdout", "data": base64.b64encode(output).decode()}
                )
                + '\n{"seq":2,"kind":"exit"}\n',
            )
        return worker.reply(request)

    row = asyncio.run(scenario())
    assert len(workers) == 2 and all(w.requests[-1][0] == "DELETE" for w in workers)
    assert (row["run_status"], row["stage"]) == ("completed", "grading")
    assert row["verdict"] == ("error" if grader_broken else "pass")


def test_eval_approval_limits_paths_and_commands():
    policy = CaseApproval(get_case("fix-empty-input"))
    req = ApprovalRequest(
        "c", "execute_command", {"argv": ["python3", "test_public.py"]}, "sandbox", ""
    )
    assert asyncio.run(policy.approve(req))
    for changed in (
        replace(req, workspace="/tmp"),
        replace(req, arguments=req.arguments | {"cwd": "sub"}),
        replace(req, arguments={"argv": ["python3", "-c", "print(1)"]}),
        replace(req, tool_name="write_file", arguments={"path": "test_public.py"}),
    ):
        assert not asyncio.run(policy.approve(changed))


def test_compare_counts_only_scorable_pairs_and_documents_missing_data(tmp_path):
    plan = {
        "experiment_id": "test",
        "profile": "offline",
        "cases": [{"id": "a", "version": 1, "category": "coding"}],
        "repeat": 2,
        "suite_hash": "v1",
    }
    row = {
        "case_id": "a",
        "case_version": 1,
        "category": "coding",
        "verdict": "pass",
        "trial": 1,
        "steps": 2,
        "run_ms": 4.0,
        "input_tokens": 100,
    }

    def save(name, manifest, rows):
        root = tmp_path / name
        root.mkdir()
        (root / "manifest.json").write_text(json.dumps(manifest))
        (root / "trials.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        return root

    a = save("old", plan, [row, row | {"trial": 2, "verdict": "error"}])
    b = save("new", plan, [row | {"verdict": "fail", "input_tokens": 75}])
    diff = compare(a, b)
    assert [p["outcome"] for p in diff["pairs"]] == ["regression", "unpaired"]
    assert diff["pairs"][0]["delta"]["input_tokens"] == -25
    assert diff["baseline"]["success_rate"] == 0.5
    assert diff["baseline"]["scorable_pass_rate"] == 1
    assert diff["baseline"]["repeated_cases"]["excluded"] == 1
    c = save("other", plan | {"suite_hash": "v2"}, [])
    assert compare(a, c)["comparable"] is False


def test_trial_deadline_and_operator_cancellation_have_different_verdicts(tmp_path):
    class Waiting(ScriptedProvider):
        async def complete(self, request):
            entered.set()
            await asyncio.Future()

    async def scenario():
        nonlocal entered
        entered = asyncio.Event()
        case = get_case("cli-entry")
        provider = Waiting(case)
        first = await run_trial(
            case, 1, tmp_path, RunConfig(), Limits(trial_timeout=0.03), provider, None
        )
        entered.clear()
        trial = asyncio.create_task(
            run_trial(case, 2, tmp_path, RunConfig(), Limits(), provider, None)
        )
        await entered.wait()
        trial.cancel()
        return first, await trial

    entered = None
    timed_out, stopped = asyncio.run(scenario())
    assert (timed_out["verdict"], timed_out["reason"]) == ("fail", "trial_timeout")
    assert stopped["verdict"] == "cancelled"


def test_partial_journal_preserves_completed_rows(tmp_path):
    journal = tmp_path / "trials.jsonl"
    journal.write_bytes(b'{"case_id":"a"}\n{"case_')
    assert trial_rows(tmp_path) == [{"case_id": "a"}]
    journal.write_bytes(b'{"case_id":"a"}\n{bad}\n')
    with pytest.raises(ValueError):
        trial_rows(tmp_path)
