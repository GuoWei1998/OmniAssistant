"""SWE-bench Full: dataset snapshot, independent checkouts, predictions and official grading."""

import hashlib
import json
import math
import os
import random
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

DATASET = "princeton-nlp/SWE-bench"
PROJECT = Path(__file__).resolve().parents[2]
LABEL = "OmniAssistant"


def arguments(parser):
    parser.add_argument(
        "--sample-ratio", type=float, help="Random fraction (0, 1]; default: full test split"
    )
    parser.add_argument("--seed", type=int, help="Reproduce the sample in another experiment")
    parser.add_argument("--label", help="System name for official predictions and reports")
    parser.add_argument("--phase", choices=["all", "predict", "grade"], default="all")
    parser.add_argument("--workers", type=int, default=2, help="Official grading workers")
    parser.add_argument(
        "--namespace", default="swebench", help="Docker Hub namespace; use none to build locally"
    )
    parser.add_argument("--retry-errors", action="store_true", help="Retry failed agent attempts")
    parser.add_argument("--revision", default="main", help="Hugging Face dataset revision")


def save(path, content):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(path)


def snapshot(root, revision):
    path = root / "dataset.json"
    if not path.exists():
        from datasets import load_dataset

        rows = load_dataset(DATASET, revision=revision, split="test")
        save(path, json.dumps(list(rows), ensure_ascii=False))
    rows = json.loads(path.read_text())
    if len(rows) != 2294 or len({r["instance_id"] for r in rows}) != len(rows):
        raise ValueError("Expected 2294 unique SWE-bench Full test instances")
    for r in rows:
        if not (
            re.fullmatch(r"[\w.-]+__[\w.-]+-\d+", r["instance_id"])
            and re.fullmatch(r"[\w-]+/[\w.-]+", r["repo"])
            and re.fullmatch(r"[0-9a-f]{40}", r["base_commit"])
            and r["problem_statement"].strip()
        ):
            raise ValueError("Invalid SWE-bench instance")
    return rows


def choose_sample(rows, ratio, seed):
    ids = sorted(row["instance_id"] for row in rows)
    count = math.ceil(len(ids) * ratio)
    seed = secrets.randbits(64) if seed is None else seed
    return {"ratio": ratio, "seed": seed, "instance_ids": random.Random(seed).sample(ids, count)}


def git(*args, cwd=None):
    return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd)


def mirror_for(root, repo):
    cache = root / "repositories"
    cache.mkdir(exist_ok=True)
    path = cache / repo.replace("/", "__")
    if not path.exists():
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            clone = Path(tmp) / "clone"
            git("clone", "--mirror", f"https://github.com/{repo}.git", str(clone))
            clone.rename(path)
    return path


