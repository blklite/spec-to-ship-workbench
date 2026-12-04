"""AC 4: every `config:<key>` that a process file names exists in the example
config, and the example holds the values the process needs."""

from __future__ import annotations

import re
import tomllib

import pytest

from conftest import ROOT

EXAMPLE = ROOT / "config" / "workbench.example.toml"
REF = re.compile(r"`config:([A-Za-z0-9_.]+)`")


def load():
    with EXAMPLE.open("rb") as f:
        return tomllib.load(f)


def resolve(cfg: dict, key: str):
    node = cfg
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(key)
        node = node[part]
    return node


def referenced_keys() -> set[str]:
    keys = set()
    for path in sorted((ROOT / "process").glob("*.md")):
        keys |= set(REF.findall(path.read_text(encoding="utf-8")))
    return keys


def test_process_files_refer_to_config():
    assert len(referenced_keys()) >= 10


@pytest.mark.parametrize("key", sorted(referenced_keys()))
def test_each_referenced_key_exists(key):
    resolve(load(), key)


def test_resolve_rejects_a_missing_key():
    with pytest.raises(KeyError):
        resolve(load(), "budget.medium.no_such_key")
    with pytest.raises(KeyError):
        resolve(load(), "budget.medium.usd.deeper")


def test_example_values():
    cfg = load()
    assert cfg["owner"]["name"]
    assert cfg["owner"]["waiting_state"] == "Waiting for Owner"
    for size, usd, hours in (("small", 40, 2), ("medium", 100, 4)):
        b = cfg["budget"][size]
        assert (b["usd"], b["hours"], b["rework_rounds"]) == (usd, hours, 2)
    assert (cfg["budget"]["alert_percent"], cfg["budget"]["stop_percent"]) == (80, 100)
    assert cfg["tiers"]["high"]["actions"]
    assert (cfg["specs"]["home"], cfg["specs"]["max_kb"]) == ("specs/", 8)


# A sentence that states the example config's values on purpose: it starts a
# line or follows a full stop, starts with "the example config", and ends on
# the same line at a full stop followed by white space.
EXAMPLE_SENTENCE = re.compile(r"(?im)(?:^|(?<=\.\s))[ \t]*the example config\b[^\n]*?\.(?=\s|$)")
# A budget value typed in place of a `config:` key: dollars (other than $0, the
# token price of a local model), hours, rounds, and alert or stop percentages,
# in digits or as a spelled-out number ("four hours", "two rounds").
SPELLED = ("one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
           "|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred")
TYPED_VALUE = re.compile(
    r"\$ ?[0-9][0-9.,]*"
    r"|\b(?:[0-9]+(?:\.[0-9]+)?|(?:" + SPELLED + r")\b)"
    r"[ -]*(?:hours?|hrs?|h\b|(?:[a-z]+[ -])?rounds?\b|percent\b|%)",
    re.I,
)
ZERO_DOLLARS = re.compile(r"\$ ?0[.,]?")


def typed_values(text: str) -> list[str]:
    found = TYPED_VALUE.findall(EXAMPLE_SENTENCE.sub(" ", text))
    return [v for v in found if not ZERO_DOLLARS.fullmatch(v)]


def test_typed_value_finder():
    for bad in ("costs $100 at most", "stop after 4 hours", "for 2 rounds",
                "at most 2 rework rounds", "at most 2 review rounds",
                "an alert at 80 percent", "stop at 100% of a limit",
                "a limit of 3h", "a 4-hour limit", "costs $0.50 a call",
                "## The example config\n\nStop after 4 hours. Next.",
                "- The example config: see below\n- stop after 4 hours.",
                "The example config: see below\nstop after 4 hours.",
                "Next to the example config, stop after 4 hours.",
                "The example config sets 4 hours. Stop after 4 hours.",
                "The example config is short. Stop at 100% of a limit here.",
                "stop after four hours", "at most two rounds",
                "at most two rework rounds", "an alert at eighty percent",
                "a twelve-hour limit"):
        assert typed_values(bad), bad
    for ok in ("An alert at `config:budget.alert_percent` percent.",
               "A local model costs $0 for each token.",
               "The example config sets Small to $40, 2 hours and 2 rounds. Next.",
               "Intro. The example config sets 4 hours. Next.",
               "The example config sets four hours and two rounds. Next.",
               "Someone reviews it. Then the second round starts."):
        assert not typed_values(ok), ok


