"""Guards for the summary layer's determinism + truncation invariants.

Three bugs motivated this file, and all three were the same shape: a rule that
was written down in CLAUDE.md and honored in one call site, while a sibling call
site quietly did the other thing.

  #47 — no call passed ``temperature``, so the "temperature=0, same input →
        same output" invariant ran at the API default. Measured: an identical
        re-request produced 8,527 then 9,603 output tokens.
  #51 — the fix for #47 was itself the outage: claude-sonnet-5 rejects a
        non-default ``temperature`` with a 400, so pinning it took every
        grouping, outcome and summary call in the 2026-08-05 run to zero.
  #48 — ``summarizer.py`` was raised off the truncating 8192 ceiling, but
        ``batch.py`` / ``bulk_batch.py`` — the scripts an operator reaches for
        when recovering from exactly that failure — kept it.
  (unnumbered) — those same two scripts had been dead on import for months,
        importing prompt constants that ``prompts.py`` stopped exporting. A
        source-reading test certified them as correct the whole time.

So the guards here come in two layers. The behavioral ones call the real
builders and assert on real values; the AST ones sweep every module for a
hand-rolled request that bypassed a builder. Neither alone is enough: the first
cannot see a new call site, and the second cannot see whether the file runs.
"""

import ast
import importlib
import pathlib

import pytest

from .conftest import (
    CLIENT_ONLY_PARAMS, SAMPLING_PARAMS, SUMMARY_LAYER_API_PARAMS,
)
from pipeline import batch_state as bs
from pipeline.grouper import (
    GROUPING_MAX_TOKENS, GROUPING_RETRY_MAX_TOKENS, OUTCOME_MAX_TOKENS,
    build_grouping_request, build_outcome_request,
)
from pipeline.summarizer import (
    SUMMARY_MAX_TOKENS, SUMMARY_RETRY_MAX_TOKENS,
    build_summary_messages, build_summary_request,
)

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[1]

# Every module that builds a request whose output becomes a published summary.
# Auxiliary layers (news_ranker, etc.) are deliberately absent — they are
# allowed LLM freedom under CLAUDE.md's "What IS allowed".
SUMMARY_LAYER_MODULES = [
    SCRIPTS_DIR / "batch.py",
    SCRIPTS_DIR / "bulk_batch.py",
    SCRIPTS_DIR / "summarize.py",
    SCRIPTS_DIR / "pipeline" / "grouper.py",
    SCRIPTS_DIR / "pipeline" / "summarizer.py",
]

# The scripts that only ever run during a manual recovery, i.e. the ones whose
# breakage nothing else would surface.
RECOVERY_MODULES = ["batch", "bulk_batch"]

# The ceiling that truncated real threads. A 31-speech thread needed ~9.6k
# output tokens, and a truncated response is unparseable.
TRUNCATING_CEILING = 8192

# Sampling params. claude-sonnet-5 rejects any of these with a 400 (#51), so on
# the summary layer they are forbidden outright rather than pinned to a value.
# The check is presence-based on purpose: "temperature must equal 0" was the
# previous guard, and it certified the request that produced the outage.
# Imported from conftest, where the fake client raises the same 400, so the AST
# guard and the on-the-wire guard cannot drift apart.
FORBIDDEN_PARAMS = set(SAMPLING_PARAMS)

# What the summary layer can still control, now that sampling is not pinnable:
# thinking is switched off explicitly, because Sonnet 5 turns adaptive thinking
# ON when the param is omitted. Checked by VALUE everywhere, including in the
# AST sweep: presence alone would pass {"type": "enabled"}, which is the exact
# mistake the old temperature guard made in reverse.
REQUIRED_THINKING = {"type": "disabled"}

# The summary request's param set, per schema version. compute_input_hash covers
# every one of these except max_tokens, so a sidecar written under one version's
# set cannot be verified under another's — which is why the set and the version
# have to move together. See test_summary_request_param_set_is_pinned.
#
# History is kept, not just the current row, so the table shows what a bump was
# FOR. Note v2 and v4 carry the same set: v3 added temperature and v4 took it
# back out. So "an older version's hashes always cover a different param set" is
# not true of v2 — v4 rejects a v2 sidecar out of caution, not necessity.
PARAM_SET_BY_SCHEMA_VERSION = {
    2: ["max_tokens", "messages", "model", "system", "thinking"],
    3: ["max_tokens", "messages", "model", "system", "temperature", "thinking"],
    4: ["max_tokens", "messages", "model", "system", "thinking"],
    5: ["max_tokens", "messages", "model", "output_config", "system", "thinking"],
}

# The grouping/outcome builders' param set. Not schema-versioned — their output
# is not hashed into a sidecar — but pinned for the same reason: an allowlist
# catches the *next* param Claude 5 starts rejecting, which a denylist of the
# three known-bad names cannot.
BUILDER_PARAM_SET = [
    "max_tokens", "messages", "model", "output_config", "system", "thinking"]

