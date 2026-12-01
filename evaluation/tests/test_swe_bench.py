import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from evaluation.swe_bench import pipeline as bench


def test_real_checkout_agent_patch_and_resume(tmp_path, monkeypatch):
    repo = tmp_path / "original"
    bench.git("init", "-q", str(repo))
    (repo / "bug.py").write_text("broken\n")
    (repo / "obsolete").write_text("unused")
    bench.git("add", ".", cwd=repo)
    bench.git(
        "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "base", cwd=repo
    )
    base = bench.git("rev-parse", "HEAD", cwd=repo).decode().strip()
    (repo / "bug.py").write_text("a later commit\n")
    bench.git(
        "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qam", "later", cwd=repo
    )
    agent = tmp_path / "solver.py"
    agent.write_text("""from pathlib import Path
import os, sys
assert sys.stdin.read() == "Fix the bug"
assert not Path('.git').exists()
assert Path('bug.py').read_text() == 'broken\\n'
Path('bug.py').write_text('fixed\\n')
Path('new.py').write_text('new')
Path('obsolete').unlink()
Path('.omniassistant/runs/1').mkdir(parents=True)
log = Path(os.environ['OMNI_EVAL_LOG_DIR']) / '1'
log.mkdir(parents=True)
(log / 'events.jsonl').write_text('log')
""")
    row = {
        "repo": "sample/sample",
        "base_commit": base,
        "instance_id": "sample__sample-1",
        "problem_statement": "Fix the bug",
        "patch": "secret",
        "test_patch": "secret",
    }
    monkeypatch.setattr(bench, "mirror_for", lambda *args: repo)
    command = [sys.executable, str(agent)]
    bench.generate([row], tmp_path, command, 10)
    agent.unlink()
    bench.generate([row], tmp_path, command, 10)
    result = json.loads(bench.predictions([row], tmp_path).read_text())
    patch = result["model_patch"]
    assert "new file mode" in patch and "deleted file mode" in patch and "+fixed" in patch
    assert ".omniassistant" not in patch
    assert (tmp_path / "instances/sample__sample-1/runs/1/events.jsonl").is_file()


def test_full_report_and_error_accounting(tmp_path, monkeypatch):
    rows = [{"instance_id": str(i)} for i in range(2294)]
    for row in rows:
        directory = tmp_path / "instances" / row["instance_id"]
        directory.mkdir(parents=True)
        if row == rows[-1]:
            (directory / "error.txt").write_text("timeout")
        else:
            (directory / "model.patch").write_text("diff")
    path = bench.predictions(rows, tmp_path)
    ids = [json.loads(line)["instance_id"] for line in path.read_text().splitlines()]
    assert len(ids) == len(set(ids)) == 2294
    (tmp_path / "dataset.sha256").write_text("fixture")
    args = SimpleNamespace(output=tmp_path, workers=2, namespace="swebench")

    def official(argv, cwd, check):
        assert check and "swebench.harness.run_evaluation" in argv
        assert argv[argv.index("--dataset_name") + 1] == str(tmp_path / "dataset.json")
        assert argv[argv.index("--predictions_path") + 1] == str(path)
        report = {
            "submitted_ids": ids,
            "incomplete_ids": [],
            "total_instances": len(ids),
            "resolved_instances": 1,
            "unresolved_instances": 2292,
            "empty_patch_instances": 1,
            "error_instances": 0,
        }
        run_id = argv[argv.index("--run_id") + 1]
        (cwd / f"OmniAssistant.{run_id}.json").write_text(json.dumps(report))

    monkeypatch.setattr(subprocess, "run", official)
    assert bench.grade(rows, args, path) == 1
    assert json.loads((tmp_path / "summary.json").read_text())["resolved_rate"] == 1 / 2294
    (tmp_path / "instances/0/model.patch").unlink()
    with pytest.raises(ValueError, match="Missing prediction"):
        bench.predictions(rows, tmp_path)


def test_partial_dataset_is_rejected(tmp_path):
    (tmp_path / "dataset.json").write_text("[]")
    with pytest.raises(ValueError, match="2294"):
        bench.snapshot(tmp_path, "main")


def test_agent_failure_resume_and_retry(tmp_path, monkeypatch):
    row = {"repo": "a/a", "instance_id": "a__a-1"}
    command = ["test-agent"]
    monkeypatch.setattr(bench, "mirror_for", lambda *_: tmp_path)
    attempts = []

    def solve(*args):
        attempts.append(args)
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(1, command)
        return "fixed"

    monkeypatch.setattr(bench, "predict", solve)
    bench.generate([row], tmp_path, command, 10)
    bench.generate([row], tmp_path, command, 10)
    assert len(attempts) == 1
    assert json.loads(bench.predictions([row], tmp_path).read_text())["model_patch"] == ""
    bench.generate([row], tmp_path, command, 10, retry_errors=True)
    assert json.loads(bench.predictions([row], tmp_path).read_text())["model_patch"] == "fixed"
    assert not (tmp_path / "instances/a__a-1/error.txt").exists()


def test_sample_persisted_across_prediction_and_official_grade(tmp_path, monkeypatch):
    from evaluation.run import main

    rows = [{"instance_id": str(i)} for i in range(2294)]
    (tmp_path / "dataset.json").write_text(json.dumps(rows))
    monkeypatch.setattr(bench, "snapshot", lambda *_: rows)
    monkeypatch.setattr(bench, "version", lambda *_: "4.1.0")
    selected = []

    def generate(sample, root, *args):
        selected.extend(r["instance_id"] for r in sample)
        for key in selected:
            folder = root / "instances" / key
            folder.mkdir(parents=True)
            (folder / "model.patch").write_text("diff")

    def official(argv, **kwargs):
        if argv[0] == "docker":
            return
        ids = argv[argv.index("--instance_ids") + 1 :]
        assert ids == selected
        report = dict(
            submitted_ids=ids,
            total_instances=23,
            resolved_instances=2,
            unresolved_instances=21,
            empty_patch_instances=0,
            error_instances=0,
            incomplete_ids=[],
        )
        run_id = argv[argv.index("--run_id") + 1]
        (tmp_path / f"solver.{run_id}.json").write_text(json.dumps(report))

    monkeypatch.setattr(bench, "generate", generate)
    monkeypatch.setattr(subprocess, "run", official)
    base = ["swe-bench", "--output", str(tmp_path)]
    assert (
        main(
            base
            + [
                "--phase",
                "predict",
                "--sample-ratio",
                ".01",
                "--seed",
                "42",
                "--agent",
                sys.executable,
                "--label",
                "solver",
            ]
        )
        == 0
    )
    assert len(set(selected)) == 23
    assert selected == bench.choose_sample(rows, 0.01, 42)["instance_ids"]
    assert main(base + ["--phase", "grade"]) == 0
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["scope"] == "sample" and summary["resolved_rate"] == 2 / 23
    assert main(base + ["--phase", "grade", "--sample-ratio", ".1"]) == 1


@pytest.mark.parametrize("ratio", ["0", "-1", "1.1", "nan", "inf"])
def test_invalid_sample_fraction(tmp_path, ratio):
    from evaluation.run import main

    assert main(["swe-bench", "--output", str(tmp_path), "--sample-ratio", ratio]) == 1
    assert not (tmp_path / "manifest.json").exists()
