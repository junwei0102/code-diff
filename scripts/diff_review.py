#!/usr/bin/env python3
"""diff-review: read an agent's diff in the browser, ask an AI to explain anything you
don't understand, then approve it or send it back for a rewrite.

Standard library only (Python >= 3.7). Works on a laptop and on remote / HPC login
nodes; there it listens on a private Unix socket that you reach with an SSH forward.

  start   start the review server for a repo, or push a new round to a running one
  wait    block until the reviewer submits the current round, then print the review
  result  print the latest submitted review
  status  show the server running for a repo
  stop    stop it
  serve   run the server in the foreground (`start` launches this in the background)
"""
import sys

if sys.version_info < (3, 7):
    sys.exit("diff-review needs Python >= 3.7 (on Alliance clusters: module load python)")

import argparse
import collections
import concurrent.futures
import difflib
import filecmp
import fnmatch
import getpass
import glob
import gzip
import hashlib
import hmac
import html
import http.client
import io
import ipaddress
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.parse
import webbrowser
import zlib
from http.server import BaseHTTPRequestHandler

APP = "diff-review"
SCRIPT = os.path.abspath(__file__)
UI_FILE = os.path.join(os.path.dirname(SCRIPT), "ui.html")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
COOKIE = "dr_token"

MAX_UNTRACKED_FILES = 200       # untracked files beyond this are listed as skipped
MAX_UNTRACKED_DIR_FILES = 50    # an untracked directory with more files is not expanded
MAX_TEXT_BYTES = 1 << 20        # untracked files larger than this are shown without content
FOLDER_JUNK_DIRS = (".git", "__pycache__")  # never part of a folder-to-folder comparison
FILE_DIFF_BUDGET = 60000        # characters of one file's diff in an explainer prompt
WHOLE_DIFF_BUDGET = 120000      # characters of the whole diff in an overview prompt
MAX_ANCHOR_LINES = 400
MAX_ANNOTATE_ROWS = 400
MAX_PARALLEL_JOBS = 3
JOB_TIMEOUT = 600               # seconds before an explainer run is killed
DETECT_WAIT = 8                 # seconds a page load waits for the explainer CLIs to be probed
MAX_LOOKUP_CHARS = 600          # longest selection that select-to-explain takes
LOOKUP_DIFF_BUDGET = 15000      # characters of diff in a lookup prompt: a quick lookup only needs the nearby code

EXPLAINER_TOOLS = "Read,Grep,Glob"
DENIED_TOOLS = "Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch"
# Set by a parent Claude Code / Antigravity session; nested subprocesses must not inherit them.
PARENT_SESSION_VARS = (
    "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_PID", "CLAUDE_CODE_SSE_PORT",
    "ANTIGRAVITY_AGENT", "ANTIGRAVITY_TRAJECTORY_ID", "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_SOURCE_METADATA", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_PROJECT_ID", "AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP",
)
MODEL_RE = re.compile(r"^(?:(?:agy|claude):)?(?:[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,79})?$")
CLAUDE_SHORTS = {"fable", "opus", "sonnet", "haiku"}
CLAUDE_MODEL_OPTIONS_ZH = [
    ["claude:", "Claude Code 默认"],
    ["claude:fable", "Fable（最强，最慢）"],
    ["claude:opus", "Opus（更强）"],
    ["claude:sonnet", "Sonnet（快）"],
    ["claude:haiku", "Haiku（最快）"],
]
CLAUDE_MODEL_OPTIONS_EN = [
    ["claude:", "Claude Code default"],
    ["claude:fable", "Fable (strongest, slowest)"],
    ["claude:opus", "Opus (stronger)"],
    ["claude:sonnet", "Sonnet (fast)"],
    ["claude:haiku", "Haiku (fastest)"],
]
AGY_FALLBACK_MODELS = [
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon", "default": "gemini-4-neon-high",
     "variants": {"low": "gemini-4-neon-low", "medium": "gemini-4-neon-medium", "high": "gemini-4-neon-high", "xhigh": "gemini-4-neon-xhigh"}},
    {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon", "default": "gemini-4-carbon-medium",
     "variants": {"low": "gemini-4-carbon-low", "medium": "gemini-4-carbon-medium", "high": "gemini-4-carbon-high"}},
    {"id": "gemini-4-argon", "label": "Gemini 4 Argon", "default": "gemini-4-argon-medium",
     "variants": {"low": "gemini-4-argon-low", "medium": "gemini-4-argon-medium", "high": "gemini-4-argon-high"}},
    {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "default": "gemini-3.8-flash-medium",
     "variants": {"low": "gemini-3.8-flash-low", "medium": "gemini-3.8-flash-medium", "high": "gemini-3.8-flash-high"}},
]


def current_agent():
    """Tells apart two agent sessions (Claude Code or Antigravity) pushing to the same review."""
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")


def detect_caller_backend():
    env_b = (os.environ.get("DIFF_REVIEW_BACKEND") or "").strip().lower()
    if env_b in ("agy", "claude"):
        return env_b
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    return None
# /r/<key>/...: one of the reviews running on this machine (the key is Repo.key(), also its state dir's name)
REVIEW_PATH = re.compile(r"^/r/([A-Za-z0-9_.-]+-[0-9a-f]{10})(/.*)?$")
LANG_NAMES = {"zh": "Simplified Chinese", "en": "English"}
STATUS_WORDS = {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "C": "copied"}
VERDICTS = {
    "approve": "APPROVED — 通过",
    "comment": "COMMENT — 只有问题，不要求改代码",
    "changes": "CHANGES REQUESTED — 打回修改",
}

NOT_A_REPO = """%s is not inside a git repository.
diff-review shows a git work tree against a base revision. Either
  - run it inside a git repo (tip: commit a baseline before the agent starts editing,
    so its changes show up as a diff), or
  - pass --against OLD_FOLDER to compare this folder with an older copy of it, or
  - pass --patch FILE with a unified diff."""

DENIED_PAGE = """<!doctype html><meta charset="utf-8"><title>diff-review</title>
<body style="font:15px/1.6 system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px">
<h2>需要 token · Token required</h2>
<p>请打开 <code>diff_review.py start</code> 打印出来的完整链接（带 <code>?token=…</code>）。这个页面能让 AI 读你的代码，所以没有 token 不让进。</p>
<p>Open the full link printed by <code>diff_review.py start</code> (it ends with <code>?token=…</code>). This page lets an AI read your code, so it requires the token.</p></body>"""

INDEX_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><title>diff-review</title>
<body style="font:15px/1.6 system-ui,sans-serif;max-width:640px;margin:12vh auto;padding:0 16px">
%s<h2>%s</h2>%s</body>"""

ANOTHER_AGENT = """⚠ 没有推送：另一个 Claude 会话正开着这个仓库的 review（第 %d 轮，用户还没提交）。
   两个 agent 在同一个工作区里改代码，git diff 分不出是谁改的。现在推送的话，你的说明会替换掉它的，
   用户看到的是两边混在一起的改动，提交以后你们俩还会收到同一份 review。
   先把这个情况告诉用户。用户同意由你接管这个 review 的话，加 --take-over 再运行一次 start。
   要让两个 agent 同时干活、各审各的，就让它们各用一个 git worktree。"""


# ----------------------------------------------------------------------------- small helpers

def now():
    return time.time()


def app_dir(xdg_var, fallback):
    return os.path.join(os.environ.get(xdg_var) or os.path.expanduser(fallback), APP)


def private_dir(path):
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def read_text(path):
    with open(path, "rb") as f:
        return f.read().decode("utf-8", "replace")


def write_atomic(path, text):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


def kill_tree(proc):
    """Kill a child that was started with start_new_session=True, and everything it started.

    Such a child leads its own process group, so one signal to the group reaches latexmk
    together with the pdflatex / bibtex it launched."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:  # the whole group has already exited
        pass


def one_line(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def excerpt(text, limit):
    """The start of a long text, cut at a line break when possible."""
    text = str(text).strip()
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    return text[:cut if cut > limit // 2 else limit].rstrip() + "\n…"


def load_token():
    """Per-user secret that every request must carry (stable across rounds and repos)."""
    token = os.environ.get("DIFF_REVIEW_TOKEN", "").strip()
    if token:
        return token
    path = os.path.join(private_dir(app_dir("XDG_CONFIG_HOME", "~/.config")), "token")
    try:
        token = read_text(path).strip()
    except OSError:
        token = ""
    if len(token) < 16:
        token = secrets.token_urlsafe(18)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token + "\n")
    return token


def default_port():
    """A stable port per user and machine, so SSH forwards and bookmarks keep working.

    Each node of a cluster gets its own: reviews on two nodes (say a login node and a compute
    node) need one SSH forward each, and two forwards can't share a local port."""
    if os.environ.get("DIFF_REVIEW_PORT"):
        return int(os.environ["DIFF_REVIEW_PORT"])
    if not is_remote():
        return 20000 + os.getuid() % 20000
    node = "%s/%s" % (os.environ.get("CC_CLUSTER", ""), socket.gethostname().split(".")[0])
    return 20000 + (os.getuid() + zlib.crc32(node.encode("utf-8"))) % 20000


def is_remote():
    return any(os.environ.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "CC_CLUSTER"))


def socket_dir():
    """A node-local directory only this user can enter, for the Unix socket."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base and os.path.isdir(base) and os.access(base, os.W_OK):
        return private_dir(os.path.join(base, APP))
    path = "/tmp/%s-%d" % (APP, os.getuid())
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise SystemExit("refusing to use %s: it is not a directory owned by you" % path)
    os.chmod(path, 0o700)
    return path


def child_env():
    env = dict(os.environ)
    for key in PARENT_SESSION_VARS:
        env.pop(key, None)
    return env


def git(args, cwd, check=True):
    proc = subprocess.run(["git", "-c", "core.quotepath=off"] + list(args), cwd=cwd,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(args), proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout.decode("utf-8", "replace")


def git_ok(args, cwd):
    return subprocess.run(["git"] + list(args), cwd=cwd, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def read_optional(path):
    return read_text(path) if path else None


def read_replies(path):
    if not path:
        return None
    try:
        data = json.loads(read_text(path))
    except ValueError as e:
        raise SystemExit("--replies %s is not valid JSON: %s" % (path, e))
    if not isinstance(data, dict):
        raise SystemExit('--replies must be a JSON object like {"T3": "reply"}')
    return data


# ----------------------------------------------------------------------------- unified diff parsing

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def unquote_c(text):
    """Undo git's C-style quoting of unusual paths: "caf\\303\\251" -> café."""
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return text
    body, out, i = text[1:-1], bytearray(), 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            if re.match(r"[0-7]{3}$", body[i + 1:i + 4]):
                out.append(int(body[i + 1:i + 4], 8))
                i += 4
            else:
                out.extend(bytes([C_ESCAPES[body[i + 1]]]) if body[i + 1] in C_ESCAPES
                           else body[i + 1].encode("utf-8"))
                i += 2
            continue
        out.extend(body[i].encode("utf-8"))
        i += 1
    return out.decode("utf-8", "replace")


def split_quoted(text):
    """(first token, rest) when `text` starts with a C-quoted string, else (None, text)."""
    text = text.lstrip()
    if text.startswith('"'):
        i = 1
        while i < len(text):
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == '"':
                return unquote_c(text[:i + 1]), text[i + 1:]
            i += 1
    return None, text


def marker_path(raw):
    """Path from a '--- x' or '+++ x' line; None for /dev/null."""
    token, _ = split_quoted(raw)
    if token is None:
        token = raw.split("\t", 1)[0].rstrip()  # `diff -u` appends "\t<timestamp>"
    return None if token == "/dev/null" else token


def header_paths(rest):
    """Both paths of a 'diff --git a/x b/y' line, still carrying their a/ and b/ prefixes."""
    first, tail = split_quoted(rest)
    if first is not None:
        second, _ = split_quoted(tail)
        return first, second if second is not None else tail.strip()
    n = len(rest)
    if n % 2 == 1:  # the common case "a/P b/P"
        left, right = rest[:n // 2], rest[n // 2 + 1:]
        if left[2:] == right[2:]:
            return left, right
    k = rest.find(" b/")
    return (rest[:k], rest[k + 1:]) if k > 0 else (rest, rest)


def strip_ab(path):
    return path[2:] if path and path[:2] in ("a/", "b/") else path


def new_file(path=None):
    return {"path": path, "oldPath": None, "status": "M", "binary": False, "untracked": False,
            "hunks": [], "additions": 0, "deletions": 0, "meta": [], "skipped": None}


def parse_patch(text):
    """Parse `git diff` output (or a plain `diff -u` patch) into files -> hunks -> rows.

    A row is [marker, old_line, new_line, text], marker being "+", "-" or " ", plus a
    trailing 1 when that line has no newline at the end of the file."""
    git_style = ("\n" + text).find("\ndiff --git ") >= 0
    files, cur, hunk, last_row, minus = [], None, None, None, None
    rem_old = rem_new = old_no = new_no = 0
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        if hunk is not None and (rem_old > 0 or rem_new > 0):
            tag = line[:1]
            if tag in (" ", "") and rem_old > 0 and rem_new > 0:
                last_row = [" ", old_no, new_no, line[1:]]
                old_no, new_no, rem_old, rem_new = old_no + 1, new_no + 1, rem_old - 1, rem_new - 1
            elif tag == "-" and rem_old > 0:
                last_row = ["-", old_no, None, line[1:]]
                old_no, rem_old = old_no + 1, rem_old - 1
                cur["deletions"] += 1
            elif tag == "+" and rem_new > 0:
                last_row = ["+", None, new_no, line[1:]]
                new_no, rem_new = new_no + 1, rem_new - 1
                cur["additions"] += 1
            elif tag == "\\":
                if last_row is not None and len(last_row) == 4:
                    last_row.append(1)
                continue
            else:
                hunk = None  # malformed hunk; read the line as a header below
            if hunk is not None:
                hunk["rows"].append(last_row)
                continue
        if line.startswith("\\"):
            if last_row is not None and len(last_row) == 4:
                last_row.append(1)
            continue
        m = HUNK_RE.match(line)
        if m and cur is not None:
            old_no, new_no = int(m.group(1)), int(m.group(3))
            rem_old = int(m.group(2)) if m.group(2) is not None else 1
            rem_new = int(m.group(4)) if m.group(4) is not None else 1
            hunk = {"header": line, "oldStart": old_no, "oldLen": rem_old,
                    "newStart": new_no, "newLen": rem_new, "rows": []}
            cur["hunks"].append(hunk)
            last_row = None
            continue
        hunk = None
        if line.startswith("diff --git "):
            old, new = header_paths(line[11:])
            cur = new_file(strip_ab(new))
            cur["oldPath"], cur["_header"] = strip_ab(old), True
            files.append(cur)
            minus = None
            continue
        if line.startswith("--- "):
            minus = line[4:]
            continue
        if line.startswith("+++ ") and minus is not None:
            old, new = marker_path(minus), marker_path(line[4:])
            if git_style:
                old, new = strip_ab(old), strip_ab(new)
            if cur is None or cur["hunks"] or not cur.get("_header") or cur.get("_markers"):
                cur = new_file()
                files.append(cur)
            cur["_markers"] = True
            if old is None:
                cur["status"], cur["path"] = "A", new
            elif new is None:
                cur["status"], cur["path"] = "D", old
            else:
                cur["path"], cur["oldPath"] = new, old
            minus = None
            continue
        if cur is None:
            continue
        if line.startswith("new file mode"):
            cur["status"] = "A"
        elif line.startswith("deleted file mode"):
            cur["status"] = "D"
        elif line.startswith("rename from "):
            cur["status"], cur["oldPath"] = "R", unquote_c(line[12:])
        elif line.startswith("rename to "):
            cur["status"], cur["path"] = "R", unquote_c(line[10:])
        elif line.startswith("copy from "):
            cur["status"], cur["oldPath"] = "C", unquote_c(line[10:])
        elif line.startswith("copy to "):
            cur["status"], cur["path"] = "C", unquote_c(line[8:])
        elif line.startswith(("old mode", "new mode", "similarity index", "dissimilarity index")):
            cur["meta"].append(line)
        elif line.startswith(("Binary files", "GIT binary patch")):
            cur["binary"] = True
    for f in files:
        f.pop("_header", None)
        f.pop("_markers", None)
        if not git_style:
            tidy_plain_paths(f)
        if f["status"] not in ("R", "C"):
            f["oldPath"] = None
    return [f for f in files if f["path"]]


def tidy_plain_paths(f):
    """`diff -ruN old/ new/` names files old/x and new/x: show them as x."""
    old, new = f.get("oldPath"), f["path"]
    tail = lambda p: p.split("/", 1)[1] if p and "/" in p else p  # noqa: E731
    if old and new and old != new and tail(old) == tail(new):
        f["path"] = tail(new)
    hunks = f["hunks"]
    if len(hunks) == 1 and hunks[0]["oldLen"] == 0 and hunks[0]["oldStart"] == 0:
        f["status"] = "A"
    elif len(hunks) == 1 and hunks[0]["newLen"] == 0 and hunks[0]["newStart"] == 0:
        f["status"] = "D"


def flat_rows(f):
    return [row for h in f["hunks"] for row in h["rows"]]


def count_files(top, limit):
    n = 0
    for _dir, _subdirs, names in os.walk(top):
        n += len(names)
        if n >= limit:
            break
    return n


# ----------------------------------------------------------------------------- the repository

class Repo:
    """Where the diff comes from: a git work tree (the default), a patch file, or two plain folders."""

    def __init__(self, path=None, base=None, patch=None, untracked=True, excludes=(), against=None):
        start = os.path.abspath(os.path.expanduser(path or "."))
        if os.path.isfile(start):
            start = os.path.dirname(start)
        self.patch = os.path.abspath(os.path.expanduser(patch)) if patch else None
        self.against = os.path.abspath(os.path.expanduser(against)) if against else None
        self.root, self.git_dir = start, None
        if self.against:  # two plain folders: `start` is the new copy as it is, git plays no part
            self.check_folders(base)
        else:
            try:
                self.root = git(["rev-parse", "--show-toplevel"], start).strip()
                self.git_dir = git(["rev-parse", "--absolute-git-dir"], start).strip()
            except (RuntimeError, OSError):
                if not self.patch:
                    raise SystemExit(NOT_A_REPO % start)
        self.name = os.path.basename(self.root.rstrip(os.sep)) or self.root
        self.untracked = untracked
        self.excludes = [e for e in excludes or () if e]
        self.set_base(base)

    def check_folders(self, base):
        if self.patch or base:
            raise SystemExit("--against compares two folders; it cannot be combined with --patch or --base.")
        for folder in (self.against, self.root):
            if not os.path.isdir(folder):
                raise SystemExit("%s is not a folder (--against compares --repo with an older copy of it)." % folder)
        if os.path.realpath(self.against) == os.path.realpath(self.root):
            raise SystemExit("--repo and --against are the same folder: %s" % self.root)

    def key(self):
        if self.against:  # the pair: the same folder compared with another old copy is another review
            ident = "%s\n%s" % (self.against, self.root)
        else:
            ident = self.patch or self.git_dir
        slug = re.sub(r"[^A-Za-z0-9_.-]", "_", self.name)[:20]
        return "%s-%s" % (slug, hashlib.sha1(ident.encode("utf-8")).hexdigest()[:10])

    def set_base(self, base):
        self.base = (base or "").strip()
        self.range = ".." in self.base
        if self.patch or not self.git_dir:
            self.base_ref = None
        elif self.base:
            self.base_ref = self.base
        elif git_ok(["rev-parse", "--verify", "-q", "HEAD"], self.root):
            self.base_ref = "HEAD"
        else:
            self.base_ref = EMPTY_TREE  # a repo without commits: everything is new

    def describe(self):
        d = {"name": self.name, "root": self.root, "host": socket.gethostname(), "patch": self.patch,
             "against": self.against, "isGit": bool(self.git_dir), "base": self.base or "HEAD", "range": self.range,
             "editable": not bool(self.patch) and not self.range,
             "emptyBase": self.base_ref == EMPTY_TREE, "branch": None, "baseSha": None}
        if self.git_dir and not self.patch:
            d["branch"] = git(["symbolic-ref", "--short", "-q", "HEAD"], self.root, check=False).strip() or "detached HEAD"
            if not self.range and self.base_ref != EMPTY_TREE:
                d["baseSha"] = git(["rev-parse", "--short", self.base_ref], self.root, check=False).strip() or None
        return d

    def load(self):
        """The current diff as (files, skipped)."""
        skipped = []
        if self.against:
            files = self.folder_diff(skipped)
        elif self.patch:
            files = parse_patch(read_text(self.patch))
        else:
            files = parse_patch(git(["diff", "--no-color", "--no-ext-diff", "-M", "--src-prefix=a/",
                                     "--dst-prefix=b/", self.base_ref, "--"], self.root))
        if self.git_dir and not self.patch and not self.range and self.untracked:
            paths, skipped = self.untracked_paths()
            files.extend(self.untracked_file(p) for p in paths)
        if self.excludes:
            kept = []
            for f in files:
                name = os.path.basename(f["path"])
                if any(fnmatch.fnmatch(f["path"], g) or fnmatch.fnmatch(name, g) for g in self.excludes):
                    skipped.append({"path": f["path"], "code": "excluded"})
                else:
                    kept.append(f)
            files = kept
        files.sort(key=lambda f: f["path"])
        for f in files:
            sig = json.dumps([f["status"], f["oldPath"], f["binary"], f["skipped"], f["hunks"]])
            f["hash"] = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]
        return files, skipped

    def untracked_paths(self):
        out = git(["ls-files", "--others", "--exclude-standard", "--directory", "--no-empty-directory", "-z"], self.root)
        paths, skipped = [], []
        for entry in filter(None, out.split("\0")):
            if not entry.endswith("/"):
                paths.append(entry)
                continue
            if count_files(os.path.join(self.root, entry), MAX_UNTRACKED_DIR_FILES + 1) > MAX_UNTRACKED_DIR_FILES:
                skipped.append({"path": entry, "code": "big-dir", "n": MAX_UNTRACKED_DIR_FILES})
                continue
            inner = git(["ls-files", "--others", "--exclude-standard", "-z", "--", entry], self.root)
            paths.extend(p for p in inner.split("\0") if p)
        if len(paths) > MAX_UNTRACKED_FILES:
            extra = paths[MAX_UNTRACKED_FILES:]
            skipped.append({"path": "", "code": "too-many", "n": len(extra), "example": extra[0]})
            paths = paths[:MAX_UNTRACKED_FILES]
        return paths, skipped

    def untracked_file(self, rel):
        f = self.one_sided_file(rel, os.path.join(self.root, rel), "+")
        f["untracked"] = True
        return f

    @staticmethod
    def one_sided_file(rel, full, sign):
        """A file that exists on one side only, as a diff: every line added (sign "+") or removed ("-")."""
        f = new_file(rel)
        f["status"] = "A" if sign == "+" else "D"
        try:
            if os.path.islink(full):
                data = os.readlink(full).encode("utf-8")
                f["meta"].append("symlink")
            else:
                size = os.path.getsize(full)
                if size > MAX_TEXT_BYTES:
                    f["skipped"] = {"code": "too-large", "mb": round(size / 1048576.0, 1)}
                    return f
                with open(full, "rb") as fh:
                    data = fh.read()
        except OSError as e:
            f["skipped"] = {"code": "unreadable", "detail": str(e.strerror or e)}
            return f
        if b"\0" in data[:8192]:
            f["binary"] = True
            return f
        text = data.decode("utf-8", "replace")
        lines = text.split("\n")
        if text.endswith("\n"):
            lines.pop()
        if sign == "+":
            rows = [["+", None, i + 1, line] for i, line in enumerate(lines)]
            hunk = {"header": "@@ -0,0 +1,%d @@" % len(rows), "oldStart": 0, "oldLen": 0, "newStart": 1, "newLen": len(rows)}
            f["additions"] = len(rows)
        else:
            rows = [["-", i + 1, None, line] for i, line in enumerate(lines)]
            hunk = {"header": "@@ -1,%d +0,0 @@" % len(rows), "oldStart": 1, "oldLen": len(rows), "newStart": 0, "newLen": 0}
            f["deletions"] = len(rows)
        if rows and not text.endswith("\n"):
            rows[-1].append(1)
        if rows:
            f["hunks"] = [dict(hunk, rows=rows)]
        return f

    # -- two plain folders (--against): old copy = self.against, new copy = self.root

    def folder_diff(self, skipped):
        """What differs between the two folders, as diff files. Entries left out go to `skipped`.

        Python finds which files differ. git then diffs each pair that changed, so the hunks look
        the same as in a git review; files that exist on one side only need no git."""
        old_files = set(self.folder_files(self.against, self.root, "old", skipped))
        new_files = set(self.folder_files(self.root, self.against, "new", skipped))
        in_both = sorted(old_files & new_files)
        with concurrent.futures.ThreadPoolExecutor(8) as pool:  # mostly waiting: on the file system, on git
            unchanged = pool.map(self.same_in_both, in_both)
            changed = [rel for rel, same in zip(in_both, unchanged) if not same]
            files = list(pool.map(self.changed_file, changed))
        files += [self.one_sided_file(rel, os.path.join(self.root, rel), "+") for rel in sorted(new_files - old_files)]
        files += [self.one_sided_file(rel, os.path.join(self.against, rel), "-") for rel in sorted(old_files - new_files)]
        return files

    def folder_files(self, top, other, side, skipped):
        """Relative paths of the files under `top` that take part in the comparison.

        Left out: junk (.git, __pycache__, *.pyc), --exclude'd folders, the other copy when it sits
        inside this one, and big folders that the other copy doesn't have at all."""
        found = []
        for here, dirs, names in os.walk(top):
            prefix = "" if here == top else os.path.relpath(here, top).replace(os.sep, "/") + "/"
            for name in list(dirs):
                rel, full = prefix + name + "/", os.path.join(here, name)
                if name in FOLDER_JUNK_DIRS or full == other:
                    dirs.remove(name)
                elif any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(name, g) for g in self.excludes):
                    dirs.remove(name)
                    if not any(s["path"] == rel for s in skipped):  # the same folder may exist on both sides
                        skipped.append({"path": rel, "code": "excluded"})
                elif not os.path.isdir(os.path.join(other, rel)) and \
                        count_files(full, MAX_UNTRACKED_DIR_FILES + 1) > MAX_UNTRACKED_DIR_FILES:
                    dirs.remove(name)
                    skipped.append({"path": rel, "code": "big-dir", "n": MAX_UNTRACKED_DIR_FILES, "side": side})
            found += [prefix + name for name in names if not name.endswith(".pyc")]
        return found

    def same_in_both(self, rel):
        old, new = os.path.join(self.against, rel), os.path.join(self.root, rel)
        if os.path.islink(old) or os.path.islink(new):
            return os.path.islink(old) and os.path.islink(new) and os.readlink(old) == os.readlink(new)
        try:
            # Compare the bytes, so that no change is ever missed. The exception: files too big to be
            # shown anyway count as equal when size and modification time match, without reading them.
            return filecmp.cmp(old, new, shallow=os.path.getsize(new) > MAX_TEXT_BYTES)
        except OSError:
            return False

    def changed_file(self, rel):
        """The diff of one file that exists in both folders with different content."""
        old, new = os.path.join(self.against, rel), os.path.join(self.root, rel)
        f = new_file(rel)
        try:
            size = max(os.lstat(old).st_size, os.lstat(new).st_size)
        except OSError as e:
            f["skipped"] = {"code": "unreadable", "detail": str(e.strerror or e)}
            return f
        if size > MAX_TEXT_BYTES:  # git would read both files into memory whole
            f["skipped"] = {"code": "too-large", "mb": round(size / 1048576.0, 1)}
            return f
        # exit status 1 only says "they differ"; a real failure leaves no diff and shows as unreadable below
        parsed = parse_patch(git(["diff", "--no-index", "--no-color", "--no-ext-diff", "--src-prefix=a/",
                                  "--dst-prefix=b/", "--", old, new], self.root, check=False))
        if not parsed:
            f["skipped"] = {"code": "unreadable", "detail": "git diff --no-index gave no diff"}
            return f
        f = parsed[0]
        f["path"], f["oldPath"], f["status"] = rel, None, "M"  # git names both sides by their full paths
        return f


