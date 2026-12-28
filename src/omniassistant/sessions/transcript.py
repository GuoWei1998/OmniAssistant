from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from omniassistant.contracts.context import RunContextSnapshot
from omniassistant.contracts.messages import Message, Usage
from omniassistant.contracts.modes import ModeState
from omniassistant.contracts.plans import PlanVersion


@dataclass
class Session:
    workspace: Path
    session_id: str = field(default_factory=lambda: uuid4().hex)
    user_id: str = "local"
    history: list[Message] = field(default_factory=list)
    usable: bool = True
    model: str | None = None
    instructions: str | None = None
    context_snapshot: RunContextSnapshot | None = None
    last_usage: Usage = field(default_factory=Usage)
    # Input estimate for the last ordinary request, before provider calibration.
    last_estimate: int | None = None
    interrupted: bool = False
    journal_size: int = 0
    run_sequence: int = 0
    last_mode: str | None = None
    control_state: ModeState | None = None
    plans: dict[tuple[str, int], PlanVersion] = field(default_factory=dict)

    def __post_init__(self):
        self.history = list(self.history)
        self.workspace = self.workspace.resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("Workspace must be a directory.")
