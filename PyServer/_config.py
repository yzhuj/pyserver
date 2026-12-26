"""Directory registrations. Only this module reads or replaces the manager INI."""
import configparser
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
import tempfile

DEFAULT_CONFIG = b"[server]\nhost = 127.0.0.1\nport = 8000\n"


def _load(path):
    try:
        with path.open("xb") as file:
            path.chmod(0o600)
            file.write(DEFAULT_CONFIG)
    except FileExistsError:
        pass
    return path.read_bytes()


def _check_name(name):
    if (not isinstance(name, str) or name in ("server", "ws", "api")
            or not re.fullmatch("[a-z0-9][a-z0-9_-]*", name)):
        raise ValueError(f"Invalid shortcut [{name}]. Start with a lowercase letter or digit. "
                         "Use lowercase letters, digits, - or _. server, ws and api are reserved.")


def _venv_python(venv):
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


@dataclass(frozen=True)
class AppConfig:
    name: str
    directory: Path
    python: Path
    venv: Path | None = None


class Settings:
    def __init__(self, path):
        self.path = path.expanduser().resolve()
        self.data = _load(self.path)
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(self.data.decode("utf-8-sig"), source=str(self.path))
        self.port = config.getint("server", "port", fallback=8000)
        if not 1 <= self.port <= 65535:
            raise ValueError("Choose a dashboard port from 1 to 65535")
        if config.get("server", "host", fallback="127.0.0.1") not in ("localhost", "127.0.0.1"):
            raise ValueError("The manager only supports loopback addresses")
        self.apps = {}
        self.directories = {}
        for name in config.sections():
            if name == "server":
                continue
            _check_name(name)
            section = config[name]
            if not section.get("path"):
                raise ValueError(f"Missing path in [{name}]")
            directory = self._path(section["path"]).resolve()
            if directory.is_file() or (directory.suffix.lower() == ".py" and not directory.is_dir()):
                raise ValueError(f"Set path in [{name}] to the folder containing main.py.")
            if directory in self.directories:
                raise ValueError(f"Duplicate app path in [{name}]")
            if section.get("venv") and section.get("python"):
                raise ValueError(f"Specify either venv or python in [{name}]")
            venv = self._path(section["venv"]) if section.get("venv") else None
            python = Path(sys.executable)
            if venv:
                python = _venv_python(venv)
            elif section.get("python"):
                python = self._path(section["python"])
            self.apps[name] = AppConfig(name, directory, python, venv)
            self.directories[directory] = name

    def _path(self, value):
        # Preserve interpreter symlinks so virtual environments stay active.
        return self.path.parent / Path(value).expanduser()

    def view(self):
        try:
            data = _load(self.path)
            return {"path": str(self.path), "text": data.decode("utf-8-sig"),
                    "changed": data != self.data}
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Cannot read {self.path}: {exc}") from exc

    def _save(self, text):
        data = text.encode("utf-8")
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
                temp = Path(f.name)
                f.write(data)
            if self.path.read_bytes() != self.data:
                raise ValueError("Settings changed on disk. Restart PyServer before editing apps.")
            temp.replace(self.path)
        except OSError as exc:
            raise ValueError(f"Cannot save {self.path}: {exc}") from exc
        finally:
            if temp:
                temp.unlink(missing_ok=True)
        self.data = data

    def add(self, name, folder, venv=""):
        _check_name(name)
        if name in self.apps:
            raise ValueError("That shortcut is already in use.")
        if not isinstance(folder, str) or not folder.strip() or any(c in folder for c in "\r\n\0"):
            raise ValueError("Enter an app folder.")
        try:
            directory = Path(folder).expanduser()
            if not directory.is_absolute() or not directory.is_dir():
                raise ValueError("Choose an existing folder or enter its full path.")
            directory = directory.resolve()
            if any(c in str(directory) for c in "\r\n") or str(directory).rstrip() != str(directory):
                raise ValueError("This folder name cannot be stored in the INI file.")
            script = directory / "main.py"
            if script.is_symlink() or not script.is_file():
                raise ValueError("Choose a folder containing a regular main.py at its top level.")
        except (RuntimeError, OSError) as exc:
            raise ValueError("Cannot access that folder.") from exc
        if directory in self.directories:
            raise ValueError(f"This folder is already registered as {self.directories[directory]}.")
        if not isinstance(venv, str) or any(c in venv for c in "\r\n\0"):
            raise ValueError("Enter a virtual environment folder or leave it blank.")
        section = f"\n[{name}]\npath = {directory}\n"
        environment = None
        python = Path(sys.executable)
        if venv.strip():
            try:
                environment = Path(venv.strip()).expanduser()
                python = _venv_python(environment)
                if not environment.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
                    raise ValueError("Choose a virtual environment folder containing a Python executable.")
            except (RuntimeError, OSError) as exc:
                raise ValueError("Cannot access that virtual environment.") from exc
            section += f"venv = {environment}\n"
        entry = AppConfig(name, directory, python, environment)
        self._save(self.data.decode("utf-8") + section)
        self.apps[name] = entry
        self.directories[directory] = name
        return entry

    def remove(self, name):
        text = self.data.decode("utf-8-sig")
        headers = list(re.finditer(r"(?m)^[ \t]*\[([^]\r\n]+)\]", text))
        start = next(i for i, header in enumerate(headers) if header[1] == name)
        end = headers[start + 1].start() if start + 1 < len(headers) else len(text)
        self._save(text[:headers[start].start()] + text[end:])
        entry = self.apps.pop(name)
        del self.directories[entry.directory]