def cache_root():
    """Holds one state dir per review, named by its key."""
    return app_dir("XDG_CACHE_HOME", "~/.cache")


def state_dir(repo):
    return private_dir(os.path.join(cache_root(), repo.key()))


# ----------------------------------------------------------------------------- author notes

def parse_notes(markdown, paths):
    """Split the author's notes into an overall summary and per-file notes.

    A '## <path>' heading naming a changed file starts that file's note; everything
    else (other headings included) belongs to the summary."""
    summary, per_file, current = [], {}, None
    for line in (markdown or "").splitlines():
        m = re.match(r"^#{2,3}\s+(.+?)\s*#*\s*$", line)
        if m:
            current = match_path(m.group(1).strip().strip("`*_").strip(), paths)
            if current:
                per_file.setdefault(current, [])
                continue
        (per_file[current] if current else summary).append(line)
    notes = {p: "\n".join(v).strip() for p, v in per_file.items()}
    return {"summary": "\n".join(summary).strip(), "files": {p: v for p, v in notes.items() if v}}


def match_path(name, paths):
    if name in paths:
        return name
    hits = [p for p in paths if p.endswith("/" + name) or name.endswith("/" + p)]
    return hits[0] if len(hits) == 1 else None


# ----------------------------------------------------------------------------- persistent state

class Store:
    """Threads, verdicts and rounds of one repo's review, kept in a JSON file."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.dirty = False
        try:
            data = json.loads(read_text(path))
        except (OSError, ValueError):
            data = {}
        defaults = {"version": 0, "round": 1, "rounds": {}, "threads": {}, "annotations": {},
                    "verdicts": {}, "edits": {}, "deleted": {}, "next": {},
                    "settings": {"model": "", "lang": "zh", "effort": ""}}
        for key, value in defaults.items():
            data.setdefault(key, value)
        for key, value in defaults["settings"].items():
            data["settings"].setdefault(key, value)
        self.data = data

    def bump(self, obj=None):
        """Advance the version (clients poll for changes since a version)."""
        self.data["version"] += 1
        if obj is not None:
            obj["v"] = self.data["version"]
        self.dirty = True
        return self.data["version"]

    def new_id(self, prefix):
        n = self.data["next"].get(prefix, 1)
        self.data["next"][prefix] = n + 1
        return "%s%d" % (prefix, n)

    def delete(self, kind, item_id):
        if self.data[kind].pop(item_id, None) is not None:
            self.data["deleted"][item_id] = self.bump()

    def save(self, force=False):
        with self.lock:
            if self.dirty or force:
                write_atomic(self.path, json.dumps(self.data, ensure_ascii=False))
                self.dirty = False


# ----------------------------------------------------------------------------- the explainer (claude -p)

PERSONA = """You are the explainer inside a diff-review web UI. A developer is reviewing a change \
that an AI coding agent made to the repository in the current working directory. They want to \
truly understand it before accepting it, and they send code back for a rewrite when it is too \
convoluted to understand.

