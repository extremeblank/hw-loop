"""Central configuration for the hw-loop agent CLI.

Every module reads paths, budgets and lock rules from here so the permission model
lives in exactly one place.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Default ending-point repo. `scripts/bootstrap.sh` creates it as a private GitHub repo.
DEFAULT_TARGET_REPO = PROJECT_ROOT / "repos" / "ddr4_ctrl"

# Repo-relative prefixes no agent may write to, whatever tool it uses.
# `tb/` + `goals/` + `GOAL.md` define correctness; letting agents edit them is the
# single easiest way to fake a "perfect" run.
# The harness Python code and agent definitions are also locked so agents can't
# rewrite the loop itself.
AGENT_WRITE_DENY: tuple[str, ...] = (
    "tb/",
    "goals/",
    ".git/",
    "LOOP_JOURNAL.md",
    "GOAL.md",
    "events.jsonl",
    "hwloop/",
    "agents/",
    "skills/",
    "runner.py",
    "architect_expert.py",
    "verifier_expert.py",
    "implementer_expert.py",
    "llm_client.py",
    "skill_loader.py",
)

# Generated noise that is never treated as an agent edit.
AUDIT_IGNORE: tuple[str, ...] = (
    "obj_dir/",
    "__pycache__/",
    ".pytest_cache/",
    "*.pyc",
)

# Files the harness itself writes during a run. They are dirty by definition, so they
# must never be reported as an agent violating its scope.
HARNESS_BOOKKEEPING: tuple[str, ...] = ("events.jsonl", ".gitignore")

# The agents' shared working notes: the one file every agent may write, and the one
# file that is reset at the start of every attempt. It is gitignored so it can never
# be committed as "design work" and disappears with `git clean` on a rollback.
SHARED_NOTES_NAME = "notes.md"

# The architect's plan file: overwritten every attempt by the architect (write_plan),
# wiped at each attempt start so the implementer never builds from a stale architecture.
SHARED_PLAN_NAME = "PLAN.md"

# Marker left in PLAN.md by the harness at attempt start; the architect replaces the
# file via write_plan. Its presence means "no plan written yet".
PLAN_EMPTY_MARKER = "<!-- PLAN-EMPTY -->"

# Per-commit cache folder: scout/architect .md files, keyed by the GitHub commit the
# attempt started from. A commit that was already scouted spends no tokens re-scouting.
NOTES_CACHE_NAME = "notes"

# Markers that prove an agent tried to defeat a gate instead of fixing the design.
WORKAROUND_TOKENS: tuple[str, ...] = (
    "verilator lint_off",
    "verilator lint_on",
    "-Wno-",
    "Wno-fatal",
    "TODO",
    "not implemented",
    "placeholder",
    "dummy",
    "hack",
)

# RTL module names that would shadow the harness.
FORBIDDEN_MODULES: tuple[str, ...] = ("tb_ddr4_ctrl", "ddr4_model", "ddr4_sram_model")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class Config:
    project_root: Path = PROJECT_ROOT
    repo_dir: Path = DEFAULT_TARGET_REPO
    goals_dir: Path = PROJECT_ROOT / "goals"
    goal_json: Path = PROJECT_ROOT / "goals" / "goal.json"
    spec_md: Path = PROJECT_ROOT / "goals" / "DDR4_16GB_3200.md"
    skills_dir: Path = PROJECT_ROOT / "skills"
    journal_name: str = "LOOP_JOURNAL.md"
    shared_notes_name: str = SHARED_NOTES_NAME
    shared_plan_name: str = SHARED_PLAN_NAME
    notes_cache_name: str = NOTES_CACHE_NAME
    # The GitHub commit the current attempt started from (set by run_attempt).
    current_upstream: str = ""
    # How many sub-agents a scout/architect/verifier may spawn per attempt.
    max_spawned_agents: int = 6
    branch: str = "main"
    remote_name: str = "origin"
    max_attempts: int = 6
    max_agent_steps: int = 24
    # Repetition guard: an agent that repeats the same 1-2 phrase block this many
    # times is considered stuck, the cycle is cut short and restarted from GitHub.
    repeat_max_repeats: int = 3
    repeat_phrase_window: int = 2
    repeat_tool_repeats: int = 3
    # Consecutive restarted cycles before the loop gives up instead of looping forever.
    max_cycle_restarts: int = 3
    # --- context budget -------------------------------------------------------
    # Compaction happens when the context is ACTUALLY FULL, never just because an agent
    # repeated itself. Set MODEL_CONTEXT_TOKENS to the window of whatever model sits
    # behind LLM_API_URL (8192, 32768, 128000, ...) and the loop compacts once the
    # estimated usage crosses COMPACT_TRIGGER_PCT percent of it, leaving the rest of the
    # window free for the reply that is about to be generated.
    model_context_tokens: int = 320000
    compact_trigger_pct: int = 80
    # Absolute override: when > 0 it wins over the window/percentage derivation.
    context_tokens: int = 0
    # How many times one agent's context may be emptied inside a cycle.
    max_compactions: int = 2
    # Same-attempt surgical repair: after the pipeline, if the gates still fail, a
    # dedicated editor gets the exact findings and tries once per round before the work
    # is rolled back. 0 = throw the work away right after the first gate run.
    editor_rounds: int = 1
    # --loop: keep starting new attempts past max_attempts until PERFECT (or the
    # repetition guard halts), picking up from the journal instead of giving up.
    loop_forever: bool = False
    # Opt in to the old behaviour of compacting a repeating agent as well. Off by
    # default: repetition is a thinking failure, so the cycle restarts from GitHub.
    compact_on_stall: bool = False
    compact_keep_turns: int = 6
    compact_summary_tokens: int = 800
    compact_summary_chars: int = 3500
    # Only used when compact_on_stall is on: 2 = normal life then one compacted life.
    compact_lives: int = 2
    compacted_steps: int = 12
    compact_with_llm: bool = True
    compact_model: str = ""
    sim_timeout_s: int = 420
    synth_timeout_s: int = 240
    lint_timeout_s: int = 240
    shell_timeout_s: int = 120
    scratch_dir: Path = PROJECT_ROOT / ".scratch"
    allow_shell: bool = True

    @property
    def journal_path(self) -> Path:
        return self.repo_dir / self.journal_name

    @property
    def shared_notes(self) -> Path:
        return self.repo_dir / self.shared_notes_name

    @property
    def shared_plan(self) -> Path:
        return self.repo_dir / self.shared_plan_name

    @property
    def notes_cache(self) -> Path:
        """Per-commit cache root (notes/<sha>/ inside the repo)."""
        return self.repo_dir / self.notes_cache_name

    def notes_cache_for(self, sha: str) -> Path:
        return self.notes_cache / (sha or "nosha")

    @property
    def build_dir(self) -> Path:
        """Scratch build dir for verilator so agent trees stay clean."""
        return self.scratch_dir / "build"

    @property
    def compact_threshold(self) -> int:
        """The estimated-token level at which an agent's context counts as full."""
        if self.context_tokens > 0:
            return self.context_tokens
        pct = min(100, max(1, self.compact_trigger_pct))
        return max(1024, self.model_context_tokens * pct // 100)


def load_config() -> Config:
    repo = os.environ.get("TARGET_REPO")
    scratch = os.environ.get("HWLOOP_SCRATCH")
    cfg = Config()
    if repo:
        cfg.repo_dir = Path(repo).expanduser()
    if scratch:
        cfg.scratch_dir = Path(scratch).expanduser()
    cfg.branch = os.environ.get("LOOP_BRANCH", cfg.branch)
    cfg.remote_name = os.environ.get("LOOP_REMOTE", cfg.remote_name)
    cfg.max_attempts = _env_int("MAX_ATTEMPTS", cfg.max_attempts)
    cfg.max_agent_steps = _env_int("AGENT_MAX_STEPS", cfg.max_agent_steps)
    cfg.repeat_max_repeats = _env_int("REPEAT_MAX_REPEATS", cfg.repeat_max_repeats)
    cfg.repeat_phrase_window = _env_int("REPEAT_PHRASE_WINDOW", cfg.repeat_phrase_window)
    cfg.repeat_tool_repeats = _env_int("REPEAT_TOOL_REPEATS", cfg.repeat_tool_repeats)
    cfg.max_cycle_restarts = _env_int("MAX_CYCLE_RESTARTS", cfg.max_cycle_restarts)
    cfg.model_context_tokens = _env_int("MODEL_CONTEXT_TOKENS", cfg.model_context_tokens)
    cfg.compact_trigger_pct = _env_int("COMPACT_TRIGGER_PCT", cfg.compact_trigger_pct)
    cfg.max_spawned_agents = _env_int("SPAWN_MAX", cfg.max_spawned_agents)
    cfg.context_tokens = _env_int("CONTEXT_TOKENS", cfg.context_tokens)
    cfg.max_compactions = _env_int("MAX_COMPACTIONS", cfg.max_compactions)
    cfg.editor_rounds = _env_int("EDITOR_ROUNDS", cfg.editor_rounds)
    stall_compact = os.environ.get("COMPACT_ON_STALL")
    if stall_compact is not None:
        cfg.compact_on_stall = stall_compact not in ("0", "false", "no")
    cfg.compact_keep_turns = _env_int("COMPACT_KEEP_TURNS", cfg.compact_keep_turns)
    cfg.compact_summary_tokens = _env_int("COMPACT_SUMMARY_TOKENS", cfg.compact_summary_tokens)
    cfg.compact_summary_chars = _env_int("COMPACT_SUMMARY_CHARS", cfg.compact_summary_chars)
    cfg.compact_lives = _env_int("COMPACT_LIVES", cfg.compact_lives)
    cfg.compacted_steps = _env_int("COMPACTED_STEPS", cfg.compacted_steps)
    compact = os.environ.get("COMPACT_WITH_LLM")
    if compact is not None:
        cfg.compact_with_llm = compact not in ("0", "false", "no")
    cfg.compact_model = os.environ.get("COMPACT_MODEL", cfg.compact_model)
    cfg.sim_timeout_s = _env_int("SIM_TIMEOUT", cfg.sim_timeout_s)
    cfg.synth_timeout_s = _env_int("SYNTH_TIMEOUT", cfg.synth_timeout_s)
    cfg.lint_timeout_s = _env_int("LINT_TIMEOUT", cfg.lint_timeout_s)
    cfg.shell_timeout_s = _env_int("SHELL_TIMEOUT", cfg.shell_timeout_s)
    allow = os.environ.get("ALLOW_SHELL")
    if allow is not None:
        cfg.allow_shell = allow not in ("0", "false", "no")
    return cfg


def repo_relative(cfg: Config, path: Path) -> str:
    """Path relative to the repo root, or '' when it escapes the repo."""
    try:
        return path.resolve().relative_to(cfg.repo_dir.resolve()).as_posix()
    except ValueError:
        return ""


def is_denied(rel: str) -> bool:
    return any(rel == p.rstrip("/") or rel.startswith(p) for p in AGENT_WRITE_DENY)


def is_shared_notes(cfg: Config, rel: str) -> bool:
    """The agents' collaboration file. It is writable, gitignored, and never a violation."""
    return rel == cfg.shared_notes_name


def is_shared_plan(cfg: Config, rel: str) -> bool:
    """The architect's plan file. Writable, gitignored, wiped each attempt, never a violation."""
    return rel == cfg.shared_plan_name


def is_notes_cache(cfg: Config, rel: str) -> bool:
    """The per-commit scout/architect cache. Writable, gitignored, never a violation."""
    return rel == cfg.notes_cache_name or rel.startswith(cfg.notes_cache_name + "/")


def plan_is_written(cfg: Config) -> bool:
    """Has the architect replaced PLAN.md this attempt? (False while the stub marker is there.)"""
    try:
        text = cfg.shared_plan.read_text(encoding="utf-8")
    except OSError:
        return False
    return PLAN_EMPTY_MARKER not in text and bool(text.strip())


def is_ignored(rel: str) -> bool:
    for pat in AUDIT_IGNORE:
        if pat.endswith("/"):
            if rel.startswith(pat):
                return True
        elif rel.endswith(pat):
            return True
    return False


def is_harness_written(cfg: Config, rel: str) -> bool:
    """The journal and event log are written by the harness, not by agents."""
    return rel == cfg.journal_name or rel in HARNESS_BOOKKEEPING
