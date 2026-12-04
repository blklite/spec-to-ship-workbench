"""`wb call check` and `wb call tick`: phone the owner when the pushes of wb pester are often ignored (wb/README.md).

check, a cron job each day at 06:05, reads pester-log.jsonl of the state home and sets mode on or off in
call-state.json: on when pester has logged 14 days (the first line of the log), at least 10 pushes of the last 14 days
count and more than 50 percent of them are late. A push (type wait or pileup, not cleared) counts once it has a
response, or once 120 minutes out of the quiet hours (pester.quiet, pester.quiet_minutes) passed with none; it is late
above 120 minutes. A change of mode sends 1 push through notify.command. WB_CALL_MODE of the env file forces on or
off; auto, or unset, uses the rule.

tick, a cron job at 1-59/5 (1 minute after wb pester), places at most 1 call to WB_CALL_TO, while the calls are on and
pester.enabled is true, never in pester.quiet and at most 1 in 60 minutes. A call is due for a wait of
pester-state.json that is not acked, not snoozed and has 3 or more pushes, or for a pileup push of the log after the
last call and after the calls went on, or of the last 60 minutes when forced on with neither (its refs not acked);
each wait still open in state.json (notify.still_open), since pester-state.json may be older than the last answer. The
text starts with WB_CALL_SAY_INTRO, which defaults to the count, oldest age and ADO numbers without titles.
The Gather takes 1 digit and 10 seconds. Its action is the contract URL of the voice route,
<WB_VOICE_PUBLIC_BASE>/wb-voice/twilio/gather?w=<id>.<ref>[,<id>.<ref>...] for the oldest 10 named waits,
with &talk=1 and "3 to talk it through" in the menu only with WB_CALL_TALK=1.
call-state.json saves the time of the call before the POST to Twilio; an error of Twilio sends 1 push and counts as
the call.

test places 1 call on demand, whatever the mode, pester.enabled and the quiet hours: the text of --say, else
WB_CALL_SAY_TEST, else TEST_SAY, in a Gather whose action is <WB_VOICE_PUBLIC_BASE>/wb-voice/twilio/gather?test=1.
It saves only last_test in call-state.json, before the POST, and refuses a call within call.test_gap_seconds of it.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import stat
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode
from pathlib import Path
from string import Formatter
from xml.sax.saxutils import escape, quoteattr

from runner import UsageError
from wb import notify, pester, state

STATE = "call-state.json"
WINDOW = dt.timedelta(days=14)
MIN_PUSHES = 10
LATE = 120  # minutes out of the quiet hours; a response this late is not late, 1 minute more is
SHARE = 50  # percent: calls go on above it
MODES = ("on", "off", "auto")
CALL_PUSHES = 3  # a wait is due for a call after its 2nd repeat
GAP = dt.timedelta(minutes=60)
RING = 30  # seconds
SECONDS = 30  # of the HTTP request
API = "https://api.twilio.com/2010-04-01/Accounts/{}/Calls.json"
NEEDS = ("TWILIO_ACCOUNT_SID", "TWILIO_API_KEY_SID", "TWILIO_API_KEY_SECRET", "WB_CALL_FROM", "WB_CALL_TO",
         "WB_VOICE_PUBLIC_BASE")
MAX_PAIRS = 10  # of the contract URL; the spoken counts cover each named wait
TALK = "3 to talk it through"
INTRO = "{count} {waits}, the oldest {age}. Items {items}."
MENU = "Workbench. Press 1 to snooze for 1 hour, 2 to acknowledge, 9 to hang up."
TEST_SAY = "Workbench test call. Press 1 or 2 to test the keypad, 9 to hang up."
TEST_GAP = 30  # seconds, the default of call.test_gap_seconds
ANSWER_PAUSE = 1  # seconds, the default of call.answer_pause_seconds
ANSWER_PAUSE_MAX = 5
SAY_MAX = 300  # characters of a test text or intro template
CALL_SID = re.compile(r"CA[0-9a-f]{32}")
REPLY_MAX = 65536  # bytes of the Twilio reply read for the sid


class TooSoon(Exception):
    """A test call within call.test_gap_seconds of the last one."""


def clock() -> dt.datetime:
    """The time of a run with no clock given, as the command line makes it; the tests replace it."""
    return dt.datetime.now(dt.timezone.utc)


def env(cfg: dict) -> dict:
    """The KEY=VALUE lines of call.env_file, with no shell; {} with no file. A file that the group or others can
    read or write is a usage error; no error quotes a value."""
    conf = cfg.get("call") if isinstance(cfg.get("call"), dict) else {}
    if not (isinstance(conf.get("env_file"), str) and conf["env_file"]):
        raise UsageError("call.env_file must be a path")
    path = Path(conf["env_file"]).expanduser()
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise UsageError(f"cannot open call.env_file ({type(e).__name__})") from e
    with os.fdopen(fd, "rb") as f:
        if os.name == "posix" and stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
            raise UsageError("call.env_file must have mode 600")
        data = f.read()
    out = {}
    for n, raw in enumerate(data.decode("utf-8-sig", "replace").splitlines(), 1):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        key, eq, value = text.partition("=")
        if not eq or not key.strip():
            raise UsageError(f"call.env_file line {n} is not KEY=VALUE")
        out[key.strip()] = value.strip()
    return out


def mode(values: dict) -> str:
    m = values.get("WB_CALL_MODE") or "auto"
    if m not in MODES:
        raise UsageError("WB_CALL_MODE must be on, off or auto")  # never the value
    return m


def pause_seconds(cfg: dict) -> int:
    conf = cfg.get("call") if isinstance(cfg.get("call"), dict) else {}
    pause = conf.get("answer_pause_seconds", ANSWER_PAUSE)
    if isinstance(pause, bool) or not isinstance(pause, int) or not 0 <= pause <= ANSWER_PAUSE_MAX:
        raise UsageError(f"call.answer_pause_seconds must be a whole number from 0 to {ANSWER_PAUSE_MAX}")
    return pause


def read_log(path: Path) -> list[dict]:
    """The JSON object lines of pester-log.jsonl; [] with no file."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    out = []
    for raw in data.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict):
            out.append(line)
    return out