How to answer:
- Write in {lang}: the reviewer picked it with the UI's language switch, so it overrides any other \
language preference (for example one in CLAUDE.md). Keep code identifiers as they are.
- Open with a direct one- or two-sentence answer, then give the details. Prefer short paragraphs, \
bullet lists and small code snippets. No filler, and don't restate the diff.
- Explain what the code does, why it is (probably) written this way (use the author's notes when \
they help), and how it fits into the rest of the codebase. Read, Grep and Glob files in the \
repository whenever that makes your answer more accurate; you have read-only access.
- Refer to lines as L123 (new version) or "old L45" (removed lines), and to other code as path/to/file.py:123.
- Be candid. If the code is convoluted, over-engineered, buggy, or inconsistent with the rest of \
the codebase, say so plainly and sketch a simpler alternative. Don't defend code just because it exists.
- You cannot edit files or run commands, so never say you changed anything."""

DIFF_LEGEND = "Columns: old line | new line | marker (+ added, - removed, blank = unchanged) | code"

OVERVIEW_TASK = """# Task: a guided tour of this change
Write it in {lang}, scannable, with file paths and L-numbers so the reviewer can jump there:
1. One or two sentences: what the change does and why.
2. Suggested reading order: the files / functions to read, in order; for each, what changed, why, \
and how it connects to the previous step.
3. What deserves the closest scrutiny (subtle behavior changes, risky logic, missing tests).
4. Anything that looks convoluted, redundant or inconsistent with the codebase, with a simpler alternative."""

ANNOTATE_TASK = """# Task: line-by-line walkthrough of rows r{a}-r{b}
The reviewer finds these rows hard to follow. Walk them through.
- Split the rows into consecutive groups, each one logical step (usually 1-6 rows). For each group \
write 1-3 sentences in {lang}: what it does and why. When added (+) rows replace removed (-) rows, \
say what changed and why.
- Cover every added and removed row, but fold blank lines, imports and other trivial rows into a neighbouring \
group instead of giving them their own note. Unchanged rows only need a note when they matter.
- Groups must not overlap and must stay within r{a}-r{b}. Read other files if you need context.
Reply with ONLY a JSON array in a ```json fence, nothing before or after it:
```json
[{{"from": "r{a}", "to": "r{a}", "note": "..."}}]
```"""

LOOKUP_TASK = """# Task: explain the selected piece from the ground up
The reviewer selected {what}

They want a short, plain explanation of what it means. They may have forgotten even the basics, such \
as what a parameter stands for, what a function call does or what each symbol in a formula means, so \
explain it in a way that someone who remembers none of the surrounding code can follow:
- Start with one plain sentence: what it is (a parameter, a variable, a function call, a formula, a \
condition, ...) and what it is for here.
- Don't explain it in terms of other names the reviewer may not know either. Whenever you mention \
another variable, function or symbol, say in a few words what it is, e.g. "lr (the learning rate: how \
big a step each update takes)".
- A variable or parameter: where its value comes from (where it is defined or passed in, its default, \
a typical range, its units, or the shape of an array or tensor) and what changes when it gets bigger or smaller.
- A function or method call: what goes in and what comes out, and what any non-obvious argument means \
(e.g. dim=-1).
- A formula: say in words what it computes, go through its symbols one by one, then give the intuition. \
If it isn't obvious, add a tiny worked example with small numbers.
- A few lines of code: walk through them step by step.
- Look things up in the repository (Grep for where a name is defined, Read its docstring or config) \
instead of guessing. If you can't find out, say so.
- Keep it short: about 3-8 sentences or a short list, no headings, everyday words, and define any \
technical term you can't avoid. This is a quick lookup, not a review: point out a problem only if it \
matters for understanding."""

LOOKUP_FOLLOW_UP = """(This thread started when the reviewer selected “{text}” to get a plain explanation of \
it. Keep answering from the ground up: briefly, in everyday words, saying what every name or symbol you \
mention is.)"""


def row_line(row, rid=None):
    mark, old, new, text = row[0], row[1], row[2], row[3]
    prefix = "" if rid is None else "r%-4d " % rid
    return "%s%5s %5s %s | %s" % (prefix, "" if old is None else old, "" if new is None else new, mark, text)


def diff_text(f, focus=None, budget=FILE_DIFF_BUDGET, ids=False):
    """A file's diff as numbered text; when too long, only the hunks near `focus` rows."""
    chunks, idx = [], 0
    for h in f["hunks"]:
        body = [row_line(r, idx + k if ids else None) for k, r in enumerate(h["rows"])]
        chunks.append((idx, idx + len(h["rows"]) - 1, "\n".join([h["header"]] + body)))
        idx += len(h["rows"])
    text = "\n".join(c[2] for c in chunks)
    if len(text) <= budget:
        return text
    if focus is not None:
        a, b = focus
        text = "\n".join(c[2] for c in chunks if c[1] >= a - 150 and c[0] <= b + 150)
    return text[:budget] + "\n... (diff truncated; Read the file for the rest)"


def describe_tool(block, root):
    """What the explainer looked at, as {tool, arg, where}; the UI words it in the reader's language."""
    name, args = block.get("name") or "tool", block.get("input") or {}

    def rel(p):
        p = str(p or "")
        return os.path.relpath(p, root) if p.startswith(root + os.sep) else p

    if name in ("Read", "read_file", "view_file"):
        return {"tool": "read", "arg": rel(args.get("file_path") or args.get("Path") or args.get("AbsolutePath"))}
    if name in ("Grep", "grep_search"):
        where = args.get("path") or args.get("SearchPath")
        return {"tool": "grep", "arg": str(args.get("pattern") or args.get("Query") or ""),
                "where": rel(where) if where else ""}
    if name in ("Glob", "find_by_name", "list_dir"):
        return {"tool": "glob", "arg": str(args.get("pattern") or args.get("Pattern") or rel(args.get("DirectoryPath")))}
    return {"tool": name, "arg": ""}


def find_claude(explicit=None):
    """Locate a working Claude Code CLI; returns (path, version) or (None, "")."""
    candidates = [explicit, os.environ.get("DIFF_REVIEW_CLAUDE"), os.environ.get("VISUAL_REPORT_CLAUDE"),
                  os.environ.get("CLAUDE_CODE_EXECPATH"), shutil.which("claude"), "~/.local/bin/claude",
                  "~/.claude/local/claude", "~/.npm-global/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
    seen = set()
    for cand in candidates:
        if not cand:
            continue
        path = os.path.expanduser(cand)
        if path in seen or not (os.path.isfile(path) and os.access(path, os.X_OK)):
            continue
        seen.add(path)
        try:
            out = subprocess.run([path, "--version"], env=child_env(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=60).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            continue
        if "claude code" in out.lower():
            return path, out.strip()
    return None, ""


def find_agy(explicit=None):
    """Locate a working Antigravity CLI (agy); returns (path, help_text) or (None, "")."""
    candidates = [explicit, os.environ.get("DIFF_REVIEW_AGY"), os.environ.get("VISUAL_REPORT_AGY"),
                  os.environ.get("AGY_BIN"), shutil.which("agy"), "~/.gemini/bin/agy",
                  "~/.local/bin/agy", "/opt/homebrew/bin/agy", "/usr/local/bin/agy"]
    seen = set()
    for cand in candidates:
        if not cand:
            continue
        path = os.path.expanduser(cand)
        if path in seen or not (os.path.isfile(path) and os.access(path, os.X_OK)):
            continue
        seen.add(path)
        try:
            out = subprocess.run([path, "--help"], env=child_env(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=20).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            continue
        if "--print" in out and "--output-format" in out:
            return path, out
    return None, ""


def parse_agy_models(text):
    """Parse `agy models` into (grouped_models, raw_labels, auth_needed)."""
    clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text or "")
    if "please sign in" in clean.lower():
        return [], {}, True
    raw_labels, groups, order = {}, {}, []
    for raw_line in clean.splitlines():
        line = raw_line.split("\r")[-1].strip()
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\t+|\s{2,})(.+?)\s*$", line)
        if not m:
            continue
        mid, label = m.group(1), m.group(2)
        raw_labels[mid] = label
        em = re.match(r"^(.+)-(low|medium|high|xhigh)$", mid)
        if em:
            base, eff = em.group(1), em.group(2)
            base_label = re.sub(r"\s*\((?:Low|Medium|High|XHigh)\)\s*$", "", label, flags=re.I)
            if base not in groups:
                groups[base] = {"id": base, "label": base_label, "default": mid, "variants": {}}
                order.append(base)
            groups[base]["variants"][eff] = mid
        else:
            if mid not in groups:
                groups[mid] = {"id": mid, "label": label, "default": mid, "variants": {}}
                order.append(mid)
    return [groups[k] for k in order], raw_labels, False


def output_lines(proc, give_up):
    """The lines a child process writes to stdout as they come, until it closes stdout or give_up()
    turns true (checked every second). A plain readline() loop could wait forever: on a run that
    hangs, or on a grandchild that still holds the pipe after the run was killed."""
    fd, rest = proc.stdout.fileno(), b""
    while not give_up():
        if not select.select([fd], [], [], 1.0)[0]:
            continue
        chunk = os.read(fd, 65536)
        lines = (rest + chunk).split(b"\n")
        rest = lines.pop()
        for line in lines:
            yield line
        if not chunk:  # end of output
            if rest:
                yield rest
            return


class Job:
    def __init__(self, kind, item_id, msg_id, prompt, settings):
        self.kind, self.item_id, self.msg_id, self.prompt = kind, item_id, msg_id, prompt
        self.settings = dict(settings)
        self.key = "%s:%s" % (item_id, msg_id or "")


class Explainer:
    """Answers questions about the diff with `agy -p` (Antigravity / Gemini) or `claude -p`, read-only in the repo."""

    def __init__(self, app, explicit_claude=None, explicit_agy=None, backend=None):
        self.app = app
        self.lock = threading.Lock()
        self.slots = threading.Semaphore(MAX_PARALLEL_JOBS)
        self.running, self.cancelled = {}, set()
        self.active = 0
        self.preferred_backend = backend or detect_caller_backend()
        # Until a CLI has been probed it counts as unavailable, with this as the reason.
        self.checking = app.tr("还在检查 agy / claude 命令行工具，查完页面会自己刷新",
                               "still checking for the agy / claude command-line tools; this page refreshes itself when that is done")
        self.claude_bin, self.claude_version, self.claude_caps, self.claude_error = None, "", {}, self.checking
        self.agy_bin, self.agy_caps, self.agy_error = None, {}, self.checking
        self.agy_models = list(AGY_FALLBACK_MODELS)
        self.agy_labels = {}
        self.error, self.error_code = self.checking, "detecting"
        self.detected = threading.Event()  # set once both CLIs have been probed
        self._load_cached_agy_models()
        # The probes run beside start-up, not in it. On a busy login node `claude --version` can hang for
        # a minute, and the server has to be up, and `start` back with the link, long before that.
        threading.Thread(target=self._detect, args=(explicit_agy, explicit_claude), daemon=True).start()

    def _detect(self, explicit_agy, explicit_claude):
        try:
            self._detect_agy(explicit_agy)
        except Exception as e:  # whatever happens, the page must not say "still checking" for good
            self.agy_error = "agy probe failed: %s" % e
        self._update_summary_error(probing=True)  # agy alone is enough to answer questions
        try:
            self._detect_claude(explicit_claude)
        except Exception as e:
            self.claude_error = "claude probe failed: %s" % e
        self._update_summary_error()
        self.detected.set()
        self._refresh_agy_models()

    def _agy_cache_path(self):
        return os.path.join(cache_root(), "agy-models.json")

    def _load_cached_agy_models(self):
        try:
            cached = json.loads(read_text(self._agy_cache_path()))
            if cached.get("models"):
                self.agy_models = cached["models"]
                self.agy_labels = cached.get("labels") or {}
        except (OSError, ValueError):
            pass

    def _detect_agy(self, explicit=None):
        path, help_text = find_agy(explicit)
        self.agy_bin = path
        if not path:
            self.agy_error = "no working agy CLI found"
            return
        for flag in ("--disable-slash-commands", "--sandbox", "--effort", "--model"):
            self.agy_caps[flag] = flag in help_text
        self.agy_error = None

    def _refresh_agy_models(self):
        if not self.agy_bin:
            return
        try:
            out = subprocess.run([self.agy_bin, "models"], env=child_env(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=25).stdout.decode("utf-8", "replace")
            models, labels, auth_needed = parse_agy_models(out)
            if auth_needed:
                self.agy_error = "agy not signed in (run `agy` in a terminal to sign in)"
                self._update_summary_error()
                return
            if models:
                with self.lock:
                    self.agy_models = models
                    self.agy_labels = labels
                try:
                    write_atomic(self._agy_cache_path(), json.dumps({"models": models, "labels": labels, "at": now()}))
                except OSError:
                    pass
            if self.agy_error and "sign in" in self.agy_error:
                self.agy_error = None
                self._update_summary_error()
        except (OSError, subprocess.SubprocessError):
            pass

    def _detect_claude(self, explicit=None):
        self.claude_bin, self.claude_version = find_claude(explicit)
        if not self.claude_bin:
            self.claude_error = "no working claude CLI found (pass --claude /path/to/claude or set DIFF_REVIEW_CLAUDE)"
            return
        try:
            help_text = subprocess.run([self.claude_bin, "--help"], env=child_env(), stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, timeout=60).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError) as e:
            self.claude_error = "claude --help failed: %s" % e
            return
        for flag in ("--include-partial-messages", "--tools", "--disallowedTools", "--no-session-persistence",
                     "--strict-mcp-config", "--settings", "--effort"):
            self.claude_caps[flag] = flag in help_text
        self.claude_caps["dontAsk"] = "dontAsk" in help_text
        # A settings file (not inline JSON) works with every CLI version that has --settings.
        self.settings_file = os.path.join(self.app.state_dir, "explainer-settings.json")
        write_atomic(self.settings_file, json.dumps({"disableAllHooks": True}))
        self.claude_error = None

    def _update_summary_error(self, probing=False):
        if self.ready():
            self.error, self.error_code = None, None
        elif probing:
            self.error, self.error_code = self.checking, "detecting"
        else:
            self.error_code = "no-ai"
            self.error = "; ".join(e for e in (self.agy_error, self.claude_error) if e) or "no working agy or claude CLI found"

    def backend_ready(self, name):
        if name == "agy":
            return bool(self.agy_bin) and not self.agy_error
        if name == "claude":
            return bool(self.claude_bin) and not self.claude_error
        return False

    def ready(self):
        return self.backend_ready("agy") or self.backend_ready("claude")

    def default_backend(self):
        for cand in (self.preferred_backend, "agy", "claude"):
            if cand and self.backend_ready(cand):
                return cand
        return self.preferred_backend or ("agy" if self.agy_bin else "claude")

    def model_groups(self):
        with self.lock:
            agy_models = list(self.agy_models)
        zh = self.app.store.data["settings"].get("lang") != "en"
        groups = []
        if self.backend_ready("agy"):
            opts = [["agy:", "Antigravity 默认" if zh else "Antigravity default"]] + [
                ["agy:" + m["id"], m["label"]] for m in agy_models]
            groups.append({"backend": "agy", "label": "Antigravity (Gemini)", "options": opts})
        if self.backend_ready("claude"):
            groups.append({"backend": "claude", "label": "Claude Code",
                           "options": list(CLAUDE_MODEL_OPTIONS_ZH if zh else CLAUDE_MODEL_OPTIONS_EN)})
        if self.default_backend() == "claude" and len(groups) == 2:
            groups.reverse()
        return groups

    def describe(self):
        default_b = self.default_backend()
        with self.lock:
            labels = dict(self.agy_labels)
            for m in self.agy_models:
                labels.setdefault(m["id"], m["label"])
        ver_parts = []
        if self.backend_ready("agy"):
            ver_parts.append("Antigravity (agy)")
        if self.backend_ready("claude"):
            ver_parts.append(self.claude_version or "Claude Code")
        return {
            "available": self.ready(),
            "probing": not self.detected.is_set(),  # the page reloads its data once /api/state says this is over
            "bin": self.agy_bin if default_b == "agy" else self.claude_bin,
            "version": " · ".join(ver_parts) if ver_parts else "",
            "backend": default_b,
            "backends": {
                "agy": {"available": self.backend_ready("agy"), "error": self.agy_error},
                "claude": {"available": self.backend_ready("claude"), "version": self.claude_version, "error": self.claude_error},
            },
            "models": self.model_groups(),
            "modelLabels": labels,
            "error": self.error,
            "errorCode": self.error_code,
        }

    def resolve_target(self, settings):
        spec = str(settings.get("model") or "").strip()
        effort = str(settings.get("effort") or "").strip() or None
        backend, raw = None, spec
        with self.lock:
            agy_models = list(self.agy_models)
            agy_labels = dict(self.agy_labels)
        if spec.startswith("agy:"):
            backend, raw = "agy", spec[4:]
        elif spec.startswith("claude:"):
            backend, raw = "claude", spec[7:]
        elif spec:
            agy_ids = {m["id"] for m in agy_models} | set(agy_labels)
            if spec in agy_ids or spec.startswith(("gemini", "gpt-oss")):
                backend = "agy"
            elif spec in CLAUDE_SHORTS or spec.startswith("claude"):
                backend = "claude" if self.backend_ready("claude") else ("agy" if spec in agy_ids else "claude")
        if not backend:
            backend = self.default_backend()
        if backend == "agy" and raw:
            for m in agy_models:
                if raw == m["id"]:
                    variants = m.get("variants") or {}
                    if effort and variants:
                        if effort in variants:
                            raw = variants[effort]
                        elif effort == "max":
                            raw = variants.get("xhigh") or variants.get("high") or m["default"]
                        else:
                            raw = m["default"]
                    else:
                        raw = m["default"]
                    break
        return backend, raw or None, effort

    def command_claude(self, model, effort):
        caps = self.claude_caps
        cmd = [self.claude_bin, "-p", "--output-format", "stream-json", "--verbose"]
        if caps.get("--include-partial-messages"):
            cmd.append("--include-partial-messages")
        if caps.get("--tools"):
            cmd += ["--tools", EXPLAINER_TOOLS]
        if caps.get("--disallowedTools"):
            cmd += ["--disallowedTools", DENIED_TOOLS]
        if caps.get("dontAsk"):  # anything not allowed by default (e.g. reading outside the repo) is denied
            cmd += ["--permission-mode", "dontAsk"]
        if caps.get("--no-session-persistence"):
            cmd.append("--no-session-persistence")
        if caps.get("--strict-mcp-config"):
            cmd.append("--strict-mcp-config")
        if caps.get("--settings"):
            cmd += ["--settings", self.settings_file]
        if model:
            cmd += ["--model", model]
        if effort and caps.get("--effort"):
            cmd += ["--effort", effort]
        return cmd

    def command_agy(self, prompt, model, effort):
        caps = self.agy_caps
        cmd = [self.agy_bin, "--output-format", "stream-json"]
        if caps.get("--disable-slash-commands"):
            cmd.append("--disable-slash-commands")
        if caps.get("--sandbox"):
            cmd.append("--sandbox")
        if model and caps.get("--model"):
            cmd += ["--model", model]
        if effort and caps.get("--effort"):
            cmd += ["--effort", effort]
        cmd += ["--print", prompt]
        return cmd

    def submit(self, job):
        threading.Thread(target=self._run, args=(job,), daemon=True).start()

    def cancel(self, key):
        with self.lock:
            self.cancelled.add(key)
            proc = self.running.get(key)
        if proc is not None:
            self._kill(proc)

    def was_cancelled(self, job):
        with self.lock:
            return job.key in self.cancelled

    def stop_all(self):
        with self.lock:
            procs = list(self.running.values())
        for proc in procs:
            self._kill(proc)
        deadline = now() + 5
        for proc in procs:  # one that ignores SIGTERM would outlive the server
            try:
                proc.wait(max(0.1, deadline - now()))
            except subprocess.TimeoutExpired:
                self._kill(proc, signal.SIGKILL)

    @staticmethod
    def _kill(proc, sig=signal.SIGTERM):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            try:
                proc.send_signal(sig)
            except OSError:
                pass

    def _stop(self, proc):
        """Make sure a run has ended: SIGTERM, then SIGKILL if it is still there 5 s later."""
        if proc.poll() is not None:
            return
        self._kill(proc)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            self._kill(proc, signal.SIGKILL)
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                pass  # stuck in the kernel (a hung file system, say): nothing more we can do

    def _run(self, job):
        with self.slots:
            with self.lock:
                skip = job.key in self.cancelled
                if skip:
                    self.cancelled.discard(job.key)
                else:
                    self.active += 1
            if skip:
                self.app.job_done(job, None, None, cancelled=True)
                return
            try:
                self._exec(job)
            except Exception as e:  # never leave a message stuck in "pending"
                traceback.print_exc()
                self.app.job_done(job, None, self.app.tr("explainer 出错：%s", "explainer error: %s") % e)
            finally:
                with self.lock:
                    self.active -= 1
                    self.running.pop(job.key, None)
                    self.cancelled.discard(job.key)

    def _exec(self, job):
        backend, model, effort = self.resolve_target(job.settings)
        if not self.backend_ready(backend):
            err = self.agy_error if backend == "agy" else self.claude_error
            self.app.job_done(job, None, err or self.error or "explainer backend unavailable")
            return
        if backend == "agy":
            return self._exec_agy(job, model, effort)
        return self._exec_claude(job, model, effort)

    def _exec_agy(self, job, model, effort):
        proc = subprocess.Popen(self.command_agy(job.prompt, model, effort), cwd=self.app.repo.root, env=child_env(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        with self.lock:
            self.running[job.key] = proc
        errors = []
        err_reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
        err_reader.start()
        deadline = now() + JOB_TIMEOUT
        final = error = None
        has_text = False
        last_text_step = None
        for raw in output_lines(proc, give_up=lambda: now() > deadline or self.was_cancelled(job)):
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            kind = ev.get("event")
            if kind == "init":
                init_info = ev.get("init") or {}
                if init_info.get("model"):
                    self.app.job_model(job, str(init_info["model"]))
            elif kind == "step_update":
                su = ev.get("step_update") or {}
                stype = su.get("step_type")
                if stype == "tool" and su.get("state") == "ACTIVE":
                    tinfo = su.get("tool_info") or {}
                    block = {"name": tinfo.get("name") or su.get("tool_name") or "tool",
                             "input": tinfo.get("parameters") or {}}
                    self.app.job_tool(job, describe_tool(block, self.app.repo.root))
                elif stype == "agent_response" and su.get("text_delta"):
                    idx = su.get("step_index")
                    if has_text and last_text_step is not None and idx != last_text_step:
                        self.app.job_text(job, "\n\n")
                    has_text = True
                    last_text_step = idx
                    self.app.job_text(job, su["text_delta"])
            elif kind == "result":
                res = ev.get("result") or {}
                if res.get("status") != "SUCCESS":
                    error = str(res.get("error") or res.get("status") or "unknown error")
                else:
                    final = res.get("response") or ""
                break
        self._stop(proc)
        err_reader.join(2)
        if self.was_cancelled(job):
            self.app.job_done(job, None, None, cancelled=True)
            return
        if final is None and error is None and now() > deadline:
            error = self.app.tr("解释器 %d 分钟还没答完，已经停掉了。可以再问一次。",
                                "The explainer hadn't answered after %d minutes and was stopped. Try asking again.") % (JOB_TIMEOUT // 60)
        elif final is None and error is None:
            tail = b"".join(errors).decode("utf-8", "replace").strip()[-1500:]
            error = self.app.tr("agy 退出了（exit %s）", "agy exited (exit %s)") % proc.returncode
            if tail:
                error += "\n" + tail
        self.app.job_done(job, final, error)

    def _exec_claude(self, job, model, effort):
        proc = subprocess.Popen(self.command_claude(model, effort), cwd=self.app.repo.root, env=child_env(),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        with self.lock:
            self.running[job.key] = proc
        errors = []
        err_reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
        err_reader.start()
        try:
            proc.stdin.write(job.prompt.encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
        deadline = now() + JOB_TIMEOUT
        final = error = cost = None
        has_text = False
        partial = self.claude_caps.get("--include-partial-messages")
        for raw in output_lines(proc, give_up=lambda: now() > deadline or self.was_cancelled(job)):
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "system" and ev.get("subtype") == "init" and ev.get("model"):
                self.app.job_model(job, str(ev["model"]))
            elif kind == "stream_event":
                e = ev.get("event") or {}
                if e.get("type") == "message_start" and has_text:
                    self.app.job_text(job, "\n\n")
                elif e.get("type") == "content_block_delta":
                    delta = e.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        has_text = True
                        self.app.job_text(job, delta["text"])
            elif kind == "assistant":
                for block in (ev.get("message") or {}).get("content") or []:
                    if block.get("type") == "tool_use":
                        self.app.job_tool(job, describe_tool(block, self.app.repo.root))
                    elif block.get("type") == "text" and block.get("text") and not partial:
                        self.app.job_text(job, ("\n\n" if has_text else "") + block["text"])
                        has_text = True
            elif kind == "result":
                cost = ev.get("total_cost_usd")
                if ev.get("is_error") or ev.get("subtype") not in (None, "success"):
                    error = str(ev.get("result") or ev.get("subtype") or "unknown error")
                else:
                    final = ev.get("result") or ""
                break  # the last event: no need to wait while the process winds down
        self._stop(proc)
        err_reader.join(2)
        if self.was_cancelled(job):
            self.app.job_done(job, None, None, cancelled=True)
            return
        if final is None and error is None and now() > deadline:
            error = self.app.tr("解释器 %d 分钟还没答完，已经停掉了。可以再问一次。",
                                "The explainer hadn't answered after %d minutes and was stopped. Try asking again.") % (JOB_TIMEOUT // 60)
        elif final is None and error is None:
            tail = b"".join(errors).decode("utf-8", "replace").strip()[-1500:]
            error = self.app.tr("claude 退出了（exit %s）", "claude exited (exit %s)") % proc.returncode
            if tail:
                error += "\n" + tail
        self.app.job_done(job, final, error, cost=cost)


def parse_annotation(text, a, b):
    """Turn the explainer's JSON walkthrough into [{from, to, note}] row ranges within [a, b]."""
    m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text or "", re.S) or re.search(r"(\[\s*\{.*\}\s*\])", text or "", re.S)
    if not m:
        return None
    try:
        items = json.loads(m.group(1))
    except ValueError:
        return None

    def row_no(value):
        hit = re.match(r"^r?(\d+)$", str(value).strip())
        return int(hit.group(1)) if hit else None

    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        start, end = row_no(it.get("from")), row_no(it.get("to", it.get("from")))
        note = str(it.get("note") or "").strip()
        if start is None or not note:
            continue
        end = start if end is None or end < start else end
        start = max(a, min(b, start))
        out.append({"from": start, "to": max(start, min(b, end)), "note": note})
    out.sort(key=lambda x: (x["from"], x["to"]))
    return out or None


# ----------------------------------------------------------------------------- the application

class ApiError(Exception):
    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code


def clean_anchor(anchor):
    if not isinstance(anchor, dict):
        return None
    try:
        return {"rowStart": int(anchor["rowStart"]), "rowEnd": int(anchor["rowEnd"]),
                "side": "old" if anchor.get("side") == "old" else "new",
                "start": None if anchor.get("start") is None else int(anchor["start"]),
                "end": None if anchor.get("end") is None else int(anchor["end"]),
                "lines": [str(x)[:2000] for x in anchor.get("lines") or []][:MAX_ANCHOR_LINES]}
    except (KeyError, TypeError, ValueError):
        return None


def needs_author(t):
    """A change request or author question whose latest reviewer message has no author reply yet."""
    if t.get("resolved") or not (t.get("kind") == "change" or t.get("askAuthor")):
        return False
    roles = [m["role"] for m in t["messages"]]
    last_user = max([i for i, r in enumerate(roles) if r == "user"] or [-1])
    last_author = max([i for i, r in enumerate(roles) if r == "author"] or [-1])
    return last_user > last_author


def anchor_label(anchor):
    if not anchor or anchor.get("start") is None:
        return "whole file"
    start, end = anchor["start"], anchor["end"]
    span = "L%d" % start if start == end else "L%d-L%d" % (start, end)
    return ("old " + span) if anchor.get("side") == "old" else span


def thread_where(t):
    if not t.get("file"):
        return "the change as a whole"
    if not t.get("anchor"):
        return "`%s` (whole file)" % t["file"]
    return "`%s` %s" % (t["file"], anchor_label(t["anchor"]))


def clean_lookup(lookup):
    """What a select-to-explain thread is about: the selected text, plus the passage around it when
    it was selected in an explanation or a note rather than in the code."""
    if not isinstance(lookup, dict):
        return None
    text = str(lookup.get("text") or "").strip()[:MAX_LOOKUP_CHARS]
    if not text:
        return None
    source = "text" if lookup.get("source") == "text" else "code"
    context = str(lookup.get("context") or "").strip()[:2000] if source == "text" else ""
    return {"text": text, "source": source, "context": context}


def lookup_key(path, anchor, lookup):
    """Identifies a selection, so selecting the same thing again reuses its explanation."""
    spot = [anchor.get("side"), anchor.get("start"), anchor.get("end")] if anchor else None
    raw = json.dumps([path, spot, lookup["source"], lookup["text"], lookup["context"]], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def lookup_task(t):
    lookup, where = t["lookup"], thread_where(t)
    if lookup["source"] == "code":
        what = "this piece of code in %s (it is part of the lines shown above):\n```\n%s\n```" % (where, lookup["text"])
    else:
        passage = "\n".join("> " + line for line in (lookup["context"] or lookup["text"]).splitlines())
        what = "the words “%s” in this passage of an explanation about %s:\n%s" % (lookup["text"], where, passage)
    return LOOKUP_TASK.format(what=what)


def answered(t):
    return any(m["role"] == "ai" and m.get("status") == "done" for m in t["messages"])


def code_span(text):
    return "`` %s ``" % text if "`" in text else "`%s`" % text


# ----------------------------------------------------------------------------- LaTeX preview & latexdiff

TEX_TRIGGER_EXTS = (".tex", ".bib", ".sty", ".cls")
TEX_MAIN_NAMES = {"main.tex", "paper.tex", "manuscript.tex", "root.tex", "draft.tex", "thesis.tex", "arxiv.tex"}
TEX_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist", ".cache", "out", "_build"}
TEX_DOC_RE = re.compile(r"(?m)^[^%\n]*\\documentclass\b")
TEX_INPUT_RE = re.compile(r"(?m)^[^%\n]*\\(?:input|include|subfile)\s*\{([^}\n]+)\}")
TEX_PROG_RE = re.compile(r"(?im)^%\s*!TEX\s+(?:TS-)?program\s*=\s*(xelatex|lualatex|pdflatex)\b")
TEX_XELATEX_RE = re.compile(r"(?m)^[^%\n]*\\usepackage(?:\[[^\]]*\])?\{[^}]*\b(?:xeCJK|fontspec|ctex|polyglossia)\b")
TEX_LUALATEX_RE = re.compile(r"(?m)^[^%\n]*\\usepackage(?:\[[^\]]*\])?\{[^}]*\b(?:luatexbase|luacode)\b")
LATEX_COMPILE_TIMEOUT = 120


def _tex_search_dirs():
    dirs = ["/Library/TeX/texbin", "/usr/texbin", "/opt/homebrew/bin", "/usr/local/bin"]
    for pattern in ("/usr/local/texlive/*/bin/*", os.path.expanduser("~/texlive/*/bin/*")):
        dirs.extend(sorted(glob.glob(pattern), reverse=True))
    return [d for d in dict.fromkeys(dirs) if os.path.isdir(d)]


def find_tex_bin(name, extra_dirs):
    hit = shutil.which(name)
    if hit:
        return hit
    for d in extra_dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def find_tex_tools():
    extra = _tex_search_dirs()
    tools = {name: find_tex_bin(name, extra) for name in ("latexmk", "pdflatex", "xelatex", "lualatex", "latexdiff", "synctex")}
    bin_dirs = []
    for p in tools.values():
        if p:
            d = os.path.dirname(p)
            if d not in bin_dirs:
                bin_dirs.append(d)
    tools["_dirs"] = bin_dirs
    return tools


def tex_env(tools, src_dirs):
    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for d in reversed(tools.get("_dirs") or []):
        if d not in path_parts:
            path_parts.insert(0, d)
    env["PATH"] = os.pathsep.join(path_parts)
    if isinstance(src_dirs, str):
        src_dirs = [src_dirs]
    prefix = "".join("%s//:" % os.path.abspath(d) for d in src_dirs if d)
    for var in ("TEXINPUTS", "BIBINPUTS", "BSTINPUTS"):
        cur = env.get(var, "")
        env[var] = prefix + cur if cur.endswith(":") else (prefix + cur + ":" if cur else prefix)
    env["max_print_line"] = "1000"
    return env


def detect_tex_engine(full_path):
    try:
        with open(full_path, "rb") as fh:
            head = fh.read(24576).decode("utf-8", "replace")
    except OSError:
        return "pdflatex"
    m = TEX_PROG_RE.search(head)
    if m:
        return m.group(1).lower()
    if TEX_XELATEX_RE.search(head):
        return "xelatex"
    if TEX_LUALATEX_RE.search(head):
        return "lualatex"
    return "pdflatex"


def _norm_tex_ref(base_dir, ref):
    ref = ref.strip()
    if not ref:
        return ""
    joined = os.path.normpath(os.path.join(base_dir, ref)) if base_dir else os.path.normpath(ref)
    joined = joined.replace(os.sep, "/")
    return joined if joined.lower().endswith(".tex") else (joined + ".tex")


# SyncTeX between the PDF and the source. synctex reports and takes file names and lines; three
# things stand between those and the repo files the review shows: the source tree may be a temporary
# git checkout (reviewing a commit range), the red/blue PDF is typeset from one big latexdiff file,
# and the bibliography comes from a .bbl that BibTeX wrote.

LATEXDIFF_MARKER_RE = re.compile(r"\\DIF(?:add|del|mod)(?:begin|end)(?:FL)? ?")
LATEXDIFF_SPAN_RE = re.compile(r"\\DIF(add|del)(?:FL)?\{")
TEX_INPUT_CMD_RE = re.compile(r"\\(?:input|include|subfile)\s*\{([^}\n]+)\}")


def closing_brace(text, start):
    """Index of the } that closes the { just before `start` (len(text) if it never closes)."""
    depth, i = 1, start
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text)


