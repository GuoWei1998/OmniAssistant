"""Environment settings stay at the application boundary, out of the runtime."""

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    api_key: str = field(repr=False)
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    context_window: int = 1_000_000
    thinking: bool = False
    agent_env_url: str = ""
    agent_env_token: str = field(default="", repr=False)

    @classmethod
    def load(cls, env_file: str = ".env") -> "Settings":
        # Explicit path only: never search ancestors or the agent's target repository.
        load_dotenv(env_file, override=False)
        thinking = os.getenv("OMNIASSISTANT_THINKING", "false").lower()
        if thinking not in {"true", "false"}:
            raise ValueError("OMNIASSISTANT_THINKING must be true or false.")
        return cls(
            api_key=os.getenv("OMNIASSISTANT_API_KEY") or os.getenv("DEEPSEEK_API_KEY", ""),
            base_url=os.getenv("OMNIASSISTANT_BASE_URL") or "https://api.deepseek.com",
            model=os.getenv("OMNIASSISTANT_MODEL") or "deepseek-flash",
            context_window=int(os.getenv("OMNIASSISTANT_CONTEXT_WINDOW") or "1000000"),
            thinking=thinking == "true",
            agent_env_url=os.getenv("OMNIASSISTANT_AGENT_ENV_URL", ""),
            agent_env_token=os.getenv("OMNIASSISTANT_AGENT_ENV_TOKEN", ""),
        )
