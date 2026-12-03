"""fleet_mux — the one place fleet talks to the terminal multiplexer that hosts the agents.

Three backends behind the same verbs:
  herdr  the herdr TUI (`herdr` CLI): panes in tabs in workspaces; status from herdr's screen detection.
  core   herdr-core (`hc`), which the Herdr app is a client of: named terminals with labels; status is
         only what the program reports itself over OSC 7501 (Claude Code does; see docs/herdr-core.md).
  t3     T3 Code (`t3`): agent threads, not terminals, in T3 projects (folders); status is T3's
         own for every harness (see docs/t3.md).

Pick with [mux] backend in the fleet config, or FLEET_MUX=herdr|core|t3 (the env wins); code that
knows which backend a thing lives on passes it: mux("core"). [mux] also = ["herdr"] keeps the
agents of other backends in view while you move off them: listed, driven and watched with the
main one's, while new work starts on the main one.

Every verb takes a ref: a herdr pane id or agent name, an hc address (t7, box/t7) or name, or a
T3 thread id.
Agent rows are herdr's `agent list` rows on both backends (pane_id, agent, agent_status, cwd,
foreground_cwd, workspace_id, label, ...); on core pane_id is the hc address and workspace_id the
fleet group. Status words are herdr's: idle, working, blocked, done, unknown.

CLI (for bash callers such as orch), JSON out unless noted; help anywhere prints this:
  fleet mux backend (the main one) | backends | here | agents | get <ref> | status <ref> (bare word)
  fleet mux read <ref> [--lines N] [--visible] (text) | send <ref> <text> | keys <ref> <key>...
  fleet mux spawn --cwd D [--name N] [--label k=v]... [--group G] [--kind K] -- <argv>...   (core, t3)
      t3: also [--worktree <branch|tag|commit> [--branch B]]: T3 makes the thread a worktree of the
      project at D, and fleet starts its setup
  fleet mux worktree <ref> (t3, text): the folder the thread runs in, once T3 has made it
  fleet mux label <ref> k=v... (core) | close <ref>
"""
import hashlib, json, os, re, sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_proc  # noqa: E402

BACKENDS = ("herdr", "core", "t3")
LEGACY_BACKEND = "herdr"  # where anything recorded before backends existed (an orch meta without mux=) runs
STATUSES = ("idle", "working", "blocked", "done", "unknown")

# Labels fleet writes on a core terminal (docs/herdr-core.md). Read and write them by these names.
GROUP = "fleet.group"            # the worktree (or other unit) it belongs to: its workspace_id
KIND = "fleet.kind"              # the agent harness
BY = "fleet.by"                  # an orch worker's orchestrator terminal
WORKTREE = "fleet.worktree"      # a dev context's checkout
TASK = "fleet.task"              # a dev context's task name
REPO_ROOT = "fleet.repo_root"    # a dev context's repo
SESSION = "fleet.session"        # the harness session it resumed (fleet migrate)
APP_SPACE = "herdr.space"        # the Herdr app space showing it (the app's label: it hides terminals without one)

AGENT_PROGRAMS = ("claude", "codex", "opencode", "pi")

# Unset in every program fleet starts on core. hc gives a terminal the environment of its own
# server, and an hc server first started from inside an agent (any `hc` call starts one) carries
# that agent's variables: its herdr pane, which an agent there would report and act as, and its
# Claude Code session markers. Claude Code started under another's CLAUDE_CODE_CHILD_SESSION runs
# as its child and saves no transcript, so a resumed session would silently stop being saved.
# `fleet doctor` warns when the server has them (the fix: restart it from a clean shell).
CALLER_ENV = ("HERDR_ENV", "HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_SOCKET_PATH", "HERDR_BIN_PATH",
              "CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
              "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_SESSION_ATTENDED",
              "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SSE_PORT", "CLAUDE_EFFORT", "CLAUDE_PID",
              "CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED")


class MuxDown(fleet_proc.HerdrDown):
    """The multiplexer couldn't be asked (not running, not installed, bad answer). Not "no agents".
    Subclasses HerdrDown so existing `except HerdrDown` callers keep working. kind: hc's error kind
    (e.g. "name_taken") when it gave one."""

    def __init__(self, message, kind=None):
        super().__init__(message)
        self.kind = kind


def _configured():
    """([mux] backend, [mux] also) from the fleet config."""
    try:
        import fleet_config
        return fleet_config.get("mux", "backend", "herdr"), list(fleet_config.get("mux", "also", []) or [])
    except Exception:
        return "herdr", []


def _inside(env=None):
    """The backend this process runs inside (its terminal or thread), innermost first, or None."""
    env = os.environ if env is None else env
    return ("t3" if env.get("T3CODE_THREAD_ID") else "core" if env.get("HC_TERMINAL_ID")
            else "herdr" if env.get("HERDR_PANE_ID") else None)