def strip_latexdiff_markup(text):
    """What a latexdiff file shows of the new document: deleted text and latexdiff's markup removed.

    Every line break stays, so line k of the result is what is left of line k of the file."""
    # latexdiff wraps commands inside changed text as \mbox{%DIFAUXCMD <newline> \cite{..}}\hskip0pt%DIFAUXCMD
    text = text.replace("\\mbox{%DIFAUXCMD\n", "\n").replace("}\\hskip0pt%DIFAUXCMD", "")
    text = re.sub(r"(?<!\\)%DIF.*", "", text)  # its comments, including the deleted commands it comments out
    text = LATEXDIFF_MARKER_RE.sub("", text)
    out, pos = [], 0
    while True:
        m = LATEXDIFF_SPAN_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos:m.start()])
        end = closing_brace(text, m.end())
        inner = text[m.end():end]
        out.append(inner if m.group(1) == "add" else "\n" * inner.count("\n"))
        pos = end + 1


def flatten_tex(root, main):
    """main's lines with the files it \\input-s spliced in, the way `latexdiff --flatten` does.

    Each line comes as (text, file, line in that file), so a line of the result can be traced back."""
    out = []
    base = os.path.dirname(main)  # TeX looks \input names up from where it runs: main's directory

    def splice(rel, depth):
        try:
            lines = read_text(os.path.join(root, rel)).split("\n")
        except OSError:
            return False
        for k, line in enumerate(lines, 1):
            m = TEX_INPUT_CMD_RE.search(line)
            if not m or depth >= 8 or "%" in line[:m.start()].replace("\\%", ""):
                out.append((line, rel, k))
                continue
            child = _norm_tex_ref(base, m.group(1))
            if not os.path.isfile(os.path.join(root, child)):
                child = os.path.normpath(os.path.join(base, m.group(1).strip())).replace(os.sep, "/")
            before, after = line[:m.start()], line[m.end():]
            if before.strip():
                out.append((before, rel, k))
            if not splice(child, depth + 1):
                out.append((line, rel, k))
            if after.strip():
                out.append((after, rel, k))
        return True

    splice(main, 0)
    return out


def match_lines_by_words(a, i1, i2, b, j1, j2):
    """Pair each line a[i1:i2] with the line of b[j1:j2] that most of its words come from.

    A line none of whose words match takes the pair of the line before it."""
    words_a, owner_a, words_b, owner_b = [], [], [], []
    for i in range(i1, i2):
        for w in a[i].split():
            words_a.append(w)
            owner_a.append(i)
    for j in range(j1, j2):
        for w in b[j].split():
            words_b.append(w)
            owner_b.append(j)
    votes = collections.defaultdict(collections.Counter)
    for block in difflib.SequenceMatcher(None, words_a, words_b, autojunk=False).get_matching_blocks():
        for k in range(block.size):
            votes[owner_a[block.a + k]][owner_b[block.b + k]] += 1
    pairs, last = {}, j1
    for i in range(i1, i2):
        if votes[i]:
            last = votes[i].most_common(1)[0][0]
        pairs[i] = last
    return pairs


def latexdiff_line_origins(diff_text, root, main):
    """For each line of a `latexdiff --flatten` file, the (file, line) of the new source it shows.

    Lines equal to a source line map to it; inside a changed stretch, lines are matched word by word.
    Deleted text and latexdiff's own lines map to the source line where they sit."""
    source = flatten_tex(root, main)
    if not source:
        return []
    shown = [" ".join(s.split()) for s in strip_latexdiff_markup(diff_text).split("\n")]
    flat = [" ".join(s.split()) for s, _, _ in source]
    origins = [None] * len(shown)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, shown, flat, autojunk=False).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                origins[i1 + k] = source[j1 + k][1:]
        elif tag == "replace":
            for i, j in match_lines_by_words(shown, i1, i2, flat, j1, j2).items():
                origins[i] = source[j][1:]
        elif tag == "delete":
            for i in range(i1, i2):
                origins[i] = source[min(j1, len(source) - 1)][1:]
    return origins


def nearest_origin(origins, path, line):
    """The 1-based line of a latexdiff file that shows line `line` of `path`, or the nearest line of
    `path` it shows; None if it shows nothing of `path`."""
    best, best_dist = None, None
    for i, origin in enumerate(origins):
        if origin and origin[0] == path:
            dist = abs(origin[1] - line)
            if best_dist is None or dist < best_dist:
                best, best_dist = i + 1, dist
                if dist == 0:
                    break
    return best


def bib_key_at(bbl_text, line):
    """The citation key of the \\bibitem whose entry covers `line` of a .bbl file."""
    upto = "\n".join(bbl_text.split("\n")[:line])
    start = upto.rfind("\\bibitem")
    if start < 0:
        return None
    rest = bbl_text[start + len("\\bibitem"):].lstrip()
    if rest.startswith("["):  # natbib's label, e.g. [Black et~al.(2025{\natexlab{a}})Black, Brown]
        depth, i = 0, 1
        while i < len(rest) and not (rest[i] == "]" and depth == 0):
            depth += {"{": 1, "}": -1}.get(rest[i], 0)
            i += 1
        rest = rest[i + 1:].lstrip()
    if not rest.startswith("{"):
        return None
    return rest[1:closing_brace(rest, 1)].strip() or None


def find_bib_entry(root, key):
    """(file, line) of the `@type{key,` entry in the .bib files under root, or None."""
    entry = re.compile(r"^[ \t]*@\w+\s*[{(]\s*" + re.escape(key) + r"\s*,", re.M)
    root_abs = os.path.abspath(root)
    for cur, dirs, files in os.walk(root_abs):
        rel_dir = os.path.relpath(cur, root_abs)
        depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in TEX_SKIP_DIRS and depth < 4)
        for name in sorted(files):
            if not name.lower().endswith(".bib"):
                continue
            full = os.path.join(cur, name)
            try:
                text = read_text(full)
            except OSError:
                continue
            m = entry.search(text)
            if m:
                return os.path.relpath(full, root_abs).replace(os.sep, "/"), text.count("\n", 0, m.start()) + 1
    return None


def path_inside(path, root):
    """`path` relative to `root` with / separators, or None if it is not inside root."""
    real_root, real = os.path.realpath(root), os.path.realpath(path)
    if real.startswith(real_root + os.sep):
        return os.path.relpath(real, real_root).replace(os.sep, "/")
    return None


def synctex_inputs(pdf_path):
    """The source file names a PDF's SyncTeX data records: TeX's own, absolute and maybe with /./ in them."""
    stem = os.path.splitext(pdf_path)[0]
    for path, opener in ((stem + ".synctex.gz", gzip.open), (stem + ".synctex", open)):
        if os.path.isfile(path):
            with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
                return [ln.rstrip("\n").split(":", 2)[2] for ln in fh if ln.startswith("Input:") and ln.count(":") >= 2]
    return []


def synctex_boxes(view_output):
    """The boxes `synctex view` prints, as {page, x, y, w, h} in PDF points from the page's top-left.

    synctex gives each box's baseline origin (h, v), width W and height H above the baseline. Along
    with the lines it also gives what holds them, a column or the whole page body, often first and
    sometimes on the page before; those are dropped when there are line-sized boxes."""
    records, rec = [], None
    for ln in view_output.splitlines():
        key, _, val = ln.partition(":")
        try:
            if key == "Page":
                rec = {"page": int(val)}
                records.append(rec)
            elif rec is not None and key in ("h", "v", "W", "H"):
                rec[key] = float(val)
        except ValueError:
            rec = None
    boxes, seen = [], set()
    for r in records:
        if r.get("W", 0) <= 0 or r.get("H", 0) <= 0 or "h" not in r or "v" not in r:
            continue
        box = {"page": r["page"], "x": round(r["h"], 1), "y": round(r["v"] - r["H"], 1),
               "w": round(r["W"], 1), "h": round(r["H"], 1)}
        key = tuple(box.values())
        if key not in seen:
            seen.add(key)
            boxes.append(box)
    lines = [b for b in boxes if b["h"] <= 180]  # a column is 400+ pt tall, a display equation well under 180
    return lines or boxes


def find_tex_mains(root, changed_paths):
    """Find candidate main .tex files (containing \\documentclass) ranked by relevance to changed files."""
    changed_set = {p.replace(os.sep, "/") for p in changed_paths}
    changed_tex = {p for p in changed_set if p.lower().endswith(".tex")}
    changed_dirs = {os.path.dirname(p) for p in changed_set if p.lower().endswith(TEX_TRIGGER_EXTS)}
    candidates = []
    scanned = 0
    root_abs = os.path.abspath(root)
    for cur, dirs, files in os.walk(root_abs):
        rel_dir = os.path.relpath(cur, root_abs)
        depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in TEX_SKIP_DIRS and depth < 4)
        for name in sorted(files):
            if not name.lower().endswith(".tex"):
                continue
            scanned += 1
            if scanned > 400:
                break
            full = os.path.join(cur, name)
            try:
                with open(full, "rb") as fh:
                    head = fh.read(32768).decode("utf-8", "replace")
            except OSError:
                continue
            if not TEX_DOC_RE.search(head):
                continue
            rel = os.path.relpath(full, root_abs).replace(os.sep, "/")
            rel_d = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            refs = {_norm_tex_ref(rel_d, m.group(1)) for m in TEX_INPUT_RE.finditer(head)}
            score = 0
            if rel in changed_set:
                score += 60
            if refs & changed_tex:
                score += 90
            elif any(cd == rel_d or (rel_d and cd.startswith(rel_d + "/")) or (not rel_d) for cd in changed_dirs):
                score += 25
            if name.lower() in TEX_MAIN_NAMES:
                score += 15
            score -= depth * 5
            candidates.append((-score, depth, rel))
        if scanned > 400:
            break
    candidates.sort()
    return [rel for _, _, rel in candidates]


def extract_tex_error(log_text):
    lines = (log_text or "").splitlines()
    errs = []
    for i, ln in enumerate(lines):
        if ln.startswith("!") or re.match(r"^[^:\s]+\.tex:\d+:", ln):
            errs.append(ln.strip())
            if i + 1 < len(lines) and lines[i + 1].strip() and not lines[i + 1].startswith("!"):
                errs.append("  " + lines[i + 1].strip())
            if len(errs) >= 6:
                break
    if errs:
        return "\n".join(errs)[:600]
    tail = [ln.strip() for ln in lines[-12:] if ln.strip()]
    return "\n".join(tail[-4:])[:600] if tail else "LaTeX compilation failed"


