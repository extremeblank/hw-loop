import os
from pathlib import Path

SKILLS_DIR = Path(os.environ.get("SKILLS_DIR", str(Path.home() / "hw-loop/skills")))

FALLBACK_SKILLS = {
    "architect": "You are an RTL planner. Pick one file under rtl/ or src/ and state exact invariants.",
    "implementer": "You are an RTL implementer. Output only FILE: <path> followed by a fenced code block.",
    "verifier": "You are an RTL verification critic. Diagnose build/sim/synth failures concisely.",
}


def load_skill(role_name: str) -> str:
    skill_path = SKILLS_DIR / f"{role_name}.md"
    if skill_path.is_file():
        content = skill_path.read_text(encoding="utf-8").strip()
        if content:
            return content
    return FALLBACK_SKILLS[role_name]