def _time(text) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else None


def active(conf: dict, lines: list[dict], now: dt.datetime) -> bool:
    """The rule: pester has logged WINDOW (its first line is that old), at least MIN_PUSHES counted pushes in WINDOW
    up to now, and more than SHARE percent late."""
    if min((t for line in lines if (t := _time(line.get("time")))), default=now) > now - WINDOW:
        return False  # the calls stay off until pester has logged 14 days
    first = {}
    for line in lines:
        if isinstance(line.get("push"), int):
            first.setdefault(line["push"], line)  # pester logs the first response only
    counted = late = 0
    for p in lines:
        t = _time(p.get("time"))
        if p.get("type") not in ("wait", "pileup") or t is None or not now - WINDOW < t <= now:
            continue
        r = first.get(p["id"]) if isinstance(p.get("id"), int) else None
        if r is not None and isinstance(r.get("minutes"), (int, float)):
            minutes = r["minutes"]
        else:
            minutes = (now - t).total_seconds() / 60 - pester.quiet_minutes(conf, t, now)
            if minutes < LATE:  # no response yet, and not yet 120 minutes: not counted
                continue
        counted += 1
        late += minutes > LATE
    return counted >= MIN_PUSHES and late * 100 > counted * SHARE


def read_state(home: Path) -> dict:
    path = home / STATE
    cs = state.read_json(path, "call state") if path.exists() else {}
    return {"mode": "off", "since": None, "last_call": None, **cs}


def check(cfg: dict, now: dt.datetime | None = None) -> str:
    """on or off after 1 check; notify.Busy when another run holds call.flock, notify.Failed when the push fails."""
    conf, nconf, forced = pester.settings(cfg), notify.settings(cfg), mode(env(cfg))
    return notify.locked(cfg, "call.flock", lambda: _check(cfg, conf, nconf, forced, now or clock()))


