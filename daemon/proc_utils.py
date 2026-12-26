from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Mapping


def hidden_subprocess_kwargs() -> dict[str, Any]:
    """Return subprocess kwargs that prevent console windows on Windows.

    The daemon runs under pythonw.exe without a console. Console children
    spawned without CREATE_NO_WINDOW allocate a new console, which Windows 11
    hands off to Windows Terminal and steals foreground focus.
    """
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
        if create_no_window:
            kwargs["creationflags"] = create_no_window
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = startupinfo
    return kwargs


_SECRET_ENV_NAME = re.compile(
    r"(?i)(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|PWD|PASSPHRASE|CREDENTIALS?|PAT|AUTH|COOKIE|DSN)(?:_|$)"
    r"|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|SECRET_?KEY"
)


def env_without_secrets(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for project commands, minus variables that hold secrets.

    Verification runs code that a model just wrote and returns its output to
    the model. Build tools still need HOME, APPDATA, JAVA_HOME and the like, so
    this removes what looks secret instead of allowing a fixed list.
    """

    from daemon.redactor import redact_secrets

    env = dict(os.environ if base_env is None else base_env)
    return {
        name: value
        for name, value in env.items()
        if name in ("PWD", "OLDPWD") or not (_SECRET_ENV_NAME.search(name) or redact_secrets(value) != value)
    }


def git_hidden_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env
