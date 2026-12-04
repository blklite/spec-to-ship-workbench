"""The ADO sync: at each transition of the stage machine, set the state of the ADO work item, with no model.

`sync(cfg, item_id, transition)` maps a transition (intake, build, ready, wait, done) to a state of `[ado.states]`.
Off (no `[ado]` table, or `enabled = false`): no call, no file, no output. A part id (not digits only): no call and
no event. Else 1 GET reads the state C and the rev; no PATCH when C is Done, Closed or Removed, when C is not the
state of the last write of wb (`ado.json` of the item folder, `{"set", "rev"}`), or, with no `ado.json`, when C is not
in `start_states`: each gives 1 `ado_held` event. When C is the wanted state, wb only saves `ado.json`. The PATCH has a
JSON Patch `test` of `/rev`. sync never raises: each failure gives 1 `ado_failed` event and `failed (<reason>)`.
The token is read at each sync from `token_file`, held in memory only and sent only in the Authorization header to
dev.azure.com; each reason passes clean.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import quote

from runner import UsageError
from wb import events, state

HOST = "dev.azure.com"
ORG_URL = re.compile(r"https://dev\.azure\.com/([A-Za-z0-9._-]+)/?")
TRANSITIONS = ("intake", "build", "ready", "wait", "done")
CLOSED = ("Done", "Closed", "Removed")
START_STATES = ("New", "Draft", "Approved")
STATES = {"intake": "Approved", "build": "Executing", "ready": "In Review", "done": "Done"}  # wait: owner.waiting_state
FILE = "ado.json"
BUSINESS_VALUE_FIELD = "Microsoft.VSTS.Common.BusinessValue"
DEFECT_TAG = "escaped-defect"
MAX_REPLY = 1 << 20
MAX_TEXT = 200


class Failed(Exception):
    """1 ending of rule 6: its reason."""


def enabled(cfg: dict) -> bool:
    table = cfg.get("ado")
    return isinstance(table, dict) and table.get("enabled") is True


def defect_tag(cfg: dict) -> str:
    """The configured ado.defect_tag, else DEFECT_TAG; a bad value is a usage error."""
    t = cfg.get("ado")
    if not isinstance(t, dict) or "defect_tag" not in t:
        return DEFECT_TAG
    value = t["defect_tag"]
    if not (isinstance(value, str) and 1 <= len(value) <= 100 and value == value.strip()
            and ";" not in value and "\n" not in value and "\r" not in value):
        raise UsageError("the config key ado.defect_tag must be 1 tag of 1 to 100 characters with no ;:"
                         " see config/workbench.example.toml")
    return value


def good_org(value) -> bool:
    return isinstance(value, str) and ORG_URL.fullmatch(value) is not None


def clean(text, token: str | None) -> str:
    """text with the token and base64(":" + token) as ***, cut at 200 characters."""
    text = str(text)
    if token:
        for secret in (base64.b64encode(f":{token}".encode()).decode(), token):
            text = text.replace(secret, "***")
    return text[:MAX_TEXT]


def settings(cfg: dict) -> dict | None:
    """The [ado] values, or None when off; a bad value is Failed("config: <key>")."""
    t = cfg.get("ado")
    if t is None:
        return None
    if not isinstance(t, dict):
        raise Failed("config: ado")
    if t.get("enabled", False) is False:
        return None
    if t["enabled"] is not True:
        raise Failed("config: enabled")
    if not good_org(t.get("org_url")):
        raise Failed("config: org_url")
    project = t.get("project")
    if not isinstance(project, str) or not project.strip():
        raise Failed("config: project")
    token_file = t.get("token_file")
    if not isinstance(token_file, str) or not Path(token_file).is_absolute():
        raise Failed("config: token_file")
    timeout = t.get("timeout_seconds", 10)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 600:
        raise Failed("config: timeout_seconds")
    starts = t.get("start_states", list(START_STATES))
    if not isinstance(starts, list) or not all(isinstance(s, str) and s for s in starts):
        raise Failed("config: start_states")
    given = t.get("states", {})
    if not isinstance(given, dict):
        raise Failed("config: states")
    states = {**STATES, "wait": (cfg.get("owner") or {}).get("waiting_state"), **given}
    for key in TRANSITIONS:
        if not isinstance(states.get(key), str) or not states[key]:
            raise Failed(f"config: states.{key}")
    return {"org": ORG_URL.fullmatch(t["org_url"]).group(1), "project": project, "token_file": token_file,
            "timeout": timeout, "start_states": starts, "states": states}


def _token(path: str) -> str:
    """The token of a regular file with no group or other bit; never opened when it is not one."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))  # O_NONBLOCK: a FIFO does not hang
    except FileNotFoundError:
        raise Failed("token file: missing") from None
    except OSError as e:
        raise Failed(f"token file: {e.strerror or type(e).__name__}") from None
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise Failed("token file: not a regular file")
        if os.name == "posix" and mode & 0o077:
            raise Failed("token file: mode is not 0600")
        data = os.read(fd, 4097)
        if len(data) > 4096:
            raise Failed("token file: too long")
    except OSError as e:
        raise Failed(f"token file: {e.strerror or type(e).__name__}") from None
    finally:
        os.close(fd)
    try:
        token = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise Failed("token file: not UTF-8") from None
    if not token or any(c.isspace() or not c.isprintable() for c in token):
        raise Failed("token file: no token on 1 line")
    return token


