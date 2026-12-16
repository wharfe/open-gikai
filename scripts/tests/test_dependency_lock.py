"""The locks are the whole closure of the declarations, and agree with them (#93).

requirements.txt / requirements-dev.txt declare the DIRECT dependencies; CI and
the morning run install requirements-dev.lock / requirements.lock with
`--no-deps`, so a lock is the only thing that decides what runs. Before #93 the
transitive ~21 packages re-resolved every morning, which is #80's shape one
level down. These checks are offline: no network, no pip, no uv.

What installs from which lock, and with which flags, is fenced in
test_systemic_failure.py (`_assert_installs_only_from_our_requirements` and the
exact-step check) — not repeated here.
"""

import platform
import sys
from importlib import metadata
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[2]

RUNTIME_DECL = "requirements.txt"
DEV_DECL = "requirements-dev.txt"
RUNTIME_LOCK = "requirements.lock"
DEV_LOCK = "requirements-dev.lock"
TOOL_PIN = "tools/lock/requirements.txt"
# The generator version, stated here as well as in TOOL_PIN on purpose: moving
# the generator is a deliberate, reviewed act, like moving a direct pin.
UV_PIN = "uv==0.13.15"

# The one documented way to (re)generate both locks. It lives in the header of
# requirements.txt and nowhere else; this constant is what keeps the header,
# the flags and the generator pin from drifting apart.
CANONICAL_LINE = (
    "uvx --with-requirements tools/lock/requirements.txt uv pip compile "
    "--python-version 3.12 --python-platform x86_64-manylinux_2_28 "
    "--no-emit-index-url --upgrade --output-file requirements.lock "
    "requirements.txt && "
    "uvx --with-requirements tools/lock/requirements.txt uv pip compile "
    "--python-version 3.12 --python-platform x86_64-manylinux_2_28 "
    "--no-emit-index-url --upgrade --constraint requirements.lock "
    "--output-file requirements-dev.lock requirements-dev.txt"
)


def _content_lines(rel):
    path = REPO_ROOT / rel
    assert path.is_file(), (
        f"{rel} is gone — the lock moved somewhere this test cannot read. "
        f"Re-point it, do not drop it (#93)")
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _lock(rel):
    """`{canonical name: Version}` of one lock, refusing anything but `name==X`."""
    pins = {}
    for line in _content_lines(rel):
        assert not line.startswith("-"), (
            f"{rel} carries an option line (`{line}`) — an include, an index "
            f"or an editable install is a way around the pins")
        req = Requirement(line)
        name = canonicalize_name(req.name)
        clauses = list(req.specifier)
        assert (not req.extras and not req.marker and not req.url
                and len(clauses) == 1 and clauses[0].operator == "=="
                and not clauses[0].version.endswith(".*")), (
            f"{rel} has `{line}` — a lock line must be exactly `name==version`; "
            f"anything else is resolved at install time")
        assert name not in pins, f"{rel} pins {name} twice"
        pins[name] = Version(clauses[0].version)
    assert pins, f"{rel} pins nothing"
    return pins


def _declared(rel, seen=None):
    """`[Requirement]` a declaration file names, following `-r`."""
    seen = set() if seen is None else seen
    if rel in seen:
        return []
    seen.add(rel)
    out = []
    for line in _content_lines(rel):
        if line.startswith(("-r", "--requirement")):
            out += _declared(line.split(maxsplit=1)[1].strip(), seen)
        else:
            out.append(Requirement(line))
    return out


def test_every_lock_line_is_an_exact_pin():
    _lock(RUNTIME_LOCK)
    _lock(DEV_LOCK)


@pytest.mark.parametrize("decl, lock", [(RUNTIME_DECL, RUNTIME_LOCK),
                                        (DEV_DECL, DEV_LOCK)])
def test_the_lock_agrees_with_every_direct_pin(decl, lock):
    """A pin edited without regenerating the lock: the declaration says one
    thing, production installs another, and nothing else would notice."""
    pins = _lock(lock)
    for req in _declared(decl):
        name = canonicalize_name(req.name)
        assert name in pins, (
            f"{decl} declares {name} but {lock} does not pin it — regenerate "
            f"with the line at the top of {RUNTIME_DECL}")
        (clause,) = list(req.specifier)
        assert pins[name] == Version(clause.version), (
            f"{decl} pins {name}=={clause.version} but {lock} has "
            f"{pins[name]} — regenerate with the line at the top of "
            f"{RUNTIME_DECL}; never edit a lock by hand")


def test_ci_installs_a_superset_of_the_morning_at_the_same_versions():
    """#80 happened between two independently resolved sets. The dev lock is
    generated constrained by the runtime one; this is the check that it was."""
    runtime, dev = _lock(RUNTIME_LOCK), _lock(DEV_LOCK)
    for name, version in runtime.items():
        assert dev.get(name) == version, (
            f"{RUNTIME_LOCK} pins {name}=={version} but {DEV_LOCK} has "
            f"{dev.get(name)} — CI would test a different set than the "
            f"morning runs (#80)")


