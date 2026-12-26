#!/usr/bin/env python3
"""Turn sampled agent sessions into bounded, redacted digests the audit can mine.

  digest.py --root DIR --harness NAME --out DIR [--recent 20] [--largest 10] [--max-chars 6000] [--min-bytes 2048]
  digest.py --self-test

One Markdown digest per sampled session: where and when, how many turns, which tools, then the
owner's turns and the agent's final message per turn, each capped. Emails, phone numbers, money,
URLs, and key-like tokens are redacted before anything is written. An index.json in the out
directory carries per-session counts and dates for the count-and-date-range step.
Parsers: claude-code, codex, pi-agent, hermes, and a generic JSONL reader for the rest.
"""
from __future__ import annotations
import argparse, datetime as dt, glob, hashlib, json, os, re, sys, time


def label(sub): return lambda m: sub if m[1] else m[0]


# The labelled patterns match an unbroken run whole and redact it only when group 1 is there. If the group is missing
# at the run's start it is missing at every later character too; retrying from each one made a long paste (hex,
# base64url, a number array) take time that grows with the square of its length.
EMAIL = (re.compile(r"[\w.+-]+(@[\w-]+\.[\w.-]+)?"), label("<email>"))
RED = [
    # Secrets named by what stands beside them. Each scan is bounded, and a labelled value needs quotes or a digit, so "Forgot password: third time" stays readable.
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:(?:\s|\\n)+[A-Za-z0-9+/=]{16,})+(?:(?:\s|\\n)+[A-Za-z0-9+/=]{1,15}(?=(?:\s|\\n)+-----END))?(?:(?:\s|\\n)+-----END [A-Z ]*PRIVATE KEY-----)?"), "<key>"),
    (re.compile(r"\b(\w[\w+.-]{1,20}://)[^\s/@:]{0,100}:[^\s@]{1,200}@"), r"\1<login>@"),
    (re.compile(r"(?i)(\b\w{0,40}(?:password|passwd|pwd|secret|token|api[ _-]?key|[ _-]key)\w{0,40}=\\?[\"']?)[^\s\"'\\]+"), r"\1<secret>"),
    (re.compile(r"(?i)(\b\w{0,40}(?:password|passwd|pwd|secret|token|api[ _-]?key|[ _-]key)\w{0,40}(?:\\?[\"'])?\s{0,9}[:=]\s{0,9})(?:\\\"(?:(?!(?<!\\)\\\")[^\n]){1,200}\\\"|\"(?:[^\"\\\n]|\\.){1,200}\"|'(?:[^'\\\n]|\\.){1,200}'|(?=[^\s\"']{4})(?=[^\s\"']{0,200}?\d)[^\s\"']+)"), r"\1<secret>"),
    (re.compile(r"(?<![A-Za-z0-9/+])(?=[A-Za-z0-9/+]{0,39}\d)(?=[A-Za-z0-9/+]{0,39}[a-z])(?=[A-Za-z0-9/+]{0,39}[A-Z])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])"), "<key>"),
    (re.compile(r"(?<![\d.,])\d[\d.]*,\d{2}\s?€|(?<![\d.,])\d[\d.,]*\s?€(?!\s?\d)"), "<amount>"),
    EMAIL,
    (re.compile(r"(?<![\w+])\+\d{1,3}(?:[\s.-]?\(?\d{1,4}\)?){2,5}(?![\w])"), "<phone>"),
    (re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"), "<phone>"),
    (re.compile(r"(?:[$€£¥₹]|\b(?:USD|EUR|GBP|CAD|AUD|CHF|JPY|INR|SEK|NOK|DKK))\s?\d[\d,.]*"), "<amount>"),
    (re.compile(r"\b\d[\d,.]*(\s?(?:USD|EUR|GBP|CAD|AUD|CHF|JPY|INR|SEK|NOK|DKK|kr|dollars|euros|pounds)\b)?"), label("<amount>")),
    (re.compile(r"https?://\S+"), "<url>"),
    (re.compile(r"\b(?:sk|pk|ghp|xox[abp]|AKIA|AIza)[-_A-Za-z0-9]{12,}\b"), "<key>"),
    (re.compile(r"\b(?=[A-Za-z0-9_-]{24})(?:((?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{24,}\b)|[A-Za-z0-9_-]+)"), label("<token>")),
    (re.compile(r"(?<![\w.:-])(?!\d{4}-\d{2}-\d{2}\b)\d[\d -]{6,}\d(?![\w.:-])"), "<number>"),
]


