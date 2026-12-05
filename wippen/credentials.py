"""Set up provider defaults and keep saved keys in the OS credential store."""

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from .config import ConfigError, _read_layer, _user_directory

_SERVICE = "wippen"


class CredentialStoreError(RuntimeError):
    """A credential-store operation failed without exposing its input."""


class SettingsChange(NamedTuple):
    """The connection the user just configured, for the next session to use."""

    option: str
    provider: str
    model: str
    made_default: bool


def _store_errors() -> tuple[type[BaseException], ...]:
    """Errors a native store raises when it is locked, denied or unavailable."""
    from keyring.errors import KeyringError

    errors: tuple[type[BaseException], ...] = (KeyringError, RuntimeError)
    if sys.platform == "win32":
        try:
            from win32ctypes.pywin32.pywintypes import error
        except ImportError:
            pass
        else:
            errors += (error,)
    if sys.platform.startswith("linux"):
        # keyring's Secret Service backend lets some D-Bus and prompt errors through.
        try:
            from jeepney.wrappers import DBusErrorResponse
            from secretstorage.exceptions import SecretStorageException
        except ImportError:
            pass
        else:
            errors += (DBusErrorResponse, SecretStorageException)
    return errors


def _credential_store():
    """Select only native stores, with environment variables as the fallback."""
    from keyring.errors import KeyringError

    try:
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        elif sys.platform.startswith("linux"):
            from keyring.backends.SecretService import Keyring
        elif sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring as Keyring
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
    try:
        store = _credential_store()
    except CredentialStoreError:
        return None
    try:
        return store.get_password(_SERVICE, name)
    except _store_errors() as exc:
        # A locked or denied store is not the same as a missing key.
        print(f"wippen: could not read the saved {name} ({type(exc).__name__}).", file=sys.stderr)
        return None


def _write_defaults(path: Path, settings: dict) -> None:
    # Write through a symlinked configuration file instead of replacing the link.
    path = path.resolve()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    # A failed write should leave the existing user configuration readable.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(settings, output, indent=2, ensure_ascii=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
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
    *, preferred: str | None = None, preferred_model: str | None = None,
) -> SettingsChange | None:
    """Edit the user's default connection and optionally add or rotate its key."""
    if not sys.stdin.isatty():
        print("Open settings in an interactive terminal, or set the API key in your environment.", file=sys.stderr)
        return None
    settings_path = _user_directory() / "config.json"
    from .repl import provider_dialog

    try:
        settings = _read_layer(settings_path)
        previous = settings.get("provider") or settings.get("preset")
        focused = preferred if preferred in providers else previous
        provider = provider_dialog.choose_provider(tuple(providers), focused if focused in providers else None)
        if provider is None:
            return None
        option, key_name, suggested_model = providers[provider]
        if provider == preferred and preferred_model:
            model = preferred_model
        else:
            model = settings.get("model") if previous == provider else None
        existing = os.getenv(key_name) or (session_keys or {}).get(key_name) or load_saved_key(key_name)
        connection = provider_dialog.enter_connection(
            provider, model or suggested_model, previous in (None, provider),
            require_key=not existing, replaces_endpoint=bool(settings.get("base_url")),
            first_connection=previous is None,
        )
        if connection is None:
            return None
        if connection.key:
            try:
                _credential_store().set_password(_SERVICE, key_name, connection.key)
            except _store_errors():
                if session_keys is None:
                    print("Could not save the API key. Open Wippen for temporary use or set it in the environment.", file=sys.stderr)
                    return None
                if not provider_dialog.confirm(
                    "Credential store unavailable", "Use this key until Wippen exits?", "Use once", "Cancel",
                ):
                    return None
                session_keys[key_name] = connection.key
            else:
                if session_keys is not None:
                    session_keys.pop(key_name, None)
            if os.getenv(key_name):
                print(f"{key_name} is set in the environment, which takes precedence over the new key.")

        removed = []
        if connection.make_default:
            previous_model = settings.get("model")
            for name in ("provider", "preset", "base_url", "model"):
                settings.pop(name, None)
            # Settings tied to the previous provider or model would make the
            # next start fail validation or apply the wrong model limits.
            stale = ["anthropic_prompt_cache", "clear_old_at"] if provider != "anthropic" else []
            if previous is not None and (previous, previous_model) != (provider, connection.model):
                stale += ["context_window", "max_output_tokens"]
            removed = [name for name in stale if settings.pop(name, None) is not None]
            settings[option] = provider
            settings["model"] = connection.model
            _write_defaults(settings_path, settings)
        if not (connection.key or connection.make_default):
            return None
    except (EOFError, KeyboardInterrupt):
        return None
    except (OSError, ConfigError):
        print("Could not read or write the user configuration.", file=sys.stderr)
        return None
    print("Saved provider settings." if connection.make_default else "Updated the provider credential.")
    if removed:
        print(f"Removed settings for the previous provider or model: {', '.join(removed)}.")
    return SettingsChange(option, provider, connection.model, connection.make_default)
