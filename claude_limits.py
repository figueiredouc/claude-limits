#!/usr/bin/env python3
"""Menu bar monitor for Claude Code 5h-session + weekly usage limits.

Read-only: GETs the same official endpoint /usage uses, reads Claude Code's own
OAuth token from the macOS keychain. Never writes anything to Claude / Anthropic.

Run:  python3 claude_limits.py
Test: python3 claude_limits.py --selftest
"""
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
STATE_FILE = os.path.expanduser("~/.claude-limits-state.json")
POLL_SECONDS = 180  # ponytail: endpoint 429s aggressively; drop lower only if it holds up
THRESHOLDS = [50, 80, 90]
# windows we alert on: (json key, short label)
WINDOWS = [("five_hour", "5h"), ("seven_day", "wk")]


# ---- pure logic (covered by --selftest) ----
def newly_crossed(util, already_fired):
    """Thresholds util has reached that haven't fired yet."""
    return [t for t in THRESHOLDS if util >= t and t not in already_fired]


def update_window(state, key, util, resets_at):
    """Mutate state for one window; return list of thresholds to notify now.
    Re-arms (clears fired) when resets_at changes -> new window."""
    w = state.get(key)
    if not w or w.get("resets_at") != resets_at:
        w = {"resets_at": resets_at, "fired": []}
        state[key] = w
    fires = newly_crossed(util, w["fired"])
    w["fired"].extend(fires)
    return fires


# ---- io ----
def now_ts():
    return datetime.now(timezone.utc).timestamp()


DEFAULT_SERVICE = "Claude Code-credentials"


def service_for(config_dir):
    """Keychain service Claude Code uses when CLAUDE_CONFIG_DIR=config_dir."""
    return f"{DEFAULT_SERVICE}-{hashlib.sha256(config_dir.encode()).hexdigest()[:8]}"


def _email(claude_json):
    try:
        return json.load(open(claude_json)).get("oauthAccount", {}).get("emailAddress")
    except (OSError, json.JSONDecodeError, AttributeError):
        return None


def discover_accounts(home=None):
    """Default ~/.claude account + every ~/.claude_* / ~/.claude-* config dir that has a .claude.json."""
    home = home or os.path.expanduser("~")
    default_dir = os.path.join(home, ".claude")
    accts = [{
        "id": "default",
        "label": _email(os.path.join(home, ".claude.json")) or "default",
        # plain entry when CLAUDE_CONFIG_DIR is unset, hashed one when it points at ~/.claude
        "services": [DEFAULT_SERVICE, service_for(default_dir)],
    }]
    for name in sorted(os.listdir(home)):
        d = os.path.join(home, name)
        if not (name.startswith((".claude_", ".claude-")) and os.path.isdir(d)):
            continue
        cj = os.path.join(d, ".claude.json")
        if not os.path.isfile(cj):
            continue
        accts.append({"id": name, "label": _email(cj) or name, "services": [service_for(d)]})
    return accts


def pick_token(creds, now):
    """Newest non-expired accessToken among keychain JSON blobs (None entries allowed)."""
    best = None
    for c in creds:
        o = (c or {}).get("claudeAiOauth") or {}
        exp, tok = o.get("expiresAt") or 0, o.get("accessToken")
        if tok and exp / 1000 > now and (best is None or exp > best[0]):
            best = (exp, tok)
    return best[1] if best else None


def account_state(state, account_id):
    """Notification state for one account (thresholds fire per account)."""
    return state.setdefault("accounts", {}).setdefault(account_id, {})


def selected_account(state, accts):
    ids = [a["id"] for a in accts]
    sel = state.get("selected")
    return sel if sel in ids else ids[0]


def read_keychain(service):
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def get_token(account):
    """OAuth access token for account (from discover_accounts). None if missing/expired."""
    return pick_token([read_keychain(s) for s in account["services"]], now_ts())


def claude_version():
    try:
        out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=5)
        return out.stdout.split()[0] or "2.1.153"
    except Exception:
        return "2.1.153"  # ponytail: UA must look like claude-code/<ver> or endpoint 429s


def fetch_usage(token, ver):
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": f"claude-code/{ver}",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def notify(title, msg):
    subprocess.run([
        "osascript", "-e",
        f'display notification {json.dumps(msg)} with title {json.dumps(title)} sound name "Glass"',
    ])


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(s):
    json.dump(s, open(STATE_FILE, "w"))


