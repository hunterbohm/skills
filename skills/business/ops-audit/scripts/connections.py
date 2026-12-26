#!/usr/bin/env python3
"""Find every account connection an agent on this machine can already use. Read-only, names and states only.

  connections.py inventory [--home DIR] [--json]
  connections.py inventory --host <ssh alias> [--json]      # runs this same file on the remote host

Four kinds: connector and vendor CLIs on PATH with their sign-in state, MCP servers configured per
harness, secret stores, and connector services (a self-hosted Executor, an Agent Vault broker).
Values, tokens, URLs with keys, and account identities are never printed. A status command's text is
dropped; only its exit code counts, and for four CLIs whether it says that nobody is signed in. A service
probe sends no credentials and prints no URL from the environment, only the variable's name.
"""
from __future__ import annotations
import argparse, collections, json, os, re, shutil, subprocess, sys, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

# name, status command (read-only, exit 0 means signed in; [] when none is safe to run or tells signed in from signed out), what it is
CLIS = [
    ("composio", ["composio", "whoami"], "connector layer for many apps (Composio)"),
    ("gog", ["gog", "auth", "list"], "Google CLI: Gmail, Calendar, Drive"),
    ("gh", ["gh", "auth", "status"], "GitHub CLI"),
    ("glab", ["glab", "auth", "status"], "GitLab CLI"),
    ("xurl", [], "X API CLI"),
    ("gcloud", ["gcloud", "auth", "list", "--format=value(account)"], "Google Cloud CLI"),
    ("az", ["az", "account", "show"], "Azure CLI"),
    ("vercel", ["vercel", "whoami"], "Vercel CLI"),
    ("wrangler", ["wrangler", "whoami"], "Cloudflare CLI"),
    ("stripe", [], "Stripe CLI"),
    ("slack", [], "Slack CLI, or on Linux the desktop app"),   # they share the name, and a status command would open the app
    ("himalaya", [], "IMAP mail CLI"),
    ("infisical", [], "secret store"),   # with nobody signed in, `user get token` starts a sign-in by itself
    ("op", ["op", "account", "list"], "secret store (1Password)"),
    ("bw", ["bw", "login", "--check"], "secret store (Bitwarden)"),
    ("vault", ["vault", "token", "lookup"], "secret store (HashiCorp)"),
    ("doppler", ["doppler", "me"], "secret store (Doppler)"),
    ("secrets", None, "secret wrapper CLI (runs commands without exposing keys)"),
]
EMPTY_IS_SIGNED_OUT = ("gcloud", "op", "gog")   # these list accounts: with none they print nothing and still exit 0
SAYS_SIGNED_OUT = {"wrangler": b"not authenticated"}   # says so and still exits 0
EXECUTOR_DEFAULT = "http://127.0.0.1:4788"   # Executor's default loopback address
PROBE_TIMEOUT = 2
# harness, config file relative to home, how to read server names
MCP_CONFIGS = [
    ("claude-code", ".claude.json", "claude:mcpServers"),
    ("codex", ".codex/config.toml", "toml:mcp_servers"),
    ("opencode", ".config/opencode/opencode.json", "json:mcp"),
    ("cursor", ".cursor/mcp.json", "json:mcpServers"),
    ("gemini-cli", ".gemini/settings.json", "json:mcpServers"),
    ("hermes", ".hermes/config.yaml", "yaml:mcp_servers"),
]


def cli_row(name, cmd, what, home):
    if not shutil.which(name): return []
    status = exit_code(cmd, home, 12, name in EMPTY_IS_SIGNED_OUT, SAYS_SIGNED_OUT.get(name)) if cmd else None
    status = "present" if cmd is None else {0: "signed in", None: "present, state unknown"}.get(status, "present, not signed in")
    return [{"kind": "cli", "name": name, "status": status, "what": what, "harness": None, "where": shutil.which(name)}]


def exit_code(cmd, home, timeout, empty_fails=False, signed_out=None):
    """Run a read-only status command and keep only its exit code; None when it cannot run."""
    try: done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=dict(os.environ, HOME=home))
    except (subprocess.TimeoutExpired, OSError): return None
    said_no = empty_fails and not done.stdout.strip() or signed_out and signed_out in done.stdout + done.stderr
    return 1 if said_no else done.returncode


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): return None


