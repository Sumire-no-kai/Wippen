"""Set up provider defaults and keep saved keys in the OS credential store."""

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from .config import ConfigError, _read_layer, _user_directory

_SERVICE = "wippen"


class CredentialStoreError(RuntimeError):
    """A credential-store operation failed without exposing its input."""


def _credential_store():
    """Select only native stores, with environment variables as the fallback."""
    from keyring.errors import KeyringError

    try:
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        elif sys.platform.startswith("linux"):
            from keyring.backends.SecretService import Keyring
        else:
            raise CredentialStoreError("No supported OS credential store is available.")
        store = Keyring()
        if not store.priority:
            raise CredentialStoreError("No supported OS credential store is available.")
        return store
    except (ImportError, RuntimeError, KeyringError):
        raise CredentialStoreError("No supported OS credential store is available.") from None


def load_saved_key(name: str) -> str | None:
    """Read a key only after the caller checks its endpoint and environment."""
    from keyring.errors import KeyringError

    try:
        return _credential_store().get_password(_SERVICE, name)
    except (ImportError, KeyringError, RuntimeError):
        return None


def _write_defaults(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    # A failed write should leave the existing user configuration readable.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(settings, output, indent=2, ensure_ascii=False)
            output.write("\n")
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def setup(argv: Sequence[str], providers: dict[str, tuple[str, str, str]]) -> int:
    """Open provider settings directly from the shell."""
    parser = argparse.ArgumentParser(prog="wippen setup", description=__doc__)
    parser.parse_args(argv)
    return 0 if edit_settings(providers) else 1


def edit_settings(
    providers: dict[str, tuple[str, str, str]], session_keys: dict[str, str] | None = None,
    *, preferred: str | None = None,
) -> bool:
    """Edit the user's default connection and optionally add or rotate its key."""
    from keyring.errors import KeyringError

    if not sys.stdin.isatty():
        print("Open settings in an interactive terminal, or set the API key in your environment.", file=sys.stderr)
        return False
    settings_path = _user_directory() / "config.json"
    from .repl import provider_dialog

    try:
        settings = _read_layer(settings_path)
        previous = settings.get("provider") or settings.get("preset")
        focused = preferred if preferred in providers else previous
        provider = provider_dialog.choose_provider(tuple(providers), focused if focused in providers else None)
        if provider is None:
            return False
        option, key_name, suggested_model = providers[provider]
        model = settings.get("model") if previous == provider else None
        existing = os.getenv(key_name) or (session_keys or {}).get(key_name) or load_saved_key(key_name)
        connection = provider_dialog.enter_connection(
            provider, model or suggested_model, previous in (None, provider),
            require_key=not existing, replaces_endpoint=bool(settings.get("base_url")),
            first_connection=previous is None,
        )
        if connection is None:
            return False
        if connection.key:
            try:
                _credential_store().set_password(_SERVICE, key_name, connection.key)
            except (ImportError, KeyringError, RuntimeError):
                if session_keys is None:
                    print("Could not save the API key. Open Wippen for temporary use or set it in the environment.", file=sys.stderr)
                    return False
                if not provider_dialog.confirm(
                    "Credential store unavailable", "Use this key until Wippen exits?", "Use once", "Cancel",
                ):
                    return False
                session_keys[key_name] = connection.key
            else:
                if session_keys is not None:
                    session_keys.pop(key_name, None)

        if connection.make_default:
            for name in ("provider", "preset", "base_url", "model"):
                settings.pop(name, None)
            settings[option] = provider
            settings["model"] = connection.model
            _write_defaults(settings_path, settings)
        if not (connection.key or connection.make_default):
            return False
    except (EOFError, KeyboardInterrupt):
        return False
    except (OSError, ConfigError):
        print("Could not read or write the user configuration.", file=sys.stderr)
        return False
    print("Saved provider settings." if connection.make_default else "Updated the provider credential.")
    return True