def _check(cfg: dict, conf: dict, nconf: dict, forced: str, now: dt.datetime) -> str:
    home = state.home(cfg)
    cs = read_state(home)
    new = forced if forced != "auto" else "on" if active(conf, read_log(home / pester.LOG), now) else "off"
    if new != cs["mode"]:
        body = (f"WB_CALL_MODE forces the calls {new}." if forced != "auto"
                else "Most pushes wait over 2 hours: a call goes for a wait that is pushed 3 times." if new == "on"
                else "No more calls.")
        why = notify.send(nconf["command"], {"title": f"Workbench calls {new}", "body": body, "priority": "default",
                                             "tags": "workbench", "click": None})
        if why:
            raise notify.Failed(why)  # before the save: the next check pushes again
        cs.update(mode=new, since=now.isoformat())
    state.write_json(home / STATE, cs)
    return new


def tick(cfg: dict, now: dt.datetime | None = None, opener=None) -> int:
    """The calls placed (0 or 1); notify.Busy when another run holds call.flock, notify.Failed when Twilio or the
    push fails."""
    conf, nconf, values = pester.settings(cfg), notify.settings(cfg), env(cfg)
    forced = mode(values)
    pause_seconds(cfg)
    return notify.locked(cfg, "call.flock", lambda: _tick(cfg, conf, nconf, values, forced, now or clock(),
                                                                   opener or urllib.request.urlopen))


def _tick(cfg: dict, conf: dict, nconf: dict, values: dict, forced: str, now: dt.datetime, opener) -> int:
    home = state.home(cfg)
    cs = read_state(home)
    on = forced == "on" or forced == "auto" and cs["mode"] == "on"
    last = _time(cs["last_call"])
    if (not on or not conf["enabled"] or not (home / pester.STATE).exists()
            or notify.quiet(conf, now.astimezone(conf["zone"])) or last and now - last < GAP):
        return 0
    waits = state.read_json(home / pester.STATE, "pester state").get("waits") or {}
    named = {k: w for k, w in waits.items() if not w.get("acked") and w.get("pushes", 0) >= CALL_PUSHES
             and not (_time(w.get("snooze")) and now < _time(w["snooze"])) and notify.still_open(cfg, w)}
    # the later of the last call and the time the calls went on: an old pile-up never calls; forced on with neither:
    # the last 60 minutes
    since = max((t for t in (last, _time(cs["since"]) if cs["mode"] == "on" else None) if t), default=now - GAP)
    for p in read_log(home / pester.LOG):
        t = _time(p.get("time"))
        if p.get("type") == "pileup" and t and since < t <= now and isinstance(p.get("refs"), list):
            named.update({k: waits[k] for k in p["refs"] if k in waits and not waits[k].get("acked")
                          and notify.still_open(cfg, waits[k])})
    if not named:
        return 0
    for key in NEEDS:
        if not values.get(key):
            raise UsageError(f"call.env_file has no {key}")
    body = twiml(cfg, values, sorted(named.values(), key=lambda w: w["start"]), now)
    cs["last_call"] = now.isoformat()
    state.write_json(home / STATE, cs)  # before the POST: a crash after it never calls twice in 60 minutes
    why = place(values, body, opener)
    if why:
        sent = notify.send(nconf["command"], {"title": "Workbench call failed", "body": f"Twilio: {why}",
                                              "priority": "high", "tags": "warning", "click": None})
        raise notify.Failed(f"Twilio: {why}" + (f"; the push: {sent}" if sent else ""))
    return 1