# Resolved from the modules under test, so an AST site written as a Name is
# checked by VALUE. Checking only for the literal 8192 is what made the original
# version of this test unfailable: after the constants landed, not one request
# site in the tree was a literal any more.
KNOWN_CEILINGS = {
    "GROUPING_MAX_TOKENS": GROUPING_MAX_TOKENS,
    "GROUPING_RETRY_MAX_TOKENS": GROUPING_RETRY_MAX_TOKENS,
    "OUTCOME_MAX_TOKENS": OUTCOME_MAX_TOKENS,
    "SUMMARY_MAX_TOKENS": SUMMARY_MAX_TOKENS,
}

# Sentinel for a site whose ceiling is a function parameter rather than a
# module constant — summarize_thread's inner _call takes it so the same code
# can issue both the first attempt and the higher retry.
LOCAL_CEILING = "<local>"

# Every place in the summary layer allowed to construct a request, mapped to the
# set of ceiling constants it may use.
#
# batch.py, bulk_batch.py and summarize.py appear with NO entries on purpose:
# they must not build requests at all any more, only call the builders. Adding
# a key here is a deliberate act — that is the point of the table.
#
# summarize.py's repair path DOES reach the wire, through OPAQUE_SITES below.
EXPECTED_SITES = {
    "batch.py": {},
    "bulk_batch.py": {},
    "summarize.py": {},
    "grouper.py": {
        # Two sites: the first call, then the truncation retry one tier up.
        "group_meeting": {"GROUPING_MAX_TOKENS", "GROUPING_RETRY_MAX_TOKENS"},
        "build_grouping_request": {"GROUPING_RETRY_MAX_TOKENS"},
        "build_outcome_request": {"OUTCOME_MAX_TOKENS"},
        "extract_meeting_outcome": {"OUTCOME_MAX_TOKENS"},
    },
    "summarizer.py": {
        "summarize_thread": LOCAL_CEILING,
        "build_summary_request": {"SUMMARY_MAX_TOKENS"},
    },
}

# The request sites the sweep CANNOT read, each mapped to the one name it may
# splat: exactly ``create(**<name>)``, nothing else in the call (#55). Since #55
# such a call is a failure anywhere else, because a site the sweep could not
# read used to be a site it approved.
#
# summarize.py's repair path re-issues a copy of build_summary_request's params
# at a higher ceiling. No AST check can see those keys; what covers it is
# behavioral: the fake client in conftest raises the real 400 on any sampling
# param and, since #58, on any param outside SUMMARY_LAYER_API_PARAMS /
# CLIENT_ONLY_PARAMS, so the test_resume repair tests fail if one is added.
OPAQUE_SITES = {
    "summarize.py": {"_repair_unusable_results": "params"},
}

# Keys that mark a dict as a request when the dict cannot be fully read.
REQUEST_KEYS = SUMMARY_LAYER_API_PARAMS | FORBIDDEN_PARAMS

MEETING = {
    "meetingId": "m1",
    "house": "参議院",
    "meeting": "外交防衛委員会",
    "date": "2026-05-14",
    "speeches": [
        {"speaker": "A", "speech": "そ" * 200, "speechOrder": 1},
        {"speaker": "B", "speech": "り" * 200, "speechOrder": 2},
    ],
}


def _voted_meeting() -> dict:
    """A meeting whose procedural text trips BOTH outcome patterns.

    The vote regex needs one of 原案のとおり / 修正議決 / 全会一致で before the
    可決 — an earlier version of this fixture said only "可決すべきものと決定"
    and so exercised the 附帯決議 branch alone, while asserting in its failure
    message that it covered the vote branch.
    """
    return dict(MEETING, speeches=[
        {"speaker": "委員長", "speakerRole": "委員長",
         "speech": "本案に賛成の諸君の起立を求めます。原案のとおり可決すべきものと"
                   "決定いたしました。附帯決議を付することに御異議ございませんか。"
                   + "な" * 60,
         "speechOrder": 1},
    ])


def _parse(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _dict_items(node: ast.Dict) -> dict:
    """Constant-keyed entries of a dict literal, as {key: value_node}."""
    return {
        k.value: v
        for k, v in zip(node.keys, node.values)
        if isinstance(k, ast.Constant) and isinstance(k.value, str)
    }


def _literal(node):
    """Python value of a literal AST node, or a unique sentinel if it is not one.

    The sentinel matters: returning None for "not a literal" would make a site
    that omits the param and a site that writes ``thinking=None`` look the same
    as each other, and both would compare unequal to REQUIRED_THINKING only by
    luck. Anything unresolvable must FAIL the comparison, not pass it.
    """
    if node is None:
        return _UNRESOLVED
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError, TypeError):
        return _UNRESOLVED


class _Unresolved:
    def __repr__(self):
        return "<unresolved>"


_UNRESOLVED = _Unresolved()


def _enclosing_functions(tree: ast.Module) -> dict:
    """Map every node in the tree to the name of the function containing it."""
    owner = {}
    for func in ast.walk(tree):
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(func):
                owner.setdefault(child, func.name)
    return owner


def _callee_name(func):
    return (func.id if isinstance(func, ast.Name)
            else func.attr if isinstance(func, ast.Attribute) else None)


