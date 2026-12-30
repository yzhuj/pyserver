"""Read, validate and atomically update manager settings and access grants."""
import configparser
from dataclasses import dataclass
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import unicodedata

from ._auth import public_key

HTTPS_FIELDS = ("origin", "https_cert", "https_key")
DEFAULTS = {
    "server": {"port": "8000"},
    "remote": {"enabled": "false", "port": "8443"},
    "proxy": {"enabled": "false", "port": "9000"},
}
BLANK_FIELDS = {"remote": HTTPS_FIELDS, "proxy": ("origin",)}


def _complete(text, config):
    """Fill in listener defaults without rewriting app paths or custom settings."""
    nl = "\r\n" if "\r\n" in text else "\n"
    for index, (section, defaults) in enumerate(DEFAULTS.items()):
        missing = [f"{key} = {value}" for key, value in defaults.items()
                   if not config.has_option(section, key)]
        blank = [f"{key} =" for key in BLANK_FIELDS.get(section, ())
                 if not config.has_option(section, key)]
        if not missing and not blank:
            continue
        if not config.has_section(section):
            # Insert in server, remote, proxy order, ahead of registrations.
            later = tuple(DEFAULTS)[index + 1:]
            headers = re.finditer(r"(?m)^[ \t]*\[([^]\r\n]+)\]", text)
            pos = next((m.start() for m in headers if m[1] in later or m[1].startswith(("app:", "user:"))),
                       len(text))
            prefix = text[:pos].rstrip("\r\n")
            values = nl.join([f"[{section}]", *missing, *blank])
            text = (prefix + nl * 2 if prefix else "") + values + nl + (nl + text[pos:] if pos < len(text) else "")
            continue

        header = re.search(rf"(?m)^[ \t]*\[{section}\].*$", text)
        if not header:
            raise ValueError(f"Invalid [{section}] header.")
        if missing:
            end = header.end()
            text = text[:end].rstrip("\r") + nl + nl.join(missing) + nl + text[end:].removeprefix("\n")
        if blank:
            following = re.compile(r"(?m)^[ \t]*\[").search(text, header.end())
            end = following.start() if following else len(text)
            text = text[:end].rstrip("\r\n") + nl + nl.join(blank) + nl + (nl + text[end:] if following else "")
    return text


def _edit_options(section, changes, nl):
    """Preserve comments, indentation and unrelated options in an INI section."""
    pending = changes.copy()

    def replace(match):
        key = match[2].lower()
        if key not in pending:
            return match[0]
        value = pending.pop(key)
        return "" if value is None else f"{match[1]}{value}{nl}"

    section = re.sub(r"(?m)^([ \t]*([\w-]+)[ \t]*[=:][ \t]*)[^\r\n]*(?:\r?\n|$)", replace, section)
    extra = [f"{key} = {value}" for key, value in pending.items() if value is not None]
    if extra:
        prefix = section.rstrip("\r\n")
        section = prefix + nl + nl.join(extra) + (section[len(prefix):] or nl)
    return section


def _check_options(config):
    for header in config.sections():
        if header == "server":
            allowed = {"port"}
        elif header == "remote":
            allowed = {"enabled", "port", "session_minutes", *HTTPS_FIELDS}
        elif header == "proxy":
            allowed = {"enabled", "port", "origin"}
        elif header.startswith("user:"):
            allowed = {"apps"}
        elif header.startswith("app:"):
            allowed = {"path", "venv", "python"}
        else:
            raise ValueError(f"Unknown section [{header}]. Use [app:name] for applications.")
        for key, value in config[header].items():
            if key not in allowed and not (header.startswith("user:") and key.startswith("key_")):
                raise ValueError(f"Unknown setting '{key}' in [{header}].")
            if "\n" in value or "\0" in value:
                raise ValueError(f"Invalid value for [{header}] {key}.")


def _number(config, section, key, maximum=65535, default=None):
    try:
        value = config.getint(section, key, fallback=default)
        if value is not None and 1 <= value <= maximum:
            return value
    except ValueError:
        pass
    raise ValueError(f"[{section}] {key} must be an integer from 1 to {maximum}.")


def _enabled(config, section):
    try:
        return config.getboolean(section, "enabled")
    except ValueError as exc:
        raise ValueError(f"[{section}] enabled must be true or false.") from exc


def _check_origin(section, origin, port=None):
    # Browsers omit the default HTTPS port. A proxy can publish a different port.
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    match = re.fullmatch(rf"https://{label}(?:\.{label})*(?::([1-9][0-9]{{0,4}}))?", origin)
    if match:
        public_port = int(match[1]) if match[1] else 443
        if public_port <= 65535 and match[1] != "443" and port in (None, public_port):
            return
    suffix = f" for port {port}" if port else " without a path or trailing slash"
    raise ValueError(f"[{section}] origin must be an HTTPS origin{suffix}.")