def test(cfg: dict, say: str | None = None, now: dt.datetime | None = None, opener=None) -> str:
    """The sid of 1 test call, or unknown; each usage error comes before the lock and the gap. notify.Busy when
    another run holds call.flock, TooSoon within call.test_gap_seconds of last_test, notify.Failed when Twilio fails
    (no push: the owner sees the output)."""
    values = env(cfg)
    text = say_text(say, values)
    for key in NEEDS:
        if not values.get(key):
            raise UsageError(f"call.env_file has no {key}")
    base, tag = voiced(values)
    gap = (cfg.get("call") or {}).get("test_gap_seconds", TEST_GAP)
    if isinstance(gap, bool) or not isinstance(gap, int) or gap < 0:
        raise UsageError("call.test_gap_seconds must be a whole number of 0 or more")
    pause = pause_seconds(cfg)
    lead = f'<Pause length="{pause}"/>' if pause else ""
    body = (f'<Response>{lead}<Gather numDigits="1" timeout="10" action={quoteattr(base + "/wb-voice/twilio/gather?test=1")}>'
            f'{tag}{escape(text, {chr(34): "&quot;", chr(39): "&apos;"})}</Say></Gather></Response>')
    return notify.locked(cfg, "call.flock", lambda: _test(cfg, values, body, gap, now or clock(),
                                                                   opener or urllib.request.urlopen))