# Request-sending methods. stream() takes the same params as create(), and is
# what a sync call moves to once it outgrows the SDK's non-streaming cap.
REQUEST_METHODS = {"create", "stream"}


def _readable_params(value) -> bool:
    return isinstance(value, ast.Dict) and "model" in _dict_items(value)


# The only things x["params"] may be handed to. Anything else — an alias, an
# edit, a replacement — changes a built request after the builder returned,
# and no AST check can follow an alias to see what it ends up sending.
PARAMS_READERS = {"dict", "compute_input_hash"}


def _misuses_params(node, parents) -> bool:
    if not (isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "params"):
        return False
    parent = parents.get(node)
    return not (isinstance(node.ctx, ast.Load) and isinstance(parent, ast.Call)
                and node in parent.args
                and _callee_name(parent.func) in PARAMS_READERS)


def _request_sites(tree: ast.Module):
    """Yield (lineno, function, description, params, splats, unreadable).

    ``splats`` are the value nodes of any ``**x`` in the call or dict literal.
    They are returned rather than dropped because a splat is where a param can
    arrive without its name appearing at the site (#58).

    ``unreadable`` lists why the site's params cannot be fully read. It is
    non-empty for every shape #55 measured slipping past this sweep — a request
    built with dict(...), create(**params), an aliased or getattr'd create, a
    computed key — and the sweep FAILS on it. Each of those used to be skipped,
    and a skipped site is an approved one.

    Matching is deliberately loose on the *shape* and strict on the response:
    anything that looks like it might be a request has to be declared in
    EXPECTED_SITES below. An earlier version keyed on a dict literal containing
    both "max_tokens" and "model", and a params dict that merely assigned
    ``params["max_tokens"]`` on the next line slipped past it with no
    temperature at all — so a "model" key alone now makes a dict a site.
    """
    owner = _enclosing_functions(tree)
    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    parents = {child: parent for parent in ast.walk(tree)
               for child in ast.iter_child_nodes(parent)}

    def site(node, what, params, splats, unreadable):
        return (node.lineno, owner.get(node), what, params, splats, unreadable)

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            items = _dict_items(node)
            splats = [v for k, v in zip(node.keys, node.values) if k is None]
            computed = [k for k in node.keys if k is not None
                        and not (isinstance(k, ast.Constant)
                                 and isinstance(k.value, str))]
            if "model" in items or ((splats or computed)
                                    and REQUEST_KEYS & set(items)):
                yield site(node, "request params dict", items, splats,
                           [f"key {ast.unparse(k)} is not a string literal"
                            for k in computed])
            # A batch request's params must be a literal this sweep reads as a
            # site, i.e. one with a literal "model" key.
            if "params" in items and not _readable_params(items["params"]):
                yield site(node, "batch request", {}, [], [
                    f'"params": {ast.unparse(items["params"])} is not a dict '
                    f'literal with a literal "model" key'])
        elif isinstance(node, ast.Call):
            name = _callee_name(node.func)
            kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            splats = [kw.value for kw in node.keywords if kw.arg is None]
            if name == "getattr" and len(node.args) > 1:
                attr = node.args[1]
                if not (isinstance(attr, ast.Constant)
                        and isinstance(attr.value, str)):
                    yield site(node, "getattr(...)", {}, [], [
                        f"attribute name {ast.unparse(attr)} is computed; it "
                        f"may be create"])
                elif attr.value in REQUEST_METHODS:
                    yield site(node, "getattr(..., 'create')", {}, [], [
                        "create is fetched by name; its call is not visible"])
            elif name in ("dict", "OrderedDict"):
                if REQUEST_KEYS & set(kwargs):
                    yield site(node, "dict(...) params", kwargs, splats,
                               ["positional argument to dict()"] * bool(node.args))
                if "params" in kwargs and not _readable_params(kwargs["params"]):
                    yield site(node, "batch request", {}, [], [
                        f"params={ast.unparse(kwargs['params'])} is not a dict "
                        f'literal with a literal "model" key'])
            elif name in REQUEST_METHODS:
                # batches.create(requests=[...]) has no model of its own.
                if set(kwargs) == {"requests"} and not splats and not node.args:
                    continue
                unreadable = []
                if "model" not in kwargs and not node.args and not kwargs \
                        and len(splats) == 1 and isinstance(splats[0], ast.Name):
                    what = f"messages.{name}(**name)"
                else:
                    what = f"messages.{name}()"
                if node.args:
                    unreadable.append("positional arguments")
                if "model" not in kwargs:
                    unreadable.append("no model= keyword, so its params arrive "
                                      "where this sweep cannot read them")
                yield site(node, what, kwargs, splats, unreadable)
        elif _misuses_params(node, parents):
            yield site(node, "use of [\"params\"]", {}, [], [
                f"{ast.unparse(node)} is used other than copied with dict() or "
                f"hashed, so the request can change after the builder returned "
                f"where this sweep cannot read it"])
        elif (isinstance(node, ast.Attribute) and node.attr in REQUEST_METHODS
              and id(node) not in called):
            yield site(node, "reference to .create", {}, [],
                       ["create is referenced without being called; the call "
                        "it is aliased into is not visible"])


