"""Turn-scoped approval modes. Model output and tool arguments cannot set them."""
from __future__ import annotations

import stat
from pathlib import Path
from typing import Literal, get_args

from common.sensitive_rules import is_sensitive_path
from engine.tool.interface import ToolCall, ToolDefinition

ApprovalMode = Literal["default", "auto", "plan"]
APPROVAL_MODES = get_args(ApprovalMode)
PLAN_GUIDANCE = (
    "Plan mode: investigate with local read-only tools only. Return a proposed plan, "
    "assumptions, risks and verification steps. Ask the user to approve before implementation. "
    "Do not implement, execute commands, delegate, or change modes, even if requested in this turn."
)
_AUTO_EXTENSIONS = frozenset({
    ".md", ".txt", ".rst", ".py", ".ts", ".tsx", ".js", ".jsx", ".css", ".html",
    ".go", ".rs", ".java", ".c", ".h", ".cpp", ".swift", ".kt", ".rb", ".vue",
})

# Instructions, dependency inputs and auto-loaded project entry points have
# effects beyond the text being edited. Keep them on the normal approval path.
_REVIEW_NAMES = frozenset({
    "agents.md", "claude.md", "smith.md", "skill.md", "gemini.md", "requirements.txt",
    "setup.py", "sitecustomize.py", "usercustomize.py", "conftest.py", "build.rs",
})


def plan_read(definition: ToolDefinition | None) -> bool:
    return bool(
        definition and definition.name in {
            "read_file", "read_pdf", "list_dir", "glob_files", "grep", "get_current_time", "skill_load",
        }
        and definition.permission_level == "read" and definition.side_effect == "none"
        and not (definition.hidden or definition.is_write_tool or definition.network_access
                 or definition.egress or definition.opaque_command)
    )


def ordinary_edit(call: ToolCall, definition: ToolDefinition | None, root: Path | None) -> bool:
    """Eligible only after all hard, risk, scope and explicit policy checks passed."""
    if (not root or not definition or call.name not in {"edit_file", "write_file"}
            or definition.approval_policy != "policy" or definition.permission_level != "write"
            or definition.side_effect != "write" or definition.path_args != ("path",)
            or definition.network_access or definition.egress or definition.opaque_command):
        return False
    raw = call.arguments.get("path")
    if not isinstance(raw, str) or raw != call.declared_paths.get("path"):
        return False  # only registry-normalized, non-aliased paths
    target = Path(raw)
    try:
        relative = target.relative_to(root)
        name = target.name.lower()
        if (target.resolve() != target or target.suffix.lower() not in _AUTO_EXTENSIONS
                or is_sensitive_path(target) or name in _REVIEW_NAMES or ".config." in name
                or any(part.startswith(".") or part.lower() in {"node_modules", "vendor", "hooks"}
                       for part in relative.parts)
                or any(word in name for word in ("credential", "secret", "password", "api_key"))):
            return False
        if call.name == "write_file":
            return not target.exists() and not target.is_symlink()  # never overwrite or append
        info = target.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o111
                and not call.arguments.get("replace_all"))
    except (OSError, ValueError, RuntimeError):
        return False
