from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from dotenv import set_key
from ruamel.yaml import YAML

from canvas_task_sync.configuration import (
    CANVAS_TOKEN_ENV,
    ExtractionAgentSettings,
    ProjectSettings,
    load_settings,
)
from canvas_task_sync.web_models import CourseSave

MAX_CREDENTIAL_FILE_BYTES = 128 * 1024


def _atomic_replace(path: Path, payload: bytes, *, backup: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        shutil.copy2(path, path.with_suffix(f"{path.suffix}.bak"))
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _restrict_to_owner(path: Path) -> None:
    """Make a secrets file readable and writable by its owner only (POSIX)."""
    if os.name == "posix":
        os.chmod(path, 0o600)


def _copy_owner_only(source: Path, target: Path) -> None:
    """Copy a secrets file without the copy ever being readable by other users.

    ``shutil.copy2`` creates the target under the process umask and only then copies the
    mode, so for a moment the copy of the secrets is world-readable.
    """
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        _restrict_to_owner(target)  # O_CREAT's mode does not apply to an existing file
        with os.fdopen(descriptor, "wb") as file, source.open("rb") as original:
            descriptor = -1
            shutil.copyfileobj(original, file)
    finally:
        if descriptor != -1:
            os.close(descriptor)


class ConfigurationService:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path.resolve()
        self.root_dir = self.config_path.parent.parent
        self.yaml = YAML()
        self.yaml.preserve_quotes = True
        self.yaml.default_flow_style = False

    def load(self) -> ProjectSettings:
        return load_settings(self.config_path)

    def save_course(self, course: CourseSave, *, creating: bool) -> ProjectSettings:
        document = self._document()
        courses = document.setdefault("courses", {})
        exists = course.id in courses
        if creating and exists:
            raise ValueError(f"Course '{course.id}' already exists.")
        if not creating and not exists:
            raise ValueError(f"Course '{course.id}' does not exist.")
        payload = course.settings.model_dump(mode="json")
        if exists:
            _merge_mapping(courses[course.id], payload)
        else:
            courses[course.id] = payload
        self._write_and_validate(document)
        return self.load()

    def set_course_enabled(self, course_id: str, enabled: bool) -> ProjectSettings:
        document = self._document()
        courses = document.setdefault("courses", {})
        if course_id not in courses:
            raise ValueError(f"Course '{course_id}' does not exist.")
        courses[course_id]["enabled"] = enabled
        self._write_and_validate(document)
        return self.load()

    def delete_course(self, course_id: str) -> ProjectSettings:
        document = self._document()
        courses = document.setdefault("courses", {})
        if course_id not in courses:
            raise ValueError(f"Course '{course_id}' does not exist.")
        del courses[course_id]
        self._write_and_validate(document)
        return self.load()

    def save_extraction_agent(self, agent: ExtractionAgentSettings) -> ProjectSettings:
        document = self._document()
        payload = agent.model_dump(mode="json")
        existing = document.get("extraction_agent")
        if hasattr(existing, "items"):
            _merge_mapping(existing, payload)
        elif hasattr(document, "insert") and "courses" in document:
            # Beside the other global model settings, ahead of the long course list.
            document.insert(list(document).index("courses"), "extraction_agent", payload)
        else:
            document["extraction_agent"] = payload
        self._write_and_validate(document)
        return self.load()

    def sanitized_document(self) -> dict[str, Any]:
        document = self._document()
        return json.loads(json.dumps(document))

    def save_gemini_key(self, api_key: str) -> None:
        normalized = api_key.strip()
        if not normalized:
            raise ValueError("Gemini API key cannot be blank.")
        self._save_env_value("GEMINI_API_KEY", normalized)

    def save_canvas_token(self, token: str) -> None:
        normalized = token.strip()
        if not normalized:
            raise ValueError("Canvas API token cannot be blank.")
        if not all(character.isascii() and character.isprintable() for character in normalized):
            raise ValueError("Canvas API token must be one line of printable characters.")
        if any(character.isspace() for character in normalized):
            raise ValueError("Canvas API token cannot contain spaces.")
        self._save_env_value(CANVAS_TOKEN_ENV, normalized)

    def _save_env_value(self, name: str, value: str) -> None:
        """Write one key to .env and make this process see it at once.

        ``load_dotenv`` never overrides a variable that is already set, so without the
        assignment below a replaced secret would keep its old value until a restart. Worker
        processes started from here inherit the new value, and a worker already running
        re-reads .env when the file changes.
        """
        path = self.root_dir / ".env"
        if path.exists():
            # An older .env may be readable by other users; close it before a secret lands.
            _restrict_to_owner(path)
            _copy_owner_only(path, path.with_suffix(".bak"))
        else:
            path.touch(mode=0o600)  # set_key would create it readable by other users
        set_key(path, name, value)  # changes one line, so comments and other keys stay
        _restrict_to_owner(path)  # whatever mode set_key's rewrite left behind
        os.environ[name] = value

    def save_oauth_client(self, payload: bytes) -> None:
        if len(payload) > MAX_CREDENTIAL_FILE_BYTES:
            raise ValueError("OAuth client file exceeds the 128 KiB limit.")
        try:
            document = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("OAuth client file must be valid UTF-8 JSON.") from error
        installed = document.get("installed") if isinstance(document, dict) else None
        if not isinstance(installed, dict):
            raise ValueError("OAuth client JSON must contain an 'installed' desktop client.")
        required = {"client_id", "client_secret", "auth_uri", "token_uri", "redirect_uris"}
        missing = sorted(key for key in required if not installed.get(key))
        if missing:
            raise ValueError(f"OAuth client JSON is missing: {', '.join(missing)}.")
        redirects = installed.get("redirect_uris")
        if not isinstance(redirects, list) or not any(
            str(uri).startswith("http://localhost") for uri in redirects
        ):
            raise ValueError("OAuth desktop client must allow a localhost redirect URI.")
        formatted = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        _atomic_replace(self.root_dir / "credentials.json", formatted, backup=True)

    def disconnect_google(self) -> bool:
        path = self.root_dir / "token.json"
        if not path.exists():
            return False
        backup = path.with_suffix(".json.disconnected")
        if backup.exists():
            backup.unlink()
        path.replace(backup)
        return True

    def _document(self) -> Any:
        if not self.config_path.exists():
            return {"version": 1, "courses": {}}
        with self.config_path.open("r", encoding="utf-8") as file:
            return self.yaml.load(file) or {"version": 1, "courses": {}}

    def _write_and_validate(self, document: Any) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.config_path.name}.",
            suffix=".yaml",
            dir=self.config_path.parent,
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as file:
                self.yaml.dump(document, file)
                file.flush()
                os.fsync(file.fileno())
            load_settings(temporary)
            if self.config_path.exists():
                shutil.copy2(
                    self.config_path,
                    self.config_path.with_suffix(f"{self.config_path.suffix}.bak"),
                )
            temporary.replace(self.config_path)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise


def _merge_mapping(target: Any, source: dict[str, Any]) -> None:
    """Update a round-trip YAML mapping without discarding its comments or ordering."""
    for key, value in source.items():
        existing = target.get(key) if hasattr(target, "get") else None
        if isinstance(value, dict) and hasattr(existing, "items"):
            if "type" in value and existing.get("type") != value["type"]:
                target[key] = value
            else:
                _merge_mapping(existing, value)
        else:
            target[key] = value
