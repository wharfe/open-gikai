"""#89: the step that holds VERCEL_TOKEN must not resolve packages.

`npx --yes vercel@59.3.0` pinned the CLI and nothing below it: npx resolved the
dependency tree again every morning, and ran whatever install scripts came with
it, in the one step that has the production deploy token in its environment.

Now the whole tree is locked in `tools/vercel-cli/`, `npm ci` installs it in a
step without the token, and the deploy step only runs the installed binary.
These tests pin that arrangement. They never install, deploy or use the network.

What they cannot see: a wrapper script that resolves packages itself (the one
the deploy runs since #94, scripts/mcp_deploy_status.py, is read for package
managers by name — a check of its text, not of what it does), or a locked
version that is malicious. Nor is the separate step a sandbox — an
install script can still change what later steps of the same job run. The
protection is the reviewed lockfile.
"""

import json
import posixpath
import re
import shutil
import subprocess
from pathlib import Path

# Not importorskip: a missing pyyaml must fail here, not skip the fence.
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CLI_DIR = "tools/vercel-cli"
CLI_BINARY = f"{CLI_DIR}/node_modules/.bin/vercel"

_RESOLVERS = re.compile(r"\b(npx|npm|pnpm|yarn|bunx?|corepack)\b")
_SECRETS = re.compile(r"\$\{\{[^}]*\bsecrets\b[^}]*\}\}")
# A message is not a command, unless it substitutes one.
_PLAIN_ECHO = re.compile(r'echo "(?:(?!\$\(|`)[^"])*"')
_EXACT = re.compile(r"\d+\.\d+\.\d+")


def _workflows():
    paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    assert paths, f"no workflow found under {WORKFLOWS}"
    return {p.name: yaml.safe_load(p.read_text(encoding="utf-8"))
            for p in paths}


def _deploy_job():
    return _workflows()["daily-batch.yml"]["jobs"]["deploy-mcp"]


def _commands(step):
    """The step's shell lines: comments dropped, then continuations joined. In
    that order, because a comment ending in a backslash does not continue."""
    lines = [line for line in str(step.get("run", "")).splitlines()
             if not line.strip().startswith("#")]
    joined = "\n".join(lines).replace("\\\n", " ")
    return [line.strip() for line in joined.splitlines() if line.strip()]


def _strings(node):
    if isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)
    else:
        yield str(node)


def _secret_uses(node):
    return [m for s in _strings(node) for m in _SECRETS.findall(s)]


def _holds_the_token(step, *outer_envs):
    """Whether VERCEL_TOKEN is readable in this step: from its own env, an
    enclosing job's or workflow's, or an expression anywhere in the step."""
    env = {}
    for scope in (*outer_envs, step.get("env")):
        env.update(scope or {})
    return "VERCEL_TOKEN" in env or any(
        "VERCEL_TOKEN" in use for use in _secret_uses([step, env]))


def _token_steps():
    """(workflow, job, step) for every step that can read the token."""
    found = []
    for name, spec in _workflows().items():
        for job_id, job in spec["jobs"].items():
            for step in job.get("steps", []):
                if _holds_the_token(step, spec.get("env"), job.get("env")):
                    found.append((name, job_id, step))
    return found


def _index_of(steps, predicate, what):
    found = [i for i, step in enumerate(steps) if predicate(step)]
    assert len(found) == 1, (
        f"expected exactly one step that {what}, got "
        f"{[steps[i].get('name') for i in found]}")
    return found[0]


def _deploy_index(steps):
    return _index_of(
        steps,
        lambda s: any("deploy --prod" in line for line in _commands(s)),
        "deploys to production")


def _touches_the_cli(step):
    cwd = posixpath.normpath(step.get("working-directory", "."))
    return (cwd + "/").startswith(CLI_DIR + "/") or any(
        "vercel-cli" in line for line in _commands(step))