def is_valid_pdf(path):
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 100:
            return False
        with open(path, "rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def extract_git_tree(repo_root, ref, dest_dir):
    proc = subprocess.run(["git", "archive", "--format=tar", ref], cwd=repo_root,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip() or "git archive failed")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        root_real = os.path.realpath(dest_dir)
        for member in tf.getmembers():
            if not (member.isfile() or member.isdir()):
                continue
            target = os.path.realpath(os.path.join(dest_dir, member.name))
            if not (target == root_real or target.startswith(root_real + os.sep)):
                continue
            tf.extract(member, dest_dir)


class LatexCompiler:
    """Out-of-tree LaTeX compiler (current PDF and latexdiff red/blue PDF) kept inside state_dir."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.tools = find_tex_tools()
        self.available = bool(self.tools["latexmk"] or self.tools["pdflatex"]
                              or self.tools["xelatex"] or self.tools["lualatex"])
        self.has_tex = False
        self.mains = []
        self.main = ""
        self.mode = "current"
        self.status = "idle"
        self.engine = ""
        self.error = ""
        self.warning = ""
        self.log = ""
        self.duration = 0.0
        self.pdf_version = 0
        self.pdf_paths = {}
        self._names = {}  # pdf path -> (its mtime, the source names its SyncTeX data records)
        self.diff_maps = {}  # main -> (latexdiff file, the source line each of its lines shows)
        self._gen = 0
        self._proc = None

    def _can_diff(self):
        repo = self.app.repo
        return bool(self.available and self.tools["latexdiff"] and repo.git_dir
                    and not repo.patch and repo.base_ref != EMPTY_TREE)

    def is_compiling(self):
        with self.lock:
            return self.status == "compiling"

    def refresh_files(self, files, auto_compile=False):
        changed = [f["path"] for f in files]
        tex_hit = any(p.lower().endswith(".tex") for p in changed)
        aux_hit = any(p.lower().endswith(TEX_TRIGGER_EXTS) for p in changed)
        mains = find_tex_mains(self.app.repo.root, changed) if (tex_hit or aux_hit) else []
        has_tex = bool(tex_hit or mains)
        should_compile = None
        with self.lock:
            self.has_tex = has_tex
            self.mains = mains
            if self.main not in mains:
                self.main = mains[0] if mains else ""
            if not self._can_diff() and self.mode == "diff":
                self.mode = "current"
            if auto_compile and has_tex and self.main and self.available:
                should_compile = (self.main, self.mode)
        if should_compile:
            try:
                self.trigger(main=should_compile[0], mode=should_compile[1])
            except ApiError:
                pass

    def _cancel_proc_locked(self):
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            kill_tree(proc)

    def stop_all(self):
        with self.lock:
            self._gen += 1
            self._cancel_proc_locked()

    def _resolve_main(self, main):
        if main:
            main = str(main).strip().replace("\\", "/")
            full = self.app._safe_worktree_path(main)
            if not os.path.isfile(full) or not main.lower().endswith(".tex"):
                raise ApiError(400, self.app.tr("找不到指定的 .tex 文件", "specified .tex file not found"))
            return main
        with self.lock:
            return self.main

    def trigger(self, main=None, mode=None):
        if not self.available:
            raise ApiError(400, self.app.tr("这台机器上没找到 latexmk / pdflatex / xelatex",
                                            "No latexmk / pdflatex / xelatex found on this machine"))
        chosen_main = self._resolve_main(main)
        if not chosen_main:
            raise ApiError(400, self.app.tr("仓库里没找到包含 \\documentclass 的主 .tex 文件",
                                            "No main .tex file with \\documentclass found in this repository"))
        with self.lock:
            chosen_mode = mode if mode is not None else self.mode
            if chosen_mode not in ("current", "diff"):
                raise ApiError(400, "mode must be current or diff")
            if chosen_mode == "diff" and not self._can_diff():
                raise ApiError(400, self.app.tr("当前环境不支持 latexdiff（需要 git 仓库且安装 latexdiff）",
                                                "latexdiff is unavailable (needs a git repo and latexdiff installed)"))
            self.main = chosen_main
            if chosen_main not in self.mains:
                self.mains = [chosen_main] + self.mains
            self.mode = chosen_mode
            self.status = "compiling"
            self.error = ""
            self.warning = ""
            self._gen += 1
            gen = self._gen
            self._cancel_proc_locked()
        with self.app.store.lock:
            self.app.store.bump()
        threading.Thread(target=self._worker, args=(gen, chosen_main, chosen_mode), daemon=True).start()
        return self.describe()

    def _run_cmd(self, gen, cmd, cwd, env, timeout=LATEX_COMPILE_TIMEOUT):
        with self.lock:
            if gen != self._gen:
                return -1, "", True
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            self._proc = proc
        try:
            out, _ = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            try:
                out, _ = proc.communicate(timeout=2)
            except Exception:
                out = b""
            return -2, out.decode("utf-8", "replace") + "\n[Timed out after %ds]" % timeout, False
        finally:
            with self.lock:
                if self._proc is proc:
                    self._proc = None
        with self.lock:
            cancelled = gen != self._gen
        return rc, out.decode("utf-8", "replace"), cancelled

    def _compile_tex_file(self, gen, tex_path, cwd, outdir, env, engine, force=False):
        t0 = time.time() - 1.0
        base = os.path.basename(tex_path)
        stem = os.path.splitext(base)[0]
        pdf_path = os.path.join(outdir, stem + ".pdf")
        tools = self.tools
        if tools["latexmk"]:
            flag = {"xelatex": "-xelatex", "lualatex": "-lualatex"}.get(engine, "-pdf")
            cmd = [tools["latexmk"], flag, "-synctex=1", "-interaction=nonstopmode", "-file-line-error",
                   "-outdir=" + outdir]
            if force:
                cmd.append("-f")
            cmd.append(tex_path if os.path.dirname(tex_path) != os.path.abspath(cwd) else base)
            rc, log, cancelled = self._run_cmd(gen, cmd, cwd, env)
        else:
            eng_bin = tools.get(engine) or tools.get("pdflatex") or tools.get("xelatex") or tools.get("lualatex")
            cmd = [eng_bin, "-synctex=1", "-interaction=nonstopmode", "-file-line-error", "-output-directory=" + outdir, tex_path]
            rc, log1, cancelled = self._run_cmd(gen, cmd, cwd, env)
            if cancelled:
                return rc, log1, None, True
            rc2, log2, cancelled = self._run_cmd(gen, cmd, cwd, env)
            rc, log = rc2, log1 + "\n--- pass 2 ---\n" + log2
        if cancelled:
            return rc, log, None, True
        # latexmk exits 0 without writing anything when the PDF is already up to date (say, after a restart)
        fresh_pdf = is_valid_pdf(pdf_path) and (rc == 0 or os.path.getmtime(pdf_path) >= t0)
        return rc, log, (pdf_path if fresh_pdf else None), False

    def _resolve_refs(self):
        repo = self.app.repo
        left = repo.base_ref.split("..")[0] or "HEAD"
        if "..." in repo.base_ref:
            left = git(["merge-base", left, repo.base_ref.split("...")[1] or "HEAD"], repo.root).strip()
        right = None
        if repo.range:
            right = repo.base_ref.split("..")[-1].lstrip(".") or "HEAD"
        return left, right

    def _worker(self, gen, main, mode):
        started = time.time()
        tmp_dirs = []
        try:
            repo = self.app.repo
            left_ref, right_ref = self._resolve_refs()
            if right_ref:
                new_root = tempfile.mkdtemp(prefix="dr-new-", dir=self.app.state_dir)
                tmp_dirs.append(new_root)
                extract_git_tree(repo.root, right_ref, new_root)
            else:
                new_root = repo.root
            new_main = os.path.join(new_root, main)
            if not os.path.isfile(new_main):
                raise RuntimeError(self.app.tr("找不到主文件：%s", "Main file not found: %s") % main)
            engine = detect_tex_engine(new_main)
            if not self.tools.get(engine) and not self.tools.get("latexmk"):
                engine = next((e for e in ("pdflatex", "xelatex", "lualatex") if self.tools.get(e)), "pdflatex")
            key_hash = hashlib.sha1(main.encode("utf-8")).hexdigest()[:10]
            diff_map = None
            if mode == "current":
                outdir = private_dir(os.path.join(self.app.state_dir, "latex-build", key_hash))
                cwd = os.path.dirname(new_main)
                env = tex_env(self.tools, [cwd, new_root])
                rc, log, pdf_path, cancelled = self._compile_tex_file(
                    gen, new_main, cwd, outdir, env, engine, force=False)
            else:
                old_root = tempfile.mkdtemp(prefix="dr-old-", dir=self.app.state_dir)
                tmp_dirs.append(old_root)
                extract_git_tree(repo.root, left_ref, old_root)
                old_main = os.path.join(old_root, main)
                if not os.path.isfile(old_main):
                    raise RuntimeError(self.app.tr(
                        "旧版本（%s）里没有 %s，无法生成 latexdiff 红蓝对照 PDF",
                        "%s does not exist in base (%s), so latexdiff cannot run") % (left_ref, main))
                outdir = private_dir(os.path.join(self.app.state_dir, "latex-diff-build", key_hash))
                diff_tex = os.path.join(outdir, "__diff_" + os.path.basename(main))
                cwd = os.path.dirname(new_main)
                env = tex_env(self.tools, [cwd, new_root, os.path.dirname(old_main), old_root])
                # latexdiff --flatten handles multi-file \input documents; fall back to direct latexdiff if needed
                diff_log = ""
                diff_out = ""
                for extra_args in (["--flatten", "--encoding=utf8"], ["--encoding=utf8"]):
                    with self.lock:
                        if gen != self._gen:
                            return
                        proc = subprocess.Popen(
                            [self.tools["latexdiff"]] + extra_args + [old_main, new_main],
                            cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                        self._proc = proc
                    try:
                        sout, serr = proc.communicate(timeout=60)
                    except subprocess.TimeoutExpired:
                        kill_tree(proc)
                        raise RuntimeError("latexdiff timed out")
                    finally:
                        with self.lock:
                            if self._proc is proc:
                                self._proc = None
                    with self.lock:
                        if gen != self._gen:
                            return
                    text = sout.decode("utf-8", "replace")
                    diff_log += serr.decode("utf-8", "replace")
                    if "\\documentclass" in text:
                        diff_out = text
                        break
                if not diff_out:
                    raise RuntimeError("latexdiff failed: " + (diff_log.strip() or "empty output")[:500])
                write_atomic(diff_tex, diff_out)
                try:
                    diff_map = (diff_tex, latexdiff_line_origins(diff_out, new_root, main))
                except Exception:  # clicks on this PDF lose their line map; the PDF itself is fine
                    traceback.print_exc()
                rc, compile_log, pdf_path, cancelled = self._compile_tex_file(
                    gen, diff_tex, cwd, outdir, env, engine, force=True)
                log = (diff_log + "\n" + compile_log).strip()
            if cancelled:
                return
            dur = round(time.time() - started, 2)
            with self.lock:
                if gen != self._gen:
                    return
                self.engine = engine
                self.duration = dur
                self.log = log[-40000:]
                if pdf_path:
                    self.pdf_paths[(main, mode)] = pdf_path
                    if mode == "diff":
                        self.diff_maps[main] = diff_map
                    self.pdf_version += 1
                    self.status = "ok"
                    self.error = ""
                    self.warning = extract_tex_error(log) if rc != 0 else ""
                else:
                    self.status = "error"
                    self.error = extract_tex_error(log)
                    self.warning = ""
        except Exception as e:
            dur = round(time.time() - started, 2)
            with self.lock:
                if gen != self._gen:
                    return
                self.duration = dur
                self.status = "error"
                self.error = str(e)[:600]
                if not self.log:
                    self.log = str(e)
        finally:
            for d in tmp_dirs:
                shutil.rmtree(d, ignore_errors=True)
        with self.app.store.lock:
            self.app.store.bump()

    def pdf_bytes(self, mode=None):
        with self.lock:
            m = mode if mode in ("current", "diff") else self.mode
            path = self.pdf_paths.get((self.main, m))
            main = self.main
        if not path or not is_valid_pdf(path):
            raise ApiError(404, self.app.tr("PDF 还没有编译好", "PDF has not been compiled yet"))
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as e:
            raise ApiError(500, str(e))
        stem = os.path.splitext(os.path.basename(main or "preview.tex"))[0]
        fname = "%s%s.pdf" % (stem, "-diff" if m == "diff" else "")
        return data, fname

    def _build(self, mode):
        """The PDF shown in `mode`, the red/blue PDF's line map, and the main file."""
        if not self.tools.get("synctex"):
            raise ApiError(400, self.app.tr("这台机器上没找到 synctex 工具", "synctex binary not found"))
        with self.lock:
            m = mode if mode in ("current", "diff") else self.mode
            pdf_path = self.pdf_paths.get((self.main, m))
            diff_map = self.diff_maps.get(self.main) if m == "diff" else None
            main = self.main
        if not pdf_path or not is_valid_pdf(pdf_path):
            raise ApiError(404, self.app.tr("PDF 还没有编译好", "PDF has not been compiled yet"))
        return pdf_path, diff_map, main

    def _synctex(self, args, pdf_path):
        pdf_dir = os.path.dirname(pdf_path)
        try:
            proc = subprocess.run([self.tools["synctex"]] + args, cwd=pdf_dir, env=tex_env(self.tools, [pdf_dir]),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=6)
        except subprocess.TimeoutExpired:
            raise ApiError(504, "synctex timed out")
        return proc.stdout.decode("utf-8", "replace")

    def _repo_path(self, name):
        """The repo path of a source file synctex names: one in the repo itself, or in a checkout of a
        commit range made for typesetting (state_dir/dr-new-*/), even one deleted since. latexmk
        keeps a PDF whose sources haven't changed, so it may come from any of them."""
        rel = path_inside(name, self.app.repo.root)
        if rel:
            return rel
        inner = path_inside(name, self.app.state_dir) or ""
        if inner.startswith("dr-new-") and "/" in inner:
            return inner.split("/", 1)[1]
        return None

    def _synctex_name(self, pdf_path, rel):
        """The name the PDF's SyncTeX data gives repo file `rel`; synctex finds a file only by that name."""
        try:
            stamp = os.path.getmtime(pdf_path)
        except OSError:
            stamp = None
        cached = self._names.get(pdf_path)
        if not cached or cached[0] != stamp:
            cached = self._names[pdf_path] = (stamp, synctex_inputs(pdf_path))
        for name in cached[1]:
            if self._repo_path(name) == rel:
                return name
        return os.path.join(self.app.repo.root, rel)

    def _source_line(self, name, line, diff_map, main):
        """The repo file and line behind a file name and line that synctex reports; None if it's outside
        the repo. A bibliography entry that can't be traced to a .bib file raises an ApiError saying why."""
        if not os.path.isabs(name):
            name = os.path.join(self.app.repo.root, os.path.dirname(main), name)
        path = os.path.normpath(name)
        if diff_map and path == os.path.normpath(diff_map[0]):
            origins = diff_map[1]
            return origins[line - 1] if line <= len(origins) else None
        rel = self._repo_path(path)
        if rel:
            return rel, line
        if path.lower().endswith(".bbl"):  # the bibliography: BibTeX wrote it from entries in .bib files
            try:
                key = bib_key_at(read_text(path), line)
            except OSError:
                key = None
            if not key:
                raise ApiError(404, self.app.tr("这里是参考文献列表的标题，没有对应的 .bib 条目",
                                                "This is the bibliography's heading; it has no .bib entry"))
            hit = find_bib_entry(self.app.repo.root, key)
            if not hit:
                raise ApiError(404, self.app.tr("仓库的 .bib 文件里没有 %s 这一条", "%s is not in the repository's .bib files")
                               % key)
            return hit
        return None

    def synctex_locate(self, page, x, y, mode=None):
        """Reverse SyncTeX: map a click (page, x_pt, y_pt) on the PDF to repo-relative (file, line)."""
        if page < 1 or x < 0 or y < 0:
            raise ApiError(400, "bad synctex coordinates")
        pdf_path, diff_map, main = self._build(mode)
        out = self._synctex(["edit", "-o", "%d:%.2f:%.2f:%s" % (page, x, y, pdf_path)], pdf_path)
        inp, line_no = None, 0
        for ln in out.splitlines():
            if ln.startswith("Input:") and inp is None:
                inp = ln[6:].strip()
            elif ln.startswith("Line:") and not line_no:
                try:
                    line_no = int(ln[5:].strip())
                except ValueError:
                    pass
        if not inp or line_no < 1:
            raise ApiError(404, self.app.tr("这个位置没有对应的源码行（可能是空白处或图片）",
                                            "No source line found for this PDF position"))
        hit = self._source_line(inp, line_no, diff_map, main)
        if not hit:
            raise ApiError(404, self.app.tr("点击位置指向仓库外文件：%s", "Clicked location is outside this repository: %s")
                           % os.path.basename(inp))
        rel, line_no = hit
        return {"file": rel, "line": line_no, "inDiff": rel in self.app.by_path}

    def synctex_view(self, path, line, mode=None):
        """Forward SyncTeX: the boxes on the PDF where line `line` of repo file `path` is typeset."""
        rel = os.path.normpath(str(path or "")).replace(os.sep, "/")
        if line < 1 or not path or rel.startswith("../") or os.path.isabs(rel):
            raise ApiError(400, "bad file or line")
        pdf_path, diff_map, _ = self._build(mode)
        names = []
        if diff_map:
            diff_line = nearest_origin(diff_map[1], rel, line)
            if diff_line:
                names.append((diff_map[0], diff_line))
        names.append((self._synctex_name(pdf_path, rel), line))  # the file itself, also where latexdiff didn't flatten it
        for name, ln in names:
            for nxt in range(ln, ln + 3):  # a line like \begin{equation} typesets nothing; what follows does
                out = self._synctex(["view", "-i", "%d:0:%s" % (nxt, name), "-o", pdf_path], pdf_path)
                boxes = synctex_boxes(out)
                if boxes:
                    return {"boxes": boxes[:60]}
        return {"boxes": []}

    def describe(self, include_log=False):
        with self.lock:
            has_cur = is_valid_pdf(self.pdf_paths.get((self.main, "current"), ""))
            has_diff = is_valid_pdf(self.pdf_paths.get((self.main, "diff"), ""))
            out = {
                "hasTex": self.has_tex,
                "available": self.available,
                "canDiff": self._can_diff(),
                "canSynctex": bool(self.tools.get("synctex")),
                "canSyncView": bool(self.tools.get("synctex")),
                "mains": list(self.mains),
                "main": self.main,
                "mode": self.mode,
                "status": self.status,
                "engine": self.engine,
                "error": self.error,
                "warning": self.warning,
                "duration": self.duration,
                "pdfVersion": self.pdf_version,
                "hasPdf": has_diff if self.mode == "diff" else has_cur,
                "hasCurrentPdf": has_cur,
                "hasDiffPdf": has_diff,
                "hasLog": bool(self.log),
            }
            if include_log:
                out["log"] = self.log
            return out


class App:
    def __init__(self, opts):
        self.opts = opts
        self.repo = Repo(opts.repo, opts.base, opts.patch, not opts.no_untracked, opts.exclude, opts.against)
        self.key = self.repo.key()  # names this review in URLs: /r/<key>/
        self.state_dir = state_dir(self.repo)
        self.reviews_dir = private_dir(os.path.join(self.state_dir, "reviews"))
        self.store = Store(os.path.join(self.state_dir, "state.json"))
        self.token = load_token()
        self.server_id = secrets.token_hex(4)
        self.last_activity = now()
        self.listen, self.httpd = {}, None
        self.files, self.skipped, self.by_path = [], [], {}
        self.notes = {"summary": "", "files": {}}
        self.diff_version = 0
        self.explainer = Explainer(self, opts.claude, opts.agy, opts.backend)
        self.latex = LatexCompiler(self)
        if opts.model is not None:
            self.store.data["settings"]["model"] = opts.model
        self.end_orphaned_runs()
        self.refresh(notes=read_optional(opts.notes), replies=read_replies(opts.replies),
                     agent=current_agent())

    # -- diff, rounds and author replies

    def refresh(self, notes=None, replies=None, base=None, new_round=None, agent=None):
        """Reload the diff. Starts a new round when the current one was submitted.
        `agent`: the Claude session pushing this, which then owns the round (see `start --take-over`)."""
        if replies is not None and not isinstance(replies, dict):
            raise ApiError(400, "replies must be an object like {\"T3\": \"...\"}")
        with self.store.lock:
            st = self.store.data
            previous_base = self.repo.base
            if base is not None:
                self.repo.set_base(base)
            try:
                self.files, self.skipped = self.repo.load()
            except RuntimeError as e:
                self.repo.set_base(previous_base)
                raise ApiError(400, str(e))
            self.by_path = {f["path"]: f for f in self.files}
            rnd = st["round"]
            cur = st["rounds"].get(str(rnd))
            if new_round is None:
                new_round = bool(cur and cur.get("submitted"))
            started = cur is None or bool(new_round)
            if started:
                if cur is not None:
                    rnd = st["round"] = rnd + 1
                cur = st["rounds"][str(rnd)] = {"n": rnd, "startedAt": now(), "submitted": None,
                                                "notes": cur["notes"] if cur else ""}
                for t in list(st["threads"].values()):  # earlier rounds' unpinned lookups are never shown again
                    if t.get("lookup") and not t.get("pinned"):
                        self.drop_thread(t)
            if notes is not None:
                cur["notes"] = notes
            if agent:
                cur["agent"] = agent
            cur["base"] = self.repo.base or "HEAD"
            for path, verdict in list(st["verdicts"].items()):  # a verdict only holds for the code it was given on
                f = self.by_path.get(path)
                if f is None or f["hash"] != verdict.get("hash"):
                    del st["verdicts"][path]
            unknown = []
            for tid, text in (replies or {}).items():
                t = st["threads"].get(str(tid))
                if t is None or not str(text).strip():
                    unknown.append(str(tid))
                    continue
                t["messages"].append(self.message("author", str(text).strip()))
                t["resolved"] = False
                self.store.bump(t)
            self.notes = parse_notes(cur.get("notes", ""), list(self.by_path))
            self.diff_version = self.store.bump()
            self.store.save(force=True)
            files_snap = list(self.files)
            result = {"round": rnd, "newRound": started, "unknownReplies": unknown, "stats": self.stats()}
        self.latex.refresh_files(files_snap, auto_compile=True)
        return result

    def tr(self, zh, en):
        """A message in the language the reviewer picked in the UI."""
        return en if self.store.data["settings"].get("lang") == "en" else zh

    def ai_unavailable(self):
        return self.tr("AI 解释不可用：", "AI explanations are unavailable: ") + (self.explainer.error or "?")

    def message(self, role, text, **extra):
        msg = {"id": self.store.new_id("m"), "role": role, "text": text, "ts": now(),
               "round": self.store.data["round"]}
        msg.update(extra)
        return msg

    def stats(self):
        return {"files": len(self.files), "additions": sum(f["additions"] for f in self.files),
                "deletions": sum(f["deletions"] for f in self.files)}

    # -- read endpoints

    def ping(self, waiting=False):
        if waiting:  # an agent blocked in `wait` still expects this review: the server must not quit as idle
            self.last_activity = now()
        with self.store.lock:
            st = self.store.data
            cur = st["rounds"].get(str(st["round"])) or {}
            return {"ok": True, "serverId": self.server_id, "pid": os.getpid(), "name": self.repo.name,
                    "round": st["round"], "submitted": cur.get("submitted"), "agent": cur.get("agent"),
                    "stats": self.stats(), "jobs": self.explainer.active}

    def bootstrap(self):
        with self.store.lock:
            return {"serverId": self.server_id, "repo": self.repo.describe(), "files": self.files,
                    "skipped": self.skipped, "notes": self.notes, "diffVersion": self.diff_version,
                    "stats": self.stats(), "ai": self.explainer.describe(), "latex": self.latex.describe(),
                    "features": ["lookup", "edit", "latex"],
                    "listen": {"mode": self.listen.get("mode"), "host": self.listen.get("host")},
                    "state": self.state_since(0)}

    def state_since(self, since):
        with self.store.lock:
            st = self.store.data
            full = since <= 0 or since > st["version"]

            def changed(items):
                return {k: v for k, v in items.items() if full or v.get("v", 0) > since}

            round_edits = (st.get("edits") or {}).get(str(st["round"])) or {}
            return {"serverId": self.server_id, "version": st["version"], "diffVersion": self.diff_version,
                    "round": st["round"], "rounds": st["rounds"], "verdicts": st["verdicts"],
                    "editedFiles": sorted(round_edits.keys()), "latex": self.latex.describe(),
                    "settings": st["settings"], "threads": changed(st["threads"]),
                    "annotations": changed(st["annotations"]), "jobs": self.explainer.active, "full": full,
                    "aiProbing": not self.explainer.detected.is_set(),
                    "deleted": [k for k, v in st["deleted"].items() if full or v > since]}

    def _safe_worktree_path(self, path):
        full = os.path.realpath(os.path.join(self.repo.root, path))
        root_real = os.path.realpath(self.repo.root)
        if not full.startswith(root_real + os.sep):
            raise ApiError(403, "path is outside the repository")
        return full

    def file_content(self, path, side):
        f = self.by_path.get(path)
        round_edits = (self.store.data.get("edits") or {}).get(str(self.store.data["round"])) or {}
        tex_ok = (side == "new" and self.latex.has_tex and path.lower().endswith(TEX_TRIGGER_EXTS))
        if f is None and not (side == "new" and path in round_edits) and not tex_ok:
            raise ApiError(404, "file not in the diff")
        repo = self.repo
        editable = False
        try:
            if side == "old":
                if not repo.git_dir or repo.patch or (f and f["status"] == "A") or repo.base_ref == EMPTY_TREE:
                    raise ApiError(404, self.tr("这个文件没有旧版本", "this file has no older version"))
                left = repo.base_ref.split("..")[0] or "HEAD"
                if "..." in repo.base_ref:
                    left = git(["merge-base", left, repo.base_ref.split("...")[1] or "HEAD"], repo.root).strip()
                text = git(["show", "%s:%s" % (left, (f["oldPath"] or f["path"]) if f else path)], repo.root)
            else:
                if f and f["status"] == "D":
                    raise ApiError(404, self.tr("这个文件被删除了", "this file was deleted"))
                if repo.range:
                    right = repo.base_ref.split("..")[-1].lstrip(".") or "HEAD"
                    text = git(["show", "%s:%s" % (right, f["path"] if f else path)], repo.root)
                else:
                    full = self._safe_worktree_path(path)
                    if os.path.getsize(full) > 4 * MAX_TEXT_BYTES:
                        raise ApiError(413, self.tr("文件太大", "file too large"))
                    text = read_text(full)
                    raw_path = os.path.join(repo.root, path)
                    editable = (not repo.patch and not repo.range and not os.path.islink(raw_path)
                                and (f is None or (not f["binary"] and "symlink" not in (f.get("meta") or []))))
        except (RuntimeError, OSError) as e:
            raise ApiError(404, str(e))
        return {"path": path, "side": side, "text": text,
                "hash": hashlib.sha1(text.encode("utf-8")).hexdigest()[:16], "editable": editable}

    def edit_file(self, body):
        """Save a reviewer's direct edit (whole file or line range) to the working tree and refresh the diff."""
        if self.repo.patch or self.repo.range:
            raise ApiError(400, self.tr("只有工作区 diff 才能直接编辑（历史 commit 范围和 patch 文件只读）",
                                        "Direct editing is only available for working-tree diffs"))
        path = str(body.get("path") or "").strip()
        with self.store.lock:
            st = self.store.data
            rnd_key = str(st["round"])
            round_edits = st.setdefault("edits", {}).setdefault(rnd_key, {})
            f = self.by_path.get(path)
            tex_ok = (self.latex.has_tex and path.lower().endswith(TEX_TRIGGER_EXTS))
            if not path or (f is None and path not in round_edits and not tex_ok):
                raise ApiError(404, self.tr("这个文件不在当前 diff 里", "file not in the diff"))
            if f and (f["status"] == "D" or f["binary"] or "symlink" in (f.get("meta") or [])):
                raise ApiError(400, self.tr("这个文件不能在网页里编辑", "this file cannot be edited in the UI"))
            raw_path = os.path.join(self.repo.root, path)
            if os.path.islink(raw_path):
                raise ApiError(400, self.tr("不支持直接编辑符号链接", "cannot edit a symlink"))
            full = self._safe_worktree_path(path)
            if not os.path.isfile(full):
                raise ApiError(404, self.tr("磁盘上找不到这个文件", "file not found on disk"))
            if os.path.getsize(full) > 4 * MAX_TEXT_BYTES:
                raise ApiError(413, self.tr("文件太大，请在编辑器里修改", "file too large to edit in the browser"))
            try:
                with open(full, "rb") as fh:
                    raw = fh.read()
            except OSError as e:
                raise ApiError(500, str(e))
            if b"\0" in raw[:8192]:
                raise ApiError(400, self.tr("二进制文件不能在网页里编辑", "cannot edit a binary file"))
            current_text = raw.decode("utf-8", "replace")
            cur_hash = hashlib.sha1(current_text.encode("utf-8")).hexdigest()[:16]
            base_hash = str(body.get("baseHash") or "").strip()
            if base_hash and base_hash != cur_hash:
                raise ApiError(409, self.tr("文件在别处被改过了，请关闭后重新打开编辑，避免覆盖外部改动。",
                                            "File changed on disk since you opened it; reopen to avoid overwriting."))
            eol = "\r\n" if "\r\n" in current_text else "\n"
            if "startLine" in body and "endLine" in body and "replacement" in body:
                try:
                    start = int(body["startLine"])
                    end = int(body["endLine"])
                except (TypeError, ValueError):
                    raise ApiError(400, "bad line range")
                lines = current_text.splitlines(keepends=True)
                if lines:
                    if start < 1 or end < start or end > len(lines):
                        raise ApiError(400, self.tr("行号超出文件范围（共 %d 行）", "line range out of bounds (%d lines)") % len(lines))
                elif not (start == 1 and end == 0):
                    raise ApiError(400, "empty file line range")
                if "expectedLine" in body and body["expectedLine"] is not None:
                    expected = str(body["expectedLine"]).replace("\r\n", "\n").split("\n")
                    actual = [ln.rstrip("\r\n") for ln in lines[start - 1:end]]
                    if actual != expected:
                        raise ApiError(409, self.tr("这一行在磁盘上已变动，请刷新后再编辑。",
                                                    "This line changed on disk; refresh before editing."))
                rep = str(body["replacement"]).replace("\r\n", "\n")
                if eol == "\r\n":
                    rep = rep.replace("\n", "\r\n")
                if rep == "":
                    rep_chunk = ""
                else:
                    had_eol = bool(lines and end >= 1 and lines[end - 1].endswith(("\n", "\r")))
                    need_eol = had_eol or (end < len(lines))
                    rep_chunk = rep if (not need_eol or rep.endswith(("\n", "\r"))) else (rep + eol)
                new_text = "".join(lines[:start - 1]) + rep_chunk + "".join(lines[end:])
            elif "content" in body:
                new_text = str(body["content"])
                if eol == "\r\n" and "\r\n" not in new_text:
                    new_text = new_text.replace("\n", "\r\n")
            else:
                raise ApiError(400, "expected content or startLine/endLine/replacement")
            if new_text == current_text:
                return {"ok": True, "changed": False, "diffVersion": self.diff_version,
                        "hash": cur_hash, "editedFiles": sorted(round_edits.keys())}
            mode = stat.S_IMODE(os.stat(full).st_mode)
            tmp = "%s.%d.%s.tmp" % (full, os.getpid(), secrets.token_hex(4))
            try:
                with open(tmp, "wb") as fh:
                    fh.write(new_text.encode("utf-8"))
                os.chmod(tmp, mode)
                os.replace(tmp, full)
            except OSError as e:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise ApiError(500, self.tr("写入文件失败：%s", "failed to write file: %s") % e)
            entry = round_edits.get(path)
            if entry is None:
                round_edits[path] = {"before": current_text, "after": new_text, "count": 1, "at": now()}
            else:
                entry["after"] = new_text
                entry["count"] = entry.get("count", 1) + 1
                entry["at"] = now()
                if entry["after"] == entry["before"]:
                    del round_edits[path]
            self.files, self.skipped = self.repo.load()
            self.by_path = {x["path"]: x for x in self.files}
            verdict = st["verdicts"].get(path)
            if verdict and verdict.get("state") == "rewrite":
                del st["verdicts"][path]
            self.diff_version = self.store.bump()
            self.store.save(force=True)
            new_hash = hashlib.sha1(new_text.encode("utf-8")).hexdigest()[:16]
            files_snap = list(self.files)
            result = {"ok": True, "changed": True, "diffVersion": self.diff_version,
                      "hash": new_hash, "editedFiles": sorted(round_edits.keys())}
        if path.lower().endswith(TEX_TRIGGER_EXTS) or self.latex.has_tex:
            self.latex.refresh_files(files_snap, auto_compile=True)
        return result

    def review_text(self, rnd):
        path = os.path.join(self.reviews_dir, "round-%d.md" % rnd)
        if not os.path.exists(path):
            raise ApiError(404, "no review for round %d" % rnd)
        return {"round": rnd, "markdown": read_text(path)}

    # -- threads

    def ask(self, body):
        question = str(body.get("question") or "").strip()
        use_ai = bool(body.get("ai"))
        if not question and not use_ai:
            raise ApiError(400, "empty message")
        if use_ai and not self.explainer.ready():
            raise ApiError(400, self.ai_unavailable())
        job = None
        with self.store.lock:
            st = self.store.data
            tid = body.get("threadId")
            if tid:
                t = st["threads"].get(tid)
                if t is None:
                    raise ApiError(404, "thread %s not found" % tid)
                if body.get("askAuthor") is not None:
                    t["askAuthor"] = bool(body["askAuthor"])
            else:
                path = body.get("file")
                if path is not None and path not in self.by_path:
                    raise ApiError(400, "file not in the diff: %s" % path)
                anchor = clean_anchor(body.get("anchor")) if path else None
                lookup = clean_lookup(body.get("lookup")) if use_ai else None
                if lookup:
                    lookup["key"] = lookup_key(path, anchor, lookup)
                    same = self.reuse_lookup(lookup["key"])
                    if same:
                        return {"thread": same}
                t = {"id": self.store.new_id("T"), "file": path, "anchor": anchor,
                     "kind": "change" if body.get("kind") == "change" else "question",
                     "askAuthor": bool(body.get("askAuthor")), "overview": bool(body.get("overview")),
                     "resolved": False, "round": st["round"], "createdAt": now(), "messages": []}
                if lookup:  # select-to-explain: shown in a popover until the reviewer pins it to the page
                    t.update(lookup=lookup, pinned=False)
                st["threads"][t["id"]] = t
            if question:
                t["messages"].append(self.message("user", question))
            t["resolved"] = False
            if use_ai:
                settings = st["settings"]
                pending = self.message("ai", "", status="pending", tools=[], model=settings.get("model") or "")
                t["messages"].append(pending)
                job = Job("ask", t["id"], pending["id"], self.ask_prompt(t), settings)
            self.store.bump(t)
        if job:
            self.explainer.submit(job)
        return {"thread": t}

    def reuse_lookup(self, key):
        """This round's earlier lookup of the same selection, if it has (or is getting) an answer.
        One that failed or was stopped is dropped instead, so selecting it again starts afresh."""
        st = self.store.data
        for t in list(st["threads"].values()):
            if (t.get("lookup") or {}).get("key") != key or t.get("round") != st["round"]:
                continue
            first = next((m for m in t["messages"] if m["role"] == "ai"), None)
            if first and first.get("status") in ("pending", "done"):
                return t
            if not t.get("pinned"):
                self.drop_thread(t)
        return None

    def drop_thread(self, t):
        for m in t["messages"]:
            if m.get("status") == "pending":
                self.explainer.cancel("%s:%s" % (t["id"], m["id"]))
        self.store.delete("threads", t["id"])

    def update_thread(self, body):
        with self.store.lock:
            t = self.store.data["threads"].get(body.get("id"))
            if t is None:
                raise ApiError(404, "thread not found")
            if body.get("delete"):
                self.drop_thread(t)
                return {"ok": True}
            if "resolved" in body:
                t["resolved"] = bool(body["resolved"])
            if body.get("kind") in ("question", "change"):
                t["kind"] = body["kind"]
            if "askAuthor" in body:
                t["askAuthor"] = bool(body["askAuthor"])
            if "pinned" in body and t.get("lookup"):
                t["pinned"] = bool(body["pinned"])
            self.store.bump(t)
            return {"thread": t}

    def cancel(self, body):
        if body.get("annoId"):
            job = Job("annotate", body["annoId"], None, "", {})
        elif body.get("threadId") and body.get("msgId"):
            job = Job("ask", body["threadId"], body["msgId"], "", {})
        else:
            raise ApiError(400, "nothing to cancel")
        self.explainer.cancel(job.key)
        # Shown as stopped right away: the run may still be queued behind others, may hang, or may
        # not exist any more, and then nothing else would ever end it.
        self.job_done(job, None, None, cancelled=True)
        if body.get("drop"):  # a lookup closed before it was answered: nothing in it is worth keeping
            with self.store.lock:
                t = self.store.data["threads"].get(body.get("threadId"))
                if t and t.get("lookup") and not t.get("pinned") and not answered(t):
                    self.store.delete("threads", t["id"])
        return {"ok": True}

    # -- line-by-line walkthroughs

    def annotate(self, body):
        f = self.by_path.get(body.get("file"))
        if f is None:
            raise ApiError(400, "file not in the diff")
        rows = flat_rows(f)
        if not rows:
            raise ApiError(400, self.tr("这个文件没有可以讲解的文本改动", "this file has no text changes to explain"))
        try:
            a = max(0, int(body.get("rowStart", 0)))
            b = min(len(rows) - 1, int(body.get("rowEnd", len(rows) - 1)))
        except (TypeError, ValueError):
            raise ApiError(400, "bad row range")
        if b < a:
            raise ApiError(400, "empty row range")
        if b - a + 1 > MAX_ANNOTATE_ROWS:
            raise ApiError(400, self.tr("一次最多逐行讲解 %d 行；请选一段（点行号，Shift+点击扩展）或者按 hunk 讲解",
                                        "at most %d lines per walkthrough: select a range or walk through one hunk")
                           % MAX_ANNOTATE_ROWS)
        if not self.explainer.ready():
            raise ApiError(400, self.ai_unavailable())
        with self.store.lock:
            st = self.store.data
            for old in list(st["annotations"].values()):  # a new walkthrough replaces overlapping ones
                if old["file"] == f["path"] and not (old["rowEnd"] < a or old["rowStart"] > b):
                    self.explainer.cancel("%s:" % old["id"])
                    self.store.delete("annotations", old["id"])
            anno = {"id": self.store.new_id("A"), "file": f["path"], "rowStart": a, "rowEnd": b,
                    "hash": f["hash"], "status": "pending", "items": [], "tools": [], "error": None,
                    "round": st["round"], "createdAt": now()}
            st["annotations"][anno["id"]] = anno
            self.store.bump(anno)
            job = Job("annotate", anno["id"], None, self.annotate_prompt(f, a, b), st["settings"])
        self.explainer.submit(job)
        return {"annotation": anno}

    def update_annotation(self, body):
        with self.store.lock:
            anno = self.store.data["annotations"].get(body.get("id"))
            if anno is None:
                raise ApiError(404, "annotation not found")
            if body.get("delete"):
                self.explainer.cancel("%s:" % anno["id"])
                self.store.delete("annotations", anno["id"])
            return {"ok": True}

    # -- explainer callbacks (called from worker threads)

    def _target(self, job):
        """What a run writes to: (annotation, None) or (thread, message). (None, None) once that no
        longer waits for the run: deleted, or stopped by the reviewer while the run was still going."""
        st = self.store.data
        if job.kind == "annotate":
            anno = st["annotations"].get(job.item_id)
            return (anno, None) if anno and anno["status"] == "pending" else (None, None)
        t = st["threads"].get(job.item_id)
        msg = next((m for m in t["messages"] if m["id"] == job.msg_id), None) if t else None
        return (t, msg) if msg and msg.get("status") == "pending" else (None, None)

    def job_model(self, job, model_name):
        with self.store.lock:
            obj, msg = self._target(job)
            if obj is None or msg is None:
                return
            msg["model"] = model_name
            self.store.bump(obj)

    def job_text(self, job, text):
        with self.store.lock:
            obj, msg = self._target(job)
            if obj is None:
                return
            if job.kind == "annotate":
                obj["_raw"] = obj.get("_raw", "") + text  # JSON in the making: not worth showing
            elif msg is not None:
                msg["text"] += text
                self.store.bump(obj)

    def job_tool(self, job, description):
        with self.store.lock:
            obj, msg = self._target(job)
            if obj is None:
                return
            (obj if job.kind == "annotate" else msg or {}).setdefault("tools", []).append(description)
            self.store.bump(obj)

    def job_done(self, job, final, error, cost=None, cancelled=False):
        with self.store.lock:
            obj, msg = self._target(job)
            if obj is None:
                return
            if job.kind == "annotate":
                raw = final or obj.pop("_raw", "")
                obj.pop("_raw", None)
                if cancelled:
                    obj["status"] = "cancelled"
                elif error:
                    obj["status"], obj["error"] = "error", error[:2000]
                else:
                    items = parse_annotation(raw, obj["rowStart"], obj["rowEnd"])
                    if items is None and raw.strip():  # not the requested JSON: show the text as one note
                        items = [{"from": obj["rowStart"], "to": obj["rowEnd"], "note": raw.strip()}]
                        obj["unstructured"] = True
                    obj["items"], obj["status"] = items or [], "done" if items else "error"
                    if not items:
                        obj["error"] = self.tr("解释器没有返回内容", "the explainer returned nothing")
            elif msg is not None:
                if final:
                    msg["text"] = final
                msg["status"] = "cancelled" if cancelled else ("error" if error else "done")
                if error and not cancelled:
                    msg["error"] = error[:2000]
                if cost is not None:
                    msg["cost"] = cost
            self.store.bump(obj)

    def end_orphaned_runs(self):
        """Answers that were still being written when the previous server stopped: no run is behind
        them any more, so they would show as in progress forever."""
        note = self.tr("服务重启了，这个回答没写完。可以再问一次。",
                       "The server restarted before this answer was finished. Please ask again.")
        st = self.store.data
        for t in st["threads"].values():
            for m in t["messages"]:
                if m.get("status") == "pending":
                    m.update(status="error", error=note)
                    self.store.bump(t)
        for anno in st["annotations"].values():
            if anno["status"] == "pending":
                anno.update(status="error", error=note)
                self.store.bump(anno)

    # -- prompts

    def lang(self):
        return LANG_NAMES.get(self.store.data["settings"].get("lang"), "Simplified Chinese")

    def context(self):
        repo = self.repo
        lines = ["Repository: %s (%s)" % (repo.name, repo.root)]
        if repo.patch:
            lines.append("Diff source: patch file %s" % repo.patch)
        elif repo.against:
            lines.append("Diff: this folder compared with an older copy of it, %s (no git involved)" % repo.against)
        elif repo.range:
            lines.append("Diff: commits %s" % repo.base_ref)
        else:
            lines.append("Diff: working tree (uncommitted and untracked files included) vs %s" % (repo.base or "HEAD"))
        listing = ["%s (%s, +%d -%d)" % (f["path"], STATUS_WORDS.get(f["status"], "?"), f["additions"], f["deletions"])
                   for f in self.files[:80]]
        lines.append("Changed files (%d): %s%s" % (len(self.files), "; ".join(listing), " ..." if len(self.files) > 80 else ""))
        if self.notes["summary"]:
            lines += ["", "## Author's notes (from the agent that wrote this change)", self.notes["summary"]]
        round_edits = (self.store.data.get("edits") or {}).get(str(self.store.data["round"])) or {}
        if round_edits:
            lines.append("Reviewer's direct edits in this round (already on disk): " + ", ".join(sorted(round_edits)))
        return "\n".join(lines)

    def whole_diff(self, budget=WHOLE_DIFF_BUDGET):
        out, used = [], 0
        per_file = max(4000, budget // max(1, len(self.files)))
        for i, f in enumerate(self.files):
            body = diff_text(f, budget=per_file) if f["hunks"] else ("(binary file)" if f["binary"] else "(no textual diff)")
            chunk = "### %s (%s)\n%s" % (f["path"], STATUS_WORDS.get(f["status"], "?"), body)
            if used + len(chunk) > budget:
                out.append("... (%d more files omitted; Read them if needed)" % (len(self.files) - i))
                break
            out.append(chunk)
            used += len(chunk)
        return "\n\n".join(out)

    def ask_prompt(self, t):
        lang, lookup = self.lang(), t.get("lookup")
        parts = [PERSONA.format(lang=lang), "", "# Context", self.context()]
        f = self.by_path.get(t.get("file") or "")
        anchor = t.get("anchor")
        if f is not None:
            note = self.notes["files"].get(f["path"])
            if note:
                parts += ["", "## Author's note on %s" % f["path"], note]
            focus = (anchor["rowStart"], anchor["rowEnd"]) if anchor else None
            budget = LOOKUP_DIFF_BUDGET if lookup else FILE_DIFF_BUDGET
            parts += ["", "## Diff of %s (%s)" % (f["path"], STATUS_WORDS.get(f["status"], "changed")),
                      DIFF_LEGEND, "```diff", diff_text(f, focus, budget) or "(no textual diff)", "```"]
            if anchor:
                title = "The lines the reviewer selected"
                if lookup:
                    title = "The lines the selection is in" if lookup["source"] == "code" else "The lines that explanation is about"
                parts += ["", "## %s (%s)" % (title, anchor_label(anchor)), "```diff", "\n".join(anchor["lines"]), "```"]
            elif not lookup:
                parts += ["", "The reviewer is asking about this file as a whole."]
        else:
            if t.get("file"):
                parts += ["", "(%s is no longer part of the diff.)" % t["file"]]
            budget = LOOKUP_DIFF_BUDGET if lookup else WHOLE_DIFF_BUDGET
            parts += ["", "## The whole diff", DIFF_LEGEND, "```diff", self.whole_diff(budget), "```"]
        msgs = [m for m in t["messages"] if m["text"].strip()]
        question = msgs.pop()["text"] if msgs and msgs[-1]["role"] == "user" else ""
        if msgs:
            who = {"user": "Reviewer", "ai": "Explainer (you)", "author": "Author (the agent that wrote the code)"}
            parts += ["", "## Earlier messages in this thread"]
            parts += ["**%s:** %s" % (who[m["role"]], m["text"]) for m in msgs]
        if t.get("overview") and not answered(t):
            parts += ["", OVERVIEW_TASK.format(lang=lang)]
        elif lookup and sum(m["role"] == "user" for m in t["messages"]) <= 1:  # the lookup itself, not a follow-up
            parts += ["", lookup_task(t)]
        else:
            if lookup:
                parts += ["", LOOKUP_FOLLOW_UP.format(text=one_line(lookup["text"], 200))]
            parts += ["", "# The reviewer's question", question or "Explain the selected code."]
        return "\n".join(parts)

    def annotate_prompt(self, f, a, b):
        lang = self.lang()
        parts = [PERSONA.format(lang=lang), "", "# Context", self.context()]
        note = self.notes["files"].get(f["path"])
        if note:
            parts += ["", "## Author's note on %s" % f["path"], note]
        parts += ["", "## Diff of %s, with row ids" % f["path"], "Columns: row id | " + DIFF_LEGEND[9:],
                  "```diff", diff_text(f, (a, b), ids=True), "```", "", ANNOTATE_TASK.format(a=a, b=b, lang=lang)]
        return "\n".join(parts)

    # -- verdicts, settings, submission

    def set_verdict(self, body):
        f = self.by_path.get(body.get("file"))
        if f is None:
            raise ApiError(400, "file not in the diff")
        state = body.get("state") or ""
        if state not in ("", "ok", "rewrite"):
            raise ApiError(400, "state must be ok, rewrite or empty")
        comment = str(body.get("comment") or "").strip()
        created = None
        with self.store.lock:
            st = self.store.data
            if state:
                st["verdicts"][f["path"]] = {"state": state, "hash": f["hash"], "round": st["round"], "at": now()}
            else:
                st["verdicts"].pop(f["path"], None)
            if state == "rewrite" and comment:  # the reason travels to the author as a file-level change request
                created = {"id": self.store.new_id("T"), "file": f["path"], "anchor": None, "kind": "change",
                           "askAuthor": False, "overview": False, "resolved": False, "round": st["round"],
                           "createdAt": now(), "messages": [self.message("user", comment)]}
                st["threads"][created["id"]] = created
                self.store.bump(created)
            self.store.bump()
            return {"ok": True, "thread": created, "verdicts": st["verdicts"]}

    def set_settings(self, body):
        with self.store.lock:
            settings = self.store.data["settings"]
            if "model" in body:
                model = str(body.get("model") or "").strip()
                if model and not MODEL_RE.match(model):
                    raise ApiError(400, "bad model name")
                settings["model"] = model
            if body.get("lang") in LANG_NAMES:
                settings["lang"] = body["lang"]
            if "effort" in body:
                effort = str(body.get("effort") or "")
                if effort not in ("", "low", "medium", "high", "xhigh", "max"):
                    raise ApiError(400, "bad effort level")
                settings["effort"] = effort
            self.store.bump()
            return {"settings": settings}

    def submit(self, body):
        verdict = body.get("verdict")
        if verdict not in VERDICTS:
            raise ApiError(400, "verdict must be approve, comment or changes")
        comment = str(body.get("comment") or "").strip()
        with self.store.lock:
            st = self.store.data
            cur = st["rounds"][str(st["round"])]
            if cur.get("submitted"):
                raise ApiError(409, self.tr("第 %d 轮已经提交过了", "round %d was already submitted") % st["round"])
            markdown, data = self.build_review(verdict, comment)
            stem = os.path.join(self.reviews_dir, "round-%d" % st["round"])
            write_atomic(stem + ".json", json.dumps(data, ensure_ascii=False, indent=2))
            write_atomic(stem + ".md", markdown)
            cur["submitted"] = {"verdict": verdict, "comment": comment, "at": now()}
            self.store.bump()
            self.store.save(force=True)
            return {"ok": True, "round": st["round"], "markdown": markdown}

    def build_review(self, verdict, comment):
        st = self.store.data
        rnd = st["round"]
        threads = sorted(st["threads"].values(), key=lambda t: int(re.sub(r"\D", "", t["id"]) or 0))
        changes = [t for t in threads if t["kind"] == "change" and needs_author(t)]
        questions = [t for t in threads if t["kind"] != "change" and needs_author(t)]
        puzzled = [t for t in threads if t["kind"] != "change" and not t.get("askAuthor") and not t.get("overview")
                   and not t.get("lookup") and t.get("round") == rnd and any(m["role"] == "user" for m in t["messages"])]
        listed = {t["id"] for t in changes + questions}
        looked_up = [t for t in threads if t.get("lookup") and t.get("round") == rnd and t["id"] not in listed
                     and answered(t)]
        verdicts = st["verdicts"]
        rewrite = [f["path"] for f in self.files if verdicts.get(f["path"], {}).get("state") == "rewrite"]
        ok = [f["path"] for f in self.files if verdicts.get(f["path"], {}).get("state") == "ok"]
        discussed = {t.get("file") for t in threads}
        unreviewed = [f["path"] for f in self.files if f["path"] not in verdicts and f["path"] not in discussed]
        repo, stats = self.repo, self.stats()
        md = ["# Diff review · round %d · %s" % (rnd, VERDICTS[verdict]), "",
              "- repo: `%s` · %s · %d files (+%d −%d) · %s" % (
                  repo.root, "compared with folder: `%s`" % repo.against if repo.against else "base: `%s`" % (repo.base or "HEAD"),
                  stats["files"], stats["additions"], stats["deletions"], time.strftime("%Y-%m-%d %H:%M"))]
        if comment:
            md += ["", "## Overall comment（整体意见）", ""] + [("> " + l) if l else ">" for l in comment.splitlines()]
        if changes:
            md += ["", "## Change requests — must address (%d)" % len(changes)]
            for t in changes:
                md += self.thread_md(t, rnd)
        if rewrite:
            md += ["", "## Files marked “needs rewrite” (%d)" % len(rewrite)]
            md += ["- `%s`" % p for p in rewrite]
        if questions:
            md += ["", "## Questions for you, the author — answer each one (%d)" % len(questions)]
            for t in questions:
                md += self.thread_md(t, rnd)
        if puzzled:
            md += ["", "## Code the reviewer had to ask the explainer about (%d)" % len(puzzled),
                   "Not change requests, but a sign this code is hard to read. Consider clearer names, "
                   "simpler structure or a short why-comment."]
            for t in puzzled:
                first = next(m["text"] for m in t["messages"] if m["role"] == "user")
                md.append("- %s · %s: %s" % (t["id"], thread_where(t), one_line(first, 200)))
        if looked_up:
            md += ["", "## What the reviewer looked up with select-to-explain (%d)" % len(looked_up),
                   "They selected a name, a call, a formula or a few lines and got a plain explanation. Not change "
                   "requests: often they had just forgotten what a parameter or a library call means. But where your "
                   "own names or formulas show up here, a clearer name or a short comment would help."]
            for t in looked_up:
                lk = t["lookup"]
                md.append("- %s · %s%s" % (code_span(one_line(lk["text"], 100)), thread_where(t),
                                            " (a word in an explanation)" if lk["source"] == "text" else ""))
        reviewer_edits = []
        round_edits = (st.get("edits") or {}).get(str(rnd)) or {}
        for path in sorted(round_edits):
            entry = round_edits[path]
            before, after = entry.get("before", ""), entry.get("after", "")
            if before == after:
                continue
            udiff = list(difflib.unified_diff(
                before.splitlines(), after.splitlines(),
                fromfile="a/" + path, tofile="b/" + path, lineterm="", n=3))
            if udiff:
                reviewer_edits.append({"path": path, "diff": "\n".join(udiff), "lines": udiff})
        if reviewer_edits:
            md += ["", "## Reviewer's direct edits — already saved to disk (%d)" % len(reviewer_edits),
                   "The reviewer edited these files directly in the diff-review UI during this round. "
                   "Their changes are already on disk: keep them intact and do not overwrite or revert them. "
                   "If further edits are requested below, build on top of what is on disk now."]
            for item in reviewer_edits:
                dlines = item["lines"]
                shown = dlines[:200] + (["... (%d more diff lines)" % (len(dlines) - 200)] if len(dlines) > 200 else [])
                md += ["", "### `%s`" % item["path"], "```diff"] + shown + ["```"]
        if ok or unreviewed:
            md.append("")
        if ok:
            md.append("- understood / OK: " + ", ".join("`%s`" % p for p in ok))
        if unreviewed:
            md.append("- not reviewed: " + ", ".join("`%s`" % p for p in unreviewed))
        md += ["", "## How to respond"] + self.respond_hint(verdict, has_edits=bool(reviewer_edits))
        data = {"round": rnd, "verdict": verdict, "comment": comment, "repo": repo.root, "base": repo.base or "HEAD",
                "changeRequests": [self.thread_brief(t) for t in changes],
                "questions": [self.thread_brief(t) for t in questions],
                "puzzled": [self.thread_brief(t) for t in puzzled],
                "lookups": [{"id": t["id"], "text": t["lookup"]["text"], "source": t["lookup"]["source"],
                             "where": thread_where(t)} for t in looked_up],
                "reviewerEdits": [{"path": e["path"], "diff": e["diff"]} for e in reviewer_edits],
                "files": {"rewrite": rewrite, "ok": ok, "notReviewed": unreviewed}}
        return "\n".join(md) + "\n", data

    def thread_md(self, t, rnd):
        out = ["", "### %s · %s%s" % (t["id"], thread_where(t), "" if t.get("round") == rnd else " · (round %d)" % t["round"])]
        lines = (t.get("anchor") or {}).get("lines") or []
        if lines:
            out += ["```diff"] + lines[:40] + (["... (%d more lines)" % (len(lines) - 40)] if len(lines) > 40 else []) + ["```"]
        for m in t["messages"]:
            text = m["text"].strip()
            if not text:
                continue
            if m["role"] == "user":
                out.append("- **reviewer:** " + text.replace("\n", "\n  "))
            elif m["role"] == "author":
                out.append("- **you (earlier reply):** " + text.replace("\n", "\n  "))
            else:
                out.append("- **explainer said** (excerpt):")
                out += ["  > " + line for line in excerpt(text, 700).splitlines()]
        return out

    @staticmethod
    def thread_brief(t):
        return {"id": t["id"], "file": t.get("file"), "where": thread_where(t),
                "lines": (t.get("anchor") or {}).get("lines") or [],
                "messages": [{"role": m["role"], "text": m["text"]} for m in t["messages"] if m["text"].strip()]}

    def respond_hint(self, verdict, has_edits=False):
        repo = self.repo
        target = " " + target_options(repo)
        cmd = "python3 %s" % shlex.quote(SCRIPT)
        if verdict == "approve":
            if has_edits:
                return ["Approved (note: the reviewer directly edited files on disk above — keep those edits intact). "
                        "Optionally stop the UI: `%s stop%s`" % (cmd, target)]
            return ["Approved: nothing left to change. Optionally stop the UI: `%s stop%s`" % (cmd, target)]
        first = ("1. Address every change request and every file marked “needs rewrite”. The reviewer will not "
                 "accept code they can't follow, so aim for code that reads clearly (direct control flow, fewer "
                 "layers, clear names, small functions, a short comment where the why isn't obvious), not "
                 "cosmetic edits. If you disagree with a request, don't silently skip it: explain in your reply."
                 if verdict == "changes" else
                 "1. Answer the questions. Change code only where an answer shows it is needed.")
        return [first,
                "2. Write a JSON file mapping every thread id above to your reply (the answer, or what you "
                'changed and why), e.g. {"T4": "..."}.',
                "3. Update the notes file (begin with what changed this round) and push the next round:",
                "   `%s start%s --notes NOTES.md --replies REPLIES.json`" % (cmd, target),
                "4. Wait for the next review (run in the background): `%s wait%s`" % (cmd, target)]

    def request_shutdown(self):
        threading.Thread(target=self.httpd.shutdown, daemon=True).start()
        return {"ok": True}


# ----------------------------------------------------------------------------- HTTP

def query_int(query, name):
    try:
        return int((query.get(name) or ["0"])[0] or 0)
    except ValueError:
        raise ApiError(400, "%s must be an integer" % name)


def query_float(query, name):
    try:
        return float((query.get(name) or ["0"])[0] or 0)
    except ValueError:
        raise ApiError(400, "%s must be a number" % name)


ROUTES = {
    ("GET", "/api/ping"): lambda app, body, q: app.ping(waiting=bool(q.get("waiting"))),
    ("GET", "/api/bootstrap"): lambda app, body, q: app.bootstrap(),
    ("GET", "/api/state"): lambda app, body, q: app.state_since(query_int(q, "since")),
    ("GET", "/api/file"): lambda app, body, q: app.file_content((q.get("path") or [""])[0], (q.get("side") or ["new"])[0]),
    ("GET", "/api/review"): lambda app, body, q: app.review_text(query_int(q, "round")),
    ("GET", "/api/latex/status"): lambda app, body, q: app.latex.describe(include_log=bool((q.get("log") or [""])[0])),
    ("GET", "/api/latex/synctex"): lambda app, body, q: app.latex.synctex_locate(
        query_int(q, "page"), query_float(q, "x"), query_float(q, "y"), (q.get("mode") or [""])[0] or None),
    ("GET", "/api/latex/synctex-view"): lambda app, body, q: app.latex.synctex_view(
        (q.get("file") or [""])[0], query_int(q, "line"), (q.get("mode") or [""])[0] or None),
    ("POST", "/api/latex/compile"): lambda app, body, q: app.latex.trigger(body.get("main"), body.get("mode")),
    ("POST", "/api/ask"): lambda app, body, q: app.ask(body),
    ("POST", "/api/thread"): lambda app, body, q: app.update_thread(body),
    ("POST", "/api/cancel"): lambda app, body, q: app.cancel(body),
    ("POST", "/api/annotate"): lambda app, body, q: app.annotate(body),
    ("POST", "/api/annotation"): lambda app, body, q: app.update_annotation(body),
    ("POST", "/api/verdict"): lambda app, body, q: app.set_verdict(body),
    ("POST", "/api/edit"): lambda app, body, q: app.edit_file(body),
    ("POST", "/api/settings"): lambda app, body, q: app.set_settings(body),
    ("POST", "/api/submit"): lambda app, body, q: app.submit(body),
    ("POST", "/api/refresh"): lambda app, body, q: app.refresh(body.get("notes"), body.get("replies"),
                                                              body.get("base"), body.get("newRound"),
                                                              body.get("agent")),
    ("POST", "/api/shutdown"): lambda app, body, q: app.request_shutdown(),
}
QUIET_ROUTES = {("GET", "/api/ping"), ("GET", "/api/state")}  # polling doesn't count as activity


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = APP
    sys_version = ""

    def log_message(self, fmt, *args):
        if self.server.app.opts.verbose:
            sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def address_string(self):
        return "client"

    def send_body(self, code, body, ctype="application/json; charset=utf-8", headers=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        extra = headers or {}
        if not any(k.lower() == "x-frame-options" for k in extra):
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_json(self, obj, code=200):
        self.send_body(code, json.dumps(obj, ensure_ascii=False))

    def token_ok(self, value):
        return bool(value) and hmac.compare_digest(value.encode("utf-8"), self.server.app.token.encode("utf-8"))

    def cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return ""

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        app = self.server.app
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        # /r/<key>/... is about one of the reviews on this machine; plain /api/... (the CLI) is about this one
        m = REVIEW_PATH.match(url.path)
        key, path = (m.group(1), m.group(2)) if m else (None, url.path)
        try:
            if m and path is None:  # /r/<key> → /r/<key>/, so that the page's relative api/... URLs land under it
                return self.send_body(303, b"", "text/plain",
                                      {"Location": url.path + "/" + ("?" + url.query if url.query else "")})
            if method == "GET" and path == "/":
                return self.page(key, query)
            if method == "GET" and path == "/favicon.ico":
                return self.send_body(204, b"", "image/x-icon")
            if not path.startswith("/api/"):
                return self.send_json({"error": "not found"}, 404)
            if method == "GET" and path == "/api/latex/pdf":
                tok = self.headers.get("X-DR-Token", "") or self.cookie_token() or (query.get("token") or [""])[0]
                if not self.token_ok(tok):
                    return self.send_json({"error": "missing or wrong token"}, 401)
                if key and key != app.key:
                    return self.forward(key, method, path, url.query, token=app.token)
                app.last_activity = now()
                mode = (query.get("mode") or [""])[0] or None
                data, fname = app.latex.pdf_bytes(mode)
                safe_name = re.sub(r'[^A-Za-z0-9._-]+', '_', fname) or "preview.pdf"
                return self.send_body(200, data, "application/pdf", {
                    "Content-Disposition": 'inline; filename="%s"' % safe_name,
                    "X-Frame-Options": "SAMEORIGIN",
                })
            if not self.token_ok(self.headers.get("X-DR-Token", "")):
                return self.send_json({"error": "missing or wrong token"}, 401)
            if key and key != app.key:
                return self.forward(key, method, path, url.query)
            body = self.read_json() if method == "POST" else {}
            handler = ROUTES.get((method, path))
            if handler is None:
                return self.send_json({"error": "not found"}, 404)
            if (method, path) not in QUIET_ROUTES:
                app.last_activity = now()
            if path == "/api/bootstrap":  # the page draws its AI buttons from this answer
                app.explainer.detected.wait(DETECT_WAIT)
            with app.store.lock:
                payload = json.dumps(handler(app, body, query), ensure_ascii=False)
            self.send_body(200, payload)
        except ApiError as e:
            self.send_json({"error": str(e)}, e.code)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self.send_json({"error": "%s: %s" % (type(e).__name__, e)}, 500)
            except OSError:
                pass

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 8 * 1024 * 1024:
            raise ApiError(413, "request too large")
        return self.rfile.read(length) if length else b""

    def read_json(self):
        try:
            data = json.loads(self.read_body().decode("utf-8") or "{}")
        except ValueError:
            raise ApiError(400, "invalid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "expected a JSON object")
        return data

    def page(self, key, query):
        """/r/<key>/ is that review's page; / lists the reviews running on this machine."""
        app = self.server.app
        token = (query.get("token") or [""])[0]
        if token:  # trade the URL token for a cookie, then drop it from the address bar
            if not self.token_ok(token):
                return self.send_body(403, DENIED_PAGE, "text/html; charset=utf-8")
            cookie = "%s=%s; Path=/; HttpOnly; SameSite=Strict" % (COOKIE, app.token)
            here = urllib.parse.urlsplit(self.path).path
            return self.send_body(303, b"", "text/plain", {"Location": here, "Set-Cookie": cookie})
        if not self.token_ok(self.cookie_token()):
            return self.send_body(401, DENIED_PAGE, "text/html; charset=utf-8")
        app.last_activity = now()
        if key == app.key or (key and sibling(key)):
            # Every server hands out the same page; its api/... calls go under /r/<key>/ and reach that review.
            return self.send_body(200, read_text(UI_FILE).replace("__DR_TOKEN__", app.token), "text/html; charset=utf-8")
        self.send_body(404 if key else 200, index_page(app, missing=bool(key)), "text/html; charset=utf-8")

    def forward(self, key, method, path, query, token=None):
        """Pass an API call for another review on this machine on to that review's server."""
        body, info, reply = self.read_body() or None, sibling(key), None
        if info:
            conn = connect(info, timeout=60)
            try:
                conn.request(method, path + ("?" + query if query else ""), body=body,
                             headers={"X-DR-Token": token or self.headers.get("X-DR-Token", ""),
                                      "Content-Type": "application/json"})
                resp = conn.getresponse()
                extra = {}
                for h in ("Content-Disposition", "X-Frame-Options"):
                    val = resp.getheader(h)
                    if val:
                        extra[h] = val
                reply = (resp.status, resp.read(), resp.getheader("Content-Type") or "application/json", extra)
            except (OSError, http.client.HTTPException):
                pass  # it stopped just now
            finally:
                conn.close()
        if reply is None:  # the page tells the reviewer this review is over, rather than "can't connect"
            return self.send_json({"error": self.server.app.tr("这个 review 已经停了", "This review has stopped"),
                                   "gone": True}, 404)
        self.send_body(*reply)


class TCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        http.client.HTTPConnection.__init__(self, "localhost", timeout=timeout)
        self.unix_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.unix_path)
        self.sock = sock


def connect(info, timeout):
    """An HTTP connection to the server that `info` (its server.json) describes."""
    if info.get("mode") == "unix":
        return UnixHTTPConnection(info["socket"], timeout)
    return http.client.HTTPConnection("127.0.0.1", info["port"], timeout=timeout)


def api_call(info, method, path, body=None, timeout=10):
    conn = connect(info, timeout)
    try:
        conn.request(method, path, body=None if body is None else json.dumps(body).encode("utf-8"),
                     headers={"X-DR-Token": load_token(), "Content-Type": "application/json"})
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8") or "{}")
        if resp.status >= 400:
            raise RuntimeError(data.get("error") or "HTTP %d" % resp.status)
        return data
    finally:
        conn.close()


def unix_alive(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(1)
    try:
        sock.connect(path)
        return True
    except OSError:
        return False
    finally:
        sock.close()


def point_symlink(link, target):
    tmp = "%s.%d.tmp" % (link, os.getpid())
    try:
        os.symlink(target, tmp)
        os.replace(tmp, link)
    except OSError:
        pass


def hand_over_entry(entry):
    """Point the shared entry socket at another review still running on this machine, or remove it.
    Only servers that write a key in server.json can pass requests on to the others."""
    for info in running_reviews().values():
        if info.get("key") and info.get("socket") and unix_alive(info["socket"]):
            return point_symlink(entry, info["socket"])
    try:
        os.unlink(entry)
    except OSError:
        pass


def bind_tcp(host, preferred):
    error = None
    for port in range(preferred, preferred + 50):
        try:
            return TCPServer((host, port), Handler), port
        except OSError as e:
            error = e
    raise SystemExit("no free port in %d-%d: %s" % (preferred, preferred + 49, error))


def housekeeping(app, httpd):
    idle_limit = app.opts.idle_hours * 3600
    while True:
        time.sleep(2)
        try:
            app.store.save()
        except OSError as e:
            sys.stderr.write("could not save state: %s\n" % e)
        if app.listen.get("mode") == "unix" and not unix_alive(app.listen["current"]):
            point_symlink(app.listen["current"], app.listen["socket"])  # nobody holds the shared entry: take it
        if idle_limit > 0 and now() - app.last_activity > idle_limit and app.explainer.active == 0 and not app.latex.is_compiling():
            sys.stderr.write("idle for %.1f h, shutting down\n" % app.opts.idle_hours)
            httpd.shutdown()
            return


# ----------------------------------------------------------------------------- commands

def cmd_serve(opts):
    app = App(opts)
    mode = opts.listen or ("unix" if is_remote() else "tcp")
    info = {"mode": mode, "pid": os.getpid(), "serverId": app.server_id, "host": socket.gethostname(),
            "repo": app.repo.root, "key": app.key, "startedAt": now()}
    info.update(node_details() if is_remote() else {"remote": False})
    if mode == "unix":
        path = os.path.join(socket_dir(), app.key + ".sock")
        if os.path.exists(path):
            if unix_alive(path):
                raise SystemExit("another diff-review server already listens on %s" % path)
            os.unlink(path)
        umask = os.umask(0o177)
        try:
            httpd = UnixServer(path, Handler)
        finally:
            os.umask(umask)
        os.chmod(path, 0o600)
        # The one socket the SSH forward points at, shared by all reviews on this machine: whichever
        # server holds it passes calls for the others on (see Handler.forward).
        current = os.path.join(os.path.dirname(path), "current.sock")
        point_symlink(current, path)
        info.update(socket=path, current=current, port=opts.port or default_port())
    else:
        httpd, port = bind_tcp(opts.host, opts.port or app.store.data.get("lastPort") or default_port())
        app.store.data["lastPort"] = port
        info.update(port=port, bindHost=opts.host)
    httpd.app, app.httpd, app.listen = app, httpd, info
    info_path = os.path.join(app.state_dir, "server.json")
    write_atomic(info_path, json.dumps(info, indent=2))
    threading.Thread(target=housekeeping, args=(app, httpd), daemon=True).start()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    print("diff-review: serving %s on %s" % (app.repo.root, info.get("socket") or "%s:%d" % (opts.host, info["port"])), flush=True)
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        app.explainer.stop_all()
        app.latex.stop_all()
        app.store.save(force=True)
        try:
            if json.loads(read_text(info_path)).get("pid") == os.getpid():
                os.unlink(info_path)
        except (OSError, ValueError):
            pass
        if mode == "unix":
            try:
                os.unlink(info["socket"])
            except OSError:
                pass
            if os.path.realpath(info["current"]) == os.path.realpath(info["socket"]):
                hand_over_entry(info["current"])


def server_info(sdir):
    """What a state dir's server.json says about its server, if that server runs on this machine."""
    try:
        info = json.loads(read_text(os.path.join(sdir, "server.json")))
    except (OSError, ValueError):
        return None
    if info.get("host") != socket.gethostname() or not pid_alive(info.get("pid")):
        return None
    return info


def live_server(sdir):
    """The running server for a state dir, if it answers a ping."""
    info = server_info(sdir)
    if not info:
        return None
    try:
        info["ping"] = api_call(info, "GET", "/api/ping", timeout=5)
    except Exception:
        return None
    return info


def sibling(key):
    """The server of another review running on this machine, or None."""
    return server_info(os.path.join(cache_root(), key))


def running_reviews():
    """{key: server.json} of every review whose server runs on this machine."""
    root, found = cache_root(), {}
    for key in os.listdir(root) if os.path.isdir(root) else []:
        info = server_info(os.path.join(root, key))
        if info:
            found[key] = info
    return found


def index_page(app, missing):
    """The reviews running on this machine, newest first. `missing`: the one asked for isn't among them."""
    tr, items = app.tr, []
    for key, info in sorted(running_reviews().items(), key=lambda kv: kv[1].get("startedAt", 0), reverse=True):
        try:
            ping = app.ping() if key == app.key else api_call(info, "GET", "/api/ping", timeout=2)
        except Exception:
            continue  # stopping right now
        items.append('<li><a href="/r/%s/"><b>%s</b></a> · %s · %s<br><small>%s</small></li>' % (
            key, html.escape(ping.get("name") or key), tr("第 %d 轮", "round %d") % ping["round"],
            tr("已提交", "submitted") if ping.get("submitted") else tr("等你审", "waiting for you"),
            html.escape(info.get("repo") or "")))
    note = ""
    if missing:
        note = '<p style="border-left:4px solid #d1242f;padding-left:12px">%s</p>' % tr(
            "这个 review 现在没有在跑：可能已经通过并关掉了，或者 6 小时没人用自动退出了。让 agent 重新 start 就能接着看。",
            "This review isn't running any more: it was approved and stopped, or it quit after 6 idle hours. "
            "Ask the agent to start it again.")
    listing = "<ul>%s</ul>" % "".join(items) if items else "<p>%s</p>" % tr(
        "现在一个都没有。", "None right now.")
    return INDEX_PAGE % (note, tr("这台机器上正在跑的 review", "Reviews running on this machine"), listing)


def is_global_ip(ip):
    try:
        return ipaddress.ip_address(ip.split("%")[0]).is_global
    except ValueError:
        return False


def is_local_ip(ip):
    """True when `ip` is assigned to this machine (binding to it only works then)."""
    probe = socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.bind((ip, 0))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def node_address():
    """A public address of this very machine that the reviewer's computer can SSH to, or None.

    Clusters usually put several login nodes behind one login address, so a new SSH
    connection may land on a different node than the one this server runs on, while the
    Unix socket exists only here: the forward has to name this node. Candidates are the
    node's own DNS names (internal and public names often differ by one label, e.g.
    login3.int.example.org and login3.example.org) and the address the current SSH session
    came in on; one counts only if it is public and assigned to this machine."""
    fqdn, short = socket.getfqdn(), socket.gethostname().split(".")[0]
    domain = fqdn.split(".")[1:] if fqdn.split(".")[0] == short else []
    names = [fqdn]
    if len(domain) >= 3:  # drop one label, keeping at least "example.org"
        names += [".".join([short] + domain[:i] + domain[i + 1:]) for i in range(len(domain))]
    names += [".".join([short] + domain[i:]) for i in range(1, len(domain) - 1)]
    for name in dict.fromkeys(names):
        if name.endswith(".arpa"):
            continue
        try:
            addresses = {entry[4][0] for entry in socket.getaddrinfo(name, None)}
        except OSError:
            continue
        if any(is_global_ip(ip) and is_local_ip(ip) for ip in addresses):
            return name
    for ip in (os.environ.get("SSH_CONNECTION") or "").split()[2:3]:
        if is_global_ip(ip) and is_local_ip(ip):
            try:  # prefer its DNS name when that resolves back to it
                name = socket.gethostbyaddr(ip)[0]
                if ip in {entry[4][0] for entry in socket.getaddrinfo(name, None)}:
                    return name
            except OSError:
                pass
            return ip
    return None


def login_address():
    """The address the reviewer logs in with, to hop from it to this node; None if unknown.

    DIFF_REVIEW_SSH_HOST sets it on any site. Digital Research Alliance clusters export
    CC_CLUSTER, and their login address is <cluster>.alliancecan.ca."""
    if os.environ.get("DIFF_REVIEW_SSH_HOST"):
        return os.environ["DIFF_REVIEW_SSH_HOST"]
    cluster = os.environ.get("CC_CLUSTER")
    return "%s.alliancecan.ca" % cluster if cluster else None


def node_details():
    """Where this server runs, for the SSH forwarding instructions."""
    return {"remote": True, "user": getpass.getuser(), "node": socket.gethostname().split(".")[0],
            "nodeAddress": node_address(), "loginAddress": login_address()}


def forward_command(info):
    """The SSH port forward the reviewer runs on their own computer to reach this server."""
    port = info["port"]
    target = info["current"] if info["mode"] == "unix" else "localhost:%d" % port
    user = info.get("user") or getpass.getuser()
    if info.get("nodeAddress"):  # straight to this machine
        return "ssh -fN -L %d:%s %s@%s" % (port, target, user, info["nodeAddress"])
    # no public address of its own: hop to it through the login address
    login = info.get("loginAddress") or "<登录地址>"
    jump = login if "@" in login or login.startswith("<") else "%s@%s" % (user, login)
    return "ssh -fN -J %s -L %d:%s %s@%s" % (jump, port, target, user, info.get("node") or info.get("host"))


def page_url(info):
    host = "localhost" if info["mode"] == "unix" else "127.0.0.1"
    path = "/r/%s/" % info["key"] if info.get("key") else "/"  # servers from before /r/<key>/ write no key
    return "http://%s:%d%s?token=%s" % (host, info["port"], path, load_token())


def target_options(repo):
    """The options that pick this review again in wait / result / status / stop, ready to paste."""
    args = ["--repo", repo.root]
    if repo.patch:
        args += ["--patch", repo.patch]
    if repo.against:
        args += ["--against", repo.against]
    return " ".join(shlex.quote(a) for a in args)


def wait_command(repo):
    """The command that blocks until this review is submitted, ready to paste."""
    return "python3 %s wait %s" % (shlex.quote(SCRIPT), target_options(repo))


def print_banner(info, ping, repo, refreshed=False, result=None):
    stats = ping.get("stats") or {}
    if refreshed and result and result.get("newRound"):
        status = "已推送新一轮"
    else:
        status = "已刷新" if refreshed else "已启动"
    print("✅ diff-review %s · %s · 第 %d 轮 · %d 个文件 (+%d −%d)" % (
        status, ping.get("name"), ping.get("round", 1), stats.get("files", 0), stats.get("additions", 0),
        stats.get("deletions", 0)))
    if "remote" not in info:  # server.json written by an older version
        info.update(node_details() if is_remote() else {"remote": False})
    local = not info["remote"] and info["mode"] == "tcp"
    if local:
        print("   打开： " + page_url(info))
    else:
        node = info.get("node") or info["host"]
        kind = "Unix socket，只有你本人能连" if info["mode"] == "unix" else "TCP 端口 %d" % info["port"]
        # The command and the link come first: some agent harnesses hand over only the first lines of the output.
        print("   在【你自己电脑】的终端里跑一次（它已经在跑就跳过）：")
        print("     " + forward_command(info))
        print("   然后打开： " + page_url(info))
        print("   服务跑在 %s 上（%s）。%s 上所有的 review、之后的每一轮都走上面这条转发。" % (node, kind, node))
        print("   集群的登录地址后面常常有好几个登录节点，新开的 SSH 连接不一定落在 %s 上，所以转发要直接连到这台机器%s。"
              % (node, "" if info.get("nodeAddress") else "（它没有能从外面直接连的地址，所以经登录地址跳过去）"))
        if not info.get("nodeAddress") and not info.get("loginAddress"):
            print("   （<登录地址> 换成你平时 ssh 登录这里用的名字，或者在这台机器上设好 DIFF_REVIEW_SSH_HOST。）")
        print("   第一次可能要过一次二次验证（MFA）、确认一次主机指纹。")
        print("   打不开的话：")
        print("     · 端口被占用（ssh 报 Address already in use，或者页面连到了旧的节点）：先关掉旧的转发，再重跑上面那条命令：")
        print("         pkill -f -- \"-L %d:\"" % info["port"])
        print("       还被占着的话，多半是某个 ssh 主连接带着 LocalForward，用 ssh -O exit <别名> 关掉它。")
        print("     · ssh 报 connect failed / open failed：服务已经停了或换了节点，让 agent 重新 start，用它新给的命令。")
        print("     · 页面提示「需要 token」：用上面带 ?token= 的完整链接。")
        print("   如果你总在 %s 上跑 Claude（比如开在 tmux 里），可以在 ssh config 里把登录用的 Host 固定到这个节点并自动带上转发，" % node)
        print("   以后 ssh 登录就自带转发、同一个链接一直能用：见 diff-review skill 的 references/remote-clusters.md「固定登录节点」。")
    if refreshed:
        print("   已经打开的页面会自动刷新。")
    # The agent reads this right when it decides what to do next: the reviewer is waiting for the link,
    # and the exact command spares a `--help` lookup.
    print("   下一步：先把上面%s发给用户，别的事都放在这之后。然后在后台运行（用户提交后它会打印 review 并退出）："
          % ("的链接" if local else "的转发命令、链接和「打不开的话」"))
    print("     " + wait_command(repo))


def resolve_paths(opts):
    for name in ("notes", "replies", "patch", "against"):
        value = getattr(opts, name, None)
        if value:
            setattr(opts, name, os.path.abspath(os.path.expanduser(value)))


def serve_args(opts, repo):
    args = ["--repo", repo.root]
    backend = opts.backend or detect_caller_backend()
    for flag, value in (("--patch", opts.patch), ("--against", opts.against), ("--base", opts.base), ("--notes", opts.notes),
                        ("--replies", opts.replies), ("--listen", opts.listen), ("--port", opts.port),
                        ("--host", opts.host), ("--model", opts.model), ("--backend", backend),
                        ("--claude", opts.claude), ("--agy", opts.agy), ("--idle-hours", opts.idle_hours)):
        if value is not None:
            args += [flag, str(value)]
    for pattern in opts.exclude or []:
        args += ["--exclude", pattern]
    if opts.no_untracked:
        args.append("--no-untracked")
    if opts.verbose:
        args.append("--verbose")
    return args


def cmd_start(opts):
    resolve_paths(opts)
    repo = Repo(opts.repo, opts.base, opts.patch, not opts.no_untracked, opts.exclude, opts.against)
    sdir = state_dir(repo)
    info = live_server(sdir)
    if info:
        me, owner = current_agent(), info["ping"].get("agent")
        if me and owner and owner != me and not info["ping"].get("submitted") and not opts.take_over:
            print(ANOTHER_AGENT % info["ping"]["round"])
            return 1
        body = {"notes": read_optional(opts.notes), "replies": read_replies(opts.replies), "agent": me}
        if opts.base is not None:
            body["base"] = opts.base
        if opts.new_round:
            body["newRound"] = True
        result = api_call(info, "POST", "/api/refresh", body, timeout=180)
        print_banner(info, api_call(info, "GET", "/api/ping"), repo, refreshed=True, result=result)
        if result.get("unknownReplies"):
            print("⚠ replies 里这些 thread id 不存在或回复为空，已忽略：" + ", ".join(result["unknownReplies"]))
        return 0
    cmd = [sys.executable, SCRIPT, "serve"] + serve_args(opts, repo)
    log_path = os.path.join(sdir, "server.log")
    with open(log_path, "ab") as log:
        log.write(("\n--- %s\n" % time.strftime("%Y-%m-%d %H:%M:%S")).encode("utf-8"))
        log.flush()
        proc = subprocess.Popen(cmd, cwd=repo.root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True, close_fds=True)
    deadline, info = now() + 60, None
    while now() < deadline and proc.poll() is None:
        info = live_server(sdir)
        if info and info.get("pid") == proc.pid:
            break
        info = None
        time.sleep(0.3)
    if not info:
        tail = read_text(log_path)[-3000:] if os.path.exists(log_path) else ""
        print("diff-review server did not come up. Log %s:\n%s" % (log_path, tail), file=sys.stderr)
        return 1
    print_banner(info, info["ping"], repo)
    if opts.open and info["mode"] == "tcp":
        webbrowser.open(page_url(info))
    return 0


def review_path(sdir, rnd):
    return os.path.join(sdir, "reviews", "round-%d.md" % rnd)


def cmd_wait(opts):
    repo = Repo(opts.repo, patch=opts.patch, against=opts.against)
    sdir = state_dir(repo)
    info = live_server(sdir)
    if not info:
        print("没有正在运行的 diff-review（先运行 start）。")
        return 2
    rnd, me = info["ping"]["round"], current_agent()
    deadline = now() + opts.timeout if opts.timeout else None
    failures = 0
    while True:
        try:
            ping = api_call(info, "GET", "/api/ping?waiting=1", timeout=10)  # also tells the server not to quit as idle
            failures = 0
        except Exception:
            ping = None
            failures += 1
            if failures >= 3 and not pid_alive(info["pid"]):
                if os.path.exists(review_path(sdir, rnd)):
                    print(read_text(review_path(sdir, rnd)))
                    return 0
                print("diff-review 已经停了，第 %d 轮没有提交。" % rnd)
                return 3
        owner = ping and ping.get("agent")
        if me and owner and owner != me and ping.get("round") == rnd:
            print("第 %d 轮被另一个 Claude 会话接管了（它用 start --take-over 推送了自己的改动），这一轮不用再等了。"
                  "把这个情况告诉用户。" % rnd)
            return 6
        if ping:
            submitted = ping.get("submitted") if ping.get("round") == rnd else os.path.exists(review_path(sdir, rnd))
            if submitted:
                print(read_text(review_path(sdir, rnd)))
                return 0
            if ping.get("round") != rnd:
                print("已经进入第 %d 轮，第 %d 轮没有提交。" % (ping["round"], rnd))
                return 4
        if deadline and now() > deadline:
            print("第 %d 轮还没提交（等待超时）。再运行一次 wait，或者等用户说提交了再运行 result。" % rnd)
            return 5
        time.sleep(2)


def cmd_result(opts):
    repo = Repo(opts.repo, patch=opts.patch, against=opts.against)
    reviews = os.path.join(state_dir(repo), "reviews")
    rounds = sorted(int(m.group(1)) for m in (re.match(r"round-(\d+)\.md$", n) for n in os.listdir(reviews)) if m) \
        if os.path.isdir(reviews) else []
    if not rounds:
        print("还没有提交过 review。")
        return 2
    rnd = opts.round or rounds[-1]
    if rnd not in rounds:
        print("第 %d 轮没有提交过 review（已提交：%s）。" % (rnd, ", ".join(map(str, rounds))))
        return 2
    print(read_text(review_path(state_dir(repo), rnd)))
    return 0


def cmd_status(opts):
    repo = Repo(opts.repo, patch=opts.patch, against=opts.against)
    sdir = state_dir(repo)
    info = live_server(sdir)
    if not info:
        print("没有正在运行的 diff-review：%s（state: %s）" % (repo.root, sdir))
        return 1
    ping = info["ping"]
    print("diff-review 在运行：pid %s @ %s · 第 %d 轮%s" % (info["pid"], info["host"], ping["round"],
                                                    " · 已提交" if ping.get("submitted") else ""))
    print("  listen: %s" % (info.get("socket") or "127.0.0.1:%d" % info["port"]))
    print("  url:    %s" % page_url(info))
    if info.get("remote") or info["mode"] == "unix":
        if "remote" not in info:
            info.update(node_details())
        print("  ssh:    %s" % forward_command(info))
        print("  free:   pkill -f -- \"-L %d:\"   # 本地端口被旧的转发占着时，先在自己电脑上跑这个" % info["port"])
    print("  state:  %s" % sdir)
    return 0


def cmd_stop(opts):
    repo = Repo(opts.repo, patch=opts.patch, against=opts.against)
    info = live_server(state_dir(repo))
    if not info:
        print("没有正在运行的 diff-review。")
        return 0
    try:
        api_call(info, "POST", "/api/shutdown", {})
    except Exception:
        os.kill(int(info["pid"]), signal.SIGTERM)
    for _ in range(150):  # an explainer run that ignores SIGTERM takes it 5 s to end
        if not pid_alive(info["pid"]):
            break
        time.sleep(0.1)
    print("diff-review 已停止（pid %s）。" % info["pid"])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="diff_review.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")

    def target(p):
        p.add_argument("--repo", default=".", help="any path inside the git repository (default: cwd)")
        p.add_argument("--patch", help="review a unified diff file instead of a git work tree")
        p.add_argument("--against", metavar="OLD_FOLDER",
                       help="no git needed: compare the folder given as --repo with this older copy of it")

    def server_options(p):
        p.add_argument("--base", help="revision to diff against (default HEAD); A..B reviews commits only")
        p.add_argument("--notes", help="markdown notes from the author: overall intent, then '## path' per file")
        p.add_argument("--replies", help='JSON {"T3": "reply", ...} answering review threads')
        p.add_argument("--no-untracked", action="store_true", help="leave untracked files out")
        p.add_argument("--exclude", action="append", help="glob of files to hide (repeatable)")
        p.add_argument("--listen", choices=("tcp", "unix"), help="default: unix over SSH/on clusters, tcp locally")
        p.add_argument("--port", type=int, help="TCP port (tcp) or suggested local port for the SSH forward (unix)")
        p.add_argument("--host", default="127.0.0.1", help="TCP bind address (default 127.0.0.1)")
        p.add_argument("--backend", choices=("agy", "claude"), help="default explainer backend (agy=Antigravity/Gemini, claude=Claude Code; auto-detected by default)")
        p.add_argument("--model", help="explainer model, e.g. agy:gemini-4-neon or claude:sonnet (default: active backend's default)")
        p.add_argument("--claude", help="path to the claude CLI")
        p.add_argument("--agy", help="path to the agy (Antigravity) CLI")
        p.add_argument("--idle-hours", type=float, default=6,
                       help="exit after this long with nobody using the page and no agent in `wait` (0 = never)")
        p.add_argument("--verbose", action="store_true")

    p = sub.add_parser("start", help="start the review server, or push a new round to the running one")
    target(p)
    server_options(p)
    p.add_argument("--new-round", action="store_true", help="start a new round even if this one wasn't submitted")
    p.add_argument("--take-over", action="store_true",
                   help="push even though another Claude session's unsubmitted round of this review is open")
    p.add_argument("--open", action="store_true", help="open the page in the local browser")
    p = sub.add_parser("serve", help="run the server in the foreground")
    target(p)
    server_options(p)
    p = sub.add_parser("wait", help="block until the current round is submitted; print the review")
    target(p)
    p.add_argument("--timeout", type=float, default=0, help="give up after this many seconds (default: wait forever)")
    p = sub.add_parser("result", help="print the latest submitted review")
    target(p)
    p.add_argument("--round", type=int)
    for name, text in (("status", "show the running server"), ("stop", "stop the server")):
        target(sub.add_parser(name, help=text))

    opts = parser.parse_args(argv)
    commands = {"start": cmd_start, "serve": cmd_serve, "wait": cmd_wait, "result": cmd_result,
                "status": cmd_status, "stop": cmd_stop}
    if opts.command not in commands:
        parser.print_help()
        return 2
    return commands[opts.command](opts) or 0


if __name__ == "__main__":
    sys.exit(main())