def redact(text):
    for pattern, sub in RED: text = pattern.sub(sub, text)
    return text


def hide_email(path): return EMAIL[0].sub(EMAIL[1], path)  # a cloud drive folder is often named after its account


def cap(text, n): text = re.sub(r"\s+", " ", text or "").strip(); return text if len(text) <= n else text[:n] + " …"


def text_of(content):
    """Plain text from a string or a list of content blocks; tool names collected separately."""
    if isinstance(content, str): return content, []
    texts, tools = [], []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, str): texts.append(b); continue
            if not isinstance(b, dict): continue
            t = b.get("type", "")
            if t in ("text", "input_text", "output_text") and b.get("text"): texts.append(b["text"])
            elif t in ("tool_use", "toolCall", "function_call", "tool_call") and b.get("name"): tools.append(b["name"])
    return "\n".join(texts), tools


# User rows the harness writes, not the owner. Matched by exact wrapper: an owner may paste markup or start with a tag.
CLAUDE_HARNESS = re.compile(r"\s*(?:<(task-notification|local-command-stdout|local-command-stderr|local-command-caveat|bash-stdout|system-reminder)>.*</\1>|\[Request interrupted by user(?: for tool use)?\]\s*$)", re.S)
CODEX_HARNESS = re.compile(r"\s*(?:# AGENTS\.md instructions(?: for [^\n]*)?\n\s*<INSTRUCTIONS>|<(environment_context|user_instructions|skill|turn_aborted)>.*</\1>)", re.S)


def typed(text):
    """The owner's own words in a slash command or a typed shell command."""
    name, args, shell = (re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S) for tag in ("command-name", "command-args", "bash-input"))
    if text.lstrip().startswith(("<command-name>", "<command-message>")) and name: return f"{name[1]} {args[1] if args else ''}".strip()
    return "! " + shell[1] if shell and text.lstrip().startswith("<bash-input>") else text


def turns_claude(rows):
    for r in rows:
        a = r.get("attachment") if r.get("type") == "attachment" else None  # a message sent while the agent was working
        if isinstance(a, dict) and a.get("type") == "queued_command" and a.get("commandMode") == "prompt":
            text = text_of(a.get("prompt"))[0]
            yield "harness" if a.get("isMeta") or CLAUDE_HARNESS.match(text) else "user", text, [], r.get("timestamp"), r.get("cwd"); continue
        if r.get("type") not in ("user", "assistant") or r.get("isSidechain"): continue
        m = r.get("message") or {}; text, tools = text_of(m.get("content")); role = r["type"]
        if role == "user" and text.strip():
            if r.get("isMeta") or r.get("isCompactSummary") or CLAUDE_HARNESS.match(text): role = "harness"
            else: text = typed(text)
        yield role, text, tools, r.get("timestamp"), r.get("cwd")


def turns_codex(rows):
    cwd = None
    for r in rows:
        p = r.get("payload") or {}
        if r.get("type") == "session_meta": cwd = p.get("cwd"); continue
        if r.get("type") != "response_item": continue
        if p.get("type") == "message" and p.get("role") in ("user", "assistant"):
            text, tools = text_of(p.get("content"))
            yield "harness" if p["role"] == "user" and CODEX_HARNESS.match(text) else p["role"], text, tools, r.get("timestamp"), cwd
        elif p.get("type") in ("function_call", "tool_call", "custom_tool_call") and p.get("name"):
            yield "assistant", "", [p["name"]], r.get("timestamp"), cwd


