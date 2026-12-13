"""Run against a designated private fixture repository with Git access."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from adapters.gitea import Gitea, RunRef
from adapters.http import JsonApi

phase = "configuration"


def run():
    global phase
    base_url = os.environ["SIMPLE_PM_GITEA_URL"]
    basic = os.environ.pop("SIMPLE_PM_GITEA_BASIC", None)
    api = JsonApi(base_url, {"Authorization": f"Basic {basic}"}) if basic else None
    repo = Gitea(base_url, os.environ["SIMPLE_PM_GITEA_REPOSITORY"],
                 os.environ.get("SIMPLE_PM_GITEA_TOKEN", ""), api)
    phase = "read repository"
    metadata = repo.api.request("GET", repo.path)
    if metadata["private"] is not True or metadata["description"] != "Simple PM v16 isolated integration fixture":
        raise ValueError("Expected the designated private fixture")
    remote, base = metadata["clone_url"], metadata["default_branch"]
    expected_remote = f"{repo.base}/{repo.repo}.git"
    if remote.casefold() != expected_remote.casefold():
        raise ValueError("Fixture does not match the configured origin")
    remote = expected_remote
    branch = f"test-simple-pm-{uuid4().hex}"
    with TemporaryDirectory() as directory:
        phase = "checkout fixture"
        subprocess.run(["git", "-c", "http.followRedirects=false", "clone", "--quiet", remote, directory],
                       check=True, capture_output=True, timeout=45)
        refs = RunRef(directory, remote)
        refs._git("checkout", "-b", branch)
        (Path(directory) / "synthetic.txt").write_text("Synthetic fixture\n", encoding="utf-8")
        refs._git("add", "synthetic.txt")
        refs._git("-c", "user.name=Simple PM", "-c", "user.email=automation@example.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-m", "Synthetic fixture")
        revision = refs._git("rev-parse", "HEAD")
        phase = "push branch"
        refs._git("push", remote, f"HEAD:refs/heads/{branch}")
        phase = "create PR"
        pr = repo.create_pull("Simple PM synthetic integration", branch, base)
        try:
            if pr["head"] != revision:
                raise AssertionError("Git and Gitea head differ")
            phase = "claim and handoff"
            task = branch
            run = refs.transition(task, "start", "1", "codex", revision)
            try:
                refs.transition(task, "start", "2", "opencode", revision)
            except ValueError:
                pass
            else:
                raise AssertionError("Concurrent claim not blocked")
            refs.transition(task, "transfer", "3", "codex", revision, run=run["run"], recipient="opencode")
            accepted = refs.transition(task, "start", "4", "opencode", revision)
            refs.transition(task, "finish", "5", "opencode", revision, run=accepted["run"])
        finally:
            try:
                repo.close_fixture_pull(pr["number"])
            except (OSError, ValueError, KeyError):
                print(f"Could not close synthetic pull request {pr['number']}")
                raise
    print("GITEA_FIXTURE_OK private=1 exact_sha=1 pull_closed=1 conflict=1 handoff=1")


if __name__ == "__main__":
    try:
        run()
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, AssertionError) as error:
        status = getattr(error, "status", None)
        raise SystemExit(f"Gitea fixture failed during {phase} ({type(error).__name__}, HTTP status={status})") from None
