"""Read selected settings from a project .env without executing it."""

from pathlib import Path
import shlex


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_env(path, keys):
    settings = {}
    if not path.is_file():
        return settings
    with path.open(encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            name, separator, value = line.partition("=")
            name = name.strip().removeprefix("export ").strip()
            if name not in keys or not separator:
                continue
            try:
                parts = shlex.split(value, comments=True)
                if len(parts) > 1:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{path}, line {line_number}: invalid value for {name}") from None
            settings[name] = parts[0] if parts else ""
    return settings
