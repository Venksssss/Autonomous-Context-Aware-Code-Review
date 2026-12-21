import os


_PROCESS_ENV_KEYS = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR"}


def isolated_git_environment() -> dict[str, str]:
    """Keep host credentials and inherited Git policy out of snapshot subprocesses."""
    env = {key: value for key, value in os.environ.items() if key.upper() in _PROCESS_ENV_KEYS}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
        LC_ALL="C",
    )
    return env
