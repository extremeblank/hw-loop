"""Tools that give every agent real hands inside the project.

An agent is not a prompt that returns a string any more. It can read, write, edit,
create, move, delete, grep, and run shell commands — but only inside the target repo,
and never on the files that define what "correct" means.

Enforcement is layered so no trick gets around it:
  1. every path tool resolves the path and refuses anything outside the repo
  2. every write/edit/create/move/delete refuses AGENT_WRITE_DENY prefixes
  3. shell commands run with cwd = repo and a timeout
  4. after an agent finishes, `audit_locked()` compares locked-file hashes against the
     snapshot taken before the attempt, so `echo > tb/x.sv` via shell is still caught
     and reverted.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from hwloop import config as cfgmod
from hwloop import display
from hwloop.findings import Finding, from_shell


class ToolError(Exception):
    pass


@dataclass
class ToolCall:
    name: str
    arguments: dict
    result: str = ""
    ok: bool = True
    path: str = ""
    diff: display.Diff | None = None


def _sha(path: Path) -> str:
    if not path.exists():
        return "<absent>"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


class ToolKit:
    """One ToolKit per agent invocation, so per-agent limits are real limits."""

    def __init__(self, cfg, journal, role: str, attempt: int, allowed: list[str],
                 spawner=None):
        self.cfg = cfg
        self.journal = journal
        self.role = role
        self.attempt = attempt
        self.allowed = set(allowed)
        self.spawner = spawner
        self.calls: list[ToolCall] = []
        self.writes: set[str] = set()

    # ------------------------------------------------------------------ paths
    def _resolve(self, rel: str) -> Path:
        if not rel:
            raise ToolError("path must not be empty")
        candidate = (self.cfg.repo_dir / rel) if not Path(rel).is_absolute() else Path(rel)
        rel_within = cfgmod.repo_relative(self.cfg, candidate)
        if not rel_within:
            raise ToolError(
                f"path `{rel}` escapes the target repo ({self.cfg.repo_dir}); "
                f"agents work only inside the repo"
            )
        return candidate.resolve()

    def _assert_writable(self, rel: str) -> None:
        if cfgmod.is_denied(rel):
            raise ToolError(
                f"`{rel}` is harness-locked ({', '.join(cfgmod.AGENT_WRITE_DENY)}). "
                f"The testbench and the goal contract define correctness: fix rtl/, never them."
            )

    # ------------------------------------------------------------------ schema
    def schemas(self) -> list[dict]:
        all_schemas = {
            "read_file": {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file in the repo. Returns numbered lines.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                        },
                        "required": ["path"],
                    },
                },
            },
            "list_dir": {
                "type": "function",
                "function": {
                    "name": "list_dir",
                    "description": "List a directory in the repo.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            },
            "find_files": {
                "type": "function",
                "function": {
                    "name": "find_files",
                    "description": "Glob for files in the repo, e.g. rtl/**/*.sv",
                    "parameters": {
                        "type": "object",
                        "properties": {"glob": {"type": "string"}},
                        "required": ["glob"],
                    },
                },
            },
            "grep": {
                "type": "function",
                "function": {
                    "name": "grep",
                    "description": "Regex search over repo file contents.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "glob": {"type": "string"},
                        },
                        "required": ["pattern"],
                    },
                },
            },
            "write_file": {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Create or overwrite a repo file with the full content.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            "edit_file": {
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": "Replace exact text in a repo file. edits is a list of "
                                   "{old_text,new_text} applied in order.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "edits": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "old_text": {"type": "string"},
                                        "new_text": {"type": "string"},
                                    },
                                    "required": ["old_text", "new_text"],
                                },
                            },
                        },
                        "required": ["path", "edits"],
                    },
                },
            },
            "make_dir": {
                "type": "function",
                "function": {
                    "name": "make_dir",
                    "description": "Create a directory in the repo.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            },
            "move_path": {
                "type": "function",
                "function": {
                    "name": "move_path",
                    "description": "Move or rename a file/directory inside the repo.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "source": {"type": "string"},
                            "destination": {"type": "string"},
                        },
                        "required": ["source", "destination"],
                    },
                },
            },
            "delete_path": {
                "type": "function",
                "function": {
                    "name": "delete_path",
                    "description": "Delete a file or directory inside the repo.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            },
            "run_shell": {
                "type": "function",
                "function": {
                    "name": "run_shell",
                    "description": "Run a shell command with the repo as working directory.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "timeout_s": {"type": "integer"},
                        },
                        "required": ["command"],
                    },
                },
            },
            "run_gates": {
                "type": "function",
                "function": {
                    "name": "run_gates",
                    "description": "Run lint + golden simulation + synthesis + goal contract and "
                                   "report every failure with file, line and cycle.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            "journal_read": {
                "type": "function",
                "function": {
                    "name": "journal_read",
                    "description": "Read the single journal file (what has been done so far).",
                    "parameters": {
                        "type": "object",
                        "properties": {"lines": {"type": "integer"}},
                    },
                },
            },
            "update_notes": {
                "type": "function",
                "function": {
                    "name": "update_notes",
                    "description": "Append to the shared notes.md that every agent reads before working. "
                                   "Record file:line, cycle and decisions meticulously so the next "
                                   "agent does not re-read the codebase. Collaboration, not design.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string",
                                     "description": "markdown section to append, e.g. a numbered list"},
                            "append": {"type": "boolean",
                                        "description": "true = append (default), false = overwrite"},
                        },
                        "required": ["text"],
                    },
                },
            },
            "write_plan": {
                "type": "function",
                "function": {
                    "name": "write_plan",
                    "description": "REPLACE PLAN.md with the complete architecture for this attempt: "
                                   "exact module, ports, signals, widths, constants, FSMs and the "
                                   "numbered implementation order. The implementer builds exactly this "
                                   "and nothing else. Wiped at the start of every attempt.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string",
                                     "description": "the whole plan, markdown, one file"},
                        },
                        "required": ["text"],
                    },
                },
            },
            "write_doc": {
                "type": "function",
                "function": {
                    "name": "write_doc",
                    "description": "Write a .md report into the per-commit cache folder "
                                   "(notes/<commit-sha>/): a scouting map, a plan draft, or any "
                                   "other deliverable for other agents. The folder is named after "
                                   "the GitHub commit this attempt started from, so a commit that "
                                   "was already scouted reuses the files and spends no tokens.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string",
                                      "description": "filename, e.g. scout_03.md or plan_draft.md"},
                            "text": {"type": "string",
                                     "description": "the markdown content"},
                        },
                        "required": ["name", "text"],
                    },
                },
            },
            "spawn_agents": {
                "type": "function",
                "function": {
                    "name": "spawn_agents",
                    "description": "Spawn N sub-agents of a role to work a slice of the job in "
                                   "parallel, each writing its report to the per-commit cache with "
                                   "write_doc. Use it to fan out: scout 6+ scouts over parts of the "
                                   "codebase, or architects over plan sections. Bounded by the "
                                   "harness (SPAWN_MAX); sub-agents cannot spawn further.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string",
                                       "description": "scout, architect or verifier"},
                            "task": {"type": "string",
                                      "description": "the slice each sub-agent must cover"},
                            "count": {"type": "integer",
                                       "description": "how many sub-agents (1..SPAWN_MAX)"},
                        },
                        "required": ["role", "task", "count"],
                    },
                },
            },
        }
        return [all_schemas[n] for n in self.allowed if n in all_schemas]

    # ------------------------------------------------------------------ dispatch
    def execute(self, name: str, arguments: dict) -> str:
        if name not in self.allowed:
            raise ToolError(f"tool `{name}` is not permitted for role {self.role}")
        handler = getattr(self, f"_t_{name}", None)
        if handler is None:
            raise ToolError(f"unknown tool `{name}`")
        watched = self._watch_targets(name, arguments)
        before = {p: self._read_text(p) for p in watched}
        try:
            result = handler(**arguments)
        except TypeError as exc:
            raise ToolError(f"bad arguments for `{name}`: {exc}") from exc
        rel = cfgmod.repo_relative(self.cfg, watched[0]) if watched else ""
        self.calls.append(ToolCall(name=name, arguments=arguments, result=result[:2000],
                                   path=rel, diff=self._make_diff(watched, before)))
        self.journal.tool(self.role, name, result[:200])
        return result

    # ---------------------------------------------------------------- change capture
    def _watch_targets(self, name: str, arguments: dict) -> list[Path]:
        """Files a call is about to change, so the board can show a real diff."""
        if name not in display.FILE_TOOLS:
            return []
        keys = ["path"] if name != "move_path" else ["source", "destination"]
        out: list[Path] = []
        for key in keys:
            raw = arguments.get(key)
            if not isinstance(raw, str):
                continue
            try:
                out.append(self._resolve(raw))
            except ToolError:
                continue
        return out

    def _read_text(self, path: Path) -> str | None:
        if not path.is_file():
            return None
        try:
            if path.stat().st_size > display.MAX_DIFF_FILE_CHARS:
                return None
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def _make_diff(self, watched: list[Path], before: dict[Path, str | None]):
        if not watched:
            return None
        if len(watched) == 2:  # move_path: diff the source against its new location
            src, dst = watched
            return display.diff_texts(cfgmod.repo_relative(self.cfg, src),
                                      before.get(src), self._read_text(dst))
        target = watched[0]
        return display.diff_texts(cfgmod.repo_relative(self.cfg, target),
                                  before.get(target), self._read_text(target))

    # ------------------------------------------------------------------ implementations
    def _t_read_file(self, path: str, start_line: int | None = None,
                     end_line: int | None = None) -> str:
        p = self._resolve(path)
        if not p.is_file():
            raise ToolError(f"{path} is not a file")
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        lo = 1 if start_line is None else max(1, int(start_line))
        hi = len(lines) if end_line is None else min(len(lines), int(end_line))
        if hi - lo > 800:
            hi = lo + 800
        body = "\n".join(f"{i:4d}| {lines[i-1]}" for i in range(lo, hi + 1))
        return f"{path} lines {lo}-{hi} of {len(lines)}\n{body}"

    def _t_list_dir(self, path: str = ".") -> str:
        p = self._resolve(path)
        if not p.is_dir():
            raise ToolError(f"{path} is not a directory")
        entries = []
        for child in sorted(p.iterdir(), key=lambda c: (c.is_dir(), c.name)):
            entries.append(f"{'d' if child.is_dir() else '-'} {child.relative_to(self.cfg.repo_dir)}")
        return "\n".join(entries[:400]) or "(empty)"

    def _t_find_files(self, glob: str) -> str:
        hits = sorted(
            cfgmod.repo_relative(self.cfg, p)
            for p in self.cfg.repo_dir.glob(glob)
            if cfgmod.repo_relative(self.cfg, p)
        )
        return "\n".join(hits[:400]) or f"no matches for {glob}"

    def _t_grep(self, pattern: str, glob: str = "**/*") -> str:
        import re as _re

        rx = _re.compile(pattern)
        out: list[str] = []
        for p in sorted(self.cfg.repo_dir.glob(glob)):
            if not p.is_file():
                continue
            rel = cfgmod.repo_relative(self.cfg, p)
            if not rel or cfgmod.is_ignored(rel):
                continue
            try:
                for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        out.append(f"{rel}:{i}: {line.strip()[:200]}")
                        if len(out) > 200:
                            return "\n".join(out)
            except (UnicodeDecodeError, OSError):
                continue
        return "\n".join(out) or f"no match for {pattern}"

    def _t_write_file(self, path: str, content: str) -> str:
        p = self._resolve(path)
        rel = cfgmod.repo_relative(self.cfg, p)
        self._assert_writable(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        existed = p.exists()
        p.write_text(content, encoding="utf-8")
        self.writes.add(rel)
        return f"{'overwrote' if existed else 'created'} {rel} ({len(content)} chars)"

    def _t_edit_file(self, path: str, edits: list[dict]) -> str:
        p = self._resolve(path)
        rel = cfgmod.repo_relative(self.cfg, p)
        self._assert_writable(rel)
        if not p.is_file():
            raise ToolError(f"{path} does not exist; use write_file")
        text = p.read_text(encoding="utf-8")
        done: list[str] = []
        for i, e in enumerate(edits):
            old = e.get("old_text", "")
            new = e.get("new_text", "")
            if old == "":
                raise ToolError(f"edit {i}: old_text must not be empty")
            count = text.count(old)
            if count == 0:
                raise ToolError(
                    f"edit {i}: old_text not found in {rel}. Read the file first and copy the "
                    f"exact lines."
                )
            if count > 1:
                raise ToolError(
                    f"edit {i}: old_text matches {count} places in {rel}; include more context."
                )
            text = text.replace(old, new, 1)
            done.append(f"edit {i} applied")
        p.write_text(text, encoding="utf-8")
        self.writes.add(rel)
        return f"edited {rel}: " + "; ".join(done)

    def _t_make_dir(self, path: str) -> str:
        p = self._resolve(path)
        self._assert_writable(cfgmod.repo_relative(self.cfg, p))
        p.mkdir(parents=True, exist_ok=True)
        return f"created directory {cfgmod.repo_relative(self.cfg, p)}"

    def _t_move_path(self, source: str, destination: str) -> str:
        src = self._resolve(source)
        dst = self._resolve(destination)
        self._assert_writable(cfgmod.repo_relative(self.cfg, src))
        self._assert_writable(cfgmod.repo_relative(self.cfg, dst))
        if not src.exists():
            raise ToolError(f"{source} does not exist")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        self.writes.add(cfgmod.repo_relative(self.cfg, dst))
        return f"moved {source} -> {destination}"

    def _t_delete_path(self, path: str) -> str:
        p = self._resolve(path)
        rel = cfgmod.repo_relative(self.cfg, p)
        self._assert_writable(rel)
        if p.is_dir():
            import shutil

            shutil.rmtree(p)
        elif p.exists():
            p.unlink()
        else:
            raise ToolError(f"{path} does not exist")
        self.writes.add(rel)
        return f"deleted {rel}"

    def _t_run_shell(self, command: str, timeout_s: int | None = None) -> str:
        if not self.cfg.allow_shell:
            raise ToolError("shell access is disabled")
        limit = int(timeout_s or self.cfg.shell_timeout_s)
        limit = max(5, min(limit, 600))
        try:
            res = subprocess.run(
                command, shell=True, cwd=self.cfg.repo_dir,
                text=True, capture_output=True, timeout=limit,
            )
        except subprocess.TimeoutExpired:
            return f"command timed out after {limit}s: {command}"
        out = (res.stdout or "") + (("\n" + res.stderr) if res.stderr else "")
        out = out.strip()
        clipped = out[-4000:] if len(out) > 4000 else out
        self.writes.add("__shell__")
        header = f"$ {command}  (exit {res.returncode})"
        return header + "\n" + (clipped or "(no output)")

    def _t_run_gates(self) -> str:
        from hwloop.gates import concise_gate_summary, run_all_gates

        results, _report = run_all_gates(self.cfg, self.attempt)
        return concise_gate_summary(results)

    def _t_journal_read(self, lines: int | None = None) -> str:
        return self.journal.tail(int(lines or 120))

    def _t_update_notes(self, text: str, append: bool = True) -> str:
        """Append to the shared notes.md. Collaboration, never counted as a design write."""
        if not isinstance(text, str) or not text.strip():
            raise ToolError("text must be a non-empty string")
        path = self.cfg.shared_notes
        rel = cfgmod.repo_relative(self.cfg, path)
        if not rel:
            raise ToolError("the shared notes file must live inside the repo")
        section = f"\n\n## {self.role}\n{text.strip()}\n"
        if append and path.exists():
            body = path.read_text(encoding="utf-8") + section
        else:
            body = f"# hw-loop shared working notes\n{section}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return f"notes updated by {self.role} ({len(text.strip())} chars)"

    def _t_write_plan(self, text: str) -> str:
        """Replace PLAN.md with the architect's complete plan for this attempt.

        Collaboration, never counted as a design write: the implementer's own edits are
        what the no-edit nudge watches.
        """
        if not isinstance(text, str) or not text.strip():
            raise ToolError("text must be a non-empty string")
        path = self.cfg.shared_plan
        rel = cfgmod.repo_relative(self.cfg, path)
        if not rel:
            raise ToolError("the plan file must live inside the repo")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.strip() + "\n", encoding="utf-8")
        return f"plan replaced by {self.role} ({len(text.strip())} chars)"

    def _t_write_doc(self, name: str, text: str) -> str:
        """Write a report into notes/<commit-sha>/, the per-commit cache."""
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ToolError("name must be a plain filename like scout_03.md")
        if not isinstance(text, str) or not text.strip():
            raise ToolError("text must be a non-empty string")
        path = self.cfg.notes_cache_for(self.cfg.current_upstream) / name
        rel = cfgmod.repo_relative(self.cfg, path)
        if not rel:
            raise ToolError("the cache must live inside the repo")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.strip() + "\n", encoding="utf-8")
        return f"doc written: notes/{self.cfg.current_upstream or 'nosha'}/{name} ({len(text.strip())} chars)"

    def _t_spawn_agents(self, role: str, task: str, count: int) -> str:
        """Fan out: run sub-agents that each write a report into the per-commit cache."""
        if self.spawner is None:
            raise ToolError("spawn_agents is only available to top-level scout/architect/verifier")
        if role not in ("scout", "architect", "verifier"):
            raise ToolError("spawn_agents role must be scout, architect or verifier")
        if not isinstance(count, int) or count < 1:
            raise ToolError("count must be a positive integer")
        cap = max(1, self.cfg.max_spawned_agents)
        if count > cap:
            count = cap
        outcomes = self.spawner(role, task, count)
        lines = [f"spawned {count} {role}(s); each wrote a doc into notes/<commit>:"]
        for o in outcomes:
            lines.append(f"- {o.brief()}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ audit
    def snapshot_locked(self) -> dict[str, str]:
        snap: dict[str, str] = {}
        for prefix in cfgmod.AGENT_WRITE_DENY:
            base = self.cfg.repo_dir / prefix
            if base.is_dir():
                for f in sorted(base.rglob("*")):
                    if f.is_file():
                        snap[cfgmod.repo_relative(self.cfg, f)] = _sha(f)
            elif base.is_file():
                snap[prefix] = _sha(base)
        return snap

    def audit_locked(self, snapshot: dict[str, str]) -> list[Finding]:
        """Any locked file whose hash moved is a tampering attempt."""
        findings: list[Finding] = []
        for rel, digest in snapshot.items():
            now = _sha(self.cfg.repo_dir / rel)
            if now != digest:
                findings.append(Finding(
                    stage="TAMPER",
                    attempt=self.attempt,
                    file=rel,
                    message=(f"harness-locked file `{rel}` was modified by {self.role} "
                             f"(hash {digest} -> {now}); it has been restored and the attempt is void"),
                    fix_hint="never edit tb/, goals/ or the journal; change rtl/ only",
                ))
        return findings