def invoke(command, work, issue, timeout, log):
    # A deadline or Ctrl-C terminates descendants along with the adapter.
    with log.open("wb") as output:
        process = subprocess.Popen(
            command,
            cwd=work,
            env={**os.environ, "OMNI_EVAL_LOG_DIR": str(log.parent / "runs")},
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.communicate(issue.encode(), timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGINT)
                process.wait(timeout=10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
            raise
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command)


def predict(row, mirror, command, timeout, folder):
    with tempfile.TemporaryDirectory(dir=folder) as temporary:
        directory = Path(temporary)
        work = directory / "repo"
        git("clone", "--quiet", "--shared", "--no-checkout", str(mirror), str(work))
        git("checkout", "--quiet", "--detach", row["base_commit"], cwd=work)
        # Future commits and repository metadata are outside the agent workspace.
        metadata = directory / "metadata"
        (work / ".git").rename(metadata)
        invoke(command, work, row["problem_statement"], timeout, folder / "agent.log")
        repo = [f"--git-dir={metadata}", f"--work-tree={work}"]
        git(*repo, "add", "-A", "--", ".", ":(exclude).omniassistant", cwd=work)
        return git(
            *repo, "diff", "--cached", "--binary", "--no-ext-diff", row["base_commit"], cwd=work
        ).decode()


def generate(rows, root, command, timeout, retry_errors=False):
    for index, row in enumerate(rows, 1):
        folder = root / "instances" / row["instance_id"]
        folder.mkdir(parents=True, exist_ok=True)
        patch = folder / "model.patch"
        error_path = folder / "error.txt"
        if patch.exists():
            error_path.unlink(missing_ok=True)
            continue
        if error_path.exists() and not retry_errors:
            continue
        print(f"[{index}/{len(rows)}] {row['instance_id']}", flush=True)
        try:
            content = predict(row, mirror_for(root, row["repo"]), command, timeout, folder)
        except subprocess.TimeoutExpired as error:
            save(error_path, str(error))
            continue
        except subprocess.CalledProcessError as error:
            if error.cmd != command or error.returncode != 1:
                raise
            save(error_path, str(error))
            continue
        save(patch, content)
        (folder / "error.txt").unlink(missing_ok=True)


def predictions(rows, root, label=LABEL):
    lines = []
    for row in rows:
        instance = row["instance_id"]
        patch = root / "instances" / instance / "model.patch"
        if not patch.is_file() and not patch.with_name("error.txt").exists():
            raise ValueError(f"Missing prediction for {instance}; resume prediction first")
        lines.append(
            json.dumps(
                {
                    "instance_id": instance,
                    "model_name_or_path": label,
                    "model_patch": patch.read_bytes().decode() if patch.exists() else "",
                }
            )
        )
    path = root / "predictions.jsonl"
    content = "\n".join(lines) + "\n"
    if not path.exists() or path.read_text() != content:
        (root / "summary.json").unlink(missing_ok=True)
        save(path, content)
    return path


def grade(rows, args, path, label=LABEL, sample=None):
    root = args.output
    dataset_hash = (root / "dataset.sha256").read_text()
    digest = hashlib.sha256(
        dataset_hash.encode() + args.namespace.encode() + path.read_bytes()
    ).hexdigest()[:16]
    run_id = ("sample-" if sample else "full-") + digest
    subprocess.run(
        [
            sys.executable,
            "-m",
            "swebench.harness.run_evaluation",
            "--dataset_name",
            str(root / "dataset.json"),
            "--split",
            "test",
            "--predictions_path",
            str(path),
            "--run_id",
            run_id,
            "--max_workers",
            str(args.workers),
            "--namespace",
            args.namespace,
            *(["--instance_ids", *sample["instance_ids"]] if sample else []),
        ],
        cwd=root,
        check=True,
    )
    official = root / f"{label}.{run_id}.json"
    data = json.loads(official.read_text())
    ids = {row["instance_id"] for row in rows}
    if set(data["submitted_ids"]) != ids or data["total_instances"] != len(ids):
        raise ValueError("Official report does not cover this experiment")
    summary = {
        "dataset": DATASET,
        "split": "test",
        "scope": "sample" if sample else "full",
        "sample_ratio": sample["ratio"] if sample else 1,
        "seed": sample["seed"] if sample else None,
        "total": len(ids),
        "resolved": data["resolved_instances"],
        "model_name_or_path": label,
        "resolved_rate": data["resolved_instances"] / len(ids),
        "unresolved": data["unresolved_instances"],
        "empty": data["empty_patch_instances"],
        "agent_errors": sum((root / "instances" / key / "error.txt").is_file() for key in ids),
        "errors": data["error_instances"],
        "official_report": official.name,
    }
    save(root / "summary.json", json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return int(bool(summary["errors"] or summary["agent_errors"] or data["incomplete_ids"]))


def run(args):
    root = args.output
    if args.sample_ratio is not None and not 0 < args.sample_ratio <= 1:
        raise ValueError("--sample-ratio must be greater than 0 and at most 1")
    if args.phase != "predict":
        if version("swebench") != "4.1.0":
            raise ValueError(
                "Install evaluation/swe_bench/requirements.txt in the evaluation environment"
            )
        subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], check=True)
    if args.workers < 1:
        raise ValueError("--workers must be positive")
    command = (
        [str(args.agent.resolve())]
        if args.agent
        else [
            str(PROJECT / ".venv/bin/python"),
            str(PROJECT / "evaluation/agents/omniassistant_agent.py"),
        ]
    )
    manifest = root / "manifest.json"
    label = args.label or (args.agent.name if args.agent else LABEL)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", label):
        raise ValueError("Use a filename-safe --label for the evaluated system")
    config = {
        "label": label,
        "dataset": DATASET,
        "revision": args.revision,
        "agent": command,
        "timeout": args.timeout,
    }
    if args.phase != "grade":
        if not args.agent:
            config["agent_settings"] = json.loads(subprocess.check_output([*command, "--describe"]))
        config["adapter_sha256"] = hashlib.sha256(Path(command[-1]).read_bytes()).hexdigest()
    elif not manifest.is_file():
        raise ValueError("Run prediction before grading")
    if manifest.exists():
        plan = json.loads(manifest.read_text())
        sample = plan.get("sample")
        ratio = sample["ratio"] if sample else 1
        seed = sample["seed"] if sample else None
        if (args.sample_ratio is not None and args.sample_ratio != ratio) or (
            args.seed is not None and args.seed != seed
        ):
            raise ValueError("Sample configuration changed; select a new output directory")
        if args.phase != "grade" and {k: v for k, v in plan.items() if k != "sample"} != config:
            raise ValueError("Experiment configuration changed; select a new output directory")
        rows = snapshot(root, plan["revision"])
    else:
        if args.seed is not None and args.sample_ratio in (None, 1):
            raise ValueError("--seed requires --sample-ratio below 1")
        rows = snapshot(root, args.revision)
        plan = config.copy()
        sample = None
        if args.sample_ratio is not None and args.sample_ratio < 1:
            sample = choose_sample(rows, args.sample_ratio, args.seed)
            plan["sample"] = sample
        save(manifest, json.dumps(plan, indent=2))
    fingerprint = hashlib.sha256((root / "dataset.json").read_bytes()).hexdigest()
    stamp = root / "dataset.sha256"
    if stamp.exists() and stamp.read_text() != fingerprint:
        raise ValueError("Dataset snapshot changed; select a new experiment directory")
    save(stamp, fingerprint)
    if sample:
        by_id = {row["instance_id"]: row for row in rows}
        ids = sample["instance_ids"]
        if len(ids) != math.ceil(len(rows) * sample["ratio"]) or len(
            set(ids) & by_id.keys()
        ) != len(ids):
            raise ValueError("Invalid sample IDs in experiment manifest")
        rows = [by_id[key] for key in ids]
    if args.phase != "grade":
        generate(rows, root, command, args.timeout, args.retry_errors)
    path = predictions(rows, root, plan["label"])
    if args.phase != "predict":
        return grade(rows, args, path, plan["label"], sample)
    return int(
        any((root / "instances" / row["instance_id"] / "error.txt").is_file() for row in rows)
    )