def turns_pi(rows):
    cwd = None
    for r in rows:
        if r.get("type") == "session": cwd = r.get("cwd"); continue
        if r.get("type") != "message": continue
        m = r.get("message") or {}
        if m.get("role") in ("user", "assistant"):
            text, tools = text_of(m.get("content")); yield m["role"], text, tools, r.get("timestamp"), cwd


def turns_generic(rows):
    for r in rows:
        m = r.get("message") if isinstance(r.get("message"), dict) else {}
        role = r.get("role") or m.get("role") or r.get("type")
        if role not in ("user", "assistant"): continue
        if r.get("synthetic_reason"): role = "harness"
        text, tools = text_of(r["content"] if "content" in r else m.get("content"))
        for k in ("tool_calls", "toolCalls"):
            for c in r.get(k) or []:
                name = (c.get("function") or {}).get("name") or c.get("name")
                if name: tools.append(name)
        yield role, text, tools, r.get("timestamp") or r.get("ts") or r.get("time"), r.get("cwd")


PARSERS = {"claude-code": turns_claude, "codex": turns_codex, "pi-agent": turns_pi, "oh-my-pi": turns_pi}


def read_jsonl(path):
    with open(path, "rb") as f:
        for line in f:
            try: row = json.loads(line)
            except Exception: continue
            if isinstance(row, dict): yield row


