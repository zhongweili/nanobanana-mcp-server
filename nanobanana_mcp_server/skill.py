"""Where the companion Skill ``nanobanana-images`` lives (design 9.1).

The Skill is the ``skills/nanobanana-images/`` directory of the repository. The
wheel carries a copy inside the package (``nanobanana_mcp_server/skills/…``,
see ``[tool.hatch.build.targets.wheel.force-include]``), so an installed server
can point users at it: ``nanobanana-mcp-server --skill-path``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

SKILL_NAME: Final = "nanobanana-images"


def skill_dir() -> Path | None:
    """The Skill directory: inside the installed package, else in a source checkout."""
    package = Path(__file__).resolve().parent
    for candidate in (package / "skills" / SKILL_NAME, package.parent / "skills" / SKILL_NAME):
        if (candidate / "SKILL.md").is_file():
            return candidate
    return None


__all__ = ["SKILL_NAME", "skill_dir"]
