import shutil
import subprocess
from pathlib import Path
from llm_client import call_llm
from skill_loader import load_skill


def run_gates(repo_dir: Path) -> tuple[bool, str]:
    output_parts: list[str] = []
    rtl_dir = repo_dir / "rtl"

    hdl_files: list[str] = []
    if rtl_dir.is_dir():
        for ext in ("*.sv", "*.v"):
            for p in sorted(rtl_dir.rglob(ext)):
                hdl_files.append(str(p.relative_to(repo_dir)))

    if shutil.which("verilator") and hdl_files:
        res = subprocess.run(
            ["verilator", "--lint-only", "-Wall", *hdl_files],
            cwd=repo_dir,
            text=True,
            capture_output=True,
            timeout=180,
        )
        output_parts.append(f"[verilator rc={res.returncode}]\n{res.stdout}\n{res.stderr}")
        if res.returncode != 0:
            return False, "\n".join(output_parts)

    if shutil.which("pytest") and (repo_dir / "sim").is_dir():
        res = subprocess.run(
            ["pytest", "-q", "sim"],
            cwd=repo_dir,
            text=True,
            capture_output=True,
            timeout=240,
        )
        output_parts.append(f"[pytest rc={res.returncode}]\n{res.stdout}\n{res.stderr}")
        if res.returncode != 0:
            return False, "\n".join(output_parts)

    if shutil.which("yosys") and hdl_files:
        top_module = Path(hdl_files[0]).stem
        script = (
            f"read_verilog -sv {' '.join(hdl_files)}; "
            f"hierarchy -check -top {top_module}; "
            f"proc; opt; fsm; opt; stat"
        )
        res = subprocess.run(
            ["yosys", "-q", "-p", script],
            cwd=repo_dir,
            text=True,
            capture_output=True,
            timeout=180,
        )
        combined = f"{res.stdout}\n{res.stderr}"
        output_parts.append(f"[yosys rc={res.returncode}]\n{combined}")
        if res.returncode != 0 or "latch" in combined.lower():
            return False, "\n".join(output_parts)

    return True, "\n".join(output_parts) if output_parts else "PASS (no HDL/sim gates triggered)"


def run_verifier_critic(task: str, plan: str, gate_log: str) -> str:
    skill = load_skill("verifier")
    user_prompt = (
        f"Task: {task}\n"
        f"Plan:\n{plan}\n"
        f"Gate Log:\n{gate_log[-3000:]}"
    )
    return call_llm(skill, user_prompt, max_tokens=750, temperature=0.2)