def http_health(base):
    """GET <origin>/health with no credentials and no redirects. Returns 'healthy', 'reachable', or None. Path,
    query and user info in the configured URL are dropped, so nothing secret in it leaves this machine."""
    try:
        u = urllib.parse.urlsplit(base); port = f":{u.port}" if u.port else ""
    except ValueError: return None  # not a usable address, such as http://127.0.0.1:port
    if u.scheme not in ("http", "https") or not u.hostname: return None
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    url = f"{u.scheme}://{host}{port}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=PROBE_TIMEOUT) as r: return "healthy" if 200 <= r.status < 300 else "reachable"
    except urllib.error.HTTPError: return "reachable"
    except (urllib.error.URLError, OSError, ValueError): return None


def executor_row(home):
    """A self-hosted Executor: its health endpoint, a Docker container named executor, or its CLI."""
    signals, health = [], None
    targets = [("$EXECUTOR_URL", os.environ["EXECUTOR_URL"])] if os.environ.get("EXECUTOR_URL") else [("127.0.0.1:4788", EXECUTOR_DEFAULT)]
    if os.environ.get("EXECUTOR_MCP_URL"): targets.append(("$EXECUTOR_MCP_URL", os.environ["EXECUTOR_MCP_URL"]))
    for label, base in targets:
        h = http_health(base)
        if h: signals.append(label); health = "healthy" if "healthy" in (h, health) else h
    container = False
    if shutil.which("docker"):
        try:
            out = subprocess.run(["docker", "ps", "--filter", "name=executor", "--format", "{{.Names}}"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            container = out.returncode == 0 and any(re.fullmatch(r"[\w.-]*executor[\w.-]*", n.strip()) for n in out.stdout.splitlines())
        except (subprocess.TimeoutExpired, OSError): pass
    if container: signals.append("docker container")
    if shutil.which("executor"): signals.append("cli on PATH")
    if not signals: return []
    status = {"healthy": "running", "reachable": "reachable, health unknown"}.get(health) or ("container up, not reachable" if container else "installed, not running")
    return [{"kind": "service", "name": "executor", "status": status, "what": "Executor: connector host for apps and accounts over MCP", "harness": None, "where": ", ".join(signals)}]


def service_active(name, home):
    """Is a background service with this name running under systemd (system or user) or launchd?"""
    if shutil.which("systemctl"):
        for scope in ([], ["--user"]):
            if exit_code(["systemctl", *scope, "is-active", "--quiet", f"{name}.service"], home, 5) == 0: return "systemd"
    if shutil.which("launchctl"):
        try:
            out = subprocess.run(["launchctl", "list"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            for line in out.stdout.splitlines():
                parts = line.split("\t") if "\t" in line else line.split()
                if len(parts) >= 3 and name in parts[-1] and parts[0].strip() not in ("-", ""): return "launchd"
        except (subprocess.TimeoutExpired, OSError): pass
    return None


def agent_vault_row(home):
    """An Agent Vault credential broker: its CLI with sign-in state, and its background service."""
    cli = shutil.which("agent-vault")
    manager = service_active("agent-vault", home)
    if not cli and not manager: return []
    signed = exit_code(["agent-vault", "account", "whoami"], home, 12) == 0 if cli else False
    status = ", ".join(x for x in ("running" if manager else "not running", "signed in" if signed else ("not signed in" if cli else "")) if x)
    where = ", ".join(x for x in (f"{manager} service" if manager else "", cli or "") if x)
    return [{"kind": "service", "name": "agent-vault", "status": status, "what": "Agent Vault: credential broker that attaches keys for agents", "harness": None, "where": where}]


def mcp_names(path, how):
    kind, key = how.split(":", 1)
    text = open(path, encoding="utf-8").read()
    if kind in ("json", "claude"):
        data = json.loads(text); node = data.get(key) or {}
        return sorted(k for k in node) if isinstance(node, dict) else []
    if kind == "toml":
        try:
            import tomllib
            data = tomllib.loads(text); node = data.get(key) or {}
            return sorted(k for k in node) if isinstance(node, dict) else []
        except Exception:
            return sorted(set(n.strip('"') for n in re.findall(rf"""^\[{re.escape(key)}\.("[^"]+"|[\w-]+)(?:\.[^\]]+)?\]""", text, re.M)))  # [mcp_servers.x.env] belongs to x
    block = re.search(rf"^{re.escape(key)}:[ \t]*(?:#.*)?\n((?:(?:[ \t]+.*|#.*)?\n)+)", text + "\n", re.M)
    first = block and re.search(r"^([ \t]+)[^\s#]", block[1], re.M)  # the first indent holds the servers; anything deeper is their settings
    return sorted(set(re.findall(rf"""^{first[1]}["']?([\w.-]+)["']?:[ \t]*(?:#.*|\{{.*)?$""", block[1], re.M))) if first else []


def project_servers(path):
    """MCP servers Claude Code holds for single projects: {name: how many projects have it}."""
    projects = json.load(open(path, encoding="utf-8")).get("projects") or {}
    return collections.Counter(n for p in projects.values() if isinstance(p, dict) for n in p.get("mcpServers") or {})


def mcp_rows(home):
    rows = []
    for harness, rel, how in MCP_CONFIGS:
        path = os.path.join(home, rel)
        if not os.path.isfile(path): continue
        try: names = mcp_names(path, how); projects = project_servers(path) if how.startswith("claude:") else {}
        except Exception as e: rows.append({"kind": "mcp", "name": f"(unreadable {rel})", "status": str(e)[:60], "what": "MCP config", "harness": harness, "where": path}); continue
        states = {n: f"configured in {count} project{'s' * (count > 1)}" for n, count in sorted(projects.items()) if n not in names}
        for n, status in {**dict.fromkeys(names, "configured"), **states}.items(): rows.append({"kind": "mcp", "name": n, "status": status, "what": "MCP server", "harness": harness, "where": path})
    return rows


def inventory(home):
    home = os.path.abspath(os.path.expanduser(home))
    checks = [lambda cli=cli: cli_row(*cli, home) for cli in CLIS] + [lambda f=f: f(home) for f in (executor_row, agent_vault_row, mcp_rows)]
    # A check mostly waits on the network or a hung CLI, so run them side by side; rows keep the table's order. Two per
    # core at most, so CLIs that burn CPU at start-up cannot starve each other into their timeouts on an old machine.
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    with ThreadPoolExecutor(2 * cores) as pool: return [row for rows in pool.map(lambda check: check(), checks) for row in rows]


def table(rows, host):
    if not rows: return f"No account connections found on {host}.\n"
    out = [f"Account connections on {host}:"]
    for r in rows:
        who = f" ({r['harness']})" if r["harness"] else ""
        out.append(f"  {r['kind']:<7} {r['name']:<12} {r['status']:<26} {r['what']}{who}")
    return "\n".join(out) + "\n"


def remote(host, as_json):
    script = open(__file__, encoding="utf-8").read()
    # ssh starts a command without a login, so the PATH set in ~/.zprofile or ~/.profile (Homebrew, for one) would be missing. The login shell reads them.
    # A dropped connection is silent. Ask the other side every 5 seconds and stop after 4 unanswered, not after the whole time limit.
    proc = subprocess.run(["ssh", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=4", host, "exec \"$SHELL\" -lc 'python3 - inventory --json'"], input=script, capture_output=True, text=True, timeout=240)
    if proc.returncode != 0: raise SystemExit(f"remote inventory failed on {host}: {proc.stderr.strip()[:300]}")
    dec = json.JSONDecoder(); rows = None
    for i in range(len(proc.stdout)):
        if proc.stdout.startswith(("[]", "[{", "[\n"), i):   # a banner may hold "[1]"
            try: rows, _ = dec.raw_decode(proc.stdout, i); break
            except ValueError: continue
    if rows is None: raise SystemExit(f"remote inventory on {host} returned no list: {proc.stdout.strip()[:300]}")
    for r in rows: r["host"] = host
    return json.dumps(rows, indent=1) if as_json else table(rows, host)


def main():
    p = argparse.ArgumentParser(); q = p.add_subparsers(dest="cmd", required=True)
    a = q.add_parser("inventory"); a.add_argument("--home", default="~"); a.add_argument("--host"); a.add_argument("--json", action="store_true")
    a = p.parse_args()
    if a.host: sys.stdout.write(remote(a.host, a.json)); return
    rows = inventory(a.home)
    for r in rows: r["host"] = "local"
    sys.stdout.write(json.dumps(rows, indent=1) if a.json else table(rows, "this machine"))


if __name__ == "__main__": main()