def _record(path: Path) -> dict | None:
    """The last write of wb, or None when there is none."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise Failed(f"ado.json: {getattr(e, 'strerror', None) or type(e).__name__}") from None
    except ValueError:
        raise Failed("ado.json: not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("set"), str):
        raise Failed("ado.json: no set")
    if "rev" not in data:
        raise Failed("ado.json: no rev")
    if isinstance(data["rev"], bool) or not isinstance(data["rev"], int):
        raise Failed("ado.json: bad rev")
    return data


def _connect(timeout: float) -> http.client.HTTPConnection:
    """The only connection: https to dev.azure.com (the tests replace it with a local server)."""
    return http.client.HTTPSConnection(HOST, timeout=timeout)


def _call(s: dict, token: str, method: str, path: str, body: list | None = None) -> dict:
    """1 request; a 2xx JSON object, else Failed. No redirect is followed: the token goes to dev.azure.com only."""
    basic = base64.b64encode(f":{token}".encode()).decode()
    headers = {"Authorization": f"Basic {basic}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json-patch+json"
    conn = _connect(s["timeout"])
    try:
        conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers)
        r = conn.getresponse()
        code, data = r.status, r.read(MAX_REPLY)
    except (OSError, http.client.HTTPException) as e:  # the class only: a text can quote the request
        raise Failed(f"network: {type(e).__name__}") from None
    finally:
        conn.close()
    if not 200 <= code < 300:
        raise Failed(f"HTTP {code}")
    try:
        reply = json.loads(data)
    except ValueError:
        raise Failed("bad response") from None
    if not isinstance(reply, dict):
        raise Failed("bad response")
    return reply


def _rev(reply: dict) -> int:
    rev = reply.get("rev")
    if isinstance(rev, bool) or not isinstance(rev, int):
        raise Failed("bad response")
    return rev


def _held(current: str, record: dict | None, start_states: list) -> str | None:
    """The reason that a hand state holds the write, or None: rule 5, never move a hand state back."""
    if current in CLOSED:
        return "a closed state"
    if record is not None and current != record["set"]:
        return f"not the state that wb set ({record['set']})"
    if record is None and current not in start_states:
        return "no ado.json and not a start state"
    return None


def _event(cfg: dict, kind: str, item_id: str, token: str | None, **fields) -> None:
    """1 event; each string field passes clean (the ado_state of the server can hold the token too)."""
    fields = {k: clean(v, token) if isinstance(v, str) else v for k, v in fields.items()}
    try:
        events.append(cfg, kind, item_id, **fields)
    except Exception:  # sync never raises; events.append warns on its own OSError
        pass


def sync(cfg: dict, item_id: str, transition: str) -> str:
    """Set the ADO state of transition; return the state set, `held (<C>)`, `failed (<reason>)`, or "" when off or
    for a part id. Never raises, never changes the item state."""
    if not re.fullmatch(r"[0-9]+", str(item_id)):
        return ""
    token = wanted = current = None
    try:
        s = settings(cfg)
        if s is None:
            return ""
        wanted = s["states"][transition]
        token = _token(s["token_file"])
        path = state.item_dir(cfg, item_id) / FILE
        record = _record(path)
        url = f"/{s['org']}/{quote(s['project'], safe='')}/_apis/wit/workitems/{item_id}?api-version=7.1"
        item = _call(s, token, "GET", url)
        fields = item.get("fields")
        current = fields.get("System.State") if isinstance(fields, dict) else None
        if not isinstance(current, str):
            raise Failed("bad response")
        rev = _rev(item)
        if current != wanted:
            why = _held(current, record, s["start_states"])
            if why:
                _event(cfg, "ado_held", item_id, token, transition=transition, state=wanted, ado_state=current,
                       reason=why)
                return clean(f"held ({current})", token)
            reply = _call(s, token, "PATCH", url, [{"op": "test", "path": "/rev", "value": rev},
                                                    {"op": "add", "path": "/fields/System.State", "value": wanted}])
            _event(cfg, "ado_state", item_id, token, ado=int(item_id), state=wanted)  # set, also if a later step fails
            rev = _rev(reply)
        try:
            state.write_json(path, {"set": wanted, "rev": rev})
        except OSError as e:
            raise Failed(f"ado.json: {e.strerror or type(e).__name__}") from None
        return clean(wanted, token)
    except Exception as e:  # each ending, and a fault of this code: never out of sync
        reason = clean(e if isinstance(e, Failed) else f"error: {type(e).__name__}", token)
        _event(cfg, "ado_failed", item_id, token, transition=transition, state=wanted, ado_state=current,
               reason=reason)
        return f"failed ({reason})"


def _same_points(raw, points: int) -> bool:
    """True when ADO's BusinessValue equals points (ADO may return 6 or 6.0 for an integer field)."""
    return not isinstance(raw, bool) and isinstance(raw, (int, float)) and raw == points


