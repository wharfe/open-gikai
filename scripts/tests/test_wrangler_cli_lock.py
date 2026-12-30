"""#154: the site's deploy must not resolve packages.

Cloudflare Workers Builds ran `npx --yes wrangler@4.158.0 deploy`, which pins
wrangler and nothing below it. The tree is now locked in `tools/wrangler-cli/`
and `run.sh` there installs it and runs the installed binary. Same arrangement
as `tools/vercel-cli` (#89, test_vercel_cli_lock.py).

What these tests cannot see: the commands themselves live in the Cloudflare
dashboard. The table in docs/cloudflare-cutover.md is only their record, so a
green here does not prove that the dashboard runs the script. They never
install, deploy or use the network.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = "tools/wrangler-cli"
SCRIPT = f"{CLI_DIR}/run.sh"
DOC = REPO_ROOT / "docs" / "cloudflare-cutover.md"


def _json(name):
    return json.loads((REPO_ROOT / name).read_text(encoding="utf-8"))


def _locked_packages():
    return _json(f"{CLI_DIR}/package-lock.json")["packages"]


def _sandbox(tmp_path, npm_exit=0):
    """A copy of run.sh in a fake repo, with an npm that logs its argv and
    "installs" a wrangler that logs its own argv and working directory."""
    root = tmp_path / "repo"
    (root / CLI_DIR).mkdir(parents=True)
    shutil.copy(REPO_ROOT / SCRIPT, root / SCRIPT)
    log = tmp_path / "log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    npm = fake_bin / "npm"
    npm.write_text(f"""#!/usr/bin/env bash
echo "npm $*" >> "{log}"
[ {npm_exit} = 0 ] || exit {npm_exit}
mkdir -p "{root}/{CLI_DIR}/node_modules/.bin"
printf '#!/usr/bin/env bash\\necho "wrangler $* in $PWD" >> "{log}"\\nexit "${{WRANGLER_EXIT:-0}}"\\n' \\
  > "{root}/{CLI_DIR}/node_modules/.bin/wrangler"
chmod +x "{root}/{CLI_DIR}/node_modules/.bin/wrangler"
""", encoding="utf-8")
    npm.chmod(0o755)
    # A resolver must not be reachable by accident: npx here is a failure.
    npx = fake_bin / "npx"
    npx.write_text(f'#!/usr/bin/env bash\necho "npx $*" >> "{log}"\nexit 99\n',
                   encoding="utf-8")
    npx.chmod(0o755)

    def run(*args, **env):
        result = subprocess.run(
            ["bash", str(root / SCRIPT), *args], cwd=tmp_path,
            env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}", **env},
            capture_output=True, text=True)
        return result, log.read_text(encoding="utf-8").splitlines()
    return root, run


@pytest.mark.parametrize("command", ["deploy", "preview"])
def test_the_script_installs_the_lock_then_runs_the_installed_binary(
        tmp_path, command):
    root, run = _sandbox(tmp_path)
    result, log = run(command)
    assert result.returncode == 0, result.stderr
    assert len(log) == 2, log
    assert log[0].startswith(f"npm ci --prefix {CLI_DIR} "), log
    # Without it, install scripts run in a process that can deploy.
    assert "--ignore-scripts" in log[0].split(), log
    # From the root: wrangler.jsonc and out/ are found from there.
    assert log[1] == f"wrangler {command} in {root.resolve()}", log


def test_a_failed_install_stops_before_wrangler(tmp_path):
    _, run = _sandbox(tmp_path, npm_exit=7)
    result, log = run("deploy")
    assert result.returncode == 7
    assert len(log) == 1, log


def test_a_failed_deploy_fails_the_build(tmp_path):
    _, run = _sandbox(tmp_path)
    result, _ = run("deploy", WRANGLER_EXIT="3")
    assert result.returncode == 3


def test_the_recorded_dashboard_commands_run_the_script():
    rows = dict(re.findall(r"^\| ([^|]*デプロイコマンド) \| `([^`]+)`",
                           DOC.read_text(encoding="utf-8"), re.M))
    assert rows == {
        "デプロイコマンド": f"bash {SCRIPT} deploy",
        "非本番ブランチのデプロイコマンド": f"bash {SCRIPT} preview",
    }


def test_the_cli_version_is_exact_and_locked():
    manifest = _json(f"{CLI_DIR}/package.json")
    assert set(manifest) == {"name", "private", "dependencies"}, manifest
    assert set(manifest["dependencies"]) == {"wrangler"}, manifest
    version = manifest["dependencies"]["wrangler"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
    packages = _locked_packages()
    assert packages[""]["dependencies"] == {"wrangler": version}
    assert packages["node_modules/wrangler"]["version"] == version


def test_wrangler_is_not_a_dependency_of_the_root():
    """The root `npm ci` (CI, daily batch) must not pull in its binaries."""
    assert "node_modules/wrangler" not in _json("package-lock.json")["packages"]


def test_the_lock_is_consistent(tmp_path):
    """No CI job installs this lock, so a bad merge or a partial regeneration
    would first show up as a failed production deploy."""
    for name in ("package.json", "package-lock.json"):
        shutil.copy(REPO_ROOT / CLI_DIR / name, tmp_path)
    result = subprocess.run(
        ["npm", "ls", "--package-lock-only", "--all", "--offline",
         "--logs-max=0"],
        cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_lock_keeps_the_build_platform_and_every_hash():
    """The linux-x64 binaries are optional packages: npm does not complain when
    a lock regenerated on another platform lacks them, wrangler then fails."""
    packages = _locked_packages()
    for tool, native in (("esbuild", "@esbuild/linux-x64"),
                         ("workerd", "@cloudflare/workerd-linux-64")):
        assert (packages.get(f"node_modules/{native}", {}).get("version")
                == packages[f"node_modules/{tool}"]["version"]), native
    unlocked = [
        path for path, entry in packages.items()
        if path and not (
            entry.get("integrity")
            and entry.get("resolved", "").startswith(
                "https://registry.npmjs.org/"))]
    assert not unlocked, f"not locked to a hash on npmjs: {unlocked}"