def _closure(roots, pins, where):
    """Walk installed `Requires-Dist` from `roots`; return the names reached.

    Extras are accumulated PER PACKAGE: reaching `b` plainly and later as
    `b[x]` must still evaluate x's requirements, so a package is revisited
    whenever it gains an extra it was not yet walked with.
    """
    walked = {}
    queue = [(req, "a declaration") for req in roots]
    while queue:
        req, parent = queue.pop()
        name = canonicalize_name(req.name)
        assert name in pins, (
            f"{parent} requires {req} but {where} does not pin {name} — the "
            f"lock is not the whole closure, and `--no-deps` would leave it "
            f"out (#93). Regenerate with the line at the top of "
            f"{RUNTIME_DECL}. (evaluated on {_env()})")
        assert req.specifier.contains(pins[name], prereleases=True), (
            f"{parent} requires {req} but {where} pins {name}=={pins[name]} "
            f"(evaluated on {_env()})")
        extras = set(req.extras)
        done = walked.get(name)
        if done is not None and extras <= done:
            continue
        walked[name] = (done or set()) | extras
        for raw in metadata.distribution(name).requires or []:
            dep = Requirement(raw)
            if dep.marker and not any(
                    Marker(str(dep.marker)).evaluate({"extra": e})
                    for e in [""] + sorted(walked[name])):
                continue
            queue.append((dep, f"{name}=={pins[name]}"))
    return set(walked)


def _env():
    return (f"sys.platform={sys.platform}, machine={platform.machine()}, "
            f"python={platform.python_version()}")


@pytest.mark.parametrize("decl, lock", [(RUNTIME_DECL, RUNTIME_LOCK),
                                        (DEV_DECL, DEV_LOCK)])
def test_the_lock_is_exactly_the_closure_of_its_declarations(decl, lock):
    """`pip check` in CI runs on the dev environment only, so it cannot see a
    line missing from the RUNTIME lock that the dev lock happens to supply;
    and an interpreter's pre-installed package can hide a dev-lock gap too.
    This walks the installed metadata from each file's own roots instead.

    It needs requirements-dev.lock installed at its versions — which is what
    CI and the CLAUDE.md command do. Anything else is a red, not a skip: a
    skipped closure check is one nobody ran.
    """
    dev_pins = _lock(DEV_LOCK)
    for name, version in dev_pins.items():
        try:
            installed = Version(metadata.version(name))
        except metadata.PackageNotFoundError:
            installed = None
        assert installed == version, (
            f"{name} is installed at {installed}, but {DEV_LOCK} pins "
            f"{version} — install with `pip install --no-deps "
            f"--only-binary=:all: -r {DEV_LOCK}` before running this")

    pins = _lock(lock)
    reached = _closure(_declared(decl), pins, lock)
    stale = sorted(set(pins) - reached)
    assert not stale, (
        f"{lock} pins {stale}, which nothing in {decl} reaches (evaluated on "
        f"{_env()}) — a stale line; regenerate rather than edit")


def test_the_generator_is_pinned_and_documented_once():
    tool = _content_lines(TOOL_PIN)
    assert tool == [UV_PIN], (
        f"{TOOL_PIN} must hold exactly `{UV_PIN}`, got {tool} — an unpinned "
        f"generator is the same hole one step earlier (#93). Bumping uv is "
        f"done here and in UV_PIN together, then regenerating both locks")

    header = [l.lstrip("#").strip() for l in
              (REPO_ROOT / RUNTIME_DECL).read_text(encoding="utf-8").splitlines()
              if l.startswith("#")]
    assert header.count(CANONICAL_LINE) == 1, (
        f"the header of {RUNTIME_DECL} must carry the regeneration line "
        f"exactly once, as written in CANONICAL_LINE")
    for rel in (DEV_DECL, "CLAUDE.md"):
        assert "uvx --with-requirements" not in (
            REPO_ROOT / rel).read_text(encoding="utf-8"), (
            f"{rel} carries its own copy of the regeneration line — one "
            f"place only ({RUNTIME_DECL}), or the copies drift")


@pytest.mark.parametrize("lock, must", [
    (RUNTIME_LOCK, ["--output-file requirements.lock requirements.txt"]),
    (DEV_LOCK, ["--constraint requirements.lock",
                "--output-file requirements-dev.lock requirements-dev.txt"]),
])
def test_the_lock_header_says_what_it_was_generated_for(lock, must):
    """uv writes the command it ran into the header. A lock regenerated
    without the target flags resolves for the machine it ran on (a Mac), and
    the constraint is what ties the dev lock to the runtime one."""
    text = (REPO_ROOT / lock).read_text(encoding="utf-8")
    command = next((l for l in text.splitlines()[:5]
                    if "uv pip compile" in l), "")
    for flag in ["--python-version 3.12",
                 "--python-platform x86_64-manylinux_2_28",
                 "--no-emit-index-url"] + must:
        assert flag in command, (
            f"{lock} was not generated with `{flag}` (header: `{command}`) — "
            f"regenerate with the line at the top of {RUNTIME_DECL}")
