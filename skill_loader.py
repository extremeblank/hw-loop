"""Load a role's skill sheet.

Each agent's system prompt gets the contents of `skills/<role>.md` (the domain
knowledge and working method for that role). A missing file is fine: the role
simply runs without extra skill text. `SKILLS_DIR` can be pointed elsewhere for
experiments, but it defaults to the repo's own `skills/` directory.
"""

import os
from pathlib import Path

SKILLS_DIR = Path(os.environ.get("SKILLS_DIR", str(Path(__file__).resolve().parent / "skills")))

FALLBACK_SKILLS = {
    "architect": "You are an RTL planner. Pick one file under rtl/ or src/ and state exact invariants.",
    "implementer": "You are an RTL implementer. Edit files under rtl/ with edit_file/write_file.",
    "verifier": "You are an RTL verification critic. Diagnose build/sim/synth failures concisely.",
}


def load_skill(role_name: str) -> str:
    """The skill sheet for a role, or '' when the role has none."""
    skill_path = SKILLS_DIR / f"{role_name}.md"
    if skill_path.is_file():
        content = skill_path.read_text(encoding="utf-8").strip()
        if content:
            return content
    return FALLBACK_SKILLS.get(role_name, "")