def _valid(b):
    if b not in BACKENDS:
        raise MuxDown(f"unknown mux backend {b!r} (want one of {', '.join(BACKENDS)})")
    return b


def backend(override=None):
    """The main backend: where new work starts. An agent still running in a backend you're moving
    off ([mux] also) keeps that one as its main, so its dev, orch and fleet new work as before."""
    if override or os.environ.get("FLEET_MUX"):
        return _valid(override or os.environ.get("FLEET_MUX"))
    main, extra = _configured()
    inside = _inside()
    return _valid(inside if inside in extra else main)


def also():
    """The other backends fleet still lists, drives and watches ([mux] backend and also, or
    FLEET_MUX_ALSO), less the main one. None when FLEET_MUX picks one backend for a command."""
    raw = os.environ.get("FLEET_MUX_ALSO")
    if raw is not None:
        names = raw.split(",")
    elif os.environ.get("FLEET_MUX"):
        return []
    else:
        main, extra = _configured()
        names = [main, *extra]
    first, out = backend(), []
    for n in (x.strip() for x in names):
        if n and n != first and n not in out:
            out.append(_valid(n))
    return out


def backends():
    """Every backend fleet watches: the main one first."""
    return [backend(), *also()]


def is_core(override=None):
    """For the few callers whose structure differs by backend (dev's contexts, fleet new's launch):
    herdr has workspaces and tabs, core has only labelled terminals."""
    return backend(override) == "core"


def is_t3(override=None):
    return backend(override) == "t3"


def here(env=None):
    """This process's own terminal (or thread) ref, or None outside one. The innermost wins on any
    backend: a T3 thread or hc terminal started from a herdr pane inherits its HERDR_PANE_ID."""
    env = os.environ if env is None else env
    return env.get("T3CODE_THREAD_ID") or env.get("HC_TERMINAL_ID") or env.get("HERDR_PANE_ID") or None


def context_labels(worktree, task, repo_root):
    """What every terminal of a dev context carries on core (dev and fleet new both write them)."""
    return {WORKTREE: worktree, TASK: task, REPO_ROOT: repo_root}


def _call(prog, args, timeout=10, env=None, ok=(0,)):
    try:
        p = fleet_proc.run([prog, *args], timeout=timeout, **({"env": env} if env is not None else {}))
    except FileNotFoundError:
        raise MuxDown(f"{prog} isn't on PATH") from None
    if p.returncode not in ok:
        first, kind = (p.stderr.strip().splitlines() or [f"`{prog} {' '.join(args)}` exited {p.returncode}"])[0], None
        try:  # hc --json reports errors as {"error": {"message", "hint", "kind"}}
            err = json.loads(first)["error"]
            first, kind = err["message"], err.get("kind")
        except (ValueError, KeyError, TypeError):
            pass
        raise MuxDown(first[:200], kind)
    return p.stdout


def _json(prog, args, timeout=10, env=None):
    out = _call(prog, args, timeout, env)
    try:
        return json.loads(out)
    except ValueError:
        raise MuxDown(f"unexpected answer from `{prog} {args[0]}`: {out.strip()[:80]!r}") from None


# ---- herdr -----------------------------------------------------------------------------------

class Herdr:
    name = "herdr"

    def agents(self):
        return fleet_proc.herdr_agents()

    def get(self, ref):
        r = _json("herdr", ["agent", "get", ref]).get("result", {})
        return r.get("agent", r)

    def read(self, ref, lines=None, visible=False):
        args = ["agent", "read", ref, "--source", "visible" if visible else "recent-unwrapped"]
        if lines and not visible:
            args += ["--lines", str(lines)]
        return _call("herdr", args)

    def send(self, ref, text):
        _call("herdr", ["agent", "prompt", ref, text], timeout=30)

    def keys(self, ref, *keys):
        _call("herdr", ["agent", "send-keys", ref, *keys])

    def focus(self, ref):
        _call("herdr", ["agent", "focus", ref])
        return True

    def rename(self, ref, name):
        _call("herdr", ["pane", "rename", ref, name])

    def rename_group(self, group, name):
        _call("herdr", ["workspace", "rename", group, name])

    def pane_labels(self):
        """{pane id: its label} for every herdr pane."""
        return {p["pane_id"]: p.get("label") for p in _json("herdr", ["pane", "list"]).get("result", {}).get("panes", [])}

    def workspace_labels(self):
        """{workspace id: its label}."""
        return {w["workspace_id"]: w.get("label")
                for w in _json("herdr", ["workspace", "list"]).get("result", {}).get("workspaces", [])}

    def argv(self, ref):
        """The command line of the program in the pane's foreground (`fleet migrate` restarts it)."""
        info = _json("herdr", ["pane", "process-info", "--pane", ref]).get("result", {}).get("process_info", {})
        procs = info.get("foreground_processes") or []
        return list(procs[0].get("argv") or []) if procs else []

    def close(self, ref):
        """Close the pane, ending its program."""
        _call("herdr", ["pane", "close", ref])

    def spawn(self, *a, **k):
        raise MuxDown("herdr: agents start in tabs (orch, dev, fleet new), not through the seam")

    label = spawn