DEFAULT_CONFIG = _complete("", configparser.ConfigParser()).encode("utf-8")


def _load_or_create(path):
    try:
        with path.open("xb") as file:
            path.chmod(0o600)
            file.write(DEFAULT_CONFIG)
    except FileExistsError:
        pass
    return path.read_bytes()


def _check_name(name):
    if (not isinstance(name, str) or name in ("server", "ws", "api", "auth", "remote")
            or not re.fullmatch("[a-z0-9][a-z0-9_-]*", name)):
        raise ValueError(f"Invalid shortcut [{name}]. Start with a lowercase letter or digit. "
                         "Use lowercase letters, digits, - or _. server, ws, api, remote and auth are reserved.")


def _username_key(name):
    # Keep the original spelling for display and INI section names.
    return unicodedata.normalize("NFC", name.casefold())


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
        self.data = _load_or_create(self.path)
        original = self.data.decode("utf-8-sig")
        config, text = self._parse(original)
        self._load_listeners(config)
        self._load_apps(config)
        self._load_users(config)
        # Only write missing defaults after every section has passed validation.
        if text != original:
            self._save(text)

    def _parse(self, original):
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(original, source=str(self.path))
        if config.defaults():
            raise ValueError("Use explicit settings instead of [DEFAULT].")
        _check_options(config)
        text = _complete(original, config)
        if text != original:
            config = configparser.ConfigParser(interpolation=None)
            config.read_string(text, source=str(self.path))
        return config, text

    def _load_listeners(self, config):
        self.port = _number(config, "server", "port")
        self.remote_port = _number(config, "remote", "port")
        self.remote = _enabled(config, "remote")
        self.proxy = _enabled(config, "proxy")
        self.proxy_port = _number(config, "proxy", "port")
        self.proxy_origin = config["proxy"]["origin"]
        if self.proxy and self.proxy_port == self.port:
            raise ValueError("[proxy] port must differ from [server] port.")
        if self.proxy and self.remote and self.proxy_port == self.remote_port:
            raise ValueError("[proxy] port must differ from [remote] port.")
        if self.proxy and not self.proxy_origin:
            raise ValueError("Set [proxy] origin to the public HTTPS origin or set enabled = false.")
        if self.proxy_origin:
            _check_origin("proxy", self.proxy_origin)
        self.lifetime = _number(config, "remote", "session_minutes", maximum=1440, default=30) * 60
        self.origin = config.get("remote", "origin", fallback="")
        if self.remote and self.remote_port == self.port:
            raise ValueError("[remote] port must differ from [server] port.")
        if self.remote:
            missing = [key for key in HTTPS_FIELDS if not config["remote"][key]]
            if missing:
                raise ValueError("Missing [remote] settings: " + ", ".join(missing) +
                                 ". Fill them in or set enabled = false.")
        if self.origin:
            _check_origin("remote", self.origin, self.remote_port)
        if self.remote:
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            try:
                self.tls.load_cert_chain(self._path(config["remote"]["https_cert"]),
                                         self._path(config["remote"]["https_key"]))
            except OSError as exc:
                raise ValueError(f"Cannot load [remote] https_cert and https_key: {exc}") from exc

    def _load_apps(self, config):
        self.apps = {}
        self.directories = {}
        for header in config.sections():
            if not header.startswith("app:"):
                continue
            name = header.removeprefix("app:")
            _check_name(name)
            section = config[header]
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

    def _load_users(self, config):
        self.users = {}
        self._names = {}
        self._owners = {}
        for header in config.sections():
            if not header.startswith("user:"):
                continue
            name = header.removeprefix("user:")
            section = config[header]
            keys = {k[4:]: v for k, v in section.items() if k.startswith("key_")}
            apps = [a.strip() for a in section.get("apps", "").split(",") if a.strip()]
            try:
                self._validate_user(name, keys, apps)
            except ValueError as exc:
                raise ValueError(f"[{header}] {exc}") from exc
            self._store_user(name, keys, apps)

    def _path(self, value):
        # Preserve interpreter symlinks so virtual environments stay active.
        return self.path.parent / Path(value).expanduser()

    def view(self):
        try:
            data = self.path.read_bytes()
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
                raise ValueError("Settings changed on disk. Restart pyserver before editing apps.")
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
        section = {"path": directory}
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
            section["venv"] = environment
        entry = AppConfig(name, directory, python, environment)
        self._save_sections({"app:" + name: section})
        self.apps[name] = entry
        self.directories[directory] = name
        return entry

    def _save_sections(self, edits):
        """Batch edits in one pass. None removes a section or an individual option."""
        text = self.data.decode("utf-8-sig")
        nl = "\r\n" if "\r\n" in text else "\n"
        remaining = edits.copy()
        sections = re.split(r"(?m)(?=^[ \t]*\[)", text)
        for index, section in enumerate(sections):
            header = re.match(r"[ \t]*\[([^]\r\n]+)\]", section)
            if header and header[1] in remaining:
                fields = remaining.pop(header[1])
                sections[index] = "" if fields is None else _edit_options(section, fields, nl)
        for header, fields in remaining.items():
            if fields is not None:
                sections.append(_edit_options(f"{nl}[{header}]{nl}", fields, nl))
        self._save("".join(sections))

    def _validate_user(self, name, keys, apps):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Enter a username.")
        if name != name.strip():
            raise ValueError("Remove leading or trailing whitespace from the username.")
        if any(c in "[]" or unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in name):
            raise ValueError("Usernames cannot contain square brackets, line breaks or control characters.")
        identity = _username_key(name)
        if self._names.get(identity, name) != name:
            raise ValueError("That username already exists.")

        def valid_label(label):
            return isinstance(label, str) and re.fullmatch("[a-z0-9][a-z0-9_-]{0,39}", label)
        if not isinstance(apps, list) or (apps != ["*"] and
                any(not isinstance(a, str) or a not in self.apps for a in apps)):
            raise ValueError("Select existing applications or use * alone for all apps.")
        if not isinstance(keys, dict) or not all(map(valid_label, keys)):
            raise ValueError("Use 1–40 lowercase letters, digits, hyphens or underscores for the browser label. Start with a letter or digit.")
        # public_key enforces one canonical encoding, so direct comparisons are exact.
        seen = set()
        for key in keys.values():
            owner = self.owner(key)
            if owner is None:
                public_key(key)
            if key in seen or owner not in (None, name):
                raise ValueError("This browser key is already registered.")
            seen.add(key)

    def owner(self, key):
        return self._owners.get(key) if isinstance(key, str) else None

    def _store_user(self, name, keys, apps):
        previous = self.users.get(name)
        if previous:
            for key in set(previous["keys"].values()).difference(keys.values()):
                del self._owners[key]
        self.users[name] = dict(keys=keys, apps=apps)
        self._names[_username_key(name)] = name
        for key in keys.values():
            self._owners[key] = name

    def apps_for(self, name):
        """Resolve all-app access against registered shortcuts on every request."""
        user = self.users.get(name)
        if not user:
            return ()
        return self.apps.keys() if user["apps"] == ["*"] else user["apps"]

    def save_user(self, name, keys, apps):
        self._validate_user(name, keys, apps)
        apps = sorted(set(apps))
        previous = self.users.get(name)
        old_keys = previous["keys"] if previous else {}
        fields = {"apps": ", ".join(apps)}
        fields.update({"key_" + label: None for label in old_keys.keys() - keys.keys()})
        fields.update({"key_" + label: key for label, key in keys.items() if old_keys.get(label) != key})
        self._save_sections({"user:" + name: fields})
        self._store_user(name, keys.copy(), apps)

    def set_access(self, name, apps, create):
        if not isinstance(name, str):
            raise ValueError("Enter a username.")
        if create and name in self.users:
            raise ValueError("That username already exists.")
        if not create and name not in self.users:
            raise ValueError("User was removed. Refresh the dashboard.")
        self.save_user(name, {} if create else self.users[name]["keys"], apps)

    def authorize_browser(self, name, key, label=""):
        if not isinstance(name, str) or name not in self.users:
            raise ValueError("Unknown user.")
        if not isinstance(label, str):
            raise ValueError("Invalid browser label.")
        user = self.users[name]
        keys = user["keys"].copy()
        if not label:
            number = 1
            while f"browser-{number}" in keys:
                number += 1
            label = f"browser-{number}"
        if label in keys:
            raise ValueError("This browser label is already in use.")
        keys[label] = key
        self.save_user(name, keys, user["apps"])

    def revoke_browser(self, name, key):
        if not isinstance(name, str) or name not in self.users:
            raise ValueError("Unknown user.")
        user = self.users[name]
        if key not in user["keys"].values():
            raise ValueError("This browser is no longer authorized.")
        keys = {label: value for label, value in user["keys"].items() if value != key}
        self.save_user(name, keys, user["apps"])

    def remove_user(self, name):
        if not isinstance(name, str) or name not in self.users:
            raise ValueError("Unknown user.")
        self._save_sections({"user:" + name: None})
        for key in self.users[name]["keys"].values():
            del self._owners[key]
        del self._names[_username_key(name)]
        del self.users[name]

    def remove(self, name):
        edits = {"app:" + name: None}
        updated = self.users.copy()
        for username, user in self.users.items():
            if name in user["apps"]:
                apps = [a for a in user["apps"] if a != name]
                updated[username] = dict(keys=user["keys"], apps=apps)
                edits["user:" + username] = {"apps": ", ".join(apps)}
        self._save_sections(edits)
        self.users = updated
        entry = self.apps.pop(name)
        del self.directories[entry.directory]
