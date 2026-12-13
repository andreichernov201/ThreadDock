"""The isolated Core image fixes its role outside the writable data volume."""

from pathlib import Path

# The non-root runtime cannot replace this root-owned marker or its parent.
# Treat unreadable paths as startup failures, not permission to run local tools.
try:
    (Path(__file__).resolve().parents[1] / ".isolated-core").lstat()
except FileNotFoundError:
    ISOLATED_CORE = False
else:
    ISOLATED_CORE = True


def require_local_media() -> None:
    if ISOLATED_CORE:
        raise ValueError("The isolated Core image cannot run local media tools")
