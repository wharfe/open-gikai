"""A tension label outside TENSION_STYLE must not reach a thread file (#160).

2026-10-16 published "割込み," (trailing comma). The site degrades to a neutral
style, but validate-data.mjs then errors on every run, which buries real errors.
"""

import ast
import re
from pathlib import Path

import pytest

from pipeline.tension import DEFAULT_TENSION, KNOWN_TENSIONS, normalize_tension

SCRIPTS = Path(__file__).resolve().parent.parent
REPO = SCRIPTS.parent
CONFIG_TS = REPO / "src" / "lib" / "config.ts"

# Every script that builds a speech dict from the summarizer's answer.
ASSEMBLERS = [SCRIPTS / "summarize.py", SCRIPTS / "batch.py", SCRIPTS / "bulk_batch.py"]


def _tension_style_keys() -> set:
    # Same extraction validate-data.mjs uses, so both sides read one source.
    src = CONFIG_TS.read_text(encoding="utf-8")
    block = re.search(r"TENSION_STYLE[^{]*\{([\s\S]*?)\n\};", src)
    assert block, "TENSION_STYLE block not found in config.ts"
    return set(re.findall(r'^\s*"?([^\s":]+)"?\s*:', block.group(1), re.M))


def test_known_tensions_match_tension_style():
    assert set(KNOWN_TENSIONS) == _tension_style_keys()


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("割込み,", "割込み"),
        ("追及、", "追及"),
        (" 答弁。", "答弁"),
        ("「確認」", "確認"),
        ("再追及", "再追及"),
        ("\u00a0追及\u00a0", "追及"),
        ("割込み ,\u2003", "割込み"),
        ("《追及》", "追及"),
        ("追及…", "追及"),
    ],
)
def test_surrounding_punctuation_is_dropped(raw, expected):
    assert normalize_tension(raw) == expected


@pytest.mark.parametrize("raw", ["割込み,追及", "質問", "", None, 3, ["追及"]])
def test_unknown_value_falls_back_to_default(raw):
    assert normalize_tension(raw) == DEFAULT_TENSION


def test_summarize_assemble_thread_drops_trailing_comma():
    import summarize

    meeting = {"date": "2026-10-16", "source": "ndl", "nameOfMeeting": "予算委員会"}
    raw = {
        "speechOrder": 4,
        "speaker": "山内佳菜子",
        "speakerYomi": "やまうちかなこ",
        "speakerGroup": "立憲民主・社民・無所属",
        "speech": "○山内佳菜子君　質問します。",
        "speechURL": "https://kokkai.ndl.go.jp/txt/x/4",
    }
    ai_speeches = [{
        "speechOrder": 4,
        "tension": "割込み,",
        "keywords": ["介護報酬改定"],
        "quote": "質問します。",
        "summaries": {"easy": "e", "teen": "t", "adult": "a"},
    }]
    thread = summarize.assemble_thread(
        meeting, {"topic": "介護"}, ai_speeches, {4: raw}, {}, "t_test_1",
    )
    assert thread is not None
    assert [s["tension"] for s in thread["speeches"]] == ["割込み"]


@pytest.mark.parametrize("path", ASSEMBLERS, ids=lambda p: p.name)
def test_every_assembler_routes_tension_through_normalize(path):
    # batch.py / bulk_batch.py assemble inside their run loops, which need a
    # finished batch to reach; this checks the dict they build instead.
    tree = ast.parse(path.read_text(encoding="utf-8"))
    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and key.value == "tension":
                sites.append(value)
    assert sites, f"no 'tension' key built in {path.name}"
    for value in sites:
        assert (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "normalize_tension"
        ), f"{path.name}:{value.lineno} builds 'tension' without normalize_tension()"


def test_fallback_is_annotated_in_actions(monkeypatch, capsys):
    # A replaced label becomes a real category (確認) that validate-data can no
    # longer see, so the replacement must reach the run summary, not only the log.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert normalize_tension("答弁（補足）") == DEFAULT_TENSION
    out = capsys.readouterr().out
    assert out.startswith("::warning::")
    assert "答弁（補足）" in out


def test_stripping_alone_is_not_annotated(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert normalize_tension("割込み,") == "割込み"
    assert capsys.readouterr().out == ""


def test_missing_label_is_annotated_too(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert normalize_tension(None) == DEFAULT_TENSION
    assert capsys.readouterr().out.startswith("::warning::")


def test_stripping_never_touches_a_known_label():
    # _strip_surrounding relies on every key starting and ending with a letter.
    from pipeline.tension import _strip_surrounding

    for label in KNOWN_TENSIONS:
        assert _strip_surrounding(label) == label