# ---- herdr-core ------------------------------------------------------------------------------

# OSC 7501 status reports: herdr-core shows an agent's status only when the agent sends them
STATUS_SINCE = {"claude": "2.1.295", "codex": "0.162.2"}  # codex: merged after the 0.162.1 release


def _vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def reports_status(kind, version):
    """Whether this harness version tells herdr-core its status (else its sessions show unknown)."""
    since = STATUS_SINCE.get(kind)
    return bool(since and version and _vtuple(version) >= _vtuple(since))


def harness_version(kind):
    """The installed version of a configured harness, or None if it isn't installed or won't say."""
    import fleet_config
    cmd = fleet_config.agent_kinds()[kind]["cmd"][0]
    try:
        p = fleet_proc.run([cmd, "--version"], timeout=10)
    except (OSError, fleet_proc.subprocess.SubprocessError):
        return None
    m = re.search(r"(\d+\.\d+\.\d+)", (p.stdout or "") + (p.stderr or ""))
    return m.group(1) if p.returncode == 0 and m else None


_HELP = {}


def takes_flag(prog, flag):
    """Whether `prog --help` lists flag (cached per program). Codex grew --no-daemon after
    0.153; passing it to an older one makes it exit at once."""
    if prog not in _HELP:
        try:
            _HELP[prog] = fleet_proc.run([prog, "--help"], timeout=10).stdout
        except (OSError, fleet_proc.subprocess.SubprocessError):
            _HELP[prog] = ""
    return flag in _HELP[prog].split() or f"{flag}," in _HELP[prog] or f"{flag}=" in _HELP[prog]


def core_status(t):
    """herdr's word for an hc terminal. A program that never reported has no status (unknown);
    a finished terminal is done. blocked and error both need a human. idle/done follow the
    Herdr apps' shared seen rule: done while turn > herdr.seen."""
    if t.get("state") == "finished":
        return "done"
    word = ((t.get("status") or {}).get("state") or "").lower()
    if word in ("blocked", "error"):
        return "blocked"
    if word == "working":
        return "working"
    if word in ("idle", "done"):
        seen = (t.get("labels") or {}).get("herdr.seen")
        if seen not in (None, "") and str(seen).isdigit():
            return "done" if int(t.get("turn") or 0) > int(seen) else "idle"
        return word
    return "unknown"


def is_agent(t):
    """A live hc terminal running an agent: a known agent program, or one fleet labelled with a
    kind. A finished one stays listed until removed, but its agent is gone (herdr drops the pane)."""
    labels = t.get("labels") or {}
    prog = (t.get("foreground") or {}).get("name") or t.get("agent")
    return t.get("state") != "finished" and (KIND in labels or prog in AGENT_PROGRAMS or t.get("agent") in AGENT_PROGRAMS)


def herdr_shape(t):
    """An hc terminal as a `herdr agent list` row. The workspace is the fleet group, else the
    checkout it runs in, so one worktree's terminals still group together."""
    labels = t.get("labels") or {}
    fg = t.get("foreground") or {}
    cwd = fg.get("cwd") or t.get("cwd")
    return {"pane_id": t.get("address"), "agent": labels.get(KIND) or t.get("agent") or fg.get("name"),
            "agent_status": core_status(t), "cwd": t.get("cwd"), "foreground_cwd": cwd,
            "workspace_id": labels.get(GROUP) or cwd, "tab_id": t.get("address"), "label": t.get("name"),
            "terminal_title": t.get("title") or "", "terminal_title_stripped": t.get("title") or "",
            "agent_session": None, "labels": labels, "status_msg": (t.get("status") or {}).get("msg"),
            "pid": t.get("pid"), "state": t.get("state")}


# herdr-core's rule for terminal names: up to NAME_MAX of a-z 0-9 - _ . starting with a letter
# or digit (and not shaped like a terminal id, which only hc can tell).
NAME_MAX = 32


def core_name(name):
    """name made into one herdr-core accepts: lowercased, other characters as '-', cut to NAME_MAX."""
    name = re.sub(r"[^a-z0-9._-]", "-", (name or "").lower())[:NAME_MAX]
    return name.strip("-_.") or None


def group_space(group):
    """The app space id for a fleet group: the same group always gets the same space. The app
    makes a space for an id it doesn't know and names it after where its first terminal is.
    Hashed, not the group itself, so it has the app's own id shape (sp + 32 hex) whatever
    characters the group has; "fleet:" keeps it apart from ids the app makes."""
    return "sp" + hashlib.sha256(f"fleet:{group}".encode()).hexdigest()[:32]