@pytest.mark.parametrize("name", sorted(p.name for p in (ROOT / "process").glob("*.md")))
def test_process_files_name_no_budget_value(name):
    """The process refers to dollars, hours, rounds and the alert and stop
    shares by key, not by value."""
    found = typed_values((ROOT / "process" / name).read_text(encoding="utf-8"))
    assert not found, f"a value in place of a config: key in {name}: {found}"


# --- the 2 keys of the builder choice ---

from runner import UsageError, config  # noqa: E402

OPTION_CFG = {"runners": {"opus": {"adapter": "fake", "model": "m"}, "neon-build": {"adapter": "fake", "model": "n"}}}


def option_roles(builder: dict, **others) -> dict:
    return {"roles": {"builder": {"persona": "p", "runner": "opus", **builder},
                      "reviewer": {"persona": "p", "runner": "opus", **others}}}


@pytest.mark.parametrize("tiers", [None, ["Low"], ["Medium"], ["Low", "Medium"], []])
def test_option_runner_a_builder_pair_loads(tiers):
    builder = {"option_runner": "neon-build", **({} if tiers is None else {"option_tiers": tiers})}
    config.check_option_runner(OPTION_CFG, option_roles(builder))
    config.check_option_runner(OPTION_CFG, option_roles({}))


@pytest.mark.parametrize("key,value", [("option_runner", "neon-build"), ("option_tiers", ["Low"])])
def test_option_runner_a_key_on_another_role_is_a_usage_error(key, value):
    with pytest.raises(UsageError, match=f"role reviewer: {key} is a key of \\[roles.builder\\] only"):
        config.check_option_runner(OPTION_CFG, option_roles({}, **{key: value}))


@pytest.mark.parametrize("name", ["nope", 7, ["neon-build"]])
def test_option_runner_an_unknown_runner_is_a_usage_error(name):
    with pytest.raises(UsageError, match="unknown runner|option_runner must name"):
        config.check_option_runner(OPTION_CFG, option_roles({"option_runner": name}))


@pytest.mark.parametrize("tiers", [["High"], ["Low", "High"], ["x"], "Low", ["low"], [None], {"Low": 1}])
def test_option_runner_a_tier_not_low_or_medium_is_a_usage_error(tiers):
    with pytest.raises(UsageError, match="option_tiers must be a list of Low and Medium"):
        config.check_option_runner(OPTION_CFG, option_roles({"option_runner": "neon-build", "option_tiers": tiers}))


def test_option_tiers_needs_option_runner():
    with pytest.raises(UsageError, match="option_tiers needs option_runner"):
        config.check_option_runner(OPTION_CFG, option_roles({"option_tiers": ["Low"]}))


def test_option_runner_a_bad_key_is_a_usage_error_at_load(tmp_path, capsys):
    from wb.cli import main
    from wb_fakes import make_cfg

    cfg, personas = make_cfg(tmp_path)
    personas["roles"]["builder"]["option_tiers"] = ["High"]
    personas["roles"]["builder"]["option_runner"] = "fake-builder"
    assert main(["status"], cfg=cfg, personas=personas) == 2
    assert "wb: role builder: option_tiers must be a list of Low and Medium" in capsys.readouterr().err


def test_option_runner_the_personas_example_documents_the_keys_commented_out():
    path = ROOT / "config" / "personas.example.toml"
    text = path.read_text(encoding="utf-8")
    assert not set(config.OPTION_KEYS) & set(config.load_personas(path)["roles"]["builder"])
    assert [x for x in text.splitlines() if x.startswith(("# option_runner = ", "# option_tiers = "))] == [
        '# option_runner = "neon-build"', '# option_tiers = ["Low", "Medium"]']
    for key in config.OPTION_KEYS:
        text = text.replace(f"\n# {key} = ", f"\n{key} = ")
    builder = tomllib.loads(text)["roles"]["builder"]
    assert builder["option_runner"] == "neon-build" and builder["option_tiers"] == ["Low", "Medium"]
    config.check_option_runner(load(), {"roles": {"builder": builder}})


# --- the 2 keys of the Codex builder trial ---

LOW_CFG = {"runners": {"opus": {"adapter": "fake", "model": "m"}, "codex-build": {"adapter": "codex", "model": "c"}}}


@pytest.mark.parametrize("items", [None, 1, 10, 100])
def test_low_runner_a_builder_pair_loads(items):
    builder = {"low_runner": "codex-build", **({} if items is None else {"low_runner_items": items})}
    config.check_low_runner(LOW_CFG, option_roles(builder))
    config.check_low_runner(LOW_CFG, option_roles({}))


