"""Settings. Everything private lives in the data folder, outside the repository.

Data folder: ``%USERPROFILE%\\.log-sentinel`` (or the folder named by the
LOGSENTINEL_HOME environment variable). It holds config.toml, webhook.env,
state.db, events.jsonl and sentinel.log.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path

WEBHOOK_ENV = "LOGSENTINEL_WEBHOOK_URL"
WEBHOOK_FILE = "webhook.env"


def home() -> Path:
    override = os.environ.get("LOGSENTINEL_HOME")
    return Path(override) if override else Path.home() / ".log-sentinel"


@dataclass
class Config:
    home: Path = field(default_factory=home)
    # [remote]
    host: str = "amp-laptop"
    instances_root: str = r"C:\AMPDatastore\Instances"
    ignore: list[str] = field(default_factory=lambda: ["ADS01", "Factorio01"])
    max_log_mb: int = 64
    # [watch]
    interval_seconds: int = 60
    loop_window_minutes: int = 15
    aftershock_seconds: int = 180
    restart_grace_minutes: int = 6
    max_report_age_days: int = 7
    settle_seconds: int = 120
    quiet_hours: list[str] = field(default_factory=lambda: ["23:00", "07:00"])
    max_alerts_per_check: int = 5
    unreachable_notice_minutes: int = 30
    watch_down_hours: int = 12
    # [explain]
    order: list[str] = field(default_factory=lambda: ["api", "claude", "ollama"])
    api_model: str = "claude-sonnet-5-5"
    api_effort: str = "medium"
    api_monthly_limit_usd: float = 25.0
    api_python: str = ""
    claude_model: str = "sonnet"
    claude_path: str = ""
    claude_timeout: int = 120
    claude_daily_limit: int = 20
    max_explanations_per_check: int = 3
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3:4b-instruct"
    ollama_timeout: int = 90
    # [hook]
    on_incident: list[str] = field(default_factory=list)
    # [names]
    names: dict[str, str] = field(default_factory=dict)

    @property
    def state_path(self) -> Path:
        return self.home / "state.db"

    @property
    def events_path(self) -> Path:
        return self.home / "events.jsonl"

    @property
    def log_path(self) -> Path:
        return self.home / "sentinel.log"

    @property
    def tmp_path(self) -> Path:
        return self.home / "tmp"

    def display(self, instance: str) -> str:
        return self.names.get(instance) or instance

    def in_quiet_hours(self, now: datetime) -> bool:
        """Whether ``now`` is inside the quiet hours (which may cross midnight)."""
        try:
            start, end = (time.fromisoformat(x) for x in self.quiet_hours[:2])
        except (ValueError, TypeError):
            return False
        t = now.time()
        if start == end:
            return False
        if start < end:
            return start <= t < end
        return t >= start or t < end


SECTIONS = {
    "remote": ("host", "instances_root", "ignore", "max_log_mb"),
    "watch": ("interval_seconds", "loop_window_minutes", "aftershock_seconds", "restart_grace_minutes",
              "max_report_age_days", "settle_seconds", "quiet_hours", "max_alerts_per_check",
              "unreachable_notice_minutes", "watch_down_hours"),
    "explain": ("order", "api_model", "api_effort", "api_monthly_limit_usd", "api_python", "claude_model", "claude_path", "claude_timeout", "claude_daily_limit",
                "max_explanations_per_check", "ollama_url", "ollama_model", "ollama_timeout"),
    "hook": ("on_incident",),
}


def load(home_dir: Path | None = None) -> Config:
    """Read config.toml from the data folder. Missing file or keys mean the defaults."""
    cfg = Config(home=home_dir or home())
    path = cfg.home / "config.toml"
    if not path.is_file():
        return cfg
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    for section, keys in SECTIONS.items():
        table = data.get(section) or {}
        for key in keys:
            if key not in table:
                continue
            value, default = table[key], getattr(cfg, key)
            if isinstance(default, float) and isinstance(value, int) and not isinstance(value, bool):
                value = float(value)
            if isinstance(default, bool) or not isinstance(value, type(default)):
                raise ValueError(f"config.toml: [{section}] {key} must be a {type(default).__name__}")
            if isinstance(default, list) and not all(isinstance(x, str) for x in value):
                raise ValueError(f"config.toml: [{section}] {key} must be a list of text values")
            setattr(cfg, key, value)
    names = data.get("names") or {}
    cfg.names = {str(k): str(v) for k, v in names.items()}
    if cfg.interval_seconds < 20:
        raise ValueError("config.toml: [watch] interval_seconds must be 20 or more")
    return cfg


def load_webhook(home_dir: Path) -> str:
    """The Discord webhook address, from the environment or webhook.env. '' if not set."""
    value = os.environ.get(WEBHOOK_ENV, "").strip()
    if value:
        return value
    path = home_dir / WEBHOOK_FILE
    if not path.is_file():
        return ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, rest = line.partition("=")
        if sep and key.strip() == WEBHOOK_ENV:
            return rest.strip().strip('"').strip("'")
    return ""


def save_webhook(home_dir: Path, url: str) -> Path:
    home_dir.mkdir(parents=True, exist_ok=True)
    path = home_dir / WEBHOOK_FILE
    path.write_text(f"{WEBHOOK_ENV}={url.strip()}\n", encoding="utf-8")
    return path