class Core:
    name = "core"

    def terminals(self):
        """Every hc terminal as hc describes it, labels and status included. `hc ls` is a summary
        without them; the first line `hc events` prints is a full snapshot: one call, not a `get`
        per terminal."""
        try:
            first, err = fleet_proc.first_line(["hc", "events", "--json"], timeout=10)
        except FileNotFoundError:
            raise MuxDown("hc isn't on PATH") from None
        try:
            rows = json.loads(first)["terminals"]
        except (ValueError, KeyError, TypeError):
            lines = err.strip().splitlines()
            raise MuxDown(lines[0][:200] if lines else f"unexpected answer from `hc events`: {first.strip()[:80]!r}") from None
        return [t for t in rows if isinstance(t, dict)]

    def agents(self):
        return [herdr_shape(t) for t in self.terminals() if is_agent(t)]

    def get(self, ref):
        return herdr_shape(_json("hc", ["get", ref, "--json"]))

    def read(self, ref, lines=None, visible=False):
        """visible: the screen only; else the screen plus `lines` of history above it."""
        args = ["read", ref]
        if lines and not visible:
            args += ["--lines", str(lines)]
        return _call("hc", args)

    def send(self, ref, text):
        _call("hc", ["send", ref, text], timeout=30)

    def keys(self, ref, *keys):
        _call("hc", ["keys", ref, *keys])

    def focus(self, ref):
        return False  # core has no window: the Herdr app (or `hc attach`) shows a terminal

    def rename(self, ref, name):
        self.label(ref, **{TASK: name})

    def rename_group(self, group, name):
        pass  # a group is its terminals' labels; rename() already relabelled the one that matters

    def space(self, labels):
        """The Herdr app space a new terminal opens in, like a herdr workspace: [mux] space if set;
        an orch worker joins its orchestrator's; else its group's own space (made by the app the
        first time it sees the id); else the caller's, or the one most live terminals are in."""
        import fleet_config
        configured = fleet_config.get("mux", "space", "")
        if configured:
            return configured
        if labels.get(GROUP) and not labels.get(BY):
            return group_space(labels[GROUP])
        spaces = {t.get("address"): (t.get("labels") or {}).get(APP_SPACE) for t in self.terminals()
                  if t.get("state") != "finished"}
        if labels.get(BY) and spaces.get(labels[BY]):
            return spaces[labels[BY]]
        if labels.get(GROUP):
            return group_space(labels[GROUP])  # a worker whose orchestrator has no space
        top = Counter(s for s in spaces.values() if s).most_common(1)
        return spaces.get(here()) or (top[0][0] if top else None)

    def spawn(self, argv, cwd, name=None, labels=None, group=None, kind=None):
        argv = list(argv)
        if kind == "codex" and "--no-daemon" not in argv and takes_flag(argv[0], "--no-daemon"):
            argv.insert(1, "--no-daemon")  # else Codex's daemon runs its commands outside the terminal
        labels = dict(labels or {})
        if group:
            labels[GROUP] = group
        if kind:
            labels[KIND] = kind
        if APP_SPACE not in labels:
            space = self.space(labels)
            if space:
                labels[APP_SPACE] = space
            else:
                print("fleet: no Herdr app space on this core yet, so the app won't show this terminal "
                      "(set [mux] space, or hc label it herdr.space=<id> later)", file=sys.stderr)
        args = ["run", "--bg", "--json", "--cwd", cwd]
        if name:
            args += ["--name", name]
        for k, v in labels.items():
            args += ["--label", f"{k}={v}"]
        clean = ["env", *(a for k in CALLER_ENV for a in ("-u", k))]
        return _json("hc", [*args, "--", *clean, *argv], timeout=30)["address"]

    def label(self, ref, **kv):
        _call("hc", ["label", ref, *(f"{k}={v}" for k, v in kv.items())])

    def close(self, ref):
        """End the program and remove the terminal. Killing one already finished is fine (hc exit 11)."""
        _call("hc", ["kill", ref], ok=(0, 11))
        _call("hc", ["rm", ref])


# ---- T3 Code ---------------------------------------------------------------------------------

# fleet's harness kinds as T3 provider instances (`t3 thread start --provider`).
T3_PROVIDERS = {"claude": "claudeAgent", "codex": "codex", "opencode": "opencode"}
T3_KINDS = {v: k for k, v in T3_PROVIDERS.items()}
# A run in one of these has ended; any other status (idle aside) means the agent is at work.
T3_ENDED = ("completed", "failed", "cancelled", "interrupted", "rolled_back")
# How each harness's command line names its model and effort, read back into T3's options.
T3_MODEL_FLAGS = ("--model", "-m")
T3_VALUE_FLAGS = {"--model", "-m", "--effort", "-c", "--config", "--permission-mode", "--add-dir",
                  "--append-system-prompt", "--system-prompt", "--settings", "--agent", "-p", "--profile"}


