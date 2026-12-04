"""`wb doctor [--repo NAME]`: the setup faults of the host, before a step runs.

5 checks, in this order: config, runners, repository, push token, state home, and a 6th, ado token, last and only
when `[ado]` is on (`enabled = true`): the mode check of `ado.token_file` (stat only, no network) and an `org_url`
of the form https://dev.azure.com/<org>/. Each gives no reason (ok) or
the reasons of its FAIL lines; a config FAIL ends the checks. The push token check runs before the
repository check: on its FAIL the repository check is skipped (a FAIL line), so nothing reads a token path
that is not a regular file. Doctor only reads: it runs no CLI (only
`shutil.which`); the push token check only stats the token file, and the repository check reads the token as
the clone of run-next does. No reason holds a token, a header, an env value or the login of a URL.
`wb intake` refuses on a FAIL (problems), except an ado token FAIL: an ADO problem never stops wb, and the sync
of the intake gives its ado_failed event.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

from runner import UsageError, adapters, config
from wb import ado, guard, intake, machine, push, run, state

CHECKS = ("config", "runners", "repository", "push token", "state home")
BUILDER_KEYS = ("small_runner", "option_runner", "low_runner")
LS_REMOTE_TIMEOUT = 30
LOGIN = re.compile(r"(://)[^/@\s]+@")  # user:password@ of a URL
TOKEN_UNREADABLE = "the push token file can not be read"  # no text of the error: it could quote the file
URL_UNREADABLE = "the repository URL can not be read"
SKIPPED = "skipped, the push token check failed"  # the token check runs first: nothing opens a FIFO or a folder


def _no_login(text) -> str:
    return LOGIN.sub(r"\1***@", str(text))


def _config(cfg: dict, personas: dict) -> list[str]:
    try:
        intake.repos(cfg)
        config.check_small_runner(cfg, personas)
        config.check_option_runner(cfg, personas)
        config.check_low_runner(cfg, personas)
    except UsageError as e:
        return [str(e)]
    return []


def _runs(cfg: dict, role: str) -> bool:
    """True for a role that wb runs: a role of machine.STAGE_ROLES, and third-reviewer with
    review.third_reviewer on (wb/third.py start). Other roles (architect, product-owner, agentic-reviewer)
    are not checked."""
    if role == "third-reviewer":
        return bool((cfg.get("review") or {}).get("third_reviewer"))
    return any(role in roles for roles in machine.STAGE_ROLES.values())  # read at the call: machine imports intake


def _runners(cfg: dict, personas: dict) -> list[str]:
    roles = personas.get("roles") if isinstance(personas.get("roles"), dict) else {}
    roles = {role: entry for role, entry in roles.items() if _runs(cfg, role)}
    named: dict[str, list[str]] = {}  # runner name: the role keys that name it
    reasons = []
    for role, entry in roles.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("runner"), str):
            reasons.append(f"role {role}: no runner in the role map")
            continue
        for key in ("runner", *(BUILDER_KEYS if role == "builder" else ())):
            if isinstance(entry.get(key), str):
                named.setdefault(entry[key], []).append(role if key == "runner" else f"{role} {key}")
    for name, users in named.items():
        who = f"role {', '.join(users)}: runner {name}"
        try:
            table = config.runner_config(cfg, name)
            wrap = adapters.check_wrap(name, table)
        except UsageError as e:
            reasons.append(f"{who}: {e}")
            continue
        if table["adapter"] == "fake":
            continue
        exe = adapters.get(table["adapter"]).program(table)
        if shutil.which(exe) is None:  # the text of runner/step.py
            reasons.append(f"{who}: {exe} is not on PATH ({os.environ.get('PATH', os.defpath)})")
        if wrap and not (os.path.isfile(wrap[0]) and os.access(wrap[0], os.X_OK)):
            reasons.append(f"{who}: the wrap {wrap[0]} is not an executable file")
    return reasons


def _repository(cfg: dict, repo: str | None, url: str | None = None) -> list[str]:
    base = (cfg.get("work") or {}).get("base") or "main"
    known = intake.repos(cfg)
    if url is None and repo is not None and repo not in known:
        return [f"unknown repository {repo!r}: the config [repos] names {', '.join(known) or 'none'}"]
    label = (f"the repository {repo}" if repo else "the repository of the item" if url
             else "the origin of the code clone")
    try:
        # the URL that run-next clones (wb/run.py make_work_folder); it is never printed: an origin can hold a login
        url = url or (known[repo] if repo else run._git(run.ROOT, "remote", "get-url", "origin"))
    except (UsageError, OSError) as e:  # OSError: no git on PATH
        return [f"{label}: {_no_login(e)}"]
    if push.ORIGIN.fullmatch(url):  # the parse of clone_access, with a reason of its own
        try:
            push.repo(None, url)
        except push.PushError:
            return [f"{label}: {URL_UNREADABLE}"]
    try:
        clone_url, env, clean = run.clone_access(cfg, url)  # reads the push token for a GitHub URL
    except (push.PushError, OSError, UnicodeDecodeError):
        return [f"{label}: {TOKEN_UNREADABLE}"]
    env = env or {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    ref = f"refs/heads/{base}"
    try:
        r = subprocess.run([*guard.GIT, "ls-remote", "--heads", clone_url, base], env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=LS_REMOTE_TIMEOUT)
    except subprocess.TimeoutExpired:  # its text holds the command, and so the URL
        return [f"git ls-remote of {label} timed out after {LS_REMOTE_TIMEOUT} s"]
    except OSError as e:
        return [f"git ls-remote of {label} did not run: {clean(e.strerror or e)}"]
    if r.returncode != 0:
        return [f"git ls-remote of {label} failed (exit {r.returncode}): {clean(_no_login(r.stderr))}"]
    if not any(line.endswith(f"\t{ref}") for line in r.stdout.splitlines()):
        return [f"{label} has no branch {base}"]
    return []


def _push_token(cfg: dict, key: str = "delivery.push_token_file", label: str = "push token file") -> list[str]:
    """The mode check of the token file of key (`<table>.<name>`); label names it in each reason."""
    table, field = key.split(".")
    name = (cfg.get(table) or {}).get(field)
    if not isinstance(name, str) or not Path(name).is_absolute():
        return [f"the config has no absolute {key}"]
    try:
        mode = os.stat(name).st_mode  # only the mode: the file is never opened
    except OSError as e:
        return [f"cannot stat the {label} {name}: {e.strerror or e}"]
    if not stat.S_ISREG(mode):
        return [f"the {label} is not a regular file: {name}"]
    if os.name == "posix" and mode & 0o077:
        return [f"the {label} must have mode 0600 (no group or other bit): {name}"]
    return []


def _ado_token(cfg: dict) -> list[str]:
    reasons = _push_token(cfg, "ado.token_file", "ADO token file")
    if not ado.good_org(cfg["ado"].get("org_url")):
        reasons.append("the config has no https://dev.azure.com/ org_url")
    return reasons


def _state_home(cfg: dict) -> list[str]:
    reasons = []
    for what, home in (("state home", state.home), ("work home", intake.work_home)):
        try:
            path = home(cfg)
        except UsageError as e:
            reasons.append(str(e))
            continue
        near = next(p for p in (path, *path.parents) if os.path.exists(p))  # a home not made yet: its nearest folder
        if not (near.is_dir() and os.access(near, os.W_OK)):
            reasons.append(f"the {what} {path} is not writable by this process ({near})")
    return reasons


def checks(cfg: dict, personas: dict, repo: str | None = None,
           url: str | None = None) -> list[tuple[str, list[str]]]:
    """(the check, its FAIL reasons) in the order of CHECKS, then ado token when [ado] is on; after a config FAIL,
    the config only.
    url: the clone URL to check instead of the one of repo (an amendment keeps the stored work.url)."""
    found = [("config", _config(cfg, personas))]
    if found[0][1]:
        return found
    token = _push_token(cfg)  # before the repository check, which reads the token: only a regular file is read
    found += [("runners", _runners(cfg, personas)),
              ("repository", [SKIPPED] if token else _repository(cfg, repo, url)),
              ("push token", token), ("state home", _state_home(cfg))]
    return found + [("ado token", _ado_token(cfg))] if ado.enabled(cfg) else found


def problems(cfg: dict, personas: dict, repo: str | None = None, url: str | None = None) -> list[str]:
    """The FAIL reasons, each as `<check>: <reason>`; empty when the host is fine."""
    return [f"{name}: {r}" for name, reasons in checks(cfg, personas, repo, url) for r in reasons]
