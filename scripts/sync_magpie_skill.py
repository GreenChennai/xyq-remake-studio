"""Register xyq-remake-studio SKILL into Magpie Library & Claude Code skills."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path


def main() -> None:
    home = Path.home()
    magpie_dir = home / ".config" / "magpie"
    lib_json = magpie_dir / "library.json"
    skill_src = Path(__file__).resolve().parent.parent
    magpie_skill_link = magpie_dir / "library" / "skills" / "xyq-remake-studio"
    claude_skills_dir = home / ".claude" / "skills"
    claude_skill_link = claude_skills_dir / "xyq-remake-studio"

    # 1. Backup library.json
    backup = magpie_dir / "library.json.bak-xyq"
    shutil.copy2(lib_json, backup)

    # 2. Create directory junctions so edits to the repo stay live
    for link in (magpie_skill_link, claude_skill_link):
        if link.parent.exists() and not link.exists():
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(skill_src)],
                check=True,
            )

    # 3. Register in library.json across all agents
    data = json.loads(lib_json.read_text(encoding="utf-8"))
    all_agents = [
        "antigravity",
        "cc-haha",
        "claude",
        "codex",
        "commandcode",
        "copilot",
        "dsh",
        "pi",
        "workbuddy",
    ]

    skills = [s for s in data.get("skills", []) if s.get("name") != "xyq-remake-studio"]
    entry: dict = {
        "name": "xyq-remake-studio",
        "source": {"kind": "folder", "dir": str(skill_src)},
        "agents": all_agents,
    }
    if claude_skill_link.exists():
        entry["home"] = {
            "entries": [
                {
                    "agent": "claude",
                    "path": str(claude_skill_link),
                    "link": str(skill_src),
                }
            ]
        }
    skills.append(entry)
    data["skills"] = skills

    applied = data.setdefault("applied", {})
    for ag in all_agents:
        ag_cfg = applied.setdefault(ag, {})
        ag_skills = ag_cfg.setdefault("skills", [])
        if "xyq-remake-studio" not in ag_skills:
            ag_skills.append("xyq-remake-studio")

    lib_json.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 4. Also sync Antigravity static copy if present
    gemini_skill_dir = home / ".gemini" / "config" / "skills" / "xyq-remake-studio"
    if gemini_skill_dir.exists() and not gemini_skill_dir.is_symlink():
        for rel_file in ("SKILL.md", "README.md", "run.py", "config.yaml"):
            src_f = skill_src / rel_file
            if src_f.is_file():
                shutil.copy2(src_f, gemini_skill_dir / rel_file)
        for rel_dir in ("core", "scripts", "tests", "config", "extension"):
            src_d = skill_src / rel_dir
            dst_d = gemini_skill_dir / rel_dir
            if src_d.is_dir():
                shutil.copytree(src_d, dst_d, dirs_exist_ok=True)
        print("Synced Antigravity skill copy:", gemini_skill_dir)

    print("SYNC_OK")
    print("Backup:", backup)
    print("Magpie junction:", magpie_skill_link, "exists=", magpie_skill_link.exists())
    print("SKILL.md readable:", (magpie_skill_link / "SKILL.md").exists())


if __name__ == "__main__":
    main()