def digest_one(path, harness, max_chars):
    parser = PARSERS.get(harness, turns_generic)
    turns = list(parser(read_jsonl(path)))
    stamps = [t[3] for t in turns if t[3]]; cwds = [t[4] for t in turns if t[4]]
    tools = {}
    for _, _, names, _, _ in turns:
        for n in names: tools[n] = tools.get(n, 0) + 1
    user_turns = [(txt, ts) for role, txt, _, ts, _ in turns if role == "user" and txt.strip()]
    # The agent's final text per user turn: the last assistant text before the next user turn. A harness row in between
    # makes the agent speak again, so the answer it gave before that row is kept beside the last one.
    finals = []
    for role, txt, _, _, _ in turns:
        if role == "user" and txt.strip(): finals.append([""])
        elif finals and role == "assistant" and txt.strip(): finals[-1][-1] = txt
        elif finals and role == "harness" and finals[-1][-1]: finals[-1].append("")
    finals = [[t for t in replies if t] for replies in finals]
    finals = [replies if len(replies) <= 6 else replies[:1] + replies[-5:] for replies in finals]
    head = [f"# {os.path.basename(path)}", f"harness: {harness}", f"file: {hide_email(path)}", f"size: {os.path.getsize(path)} bytes",
            f"when: {str(stamps[0])[:16] if stamps else '?'} to {str(stamps[-1])[:16] if stamps else '?'}", f"project: {redact(cwds[0]) if cwds else '?'}",
            f"turns: {len(user_turns)} owner, {sum(1 for r in turns if r[0] == 'assistant')} agent", "tools: " + (", ".join(f"{k}×{v}" for k, v in sorted(tools.items(), key=lambda x: -x[1])[:12]) or "none"), ""]
    body, budget = [], max_chars
    per_turn = max(120, max_chars // max(1, min(len(user_turns), 40)) // 2)
    for i, (txt, ts) in enumerate(user_turns[:60]):
        line = f"OWNER {str(ts)[11:16] if ts else ''}: {cap(redact(txt), per_turn)}"
        chunk = "\n".join([line] + [f"  AGENT: {cap(redact(t), per_turn // 2 // len(finals[i]))}" for t in finals[i]])
        if budget - len(chunk) < 0: body.append("… (digest capped)"); break
        body.append(chunk); budget -= len(chunk)
    return "\n".join(head + body) + "\n", {"file": hide_email(path), "harness": harness, "bytes": os.path.getsize(path), "first": str(stamps[0])[:10] if stamps else None, "last": str(stamps[-1])[:10] if stamps else None, "owner_turns": len(user_turns), "tools": tools, "project": redact(cwds[0]) if cwds else None}


def record_pattern(harness):
    """The harness's own record file pattern from the inventory table, when it names JSONL files."""
    try:
        from harnesses import KNOWN
        for name, _, pattern, fmt in KNOWN:
            if name == harness and fmt == "jsonl" and pattern.endswith(".jsonl"): return pattern
    except ImportError: pass
    return os.path.join("**", "*.jsonl")


def codex_unattended(path):
    """Codex keeps sessions that an agent or a script started (a subagent, `codex exec`) beside the owner's; the first row says which."""
    with open(path, "rb") as f: first = f.readline()
    if b'"session_meta"' not in first: return False
    try: source = json.loads(first)["payload"].get("source")
    except (ValueError, KeyError, TypeError, AttributeError): return False
    return source == "exec" or isinstance(source, dict) and "subagent" in source


def sample(root, recent, largest, min_bytes, pattern=None):
    matched = glob.glob(os.path.join(glob.escape(root), pattern or os.path.join("**", "*.jsonl")), recursive=True)
    agents = {f for f in matched if "subagents" in os.path.relpath(f, root).split(os.sep) or codex_unattended(f)}
    files = [f for f in matched if f not in agents and os.path.getsize(f) >= min_bytes]
    by_time = sorted(files, key=os.path.getmtime, reverse=True)[:recent]
    by_size = sorted(files, key=os.path.getsize, reverse=True)[:largest]
    seen, out = set(), []
    for f in by_time + by_size:
        if f not in seen: seen.add(f); out.append(f)
    return out, len(files), len(matched), len(agents)


def run(root, harness, out, recent, largest, max_chars, min_bytes):
    os.makedirs(out, exist_ok=True)
    picked, eligible, matched, agents = sample(root, recent, largest, min_bytes, record_pattern(harness))
    if not picked:
        raise SystemExit(f"{harness}: {matched} .jsonl files under {root}: {agents} started by an agent or a script, {matched - agents} under {min_bytes} bytes; nothing digested" if matched else f"{harness}: no .jsonl session records under {root}; this digester reads JSONL only. Record a stated limit.")
    old = os.path.join(out, "index.json")
    if os.path.isfile(old) and json.load(open(old, encoding="utf-8"))["root"] != hide_email(root):
        raise SystemExit(f"{harness}: {out} already holds the digests of another store, and its counts would be lost. Give this one its own --out folder.")
    index = {"harness": harness, "root": hide_email(root), "eligible_files": eligible, "sampled": [], "generated": dt.date.today().isoformat()}
    for path in picked:
        text, meta = digest_one(path, harness, max_chars)
        rel = os.path.relpath(path, root)
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", hide_email(rel))[:104] + "-" + hashlib.sha1(rel.encode()).hexdigest()[:8] + ".md"
        with open(os.path.join(out, name), "w", encoding="utf-8") as f: f.write(text)
        meta["digest"] = name; index["sampled"].append(meta)
    with open(os.path.join(out, "index.json"), "w", encoding="utf-8") as f: json.dump(index, f, indent=1)
    dates = [m["first"] for m in index["sampled"] if m["first"]] + [m["last"] for m in index["sampled"] if m["last"]]
    print(f"{harness}: {len(picked)} of {eligible} sessions digested into {out}; dates {min(dates) if dates else '?'} to {max(dates) if dates else '?'}")
    left = len({f for f in os.listdir(out) if f.endswith(".md")} - {m["digest"] for m in index["sampled"]})
    if left: print(f"{harness}: {left} digests from an earlier run are still in that folder. Read and count only the ones index.json lists.")
    if agents: print(f"{harness}: left out {agents} sessions that an agent or a script started; their requests are not taken as the owner's words.")
    silent = sum(not m["owner_turns"] for m in index["sampled"])
    if silent: print(f"{harness}: {silent} of {len(picked)} digests hold no owner turn. If that is most of them, this reader does not know the format: record a stated limit.")


def self_test():
    here = os.path.dirname(os.path.abspath(__file__)); fixtures = os.path.join(here, "..", "fixtures", "sessions")
    import contextlib, io, shutil, tempfile
    fake_key = "sk-" + "live-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"  # built here: a whole one in a file trips the secret scanners of whoever installs this
    fake_aws = "wJalrXUtnFEMI" + "/K7MDENG/" + "bPxRfiCYEXAMPLEKEY"
    with tempfile.TemporaryDirectory() as tmp:
        fx = os.path.join(tmp, "fx"); shutil.copytree(fixtures, fx)
        for path in glob.glob(os.path.join(fx, "**", "*.jsonl"), recursive=True):
            with open(path, encoding="utf-8") as f: text = f.read()
            with open(path, "w", encoding="utf-8") as f: f.write(text.replace("FAKE-KEY-HERE", fake_key))
        pem = "-----BEGIN PRIVATE " + "KEY-----"
        for raw, kept, gone in ((f"aws_secret_access_key = {fake_aws} ok", "ok", "K7MDENG"), (f"my aws secret {fake_aws}", "my aws", "K7MDENG"),
                                (f"{pem}\nMIIEvQIBADANBgkqh/iG9w0B+AASC\nQIDAQAB==\n-----END PRIVATE KEY----- then", "then", "QIDAQAB"),
                                ("postgres://app:hunter2pass@localhost:5432/db", "@localhost:5432/db", "hunter2"), ("password: hunter2-Blue please", "please", "hunter2"),
                                ("DB_PASSWORD=opensesame go", "go", "opensesame"), ('DB_PASSWORD="example123" go', "go", "example"), ("password: abc123", "password:", "abc"), (f"it is {fake_aws}", "it is", "K7MDENG"),
                                ('{"password": "example123", "port": 1}', '"port"', "example"), ('{\\"client_secret\\": \\"open sesame\\"} ok', "ok", "sesame"), ("api_key: 'open sesame' ok", "ok", "sesame"), ("password:  abc123", "password:", "abc"), (r'{"password":"a\"example123"} ok', "ok", "example"), (r'{\"password\":\"a\\\"example\"} ok', "ok", "example"),
                                ("token: abc123def456", "token:", "abc123"), ("total 1.250,00 € due", "due", "250"), ("nur 99 € pro Monat", "pro Monat", "99"),
                                ("I pay EUR 1,200 a month", "a month", "200"), ("CHF500 due", "due", "500"), ("STRIPE_KEY=abc123 go", "go", "abc"), ("license key: AB12-CD34 ok", "ok", "CD34")):
            red = redact(raw); assert kept in red and gone not in red, (raw, red)
        for prose in ("Forgot password: third time this week", "Secret: we never call them after 5", "fix clients/acme/website/components/checkout", "the token: whoever holds it can post", "the primary key: whichever column is unique",
                      f"I see '{pem}' in the log. Why?", "ran it 3 times in 2025"): assert redact(prose) == prose, redact(prose)
        assert redact("I sent 3 £500 invoices") == "I sent 3 <amount> invoices" and redact("we sold 40 €9 tickets") == "we sold 40 <amount> tickets"
        mail = os.path.join(tmp, "Drive-owner@example.com", "s"); os.makedirs(mail)
        with open(os.path.join(mail, "a.jsonl"), "w") as f: f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")
        run(os.path.dirname(mail), "claude-code", os.path.join(tmp, "mail-out"), 20, 10, 6000, 0)
        for path in glob.glob(os.path.join(tmp, "mail-out", "*")): assert "owner@" not in open(path, encoding="utf-8").read(), path
        pair = os.path.join(tmp, "pair", "s"); os.makedirs(pair)
        with open(os.path.join(pair, "a.jsonl"), "w") as f:
            for role, text in (("user", "QUESTION-ONE"), ("user", "QUESTION-TWO"), ("assistant", "REPLY-TO-TWO"), ("user", "QUESTION-THREE ring +44 20 7946 0958 about 1,250.00 GBP"), ("assistant", "REPLY-TO-THREE")):
                f.write(json.dumps({"type": role, "message": {"role": role, "content": text}}) + "\n")
        run(os.path.join(tmp, "pair"), "claude-code", os.path.join(tmp, "pair-out"), 20, 10, 6000, 0)
        d = open(glob.glob(os.path.join(tmp, "pair-out", "*.md"))[0], encoding="utf-8").read()
        assert "OWNER : QUESTION-ONE\nOWNER : QUESTION-TWO\n  AGENT: REPLY-TO-TWO\nOWNER : QUESTION-THREE" in d.replace("OWNER  :", "OWNER :"), d
        assert "REPLY-TO-THREE" in d and "+44 20" not in d and "1,250.00 GBP" not in d, d
        # Only the owner's words are OWNER turns; what the harness writes into a user row is not.
        who = os.path.join(tmp, "who", "s"); os.makedirs(os.path.join(who, "x", "subagents"))
        def user(text, **flags): return {"type": "user", "message": {"role": "user", "content": text}, **flags}
        def agent(text): return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
        rows = [user("INJECTED skill body", isMeta=True), user("INJECTED summary of the chat so far", isCompactSummary=True), user("INJECTED brief", isSidechain=True),
                user("WORDS-ONE"), agent("ANSWER-ONE"), user("<task-notification>INJECTED</task-notification>"), agent("ANSWER-AFTER-NOTICE"),
                user("[Request interrupted by user for tool use]"), user("<command-name>/audit</command-name>\n<command-args>WORDS-TWO</command-args>"), user("<local-command-stdout>INJECTED</local-command-stdout>"),
                user("<bash-input>WORDS-THREE</bash-input>"), user("<bash-stdout>INJECTED</bash-stdout>"), user("<div> WORDS-FOUR is broken again"),
                {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "WORDS-FIVE"}}, user("WORDS-FIVE"), user("<task-notification> WORDS-SIX is a tag I typed"),
                agent("REPLY-A"), user("<task-notification>INJECTED</task-notification>"), agent("REPLY-B"), user("<task-notification>INJECTED</task-notification>"), agent("REPLY-C")]
        with open(os.path.join(who, "a.jsonl"), "w") as f: f.writelines(json.dumps(r) + "\n" for r in [None, ["a row that is not an object"], *rows])
        with open(os.path.join(who, "x", "subagents", "agent-1.jsonl"), "w") as f: f.write(json.dumps(user("INJECTED task for a subagent")) + "\n")
        run(os.path.join(tmp, "who"), "claude-code", os.path.join(tmp, "who-out"), 20, 10, 6000, 0)
        found = glob.glob(os.path.join(tmp, "who-out", "*.md")); d = open(found[0], encoding="utf-8").read()
        assert len(found) == 1 and "INJECTED" not in d and "turns: 7 owner" in d and d.count("WORDS-FIVE") == 2, d
        for line in ("OWNER : WORDS-ONE\n  AGENT: ANSWER-ONE\n  AGENT: ANSWER-AFTER-NOTICE", "OWNER : /audit WORDS-TWO", "OWNER : ! WORDS-THREE", "OWNER : <div> WORDS-FOUR", "  AGENT: REPLY-A\n  AGENT: REPLY-B\n  AGENT: REPLY-C"): assert line in d, (line, d)
        long_turn = os.path.join(tmp, "long-turn", "s"); os.makedirs(long_turn)
        with open(os.path.join(long_turn, "a.jsonl"), "w") as f: f.writelines(json.dumps(r) + "\n" for r in (user("w " * 9000), agent("x " * 9000), user("<task-notification>n</task-notification>"), agent("y " * 9000)))
        run(os.path.join(tmp, "long-turn"), "claude-code", os.path.join(tmp, "long-turn-out"), 20, 10, 6000, 0)
        d = open(glob.glob(os.path.join(tmp, "long-turn-out", "*.md"))[0], encoding="utf-8").read(); assert "OWNER : w w" in d and "AGENT: x x" in d and "AGENT: y y" in d, "one long turn must fit the digest"
        codex_row = lambda text: {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
        kept = ["# AGENTS.md instructions for tests are wrong, fix them", "<skill> is missing its closing tag"]
        injected = ["# AGENTS.md instructions for /p\n\n<INSTRUCTIONS>\nx\n</INSTRUCTIONS>", "# AGENTS.md instructions\n\n<INSTRUCTIONS>\nx\n</INSTRUCTIONS>", "<environment_context>x</environment_context>", "<skill>\nx\n</skill>"]
        assert [t[1] for t in turns_codex(map(codex_row, injected + kept)) if t[0] == "user"] == kept
        cx = os.path.join(tmp, "cx"); os.makedirs(cx)
        for name, source in (("owner", "cli"), ("helper", {"subagent": {"other": "x"}}), ("script", "exec")):
            with open(os.path.join(cx, name + ".jsonl"), "w") as f: f.writelines(json.dumps(r) + "\n" for r in ({"type": "session_meta", "payload": {"source": source}}, codex_row(f"asked by {name}")))
        assert [os.path.basename(f) for f in sample(cx, 20, 10, 0)[0]] == ["owner.jsonl"], "a Codex session that an agent or a script started is not the owner's"
        with open(os.path.join(cx, "owner.jsonl"), "w") as f: f.write('["session_meta"]\n')
        assert sample(cx, 20, 10, 0)[3] == 2, "a first row of another shape is not a crash"
        os.remove(os.path.join(cx, "owner.jsonl"))
        try: run(cx, "codex", os.path.join(tmp, "cx-out"), 20, 10, 6000, 0); raise AssertionError("no owner session must fail loudly")
        except SystemExit as e: assert "2 started by an agent or a script, 0 under" in str(e), e
        # Harnesses that wrap each turn in a "message" row are read by the role inside it.
        assert [t[:3] for t in turns_generic([{"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}, {"type": "message", "message": {"role": "toolResult", "content": "x"}}])] == [("user", "hi", [])]
        long_root = os.path.join(tmp, "long"); deep = os.path.join(long_root, "-Users-owner-Library-CloudStorage-GoogleDrive-owner-example-com-My-Drive-clients-acme-corporation-operations-platform-billing"); os.makedirs(deep)
        for n in range(3):
            with open(os.path.join(deep, f"{n}.jsonl"), "w") as f: f.write(json.dumps({"type": "user", "message": {"role": "user", "content": f"MARKER number {n}"}}) + "\n")
        run(long_root, "claude-code", os.path.join(tmp, "long-out"), 20, 10, 6000, 0)
        assert len(glob.glob(os.path.join(tmp, "long-out", "*.md"))) == 3, "long project names must not collide"
        run(long_root, "claude-code", os.path.join(tmp, "long-out"), 20, 10, 6000, 0)  # the same store again is fine
        said = io.StringIO()
        with contextlib.redirect_stdout(said): run(long_root, "claude-code", os.path.join(tmp, "long-out"), 1, 0, 6000, 0)
        assert "2 digests from an earlier run" in said.getvalue(), "digests the new index does not list must be named"
        try: run(os.path.join(tmp, "who"), "claude-code", os.path.join(tmp, "long-out"), 20, 10, 6000, 0); raise AssertionError("a second store must not replace the first one's index")
        except SystemExit as e: assert "its own --out folder" in str(e), e
        empty = os.path.join(tmp, "empty"); os.makedirs(empty); open(os.path.join(empty, "x.json"), "w").write("{}")
        try: run(empty, "gemini-cli", os.path.join(tmp, "empty-out"), 20, 10, 6000, 0); raise AssertionError("empty store must fail loudly")
        except SystemExit as e: assert "reads JSONL only" in str(e), e
        grok = os.path.join(tmp, "grok", "cwd", "sess"); os.makedirs(grok)
        for n in ("chat_history.jsonl", "events.jsonl", "updates.jsonl"):
            with open(os.path.join(grok, n), "w") as f: f.write(json.dumps({"role": "user", "content": f"from {n}"}) + "\n")
        run(os.path.join(tmp, "grok"), "grok-build", os.path.join(tmp, "grok-out"), 20, 10, 6000, 0)
        assert len(glob.glob(os.path.join(tmp, "grok-out", "*.md"))) == 1, "grok-build digests chat_history only"
        bracket = os.path.join(tmp, "Client [Acme]", "sessions"); os.makedirs(bracket)
        with open(os.path.join(bracket, "b.jsonl"), "w") as f: f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "bracket ok"}}) + "\n")
        run(bracket, "claude-code", os.path.join(tmp, "bracket-out"), 20, 10, 6000, 0)
        assert glob.glob(os.path.join(tmp, "bracket-out", "*.md")), "bracketed root must digest"
        for harness, sub in (("claude-code", "claude-projects"), ("codex", "codex-sessions"), ("pi-agent", "pi-agent-sessions")):
            out = os.path.join(tmp, harness); run(os.path.join(fx, sub), harness, out, 20, 10, 6000, 0)
            digests = [open(os.path.join(out, f), encoding="utf-8").read() for f in os.listdir(out) if f.endswith(".md")]
            assert digests, harness; d = digests[0]
            for raw in ("owner@example.com", "555-123-4567", "$1,250.00", fake_key, "https://console.example.com/x"): assert raw not in d, (harness, raw)
            for raw, sub in (("routing 021000021 account 123456789012", "<number>"), ("token q8Zx1Lm9Kp3Vt7Rw2Yb6Nc4Hd", "<token>"), ("card 4111 1111 1111 1111", "<number>")):
                red = redact(raw); assert sub in red and raw.split()[-1] not in red, (raw, red)
            assert redact("when 2026-09-01 22:40 ok") == "when 2026-09-01 22:40 ok", "dates and times survive"
            assert redact("a@b.co+d@e.co x1,250.00 USD") == "<email><email> x1,<amount>", "a match may start inside a run"
            assert "OWNER" in d and "AGENT" in d, d
            idx = json.load(open(os.path.join(out, "index.json"))); assert idx["sampled"][0]["owner_turns"] >= 2, idx
        claude = open(glob.glob(os.path.join(tmp, "claude-code", "*.md"))[0], encoding="utf-8").read()
        assert "tools: Bash×1" in claude and "explain simpler" in claude and "<email>" in claude and "<key>" in claude and "<amount>" in claude, claude
        codex = open(glob.glob(os.path.join(tmp, "codex", "*.md"))[0], encoding="utf-8").read()
        assert "shell×1" in codex and "did that" in codex and "<url>" in codex, codex
        pi = open(glob.glob(os.path.join(tmp, "pi-agent", "*.md"))[0], encoding="utf-8").read()
        assert "bash×1" in pi and "reverting" in pi, pi
    started = time.process_time()
    for run_of in ("0123456789abcdef" * 3000, "0.123," * 8000, "some-long-name-" * 3200, "token:" * 8000, "a://b:" * 8000, "1.250," * 8000): assert redact(run_of + " bob@example.com").endswith("<email>")
    assert time.process_time() - started < 3, "redaction time must grow with the length of a paste, not its square"
    print("digest self-test passed")


def main():
    p = argparse.ArgumentParser(); p.add_argument("--root"); p.add_argument("--harness"); p.add_argument("--out"); p.add_argument("--recent", type=int, default=20); p.add_argument("--largest", type=int, default=10); p.add_argument("--max-chars", type=int, default=6000); p.add_argument("--min-bytes", type=int, default=2048); p.add_argument("--self-test", action="store_true")
    a = p.parse_args()
    if a.self_test: return self_test()
    if not (a.root and a.harness and a.out): raise SystemExit("pass --root, --harness, and --out")
    run(os.path.abspath(os.path.expanduser(a.root)), a.harness, os.path.abspath(os.path.expanduser(a.out)), a.recent, a.largest, a.max_chars, a.min_bytes)


if __name__ == "__main__": main()