def fmt_reset(iso):
    try:
        dt = datetime.fromisoformat(iso).astimezone()
        return dt.strftime("%a %d %b %H:%M")
    except (ValueError, TypeError):
        return "?"


def fmt_left(iso):
    """Time until iso timestamp, e.g. '2h45' or '38m'."""
    try:
        secs = datetime.fromisoformat(iso).timestamp() - now_ts()
    except (ValueError, TypeError):
        return "?"
    if secs <= 0:
        return "0m"
    h, m = divmod(int(secs // 60), 60)
    return f"{h}h{m:02d}" if h else f"{m}m"


# ---- app ----
def run_app():
    import rumps  # deferred so --selftest needs no deps

    class ClaudeLimits(rumps.App):
        def __init__(self):
            super().__init__("claude-limits", title="claude … ")
            self.ver = claude_version()
            self.next_ok = 0.0   # don't call endpoint before this ts (429 backoff)
            self.backoff = 0.0
            self.accounts = discover_accounts()
            self.selected = selected_account(load_state(), self.accounts)
            self.account_menu = rumps.MenuItem("Account")
            for a in self.accounts:
                item = rumps.MenuItem(a["label"], callback=self.make_select(a["id"]))
                item.state = int(a["id"] == self.selected)
                self.account_menu.add(item)
            self.line_5h = rumps.MenuItem("5h: …")
            self.line_wk = rumps.MenuItem("week: …")
            self.line_reset = rumps.MenuItem("")
            self.menu = [self.line_5h, self.line_wk, self.line_reset, None, self.account_menu,
                         rumps.MenuItem("Refresh now", callback=lambda _: self.tick(None))]
            self.timer = rumps.Timer(self.tick, POLL_SECONDS)
            self.timer.start()
            self.tick(None)

        def account(self):
            return next(a for a in self.accounts if a["id"] == self.selected)

        def make_select(self, account_id):
            def select(_):
                self.selected = account_id
                for a in self.accounts:
                    self.account_menu[a["label"]].state = int(a["id"] == account_id)
                state = load_state()
                state["selected"] = account_id
                save_state(state)
                self.title = "claude … "
                self.line_5h.title, self.line_wk.title = "5h: …", "week: …"
                self.tick(None)
            return select

        def tick(self, _):
            if now_ts() < self.next_ok:
                return  # in 429 backoff window; don't touch the bucket
            acct = self.account()
            token = get_token(acct)
            if not token:
                self.title = "⚠ re-auth"
                self.line_5h.title = f"Token missing/expired ({acct['label']})"
                self.line_wk.title = "Run `claude` once with that account, then Refresh now"
                self.line_reset.title = ""
                return
            try:
                data = fetch_usage(token, self.ver)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    # exponential backoff 5min -> 10 -> 20, cap 30min
                    self.backoff = min(max(self.backoff * 2, 300), 1800)
                    self.next_ok = now_ts() + self.backoff
                    mins = round(self.backoff / 60)
                    self.line_reset.title = f"⚠ 429 rate-limited, retry in {mins}min"
                else:
                    self.line_reset.title = f"⚠ HTTP {e.code} (last value kept)"
                return  # keep last good title
            except Exception as e:
                self.line_reset.title = f"⚠ {type(e).__name__} (last value kept)"
                return
            self.backoff = 0.0  # success -> reset backoff

            state = load_state()
            astate = account_state(state, acct["id"])
            u5 = float((data.get("five_hour") or {}).get("utilization") or 0)
            uw = float((data.get("seven_day") or {}).get("utilization") or 0)
            r5 = (data.get("five_hour") or {}).get("resets_at")
            rw = (data.get("seven_day") or {}).get("resets_at")

            for key, label in WINDOWS:
                w = data.get(key) or {}
                util = float(w.get("utilization") or 0)
                for t in update_window(astate, key, util, w.get("resets_at")):
                    notify(f"Claude {label} limit · {acct['label']}", f"{util:.0f}% used (crossed {t}%)")
            save_state(state)

            icon = "🟢" if max(u5, uw) < 50 else "🟡" if max(u5, uw) < 80 else "🔴"
            self.title = f"{icon} {fmt_left(r5)} {u5:.0f}% · wk {uw:.0f}%"
            self.line_5h.title = f"session: {u5:.0f}%  ({fmt_left(r5)} left, resets {fmt_reset(r5)})"
            self.line_wk.title = f"week:       {uw:.0f}%  (resets {fmt_reset(rw)})"
            self.line_reset.title = f"{acct['label']} · updated {datetime.now().strftime('%H:%M:%S')}"

    ClaudeLimits().run()


def selftest():
    s = {}
    assert update_window(s, "five_hour", 33, "T1") == []          # below 50
    assert update_window(s, "five_hour", 55, "T1") == [50]        # cross 50
    assert update_window(s, "five_hour", 60, "T1") == []          # no re-fire
    assert update_window(s, "five_hour", 95, "T1") == [80, 90]    # jump fires both
    assert update_window(s, "five_hour", 99, "T1") == []          # all fired
    assert update_window(s, "five_hour", 55, "T2") == [50]        # window reset re-arms
    assert newly_crossed(100, []) == [50, 80, 90]

    # keychain service name = sha256(config dir)[:8], like Claude Code does
    assert service_for("/Users/x/.claude_personal") == \
        "Claude Code-credentials-" + hashlib.sha256(b"/Users/x/.claude_personal").hexdigest()[:8]

    # account discovery: default ~/.claude + any ~/.claude_* / ~/.claude-* dir with a .claude.json
    import tempfile
    with tempfile.TemporaryDirectory() as home:
        os.mkdir(os.path.join(home, ".claude"))
        def write_cfg(path, email):
            with open(path, "w") as f:
                json.dump({"oauthAccount": {"emailAddress": email}}, f)
        write_cfg(os.path.join(home, ".claude.json"), "work@x.pt")
        pers = os.path.join(home, ".claude_personal")
        os.mkdir(pers)
        write_cfg(os.path.join(pers, ".claude.json"), "me@x.com")
        os.mkdir(os.path.join(home, ".claude_empty"))                      # no .claude.json -> ignored
        open(os.path.join(home, ".claude-limits-state.json"), "w").close()  # file, not dir -> ignored
        accts = discover_accounts(home)
        assert [a["label"] for a in accts] == ["work@x.pt", "me@x.com"], accts
        assert accts[0]["id"] == "default"
        assert accts[0]["services"] == ["Claude Code-credentials", service_for(os.path.join(home, ".claude"))]
        assert accts[1]["id"] == ".claude_personal"
        assert accts[1]["services"] == [service_for(pers)]

    # token pick: newest non-expired wins; all expired/missing -> None
    c = lambda tok, exp: {"claudeAiOauth": {"accessToken": tok, "expiresAt": exp}}
    assert pick_token([c("old", 2000_000), c("new", 3000_000)], now=1000) == "new"
    assert pick_token([None, c("ok", 3000_000)], now=1000) == "ok"
    assert pick_token([c("dead", 500_000)], now=1000) is None
    assert pick_token([], now=1000) is None

    # per-account notification state + persisted selection
    s = {}
    assert update_window(account_state(s, "a"), "five_hour", 55, "T1") == [50]
    assert update_window(account_state(s, "b"), "five_hour", 55, "T1") == [50]  # independent
    assert selected_account(s, accts) == "default"                 # nothing saved -> first
    s["selected"] = ".claude_personal"
    assert selected_account(s, accts) == ".claude_personal"
    s["selected"] = "gone"
    assert selected_account(s, accts) == "default"                 # stale -> first
    print("selftest ok")


def probe():
    state = load_state()
    accts = discover_accounts()
    want = sys.argv[sys.argv.index("--probe") + 1] if len(sys.argv) > sys.argv.index("--probe") + 1 else None
    acct = next((a for a in accts if want in (a["id"], a["label"])), None) if want else \
        next(a for a in accts if a["id"] == selected_account(state, accts))
    if not acct:
        print("unknown account; known: " + ", ".join(a["label"] for a in accts))
        return
    print(f"account: {acct['label']}")
    token = get_token(acct)
    if not token:
        print("no valid token (missing/expired) -> run `claude` once with that account, retry")
        return
    try:
        print(json.dumps(fetch_usage(token, claude_version()), indent=2))
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}" + (" — rate-limited, wait a few min" if e.code == 429 else ""))


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif "--probe" in sys.argv:
        probe()
    else:
        run_app()
