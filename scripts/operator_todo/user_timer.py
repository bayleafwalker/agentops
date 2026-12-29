"""A systemd user timer that runs one agentops command: install it, remove it, show it."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import text


@dataclass(frozen=True)
class UserTimer:
    unit: str
    command: str  # the words after `agentops`
    purpose: str
    calendar: str  # OnCalendar
    delay: str
    timeout: int  # seconds
    installed: str  # what to tell the user
    removed: str
    verb: str = ""  # the words after `agentops` that install and remove it, if not `NAME timer`

    def files(self, folder: Path, program: Path) -> dict[Path, str]:
        path = ":".join(p for p in os.environ.get("PATH", "").split(":")
                        if p.startswith("/") and not p.startswith("/nix/store/"))
        return {folder / f"{self.unit}.service": f"""[Unit]
Description={self.purpose}

[Service]
Type=oneshot
ExecStart="{program}" {self.command}
Environment="PATH={path}"
TimeoutStartSec={self.timeout}
Nice=10
""", folder / f"{self.unit}.timer": f"""[Unit]
Description={self.purpose} ({self.calendar})

[Timer]
OnCalendar={self.calendar}
RandomizedDelaySec={self.delay}
Persistent=true

[Install]
WantedBy=timers.target
"""}

    def act(self, what: str, program: Path) -> list[str]:
        """install, remove or status. Returns what to tell the user."""
        folder = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
        files, timer = self.files(folder, program), f"{self.unit}.timer"
        ours = f"agentops {self.verb or self.command.split()[0] + ' timer'}"

        def systemctl(*words: str, check: bool = True) -> str:
            done = subprocess.run(["systemctl", "--user", *words], capture_output=True, text=True, check=False,
                                  timeout=30)
            if check and done.returncode:
                raise OSError(f"systemctl --user {words[0]} failed: {text.clean(done.stderr).strip()[:300]}")
            return done.stdout.strip()

        if what == "install":
            if any(part.endswith(".worktrees") for part in program.parts):
                raise OSError("this is a worktree, which will go away; install the timer from the main checkout")
            folder.mkdir(parents=True, exist_ok=True)
            for path, body in files.items():
                path.write_text(body, encoding="utf-8")
            systemctl("daemon-reload")
            systemctl("enable", "--now", timer)
            return [self.installed, f"Way back: {ours} remove"]
        if what == "remove":
            systemctl("disable", "--now", timer, check=False)
            systemctl("stop", f"{self.unit}.service", check=False)
            for path in files:
                path.unlink(missing_ok=True)
            systemctl("daemon-reload")
            return [self.removed]
        state = systemctl("is-active", timer, check=False) or "unknown"
        return [f"Timer: {state}" if any(p.exists() for p in files) else "Timer: not installed",
                *([f"Install it with: {ours} install"] if state != "active" else
                  [systemctl("list-timers", timer, "--no-pager", check=False)])]