def t3_status(thread):
    """herdr's word for a T3 thread: blocked while it waits on a person (an approval or question,
    or a failed run), working while a run is going, else idle."""
    if thread.get("pendingRequestCount"):
        return "blocked"
    status = thread.get("status") or ""
    if status == "failed":
        return "blocked"
    if status == "idle" or status in T3_ENDED:
        return "idle"
    return "working" if status else "unknown"


def t3_launch(kind, argv):
    """(provider, model, options, message) for a harness command line fleet built for a terminal:
    its --model/-m, its effort (Claude --effort, Codex -c model_reasoning_effort=), and its first
    instruction (the last positional). Everything else is the terminal harness's own business."""
    if kind not in T3_PROVIDERS:
        raise MuxDown(f"T3 Code can't run a {kind or 'non-agent'} program (only {', '.join(T3_PROVIDERS)})")
    model, options, message, i, rest = None, {}, None, 0, list(argv[1:])
    while i < len(rest):
        a = rest[i]
        name, eq, inline = a.partition("=")
        if a.startswith("-") and name in T3_VALUE_FLAGS:
            value = inline if eq else (rest[i + 1] if i + 1 < len(rest) else "")
            i += 1 if eq else 2
            if name in T3_MODEL_FLAGS:
                model = value
            elif name == "--effort":
                options["effort"] = value
            elif name in ("-c", "--config") and value.startswith("model_reasoning_effort="):
                options["reasoningEffort"] = value.split("=", 1)[1].strip("\"'")
            continue
        if not a.startswith("-") and not (kind == "codex" and a in ("resume", "exec")):
            message = a
        i += 1
    return T3_PROVIDERS[kind], model, options, message


def t3_default_model(provider, home=None):
    """T3's default chat model for a provider, else its first current model (its model manifest),
    else the model of the newest thread on that provider (opencode isn't in the manifest)."""
    path = os.path.join(home or os.path.expanduser("~/.t3"), "userdata", "model-manifest.json")
    try:
        with open(path) as f:
            p = json.load(f)["manifest"]["providers"][provider]
    except (OSError, ValueError, KeyError, TypeError):
        p = {}
    chat = (p.get("defaults") or {}).get("chat")
    current = [m.get("slug") for m in p.get("models") or [] if m.get("status") == "current"]
    if chat or current:
        return chat or current[0]
    try:
        row = t3_query("select json_extract(payload_json, '$.modelSelection.model') from orchestration_v2_projection_threads"
                       " where json_extract(payload_json, '$.modelSelection.instanceId') = ?"
                       " order by created_at desc limit 1", (provider,), home=home)
    except MuxDown:
        return None
    return row[0][0] if row else None


def t3_advertised(error, model):
    """For T3's "Model X is not advertised by provider P. Advertised models: a, b." the model to use
    instead: the advertised one a nickname names (opus -> claude-opus-5-5), else the first; None
    for any other error."""
    m = re.search(r"Advertised models: (.+?)\.?$", error)
    if "is not advertised" not in error or not m:
        return None
    slugs = [x.strip() for x in m.group(1).split(",") if x.strip()]
    named = [x for x in slugs if model and model.lower() in x.lower()]
    return (named or slugs or [None])[0]


T3_DB = os.path.join("userdata", "statev2.sqlite")
# One read of every live thread: its record, its project's folder, its latest run's status, and
# how many approvals or questions wait on a person.
T3_THREADS_SQL = """
select t.payload_json, p.workspace_root, p.title,
  (select r.status from orchestration_v2_projection_runs r where r.thread_id = t.thread_id
     order by r.ordinal desc limit 1),
  (select count(*) from orchestration_v2_projection_runtime_requests q
     where q.thread_id = t.thread_id and q.resolved_at is null)
from orchestration_v2_projection_threads t
left join projection_projects p on p.project_id = t.project_id
where t.deleted_at is null and t.archived_at is null
order by t.created_at
"""


