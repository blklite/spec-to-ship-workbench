"""The runner config: the `[runners.<name>]` tables and the role-to-runner map.

The loader reads the local file (`config/workbench.toml`, `config/personas.toml`)
when it exists, else the example beside it. It takes a repo root or the path of
1 file, so that a test can use its own config and never the owner's local one.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from runner import ROOT, UsageError

ADAPTER_NAMES = ("antigravity", "claude", "codex", "fake", "opencode")


def _pick(source: str | Path | None, stem: str) -> Path:
    """The file to read: `source` itself when it is a file, else the local
    `<root>/config/<stem>.toml`, else its example."""
    if source is not None and Path(source).is_file():
        return Path(source)
    root = Path(source) if source is not None else ROOT
    local = root / "config" / f"{stem}.toml"
    if local.is_file():
        return local
    example = root / "config" / f"{stem}.example.toml"
    if example.is_file():
        return example
    raise UsageError(f"no config found: neither {local} nor {example}")


def _load(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise UsageError(f"cannot read config {path}: {e}") from e


def load_workbench(source: str | Path | None = None) -> dict:
    """The workbench config: a root folder, a file path, or None for this repo."""
    return _load(_pick(source, "workbench"))


def load_personas(source: str | Path | None = None) -> dict:
    """The role map: a root folder, a file path, or None for this repo."""
    return _load(_pick(source, "personas"))


def runner_config(cfg: dict, name: str) -> dict:
    """The table of runner `name`, with its adapter name checked. The adapter
    checks its own keys (runner/adapters/)."""
    runners = cfg.get("runners")
    if not isinstance(runners, dict) or name not in runners:
        if isinstance(runners, dict) and runners:
            raise UsageError(f"unknown runner: {name} (configured: {', '.join(sorted(runners))})")
        raise UsageError(f"unknown runner: {name} (the config has no [runners.<name>] table;"
                         " copy them from config/workbench.example.toml)")
    table = runners[name]
    if not isinstance(table, dict):
        raise UsageError(f"runner {name}: not a table")
    for key in ("adapter", "model"):
        if key not in table:
            raise UsageError(f"runner {name}: the required key {key} is missing")
    if table["adapter"] not in ADAPTER_NAMES:
        raise UsageError(f"runner {name}: unknown adapter: {table['adapter']}")
    if table["model"] == "local" and table["adapter"] != "opencode":
        raise UsageError(f"runner {name}: the model local is the $0 price of the opencode adapter only")
    if not isinstance(table.get("guard", False), bool):
        raise UsageError(f"runner {name}: guard must be true or false")
    return dict(table)


def guard(table: dict) -> bool:
    """The secret guard of a runner (wb scans before its steps): on by default
    for each adapter except fake."""
    return table.get("guard", table["adapter"] != "fake")


def role_runner(personas: dict, role: str) -> str:
    """The runner name that the role map gives a role."""
    entry = (personas.get("roles") or {}).get(role)
    if not isinstance(entry, dict) or "runner" not in entry:
        raise UsageError(f"role {role}: no runner in the role map")
    return entry["runner"]


TRIAL_KEYS = ("small_runner", "small_runner_items")
LOW_KEYS = ("low_runner", "low_runner_items")
TIERS = ("Low", "Medium", "High")


def check_small_runner(cfg: dict, personas: dict) -> None:
    """The 2 keys of the builder trial (wb/README.md), on [roles.builder] only: small_runner names a
    [runners.<name>] table; small_runner_items is a whole number of 1 to 100 and needs small_runner.
    Also runs check_tier_runners for the other roles."""
    _check_trial_keys(cfg, personas, TRIAL_KEYS)
    check_tier_runners(cfg, personas)


def check_tier_runners(cfg: dict, personas: dict) -> None:
    """The per-tier runner table `tier_runners` (wb/README.md), on any role except builder: a table of tier
    (Low, Medium, High) to a [runners.<name>] table name."""
    roles = personas.get("roles") if isinstance(personas.get("roles"), dict) else {}
    for role, entry in roles.items():
        if not isinstance(entry, dict) or "tier_runners" not in entry:
            continue
        if role == "builder":
            raise UsageError("role builder: tier_runners is not a key of [roles.builder]")
        table = entry["tier_runners"]
        if not isinstance(table, dict):
            raise UsageError(f"role {role}: tier_runners must be a table of tier to runner name")
        for tier, name in table.items():
            if tier not in TIERS:
                raise UsageError(f"role {role}: tier_runners has unknown tier {tier!r} (expected Low, Medium or High)")
            if not isinstance(name, str):
                raise UsageError(f"role {role}: tier_runners.{tier} must name a [runners.<name>] table")
            try:
                runner_config(cfg, name)
            except UsageError as e:
                raise UsageError(f"role {role}: tier_runners.{tier}: {e}") from e


def check_low_runner(cfg: dict, personas: dict) -> None:
    """The 2 keys of the Codex builder trial (wb/README.md), as check_small_runner: low_runner and low_runner_items.
    low_runner is also a runner of adapter codex (the load rule and the quota rule count those only) and is
    neither small_runner nor option_runner (each trial counts its own items, under its own cap and stop)."""
    _check_trial_keys(cfg, personas, LOW_KEYS)
    roles = personas.get("roles") if isinstance(personas.get("roles"), dict) else {}
    entry = roles.get("builder") if isinstance(roles.get("builder"), dict) else {}
    if "low_runner" not in entry:
        return
    name = entry["low_runner"]
    adapter = runner_config(cfg, name)["adapter"]
    if adapter != "codex":
        raise UsageError(f"role builder: low_runner {name} has the adapter {adapter}, not codex")
    for key in ("small_runner", "option_runner"):
        if entry.get(key) == name:
            raise UsageError(f"role builder: low_runner {name} is also the {key}; give the Codex trial a runner"
                             " of its own")


def _check_trial_keys(cfg: dict, personas: dict, keys: tuple) -> None:
    runner, items = keys
    roles = personas.get("roles") if isinstance(personas.get("roles"), dict) else {}
    for role, entry in roles.items():
        key = next((k for k in keys if isinstance(entry, dict) and k in entry), None)
        if key and role != "builder":
            raise UsageError(f"role {role}: {key} is a key of [roles.builder] only")
    entry = roles.get("builder") if isinstance(roles.get("builder"), dict) else {}
    if runner in entry:
        if not isinstance(entry[runner], str):
            raise UsageError(f"role builder: {runner} must name a [runners.<name>] table")
        runner_config(cfg, entry[runner])
    if items in entry:
        n = entry[items]
        if runner not in entry:
            raise UsageError(f"role builder: {items} needs {runner}")
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 100:
            raise UsageError(f"role builder: {items} must be a whole number of 1 to 100")


OPTION_KEYS = ("option_runner", "option_tiers")
OPTION_TIERS = ("Low", "Medium")


def check_option_runner(cfg: dict, personas: dict) -> None:
    """The 2 keys of the builder choice (wb/README.md), on [roles.builder] only: option_runner names a
    [runners.<name>] table; option_tiers is a list of Low and Medium and needs option_runner."""
    roles = personas.get("roles") if isinstance(personas.get("roles"), dict) else {}
    for role, entry in roles.items():
        key = next((k for k in OPTION_KEYS if isinstance(entry, dict) and k in entry), None)
        if key and role != "builder":
            raise UsageError(f"role {role}: {key} is a key of [roles.builder] only")
    entry = roles.get("builder") if isinstance(roles.get("builder"), dict) else {}
    if "option_runner" in entry:
        if not isinstance(entry["option_runner"], str):
            raise UsageError("role builder: option_runner must name a [runners.<name>] table")
        runner_config(cfg, entry["option_runner"])
    if "option_tiers" in entry:
        tiers = entry["option_tiers"]
        if "option_runner" not in entry:
            raise UsageError("role builder: option_tiers needs option_runner")
        if not isinstance(tiers, list) or any(t not in OPTION_TIERS for t in tiers):
            raise UsageError("role builder: option_tiers must be a list of Low and Medium")