def _install_index(steps):
    """The only step besides the deploy that touches tools/vercel-cli."""
    deploy = _deploy_index(steps)
    return _index_of(
        steps, lambda s: s is not steps[deploy] and _touches_the_cli(s),
        f"touches {CLI_DIR} without deploying")


def _manifest():
    return json.loads(
        (REPO_ROOT / CLI_DIR / "package.json").read_text(encoding="utf-8"))


def _locked_packages():
    return json.loads((REPO_ROOT / CLI_DIR / "package-lock.json").read_text(
        encoding="utf-8"))["packages"]


def test_no_step_holding_the_token_resolves_packages():
    """(1) The property itself."""
    steps = _token_steps()
    assert steps, "no step holds VERCEL_TOKEN, so this would check nothing"
    for workflow, job_id, step in steps:
        where = f"{workflow} / {job_id} / {step.get('name')}"
        assert "uses" not in step, f"{where}: an action is given VERCEL_TOKEN"
        bad = [line for line in _commands(step)
               if _RESOLVERS.search(line) and not _PLAIN_ECHO.fullmatch(line)]
        assert not bad, (
            f"{where} holds VERCEL_TOKEN and runs a package manager, so "
            f"packages are resolved and their install scripts run with the "
            f"token in reach (#89): {bad}")


def test_only_the_deploy_step_can_read_a_secret():
    """(1) Moving the token to the job's env, or reading it as
    `secrets['VERCEL_TOKEN']` or `toJSON(secrets)`, would hand it to the step
    that runs install scripts."""
    job = _deploy_job()
    deploy = job["steps"][_deploy_index(job["steps"])]
    assert _secret_uses(job) == ["${{ secrets.VERCEL_TOKEN }}"], (
        f"deploy-mcp reads secrets in: {_secret_uses(job)}")
    assert deploy["env"]["VERCEL_TOKEN"] == "${{ secrets.VERCEL_TOKEN }}"
    assert [(w, j, s.get("name")) for w, j, s in _token_steps()] == [
        ("daily-batch.yml", "deploy-mcp", deploy["name"])]


HELPER = REPO_ROOT / "scripts" / "mcp_deploy_status.py"


def test_the_deploy_runs_the_locked_binary():
    """(2) By its path: a bare `vercel` or `npm exec` can find another one.

    Since #94 the CLI is started by scripts/mcp_deploy_status.py, which is
    handed the path with `--cli` and the deploy argv after `--` (it then asks
    the deployment for its state instead of trusting the CLI's wait). The
    replacement of the old exact-line regex was approved by a human on
    2026-12-16; it keeps the four properties that regex stood for:

    * the locked binary, by path;
    * the token step resolves no packages — the step's text (test above) and
      now the helper's own source, which is the "wrapper script" the module
      docstring says a text check cannot see into;
    * the token reaches the CLI through the step's env only, never an argv;
    * a failed deploy fails the step: the line is not swallowed (`|| true`),
      not inside an `if`/`||`/`&&`, and is the step's last command under
      `set -e`, so the helper's exit is the step's.
    """
    steps = _deploy_job()["steps"]
    step = steps[_deploy_index(steps)]
    commands = _commands(step)
    lines = [line for line in commands if "deploy --prod" in line]
    assert len(lines) == 1, lines
    line = lines[0]
    raw = [r for r in str(step["run"]).splitlines() if "deploy --prod" in r]
    assert len(raw) == 1 and not raw[0].rstrip().endswith("\\"), (
        "keep the deploy invocation on one physical line, so these checks read "
        "the whole of it")

    match = re.fullmatch(
        r'python3 "\$GITHUB_WORKSPACE/scripts/mcp_deploy_status\.py" run '
        r'--cli (\S+) (.*) -- (deploy --prod .*)', line)
    assert match, f"unexpected deploy command: {line}"
    resolved = posixpath.normpath(
        posixpath.join(step["working-directory"], match.group(1)))
    assert resolved == CLI_BINARY, (
        f"the deploy runs {resolved}, not the locked CLI at {CLI_BINARY}")

    deploy_argv = match.group(3).split()
    for flag in ("--no-wait", "--json"):
        assert flag in deploy_argv, f"the deploy lacks {flag}: {line}"
    assert "--token" not in line and "VERCEL_TOKEN" not in line, (
        f"the token is on an argv: {line}")
    assert step["env"]["VERCEL_TOKEN"] == "${{ secrets.VERCEL_TOKEN }}"

    assert commands[0] == "set -e", commands[:1]
    assert commands[-1] == line, (
        f"the deploy is not the step's last command, so its exit is not the "
        f"step's: {commands[-3:]}")
    assert not re.search(r"\|\||&&|;\s*$|^\s*(if|!)\b", line), (
        f"the deploy's exit is consumed by a shell construct: {line}")

    source = HELPER.read_text(encoding="utf-8")
    code = "\n".join(l for l in source.splitlines()
                     if not l.lstrip().startswith("#"))
    assert not re.search(r"""["'](npx|npm|pnpm|yarn|bunx?|corepack)["']""",
                         code), (
        "the deploy helper starts a package manager while holding the token")
    assert "shell=True" not in code, "the helper runs the CLI through a shell"