# ---------------------------------------------------------------------------
# Behavioral guards — call the real builders
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", RECOVERY_MODULES)
def test_recovery_scripts_import(name):
    """These two are only ever run by hand, so nothing else notices when they
    rot. They spent months raising ImportError at line 1 while the AST guards
    below reported them as compliant."""
    importlib.import_module(name)


def test_build_summary_request_carries_the_invariants():
    """The one request builder the daily pipeline actually submits through."""
    params = build_summary_request(
        meeting=MEETING,
        thread_info={"topic": "T"},
        speeches=[{"speaker": "A", "speech": "x", "speechOrder": 1}],
        custom_id="s_abc_00",
        model="claude-x",
    )["params"]

    assert not FORBIDDEN_PARAMS & set(params), (
        "summary requests must send no sampling params — claude-sonnet-5 "
        "answers one with a 400 (#51)"
    )
    assert params["max_tokens"] == SUMMARY_MAX_TOKENS
    assert params["thinking"] == REQUIRED_THINKING


def test_summary_request_param_set_is_pinned():
    """Adding a param to a summary request changes what compute_input_hash
    covers, so every sidecar written before the change stops verifying. That
    does not surface as a version error — is_current_schema still passes — it
    surfaces as a per-thread "input_hash mismatch — raw/prompt changed", which
    reads like corrupted raw data and burns the retry budget to permanent loss.

    Keyed off SCHEMA_VERSION so the version is in front of whoever edits the
    expected set, and so a bump with no recorded set fails outright.

    Be honest about the limit rather than overclaiming, because overclaiming a
    guard is how this file got here: a developer who changes the param set AND
    edits this table's current row still ships green. No local test can force a
    human to increment a constant. What it does buy is that the change cannot be
    made without reading the word SCHEMA_VERSION and the history below, and that
    the two halves of the bump cannot be done by halves.
    """
    params = build_summary_request(
        meeting=MEETING,
        thread_info={"topic": "T"},
        speeches=[{"speaker": "A", "speech": "x", "speechOrder": 1}],
        custom_id="s_abc_00",
        model="claude-x",
    )["params"]

    assert bs.SCHEMA_VERSION in PARAM_SET_BY_SCHEMA_VERSION, (
        f"batch_state.SCHEMA_VERSION is {bs.SCHEMA_VERSION} but no param set is "
        f"recorded for it — add the current set to PARAM_SET_BY_SCHEMA_VERSION"
    )
    assert sorted(params) == PARAM_SET_BY_SCHEMA_VERSION[bs.SCHEMA_VERSION], (
        "summary request param set changed — bump batch_state.SCHEMA_VERSION "
        "and record the new set in PARAM_SET_BY_SCHEMA_VERSION as a NEW row. "
        "Editing the current row in place is the one way to defeat this check, "
        "and it is exactly what leaves in-flight sidecars unverifiable."
    )


def test_summary_ceilings_clear_the_truncating_one():
    """#46/#48 come back if any of these is tuned back down, and no AST sweep
    can see that — the request sites would still read the same.

    SUMMARY_RETRY_MAX_TOKENS matters most and is the easiest to overlook: it is
    the ceiling the sidecar repair path re-issues a truncated summary at, i.e.
    the rescue that #46 exists for. Setting it to 8192 breaks nothing visible.
    """
    assert TRUNCATING_CEILING < SUMMARY_MAX_TOKENS < SUMMARY_RETRY_MAX_TOKENS
    assert TRUNCATING_CEILING < GROUPING_MAX_TOKENS < GROUPING_RETRY_MAX_TOKENS \
        or GROUPING_MAX_TOKENS == TRUNCATING_CEILING, (
            "the sync grouping call may sit at the truncating ceiling because it "
            "retries; its retry may not"
        )
    assert GROUPING_RETRY_MAX_TOKENS > TRUNCATING_CEILING


def test_batch_builders_pin_the_right_ceiling_to_the_right_request():
    """A set-of-names assertion cannot tell grouping's ceiling from outcome's,
    so swapping the two would pass it while grouping ran at 1024."""
    grouping = build_grouping_request(MEETING, "group_x", "claude-x")["params"]
    assert grouping["max_tokens"] == GROUPING_RETRY_MAX_TOKENS
    assert grouping["max_tokens"] > TRUNCATING_CEILING, (
        "batch mode has no in-band truncation retry, so it must submit at the "
        "ceiling the synchronous path would retry at"
    )
    assert not FORBIDDEN_PARAMS & set(grouping)
    assert grouping["thinking"] == REQUIRED_THINKING
    # Allowlist, not just the sampling denylist. FORBIDDEN_PARAMS names the
    # three params known to 400 today; an allowlist also catches the next one
    # the API starts rejecting, and the summary builder already had this
    # protection while grouping and outcome did not.
    assert sorted(grouping) == BUILDER_PARAM_SET, (
        "grouping request param set changed — every param here is sent to a "
        "Claude 5 model, so adding one is a whole-run risk, not a tweak"
    )

    voted = _voted_meeting()
    outcome = build_outcome_request(voted, "outcome_x", "claude-x")
    assert outcome is not None, "fixture no longer trips the vote pattern matcher"
    assert outcome["params"]["max_tokens"] == OUTCOME_MAX_TOKENS
    assert not FORBIDDEN_PARAMS & set(outcome["params"])
    assert outcome["params"]["thinking"] == REQUIRED_THINKING
    assert sorted(outcome["params"]) == BUILDER_PARAM_SET, (
        "outcome request param set changed — see the grouping assertion above"
    )