def _has_control(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cs") or c in "\ufffe\uffff" for c in text)


def say_text(say: str | None, values: dict) -> str:
    """--say, else WB_CALL_SAY_TEST (blank counts as unset), else TEST_SAY; stripped, 1 to SAY_MAX characters with no
    control character (Unicode Cc, a lone surrogate, U+FFFE or U+FFFF: none is valid XML), else a usage error that
    never quotes the text."""
    if say is not None:
        source, text = "--say", say
    elif (values.get("WB_CALL_SAY_TEST") or "").strip():
        source, text = "WB_CALL_SAY_TEST", values["WB_CALL_SAY_TEST"]
    else:
        return TEST_SAY
    text = text.strip()
    if not 1 <= len(text) <= SAY_MAX or _has_control(text):
        raise UsageError(f"{source}: the text must be 1 to {SAY_MAX} characters with no control character")
    return text


def _test(cfg: dict, values: dict, body: str, gap: int, now: dt.datetime, opener) -> str:
    path = state.home(cfg) / STATE
    cs = state.read_json(path, "call state") if path.exists() else {}  # no defaults: only last_test changes
    if not isinstance(cs, dict):
        raise UsageError(f"cannot read call state {path}: not a JSON object")
    last = _time(cs.get("last_test"))  # unreadable counts as never
    if gap and last and (now - last).total_seconds() < gap:  # no timedelta of gap: it may be over its largest
        raise TooSoon()
    cs["last_test"] = now.isoformat()
    state.write_json(path, cs)  # before the POST: a crash after it never calls twice in the gap
    reply = {}
    why = place(values, body, opener, reply)
    if why:
        raise notify.Failed(f"Twilio: {why}")
    sid = reply.get("sid")
    return sid if isinstance(sid, str) and CALL_SID.fullmatch(sid) else "unknown"


def ado(cfg: dict, item: str) -> str:
    """The trailing digits of the "Work item:" link of the spec of the item, else the item id."""
    try:
        text = Path(state.load(cfg, item)["spec"]["path"]).read_text(encoding="utf-8")
    except (UsageError, OSError, TypeError, KeyError, ValueError):
        return item
    m = re.search(r"\*\*Work item:\*\*\s*(\S+)", text)
    n = re.search(r"([0-9]+)\W*$", m.group(1)) if m else None  # a link may end in "/", ".", ")" or ">"
    return n.group(1) if n else item


def voiced(values: dict) -> tuple[str, str]:
    """WB_VOICE_PUBLIC_BASE with no trailing / and the opening <Say> tag with WB_CALL_VOICE; a usage error that
    never quotes the value for a bad base or voice."""
    base = values["WB_VOICE_PUBLIC_BASE"]
    try:
        parts = urllib.parse.urlsplit(base)
    except ValueError:  # a bad [host]; its message may quote the value
        raise UsageError("WB_VOICE_PUBLIC_BASE must be an https URL with no query") from None
    if parts.scheme != "https" or not parts.netloc or parts.query or parts.fragment or "?" in base or "#" in base:
        raise UsageError("WB_VOICE_PUBLIC_BASE must be an https URL with no query")  # never the value
    voice = values.get("WB_CALL_VOICE")
    if voice and not re.fullmatch(r"[A-Za-z0-9.-]{1,64}", voice):
        raise UsageError("WB_CALL_VOICE must be 1 to 64 letters, digits, dots or dashes")
    return base.rstrip("/"), f'<Say voice={quoteattr(voice)} language="en-US">' if voice else "<Say>"


def _intro_template(values: dict) -> str:
    template = (values.get("WB_CALL_SAY_INTRO") or "").strip()
    if not template:
        return INTRO
    error = (f"WB_CALL_SAY_INTRO: the template must be 1 to {SAY_MAX} characters with no control character "
             "and only the fields {count}, {waits}, {age} and {items}")
    if len(template) > SAY_MAX or _has_control(template):
        raise UsageError(error)
    try:
        parts = list(Formatter().parse(template))
    except ValueError:
        raise UsageError(error) from None
    if any(field is not None and field not in ("count", "waits", "age", "items") for _, field, _, _ in parts):
        raise UsageError(error)
    # Rebuilt with bare fields, a template differs when it has a conversion or a format spec, also an empty one.
    plain = "".join(literal.replace("{", "{{").replace("}", "}}") + ("{" + field + "}" if field is not None else "")
                    for literal, field, _, _ in parts)
    if plain != template:
        raise UsageError(error)
    return template


def twiml(cfg: dict, values: dict, order: list[dict], now: dt.datetime) -> str:
    """The inline TwiML: the intro of WB_CALL_SAY_INTRO and the menu; no title, no case text. The Gather action is
    the contract URL with each <id>.<ref>; an id has no dot, so it splits at the last dot."""
    base, say = voiced(values)
    template = _intro_template(values)
    talk = values.get("WB_CALL_TALK") == "1"
    pairs = ",".join(f"{w['item']}.{w['key']}" for w in order[:MAX_PAIRS])
    action = f"{base}/wb-voice/twilio/gather?w={pairs}" + ("&talk=1" if talk else "")
    menu = values.get("WB_CALL_SAY_MENU") or MENU
    if talk:
        menu = (MENU.replace(", 9 to hang up", f", {TALK}, 9 to hang up") if menu == MENU
                else f"{menu} Press {TALK}.")
    numbers = ", ".join(dict.fromkeys(ado(cfg, w["item"]) for w in order))
    intro = template.format(count=len(order), waits="wait" if len(order) == 1 else "waits",
                            age=pester.age(order[0]["start"], now), items=numbers)
    text = f"{intro} {menu}"
    pause = pause_seconds(cfg)
    lead = f'<Pause length="{pause}"/>' if pause else ""
    return (f'<Response>{lead}<Gather numDigits="1" timeout="10" action={quoteattr(action)}>{say}{escape(text)}</Say>'
            "</Gather></Response>")


def place(values: dict, body: str, opener, reply: dict | None = None) -> str | None:
    """POST the call to Twilio; None, or the HTTP status or the error class: never a key, a number or the body. With
    reply, a 2xx JSON object reply is added to it ({} when the read or the parse fails)."""
    form = urllib.parse.urlencode({"To": values["WB_CALL_TO"], "From": values["WB_CALL_FROM"], "Twiml": body,
                                   "Timeout": str(RING)}).encode("ascii")
    auth = b64encode(f"{values['TWILIO_API_KEY_SID']}:{values['TWILIO_API_KEY_SECRET']}".encode("utf-8"))
    req = urllib.request.Request(API.format(urllib.parse.quote(values["TWILIO_ACCOUNT_SID"], safe="")), data=form,
                                 method="POST", headers={"Authorization": "Basic " + auth.decode("ascii")})
    try:
        with opener(req, timeout=SECONDS) as r:
            status = r.status
            if reply is not None and 200 <= status < 300:
                reply.update(_json(r))
    except urllib.error.HTTPError as e:
        e.close()
        return f"HTTP {e.code}"
    except (OSError, ValueError, http.client.HTTPException) as e:  # URLError, a timeout, a bad host or status line
        return type(e).__name__
    return None if 200 <= status < 300 else f"HTTP {status}"


def _json(r) -> dict:
    try:
        data = json.loads(r.read(REPLY_MAX))
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return {}
    return data if isinstance(data, dict) else {}