def business_value(cfg: dict, item_id: str, points: int) -> str:
    """Set Microsoft.VSTS.Common.BusinessValue = points in any ADO state without touching ado.json.
    Off or a part id makes no call and no event. Never raises."""
    if not re.fullmatch(r"[0-9]+", str(item_id)):
        return ""
    token = current = None
    wanted = str(points)
    try:
        s = settings(cfg)
        if s is None:
            return ""
        token = _token(s["token_file"])
        url = f"/{s['org']}/{quote(s['project'], safe='')}/_apis/wit/workitems/{item_id}?api-version=7.1"
        item = _call(s, token, "GET", url)
        fields = item.get("fields")
        if not isinstance(fields, dict):
            raise Failed("bad response")
        raw = fields.get(BUSINESS_VALUE_FIELD)
        current = None if raw is None else str(raw)
        rev = _rev(item)
        if not _same_points(raw, points):
            _call(s, token, "PATCH", url, [{"op": "test", "path": "/rev", "value": rev},
                                           {"op": "add", "path": f"/fields/{BUSINESS_VALUE_FIELD}",
                                            "value": points}])
        return wanted
    except Exception as e:
        reason = clean(e if isinstance(e, Failed) else f"error: {type(e).__name__}", token)
        _event(cfg, "ado_failed", item_id, token, transition="value", state=wanted, ado_state=current,
               reason=reason)
        return f"failed ({reason})"


def _with_tag(fields: dict, tag: str) -> tuple[list[str], bool]:
    """(tags with tag appended if absent ignoring case, whether tag was added)."""
    raw_tags = fields.get("System.Tags")
    if raw_tags is not None and not isinstance(raw_tags, str):
        raise Failed("bad response")
    tags = [t.strip() for t in (raw_tags or "").split(";") if t.strip()]
    if tag.casefold() in {t.casefold() for t in tags}:
        return tags, False
    tags.append(tag)
    return tags, True


def add_defect_tag(cfg: dict, item_id: str, tag: str | None = None) -> str:
    """Add defect_tag to System.Tags of item_id once, without touching ado.json.
    Off or a part id makes no call and no event. Never raises."""
    if not re.fullmatch(r"[0-9]+", str(item_id)):
        return ""
    token = current = None
    wanted = DEFECT_TAG if tag is None else tag
    try:
        s = settings(cfg)
        if s is None:
            return ""
        if tag is None:
            try:
                wanted = defect_tag(cfg)
            except UsageError:
                raise Failed("config: defect_tag") from None
        token = _token(s["token_file"])
        url = f"/{s['org']}/{quote(s['project'], safe='')}/_apis/wit/workitems/{item_id}?api-version=7.1"
        item = _call(s, token, "GET", url)
        fields = item.get("fields")
        if not isinstance(fields, dict):
            raise Failed("bad response")
        tags, added = _with_tag(fields, wanted)
        current = fields.get("System.Tags")
        rev = _rev(item)
        if added:
            reply = _call(s, token, "PATCH", url, [
                {"op": "test", "path": "/rev", "value": rev},
                {"op": "add", "path": "/fields/System.Tags", "value": "; ".join(tags)},
            ])
            _rev(reply)
        return wanted
    except Exception as e:
        reason = clean(e if isinstance(e, Failed) else f"error: {type(e).__name__}", token)
        _event(cfg, "ado_failed", item_id, token, transition="defect_tag", state=wanted, ado_state=current,
               reason=reason)
        return f"failed ({reason})"


def import_estimated_value(s: dict, token: str, item_id: str, points: int, *, dry_run: bool) -> bool:
    """Return whether the item was written or would be written. Preserve any existing Business Value."""
    url = f"/{s['org']}/{quote(s['project'], safe='')}/_apis/wit/workitems/{item_id}?api-version=7.1"
    item = _call(s, token, "GET", url)
    rev = _rev(item)
    fields = item.get("fields")
    if not isinstance(fields, dict):
        raise Failed("bad response")
    if fields.get(BUSINESS_VALUE_FIELD) is not None:
        return False
    tags, _ = _with_tag(fields, "value-estimated")
    if not dry_run:
        reply = _call(s, token, "PATCH", url, [
            {"op": "test", "path": "/rev", "value": rev},
            {"op": "add", "path": f"/fields/{BUSINESS_VALUE_FIELD}", "value": points},
            {"op": "add", "path": "/fields/System.Tags", "value": "; ".join(tags)},
        ])
        _rev(reply)
    return True