def test_batch_and_sync_grouping_send_identical_prompts():
    """The recovery path must reproduce the daily path's output, and a prompt is
    an input: batch.py used to assemble its own, which is how it drifted far
    enough to stop importing at all."""
    from pipeline.grouper import build_grouping_messages

    request = build_grouping_request(MEETING, "group_x", "claude-x")
    assert request["params"]["messages"] == build_grouping_messages(MEETING)


def test_batch_and_sync_summary_send_identical_prompts(fake_client):
    """The summary twin of the grouping check above. `summarize.py --batch` and
    `summarize.py` (sync) publish into the same data/threads/ files, so a
    divergence here means the same speech reads differently depending on which
    path happened to process it — invisible in the output, fatal to the claim.

    Compares what the sync path actually PUT ON THE WIRE against the batch
    request, rather than comparing the builder to itself: the failure mode is a
    path going back to assembling its own messages, which a builder-to-builder
    comparison cannot see.
    """
    from pipeline.summarizer import summarize_thread

    thread_info, speeches = {"topic": "T"}, MEETING["speeches"]
    fake_client.messages.create_text = '{"speeches": [], "commitments": []}'
    summarize_thread(fake_client, MEETING, thread_info, speeches, model="claude-x")

    sent = fake_client.messages.create_calls[0]
    batch = build_summary_request(MEETING, thread_info, speeches, "s_0", "claude-x")

    assert sent["messages"] == batch["params"]["messages"]
    assert sent["system"] == batch["params"]["system"]
    assert sent["thinking"] == batch["params"]["thinking"] == REQUIRED_THINKING
    # Checked against what the sync path actually put on the wire, which is the
    # only view that includes the **sync_call_kwargs() splat — an AST sweep
    # cannot see a sampling param that arrives through a helper's return value.
    assert not FORBIDDEN_PARAMS & set(sent), (
        f"sync summary call sends {sorted(FORBIDDEN_PARAMS & set(sent))} — "
        f"claude-sonnet-5 answers that with a 400 (#51)"
    )


def test_builders_return_none_when_there_is_nothing_to_ask():
    empty = dict(MEETING, speeches=[])
    assert build_grouping_request(empty, "group_x", "claude-x") is None
    assert build_outcome_request(MEETING, "outcome_x", "claude-x") is None


@pytest.mark.parametrize("max_tokens_hit", [False, True])
def test_sync_grouping_survives_a_low_per_model_cap(fake_client, max_tokens_hit):
    """A non-streaming create() with no explicit timeout raises a bare
    ValueError *before sending anything* once max_tokens exceeds the per-model
    non-streaming cap — 8192 for the opus-4.x ids, which a manual rescue run can
    pass via --model. That lands in a generic `except Exception` and is recorded
    as an ordinary meeting failure. Both grouping calls are exercised: the
    parametrization drives the 16384 retry, which is the one over every cap.
    """
    from pipeline.grouper import group_meeting
    from pipeline.prompts import GROUPING_OUTPUT_CONFIG

    fake_client.messages.create_text = '{"threads": []}'
    fake_client.messages.create_stop_reason = "max_tokens" if max_tokens_hit else "end_turn"

    assert group_meeting(fake_client, MEETING, model="claude-opus-4-1-20250805") == []
    assert len(fake_client.messages.create_calls) == (2 if max_tokens_hit else 1)
    assert all("timeout" in c for c in fake_client.messages.create_calls)
    # The retry too: with another kind's schema, every retried meeting would
    # answer without "threads" and read as having none (#169).
    assert all(c["output_config"] is GROUPING_OUTPUT_CONFIG
               for c in fake_client.messages.create_calls)


def test_sync_outcome_call_survives_a_low_per_model_cap(fake_client):
    from pipeline.grouper import extract_meeting_outcome, build_outcome_messages

    voted = _voted_meeting()
    assert build_outcome_messages(voted) is not None, "fixture no longer votes"

    fake_client.messages.create_text = '{"resolution": "r", "result": "可決"}'
    extract_meeting_outcome(fake_client, voted, model="claude-opus-4-1-20250805")

    assert fake_client.messages.create_calls, (
        "outcome API call was skipped — extract_meeting_outcome still does not "
        "re-raise (an outcome only enriches a pattern-matched result), so a "
        "silent skip and a failed call look identical from outside unless "
        "outcome_stats is passed; this test passes none, so it checks the call "
        "happened at all"
    )
    assert all("timeout" in c for c in fake_client.messages.create_calls)