def t3_db(home=None):
    """A read-only connection to T3's database (T3 owns it: never write)."""
    import sqlite3
    path = os.path.join(home or os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3"), T3_DB)
    if not os.path.exists(path):
        raise MuxDown(f"no T3 Code database at {path}: is T3 Code installed and has it run?")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def t3_query(sql, args=(), home=None):
    import sqlite3
    try:
        con = t3_db(home)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:  # a T3 upgrade that moved its tables lands here
        raise MuxDown(f"can't read T3 Code's database ({e}); this T3 version may need a fleet update")


def t3_project_roots(home=None):
    """{folder: project id} for every live T3 project."""
    return {root: pid for pid, root in t3_query(
        "select project_id, workspace_root from projection_projects where deleted_at is null", home=home)}


def t3_threads(home=None):
    """Every live T3 thread, read from T3's own database (read-only: T3 owns it, and the CLI can
    only list one project's threads at a time). Each is the thread's record plus `projectRoot`,
    `projectTitle`, `status` (its latest run's, or idle) and `pendingRequestCount`."""
    out = []
    for payload, root, title, status, pending in t3_query(T3_THREADS_SQL, home=home):
        try:
            t = json.loads(payload)
        except ValueError:
            continue
        out.append(dict(t, threadId=t.get("id"), projectRoot=root, projectTitle=title,
                        status=status or "idle", pendingRequestCount=pending or 0))
    return out


def t3_worktrees_root():
    return os.path.join(os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3"), "worktrees")


def t3_bootstrap(wt):
    """Run `dev bootstrap` (env files, warm caches, install, then node_modules/.fleet-ready) in a
    worktree T3 made, once, in the background: T3 makes worktrees with none of dev's setup. Claimed
    by fleet-setup.log in the worktree's git dir (never its files), which the setup logs to.
    The log's path when this call started it, else None."""
    import subprocess, time
    try:
        gitdir = subprocess.run(["git", "-C", wt, "rev-parse", "--absolute-git-dir"], capture_output=True,
                                text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not gitdir:
        return None
    log = os.path.join(gitdir, "fleet-setup.log")
    try:
        with open(log, "x") as f:  # exclusive create: one setup per worktree, whoever gets here first
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S dev bootstrap\n"))
    except FileExistsError:
        return None
    subprocess.run(["sh", "-c", 'cd "$1" && ( dev bootstrap </dev/null >>"$2" 2>&1 & )', "sh", wt, log], check=False)
    return log


class T3:
    """T3 Code threads. T3 owns them: a project is a folder (fleet registers each repo), and a
    thread runs in that folder or in a worktree T3 made for it. fleet reads T3's database to list
    them and drives them with the `t3` CLI; it remembers only what it adds (the names, kinds and
    labels of threads it started, STATE_DIR/t3.json)."""
    name = "t3"

    def __init__(self, state=None, home=None):
        if state is None:
            import fleet_config
            state = os.path.join(fleet_config.STATE_DIR, "t3.json")
        self.state, self.home = state, home

    def _load(self):
        try:
            with open(self.state) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d.setdefault("projects", [])
        d.setdefault("threads", {})
        return d

    def _save(self, change):
        import fleet_state
        os.makedirs(os.path.dirname(self.state), exist_ok=True)

        def apply(d):
            d.setdefault("projects", [])
            d.setdefault("threads", {})
            change(d)
        fleet_state.update(self.state, apply, default={})

    def project(self, path):
        """Make sure path is a T3 project (a thread runs at its project's root or in a worktree
        T3 makes from it) and remember it."""
        path = os.path.realpath(path)
        if path not in t3_project_roots(self.home):
            _call("t3", ["project", "add", path], timeout=60)
        self._save(lambda d: d["projects"].append(path) if path not in d["projects"] else None)
        return path

    def opened(self):
        """{worktree: dev's context labels} for each worktree `dev` made by hand. T3 doesn't know
        them (they aren't projects), so fleet remembers them until `dev done`."""
        return dict(self._load().get("worktrees") or {})

    def remember_worktree(self, path, labels):
        self._save(lambda d: d.setdefault("worktrees", {}).__setitem__(os.path.realpath(path), dict(labels)))

    def forget_worktree(self, path):
        path = os.path.realpath(path)

        def drop(d):
            (d.get("worktrees") or {}).pop(path, None)
            d["threads"] = {k: v for k, v in d["threads"].items() if v.get("cwd") != path}
        self._save(drop)

    def _row(self, t, mine, cwd=None):
        meta = mine.get(t.get("threadId")) or {}
        labels = meta.get("labels") or {}
        cwd = t.get("worktreePath") or t.get("projectRoot") or meta.get("cwd") or cwd
        return {"pane_id": t.get("threadId"), "agent": meta.get("kind") or T3_KINDS.get(t.get("providerInstanceId"))
                or t.get("providerInstanceId"), "agent_status": t3_status(t), "cwd": cwd, "foreground_cwd": cwd,
                "workspace_id": labels.get(GROUP) or cwd, "tab_id": t.get("threadId"),
                "label": meta.get("name") or t.get("title"), "terminal_title": t.get("title") or "",
                "terminal_title_stripped": t.get("title") or "", "agent_session": None, "labels": labels,
                "status_msg": t.get("status"), "pid": None, "state": t.get("status"),
                "branch": t.get("branch"), "repo": t.get("projectTitle"), "project_root": t.get("projectRoot"),
                "t3_worktree": t.get("worktreePath"), "open_prs": len(t.get("pullRequests") or [])}

    def threads(self):
        """Live threads, less settled ones and subagents (T3 shows those under their parent)."""
        return [t for t in t3_threads(self.home) if not t.get("settledAt")
                and (t.get("lineage") or {}).get("relationshipToParent") != "subagent"]

    def agents(self):
        mine = self._load()["threads"]
        return [self._row(t, mine) for t in self.threads()]

    def ref(self, ref):
        """A thread id for ref: a thread id, the name fleet gave a thread (orch drives a worker by
        its name), or a thread's title in T3 (threads started in the app); the newest wins."""
        if ref.startswith("mcp:") or re.fullmatch(r"[0-9a-f-]{36}", ref):
            return ref
        named = [k for k, v in self._load()["threads"].items() if v.get("name") == ref]
        if named:
            return named[-1]
        try:
            titled = [t["threadId"] for t in t3_threads(self.home) if (t.get("title") or "").lower() == ref.lower()]
        except MuxDown:
            titled = []
        if not titled:
            raise MuxDown(f"no T3 thread named or titled {ref!r}")
        return titled[-1]

    def _show(self, ref, messages=None):
        ref = self.ref(ref)
        args = ["thread", "show", ref, "--json"] + (["--messages", str(messages)] if messages else [])
        d = _json("t3", args, timeout=30)
        return d if messages else d.get("thread")

    def get(self, ref):
        return self._row(self._show(ref), self._load()["threads"])

    def read(self, ref, lines=None, visible=False):
        """The latest messages as text, a screen's worth (or about `lines` lines) of the transcript."""
        msgs = self._show(ref, messages=4 if visible else 20).get("messages") or []
        text = "\n\n".join(f"{m.get('role', '?')}: {m.get('text', '')}" for m in msgs) + "\n"
        return "\n".join(text.splitlines()[-(lines or 60):]) + "\n"

    def send(self, ref, text):
        _call("t3", ["thread", "send", self.ref(ref), text], timeout=60)

    def keys(self, ref, *keys):
        raise MuxDown("a T3 thread takes messages, not keys")

    def focus(self, ref):
        return False  # the T3 app shows a thread

    def rename(self, ref, name):
        ref = self.ref(ref)
        self._save(lambda d: d["threads"].setdefault(ref, {}).update(name=name))

    def rename_group(self, group, name):
        pass

    def spawn(self, argv, cwd, name=None, labels=None, group=None, kind=None, worktree=None, branch=None):
        """Start a thread on argv's first instruction in the project at cwd (added if new); with
        worktree (a branch, tag or commit) T3 makes the thread its own worktree from it, on
        branch. The thread id; T3.worktree(id) is where it runs."""
        provider, model, options, message = t3_launch(kind, argv)
        model = model or t3_default_model(provider)
        if not model:
            raise MuxDown(f"no model for T3's {provider}: pass one, or set a default in T3")
        if not message:
            raise MuxDown("a T3 thread starts with a message: give the agent its first instruction")
        project = self.project(cwd)
        args = ["thread", "start", project, message, "--provider", provider, "--model", model, "--json"]
        for k, v in options.items():
            args += ["--option", f"{k}={v}"]
        if name:
            args += ["--title", name]
        if worktree:
            args += ["--worktree", worktree] + (["--branch", branch] if branch else [])
        try:
            out = _json("t3", args, timeout=120)
        except MuxDown as e:
            slug = t3_advertised(str(e), model)
            if not slug:
                raise
            args[args.index(model)] = slug
            out = _json("t3", args, timeout=120)
        ref = out.get("threadId") or (out.get("thread") or {}).get("threadId")
        if not ref:
            raise MuxDown(f"unexpected answer from `t3 thread start`: {json.dumps(out)[:80]}")
        if worktree:  # T3 makes it just after; set it up as soon as it's there (else the watcher will)
            wt = self.worktree(ref, wait=60)
            if wt.startswith(t3_worktrees_root() + os.sep):
                t3_bootstrap(wt)
        labels = dict(labels or {}, **({GROUP: group} if group else {}), **({KIND: kind} if kind else {}))
        self._save(lambda d: d["threads"].__setitem__(ref, {"name": name, "kind": kind, "cwd": project, "labels": labels}))
        return ref

    def worktree(self, ref, wait=0):
        """The folder a thread runs in: its own worktree, else its project's. T3 makes a new
        thread's worktree just after `thread start` returns: wait up to `wait` seconds for it."""
        import time
        ref, deadline = self.ref(ref), time.monotonic() + wait
        while True:
            t = next((t for t in t3_threads(self.home) if t["threadId"] == ref), None)
            if t and (t.get("worktreePath") or time.monotonic() >= deadline):
                return t.get("worktreePath") or t.get("projectRoot")
            if not t and time.monotonic() >= deadline:
                raise MuxDown(f"no live T3 thread {ref}")
            time.sleep(0.25)

    def label(self, ref, **kv):
        ref = self.ref(ref)
        self._save(lambda d: d["threads"].setdefault(ref, {}).setdefault("labels", {}).update(kv))

    def close(self, ref):
        """Forget the thread. The CLI can't stop or archive one: settle or archive it in the app."""
        ref = self.ref(ref)
        self._save(lambda d: d["threads"].pop(ref, None))


def mux(name=None):
    """The backend `name` names, else the configured one (with any [mux] also: all of them)."""
    if name is None and also():
        return Several(backends())
    b = backend(name)
    return Core() if b == "core" else T3() if b == "t3" else Herdr()


class Several:
    """The main backend plus [mux] also, as one: agents from all of them (a backend that can't be
    asked, other than the main one, adds none), each verb on a ref to the backend that knows the
    ref, and everything else (spawn, groups) on the main one."""
    REF_VERBS = ("get", "read", "send", "keys", "focus", "rename", "argv", "close", "label", "worktree")

    def __init__(self, names):
        self.muxes = [mux(n) for n in names]
        self.name = self.muxes[0].name
        self._owners = {}

    def agents(self):
        rows = list(self.muxes[0].agents())
        for m in self.muxes[1:]:
            try:
                rows += m.agents()
            except MuxDown:
                pass
        return rows

    def owner(self, ref):
        if ref not in self._owners:
            self._owners[ref] = self.muxes[0]
            for m in self.muxes:
                try:
                    if m.get(ref):
                        self._owners[ref] = m
                        break
                except MuxDown:
                    continue
        return self._owners[ref]

    def __getattr__(self, verb):
        if verb in self.REF_VERBS:
            return lambda ref, *a, **k: getattr(self.owner(ref), verb)(ref, *a, **k)
        return getattr(self.muxes[0], verb)


def agents():
    """Agent rows (herdr's shape) on the configured backend; MuxDown when it can't answer."""
    return mux().agents()


def get(ref, name=None):
    """One agent row, or None if the multiplexer doesn't know it (or can't be asked)."""
    try:
        return mux(name).get(ref)
    except MuxDown:
        return None


def status(ref, name=None):
    return (get(ref, name) or {}).get("agent_status") or "unknown"


# ---- CLI -------------------------------------------------------------------------------------

USAGE = __doc__.strip()


def _need(rest, n, what):
    if len(rest) < n:
        raise SystemExit(f"fleet mux: {what}")
    return rest


def _spawn_args(rest):
    if "--" not in rest:
        raise SystemExit("fleet mux spawn: put the command after --")
    opts, argv = rest[:rest.index("--")], rest[rest.index("--") + 1:]
    if not argv:
        raise SystemExit("fleet mux spawn: no command after --")
    o = {"labels": {}}
    if len(opts) % 2:
        raise SystemExit(f"fleet mux spawn: {opts[-1]} needs a value")
    for f, v in zip(opts[::2], opts[1::2]):
        if f == "--label":
            k, eq, val = v.partition("=")
            if not eq or not k:
                raise SystemExit(f"fleet mux spawn: --label takes key=value, not {v!r}")
            o["labels"][k] = val
        elif f in ("--cwd", "--name", "--group", "--kind", "--worktree", "--branch"):
            o[f[2:]] = v
        else:
            raise SystemExit(f"fleet mux spawn: unknown flag {f}")
    return argv, o


def main(argv):
    if not argv or any(a in ("-h", "--help", "help") for a in argv):
        print(USAGE)
        return 0
    cmd, rest = argv[0], argv[1:]
    try:
        m = mux()
        if cmd == "backend":
            print(backend())
        elif cmd == "backends":
            print(" ".join(backends()))
        elif cmd == "here":
            print(here() or "")
        elif cmd == "agents":
            print(json.dumps(m.agents()))
        elif cmd == "get":
            print(json.dumps(m.get(_need(rest, 1, "get <ref>")[0])))
        elif cmd == "status":
            print(status(_need(rest, 1, "status <ref>")[0]))
        elif cmd == "read":
            _need(rest, 1, "read <ref> [--lines N] [--visible]")
            lines = int(rest[rest.index("--lines") + 1]) if "--lines" in rest else None
            sys.stdout.write(m.read(rest[0], lines=lines, visible="--visible" in rest))
        elif cmd == "send":
            m.send(*_need(rest, 2, "send <ref> <text>")[:2])
        elif cmd == "keys":
            m.keys(*_need(rest, 2, "keys <ref> <key>..."))
        elif cmd == "spawn":
            argv_, o = _spawn_args(rest)
            if ("worktree" in o or "branch" in o) and m.name != "t3":
                raise SystemExit("fleet mux spawn: --worktree/--branch are T3 Code's (it makes the worktree)")
            print(m.spawn(argv_, o.pop("cwd", os.getcwd()), **o))
        elif cmd == "worktree":
            if m.name != "t3":
                raise SystemExit("fleet mux worktree: only T3 Code makes worktrees for its threads")
            print(m.worktree(_need(rest, 1, "worktree <ref>")[0], wait=60))
        elif cmd == "label":
            _need(rest, 2, "label <ref> k=v...")
            m.label(rest[0], **dict(a.partition("=")[::2] for a in rest[1:]))
        elif cmd == "close":
            m.close(_need(rest, 1, "close <ref>")[0])
        else:
            raise SystemExit(f"fleet mux: unknown command {cmd!r}; see `fleet mux help`")
    except MuxDown as e:
        print(f"fleet mux: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
