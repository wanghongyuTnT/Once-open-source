"""项目授权与捕获上下文。"""

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class ProjectPolicy:
    project_id: str
    scope: str
    mode: str
    consent_version: int
    key_ref: str
    paused: bool

    @property
    def can_collect(self) -> bool:
        return not self.paused and self.mode in ("metadata", "evidence")

    @property
    def can_learn(self) -> bool:
        return not self.paused and self.mode == "evidence"

    def contains(self, directory: Path) -> bool:
        try:
            root = Path(self.scope)
            return (root.resolve(strict=True) == root and root.is_dir()
                    and directory.resolve(strict=True).is_relative_to(root)
                    and directory.is_dir())
        except (OSError, RuntimeError, ValueError):
            return False


@dataclass(frozen=True)
class CaptureContext:
    policy: ProjectPolicy
    key: bytes = field(repr=False)