def test_the_sync_and_batch_allowlists_are_one_set():
    """conftest's SUMMARY_LAYER_API_PARAMS (sync, on the wire) and
    BUILDER_PARAM_SET (batch builders) are the same rule. Two copies that can
    drift would let one path gain a param the other still rejects."""
    assert sorted(SUMMARY_LAYER_API_PARAMS) == BUILDER_PARAM_SET
    assert not CLIENT_ONLY_PARAMS & SUMMARY_LAYER_API_PARAMS


def test_every_sync_call_sends_only_allowlisted_params(fake_client):
    """The wire-level half of #58: every synchronous call site, first attempt
    and truncation retry, sends exactly the API allowlist plus client-only
    kwargs.

    The AST sweep below sees named kwargs but not what a ``**splat`` carries,
    and the fake client refuses an unvetted param — but extract_meeting_outcome
    swallows that refusal, so without counting the calls here an outcome site
    that gained a param would just stop calling, green. Hence the per-site counts.
    """
    from pipeline.grouper import extract_meeting_outcome, group_meeting
    from pipeline.summarizer import summarize_thread

    calls = fake_client.messages
    # Truncated every time, so each site's retry is reached too.
    calls.create_stop_reason = "max_tokens"

    # Counted per site, not in total: a total lets one site's lost call hide
    # behind another site's added one.
    per_site = {}

    def _run(name, call):
        before = len(calls.create_calls)
        call()
        per_site[name] = len(calls.create_calls) - before

    calls.create_text = '{"threads": []}'
    _run("grouping", lambda: group_meeting(fake_client, MEETING, model="claude-x"))
    calls.create_text = '{"resolution": "r", "result": "可決"}'
    _run("outcome", lambda: extract_meeting_outcome(
        fake_client, _voted_meeting(), model="claude-x"))
    calls.create_text = '{"speeches": [], "commitments": []}'
    _run("summary", lambda: summarize_thread(
        fake_client, MEETING, {"topic": "T"}, MEETING["speeches"],
        model="claude-x"))

    assert not calls.rejected_calls, (
        f"the fake client refused {[sorted(c) for c in calls.rejected_calls]} — "
        f"a synchronous site sends a param outside the allowlist"
    )
    # grouping first + retry, outcome (no retry), summary first + retry. A
    # site that gains a retry legitimately changes its number here; a site
    # whose call was refused and swallowed drops below it.
    assert per_site == {"grouping": 2, "outcome": 1, "summary": 2}, (
        f"synchronous calls per site: {per_site} — a site that stopped calling "
        f"is how a refused-and-swallowed param looks from outside"
    )
    for sent in calls.create_calls:
        api = set(sent) - CLIENT_ONLY_PARAMS
        assert api == SUMMARY_LAYER_API_PARAMS, (
            f"sync call sends API params {sorted(api)}, expected exactly "
            f"{sorted(SUMMARY_LAYER_API_PARAMS)}"
        )
        # timeout is required, not just tolerated: without it the SDK refuses
        # the call before sending (see test_sync_grouping_survives_...).
        assert set(sent) & CLIENT_ONLY_PARAMS == CLIENT_ONLY_PARAMS


# ---------------------------------------------------------------------------
# AST sweeps — catch a hand-rolled request that bypassed the builders
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", SUMMARY_LAYER_MODULES, ids=lambda p: p.name)
def test_every_summary_layer_request_is_a_declared_site(path):
    """Fail closed on any request this file does not already know about.

    The previous shape of this guard listed things that were forbidden, so
    every request site it failed to *recognize* was a site it approved. Three
    separate one-line edits — a params dict with max_tokens assigned on the
    following line, a hand-rolled request at exactly OUTCOME_MAX_TOKENS, a
    retry ceiling lowered to 8192 — each reintroduced #47 or #48 with the whole
    suite green. Now an unrecognized site is itself the failure: route the
    request through a builder, or add it here and say why it is safe.
    """
    _check_module(_parse(path), path.name, EXPECTED_SITES.get(path.name, {}),
                  OPAQUE_SITES.get(path.name, {}))