def test_the_cli_version_is_exact_and_locked():
    """(3) package.json and the lock must agree, or `npm ci` refuses to install
    — which nothing else would show before the next morning's deploy."""
    manifest = _manifest()
    assert set(manifest["dependencies"]) == {"vercel"}, manifest
    for key in ("scripts", "devDependencies", "optionalDependencies"):
        assert key not in manifest, f"{CLI_DIR}/package.json has {key}"
    version = manifest["dependencies"]["vercel"]
    assert _EXACT.fullmatch(version), f"vercel is not pinned exactly: {version}"

    packages = _locked_packages()
    assert packages[""]["dependencies"] == {"vercel": version}
    assert packages["node_modules/vercel"]["version"] == version
    assert "vercel" in packages["node_modules/vercel"]["bin"]


def test_the_lock_is_consistent(tmp_path):
    """(3) `npm ci` refuses a lock with a missing or out-of-range entry, and no
    CI job installs this one, so a bad merge or a partial regeneration would
    first show up as a failed deploy in the morning. `npm ls` finds both from
    the two files alone. A
    missing optional package is not an error to it, hence the next test."""
    for name in ("package.json", "package-lock.json"):
        shutil.copy(REPO_ROOT / CLI_DIR / name, tmp_path)
    result = subprocess.run(
        ["npm", "ls", "--package-lock-only", "--all", "--offline",
         "--logs-max=0"],
        cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_lock_keeps_the_runner_platform_and_every_hash():
    """(3) The linux-x64 package is optional and only used on opt-in, but a lock
    without it at the CLI's version was regenerated for another platform."""
    packages = _locked_packages()
    version = packages["node_modules/vercel"]["version"]
    native = packages.get("node_modules/@vercel/vc-native-linux-x64", {})
    assert native.get("version") == version, (
        f"the lock has the linux-x64 package of the CLI at "
        f"{native.get('version')}, not at {version}")
    unlocked = [
        path for path, entry in packages.items()
        if path and not (
            entry.get("integrity")
            and entry.get("resolved", "").startswith(
                "https://registry.npmjs.org/"))]
    assert not unlocked, f"not locked to a hash on npmjs: {unlocked}"


def test_the_cli_is_installed_from_the_lock_before_the_deploy():
    """(4) `npm ci`, without the token, and no other step touches the tree."""
    steps = _deploy_job()["steps"]
    install, deploy = _install_index(steps), _deploy_index(steps)
    step = steps[install]
    assert _commands(step) == ["npm ci"], step
    assert not _holds_the_token(step, _deploy_job().get("env"))
    assert "if" not in step and "continue-on-error" not in step, step
    assert install < deploy