@pytest.mark.parametrize("key,value", [("low_runner", "codex-build"), ("low_runner_items", 10)])
def test_low_runner_a_key_on_another_role_is_a_usage_error(key, value):
    with pytest.raises(UsageError, match=f"role reviewer: {key} is a key of \\[roles.builder\\] only"):
        config.check_low_runner(LOW_CFG, option_roles({}, **{key: value}))


@pytest.mark.parametrize("name", ["nope", 7, ["codex-build"]])
def test_low_runner_an_unknown_runner_is_a_usage_error(name):
    with pytest.raises(UsageError, match="unknown runner|low_runner must name"):
        config.check_low_runner(LOW_CFG, option_roles({"low_runner": name}))


@pytest.mark.parametrize("items", [0, 101, -1, True, "10", 10.0, None])
def test_low_runner_a_count_outside_1_to_100_is_a_usage_error(items):
    with pytest.raises(UsageError, match="low_runner_items must be a whole number of 1 to 100"):
        config.check_low_runner(LOW_CFG, option_roles({"low_runner": "codex-build", "low_runner_items": items}))


def test_low_runner_items_needs_low_runner():
    with pytest.raises(UsageError, match="low_runner_items needs low_runner"):
        config.check_low_runner(LOW_CFG, option_roles({"low_runner_items": 10}))


def test_low_runner_a_bad_key_is_a_usage_error_at_load(tmp_path, capsys):
    from wb.cli import main
    from wb_fakes import make_cfg

    cfg, personas = make_cfg(tmp_path)
    personas["roles"]["builder"].update(low_runner="fake-builder", low_runner_items=0)
    assert main(["status"], cfg=cfg, personas=personas) == 2
    assert "wb: role builder: low_runner_items must be a whole number of 1 to 100" in capsys.readouterr().err


def test_low_runner_the_personas_example_documents_the_keys_commented_out():
    path = ROOT / "config" / "personas.example.toml"
    text = path.read_text(encoding="utf-8")
    assert not set(config.LOW_KEYS) & set(config.load_personas(path)["roles"]["builder"])
    assert [x for x in text.splitlines() if x.startswith(("# low_runner = ", "# low_runner_items = "))] == [
        '# low_runner = "codex-build"', "# low_runner_items = 10"]
    for key in config.LOW_KEYS:
        text = text.replace(f"\n# {key} = ", f"\n{key} = ")
    builder = tomllib.loads(text)["roles"]["builder"]
    assert builder["low_runner"] == "codex-build" and builder["low_runner_items"] == 10
    example = load()
    assert example["runners"]["codex-build"]["adapter"] == "codex"
    config.check_low_runner(example, {"roles": {"builder": builder}})


# --- low_runner is a Codex runner of its own ---

def test_low_runner_of_an_adapter_other_than_codex_is_a_usage_error():
    cfg = {"runners": {**LOW_CFG["runners"], "agy-build": {"adapter": "antigravity", "model": "a"}}}
    with pytest.raises(UsageError, match="role builder: low_runner agy-build has the adapter antigravity, not codex"):
        config.check_low_runner(cfg, option_roles({"low_runner": "agy-build"}))


@pytest.mark.parametrize("key", ["small_runner", "option_runner"])
def test_low_runner_equal_to_small_runner_or_option_runner_is_a_usage_error(key):
    with pytest.raises(UsageError, match=f"role builder: low_runner codex-build is also the {key}"):
        config.check_low_runner(LOW_CFG, option_roles({"low_runner": "codex-build", key: "codex-build"}))


def test_low_runner_a_codex_runner_apart_from_small_and_option_runner_loads():
    cfg = {"runners": {**LOW_CFG["runners"], "codex-check": {"adapter": "codex", "model": "c"}}}
    config.check_low_runner(cfg, option_roles({"low_runner": "codex-build", "low_runner_items": 10,
                                               "small_runner": "opus", "option_runner": "codex-check"}))


def test_low_runner_of_another_adapter_is_a_usage_error_at_load(tmp_path, capsys):
    from wb.cli import main
    from wb_fakes import make_cfg

    cfg, personas = make_cfg(tmp_path)
    personas["roles"]["builder"]["low_runner"] = "fake-builder"
    assert main(["status"], cfg=cfg, personas=personas) == 2
    assert "wb: role builder: low_runner fake-builder has the adapter fake, not codex" in capsys.readouterr().err