def _check_module(tree, name, declared, opaque):
    found, opaque_seen = {}, set()

    for lineno, func, what, params, splats, unreadable in _request_sites(tree):
        where = f"{name}:{lineno} in {func}() ({what})"
        # Exactly create(**<declared name>), once per declared function: a
        # second such call, or one with anything else in it, is unreadable.
        if (what == "messages.create(**name)" and func in opaque
                and splats[0].id == opaque[func] and func not in opaque_seen):
            opaque_seen.add(func)
            continue
        assert not unreadable, (
            f"{where} cannot be read: {'; '.join(unreadable)} — the sweep fails "
            f"closed on a request it cannot see into (#55). Build it with a "
            f"builder and pass named keywords; only a bare create(**name) can "
            f"be declared in OPAQUE_SITES, saying what covers it instead"
        )
        found.setdefault(func, set())
        assert func in declared, (
            f"undeclared summary-layer request site {where} — build it with "
            f"grouper.build_grouping_request / build_outcome_request / "
            f"summarizer.build_summary_request, or declare it in EXPECTED_SITES"
        )
        sampling = FORBIDDEN_PARAMS & set(params)
        assert not sampling, (
            f"{where} sends {sorted(sampling)} — claude-sonnet-5 rejects a "
            f"non-default sampling param with a 400, which is a whole-run "
            f"outage, not a degraded day (#51)"
        )
        # Allowlist, not just the denylist above (#58). Before this, the
        # synchronous sites were checked for sampling, thinking and max_tokens
        # only, so `service_tier="auto"` added to group_meeting() passed the
        # whole suite. The client-only `timeout` is never sent, so it is taken
        # out before comparing, whether it arrives named or through the splat.
        api = set(params) - CLIENT_ONLY_PARAMS
        assert api == SUMMARY_LAYER_API_PARAMS, (
            f"{where} sends {sorted(api)}, expected exactly "
            f"{sorted(SUMMARY_LAYER_API_PARAMS)} — every API param here goes "
            f"to a Claude 5 model, and a denylist cannot name the next one it "
            f"rejects. Unexpected: "
            f"{sorted(api - SUMMARY_LAYER_API_PARAMS)}, missing: "
            f"{sorted(SUMMARY_LAYER_API_PARAMS - api)}"
        )
        # A splat hides its keys from the check above, so the only one allowed
        # is the helper whose return value the fake client inspects on the wire
        # (test_every_sync_call_sends_only_allowlisted_params).
        for splat in splats:
            # Bare or module-qualified (summarizer.sync_call_kwargs) call.
            callee = splat.func if isinstance(splat, ast.Call) else None
            func_name = (callee.id if isinstance(callee, ast.Name)
                         else callee.attr if isinstance(callee, ast.Attribute)
                         else None)
            assert func_name == "sync_call_kwargs", (
                f"{where} splats **{ast.unparse(splat)} — only "
                f"**sync_call_kwargs(...) may add kwargs to a request site, "
                f"because any other splat can carry an API param this sweep "
                f"cannot see"
            )
        assert _literal(params.get("thinking")) == REQUIRED_THINKING, (
            f"{where} does not pin thinking={REQUIRED_THINKING} — Sonnet 5 turns "
            f"adaptive thinking ON when the param is omitted, which both eats "
            f"the max_tokens budget and reintroduces run-to-run variation. "
            f"Checked by value, not presence: {{'type': 'enabled'}} is exactly "
            f"the state this is here to prevent"
        )
        ceiling, allowed = params.get("max_tokens"), declared[func]
        assert isinstance(ceiling, ast.Name), (
            f"{where} hardcodes its max_tokens — name it, so this table can "
            f"pin which ceiling belongs to which request"
        )
        if allowed is LOCAL_CEILING:
            assert ceiling.id not in KNOWN_CEILINGS, (
                f"{where} was expected to take its ceiling as a parameter"
            )
        else:
            assert ceiling.id in allowed, (
                f"{where} uses {ceiling.id}, expected one of {sorted(allowed)} — "
                f"a grouping request at the outcome ceiling truncates every thread"
            )
        found[func].add(ceiling.id)

    missing = (set(declared) - set(found)) | (set(opaque) - opaque_seen)
    assert not missing, (
        f"{name}: no request site found in {sorted(missing)} — the sweep "
        f"stopped seeing sites it used to check, so it is no longer guarding "
        f"anything there"
    )
    # Per-CEILING, not just per-function. group_meeting declares two sites (the
    # first call and the truncation retry); with only a per-function check,
    # rewriting the retry into a shape the sweep cannot see left it unguarded
    # while the test stayed green — the same fail-open this file exists to stop.
    for func, allowed in declared.items():
        if allowed is LOCAL_CEILING:
            continue
        unseen = set(allowed) - found[func]
        assert not unseen, (
            f"{name}: {func}() declares {sorted(allowed)} but the sweep only "
            f"saw {sorted(found[func])} — the site(s) using {sorted(unseen)} are "
            f"no longer recognized, so nothing checks their params any more"
        )


# One clean site, then each shape #55 measured the sweep approving. Each escape
# is appended to the clean control, so a red can only come from the escape.
_CLEAN_SITE = '''
def site(client, model, s, m):
    client.messages.create(model=model, max_tokens=GROUPING_MAX_TOKENS,
                           thinking={"type": "disabled"}, system=s, messages=m,
                           output_config=c)
'''
# Each escape maps to the diagnostic it must fail WITH, so a red for some other
# reason (a neighbouring check) cannot stand in for the guard under test.
_FULL_KWARGS = ('model=model, max_tokens=GROUPING_MAX_TOKENS, '
                'thinking={"type": "disabled"}, system=s, messages=m, '
                'output_config=c')
_FULL_ITEMS = ('"model": model, "max_tokens": GROUPING_MAX_TOKENS, '
               '"thinking": {"type": "disabled"}, "system": s, "messages": m, '
               '"output_config": c')
