from llm_client import call_llm
from skill_loader import load_skill


def run_architect(
    task: str,
    candidate_files: list[str],
    diff_stat: str,
    last_feedback: str,
    attempt: int,
) -> str:
    skill = load_skill("architect")
    user_prompt = (
        f"Task: {task}\n"
        f"Attempt: {attempt}\n"
        f"Git diff --stat:\n{diff_stat or '(clean)'}\n"
        f"Candidate files:\n" + "\n".join(candidate_files[:250]) + "\n"
        f"Prior feedback:\n{last_feedback[-2500:] if last_feedback else '(none)'}"
    )
    return call_llm(skill, user_prompt, max_tokens=750, temperature=0.2)