_ESCAPES = {
    "dict_call_params": ("    r = dict(model=model, temperature=0)\n",
                         r"\(dict\(\.\.\.\) params\) sends \['temperature'\]"),
    "batch_params_dict_call": (
        '    r = {"custom_id": "x", "params": dict(model=model)}\n',
        r'"params": dict\(model=model\) is not a dict literal'),
    "batch_params_kwarg": (
        '    r = dict(custom_id="x", params={k: v for k, v in p})\n',
        r"params=\{.*\} is not a dict literal"),
    "create_splat_only": ("    client.messages.create(**params)\n",
                          r"\(messages\.create\(\*\*name\)\) cannot be read"),
    "splatted_kw_dict": ('    kw = {"model": model, "temperature": 0}\n'
                         "    client.messages.create(**kw)\n",
                         r"\(request params dict\) sends \['temperature'\]"),
    "aliased_create": ("    fn = client.messages.create\n"
                       "    fn(model=model, temperature=0)\n",
                       r"\(reference to \.create\) cannot be read"),
    "comprehension_params": ('    p = {k: v for k, v in [("model", model)]}\n'
                             "    client.messages.create(**p)\n",
                             r"\(messages\.create\(\*\*name\)\) cannot be read"),
    "splat_beside_model": (
        "    client.messages.create(" + _FULL_KWARGS + ", **extra())\n",
        r"splats \*\*extra\(\)"),
    "base_splat_dict": ("    r = {**BASE, " + _FULL_ITEMS + "}\n",
                        r"splats \*\*BASE"),
    "base_splat_model_only": ('    r = {**BASE, "model": model}\n',
                              r"\(request params dict\) sends \['model'\]"),
    "computed_key": ("    r = {" + _FULL_ITEMS + ", TEMP: 0}\n",
                     r"key TEMP is not a string literal"),
    "getattr_create": ('    getattr(client.messages, "create")(model=model)\n',
                       r"\(getattr\(\.\.\., 'create'\)\) cannot be read"),
    "getattr_computed": (
        '    getattr(client.messages, "cre" + "ate")(model=model)\n',
        r"attribute name 'cre' \+ 'ate' is computed"),
    "params_splat_only": ('    r = {"custom_id": "x", "params": {**p}}\n',
                          r'"params": \{\*\*p\} is not a dict literal with'),
    "params_without_model": (
        '    r = {"custom_id": "x", "params": {"temperature": 0}}\n',
        r"is not a dict literal with a literal \"model\" key"),
    "builtins_dict": ("    r = builtins.dict(model=model, temperature=0)\n",
                      r"sends \['temperature'\]"),
    "stream_call": ("    client.messages.stream(model=model, temperature=0)\n",
                    r"\(messages\.stream\(\)\) sends \['temperature'\]"),
    "params_edited_after_build": (
        '    req = build_grouping_request(m, "c", model)\n'
        '    req["params"]["temperature"] = 0\n',
        r"is used other than copied"),
    "params_updated_after_build": (
        '    req["params"].update(top_p=1)\n',
        r"is used other than copied"),
    "params_aliased_then_edited": (
        '    p = req["params"]\n    p["temperature"] = 0\n',
        r"req\['params'\] is used other than copied"),
    "params_replaced": ('    req["params"] = other\n',
                        r"req\['params'\] is used other than copied"),
    "params_handed_to_other_call": ('    tweak(req["params"])\n',
                                    r"req\['params'\] is used other than copied"),
    "params_walrus_alias": ('    (p := req["params"])\n',
                            r"req\['params'\] is used other than copied"),
    "positional_create": ("    client.messages.create(params)\n",
                          r"cannot be read: positional arguments"),
}
_CLEAN_DECLARED = {"site": {"GROUPING_MAX_TOKENS"}}


def test_the_sweep_passes_the_clean_control():
    _check_module(ast.parse(_CLEAN_SITE), "fixture.py", _CLEAN_DECLARED, {})


@pytest.mark.parametrize("escape", sorted(_ESCAPES))
def test_the_sweep_fails_closed_on_shapes_it_cannot_read(escape):
    """Every row of #55's table, inside a DECLARED function: being in a
    declared function is what let the computed-key and {**BASE} rows through
    with every check green."""
    source, diagnostic = _ESCAPES[escape]
    tree = ast.parse(_CLEAN_SITE + source)
    with pytest.raises(AssertionError, match=diagnostic):
        _check_module(tree, "fixture.py", _CLEAN_DECLARED, {})


def test_an_opaque_site_must_match_its_declaration_exactly():
    """OPAQUE_SITES excuses `create(**params)` and nothing wider: another
    name, or one extra keyword, is an unreadable site again. And a declared
    opaque site that disappears is reported, like any other unseen site."""
    src = "def f(client, params):\n    client.messages.create(**params)\n"
    _check_module(ast.parse(src), "fixture.py", {}, {"f": "params"})
    for bad in ("create(**kw)", "create(timeout=1, **params)",
                "create(1, **params)", "create(**params); x.create(**params)"):
        tree = ast.parse(src.replace("create(**params)", bad))
        with pytest.raises(AssertionError, match="cannot be read"):
            _check_module(tree, "fixture.py", {}, {"f": "params"})
    with pytest.raises(AssertionError, match="no request site found"):
        _check_module(ast.parse("def f():\n    pass\n"), "fixture.py", {},
                      {"f": "params"})
