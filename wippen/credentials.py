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
    # Only asked from inside a session, where the answer opens a new conversation.
    start_new: bool = False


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


def setup(argv: Sequence[str], providers: dict[str, tuple[str, str, str, str]]) -> int:
    """Open provider settings directly from the shell."""
    parser = argparse.ArgumentParser(prog="wippen setup", description=__doc__)
    parser.parse_args(argv)
    return 0 if edit_settings(providers) else 1


def edit_settings(
    providers: dict[str, tuple[str, str, str, str]], session_keys: dict[str, str] | None = None,
    *, preferred: str | None = None, preferred_model: str | None = None, ask_new_chat: bool = False,
) -> SettingsChange | None:
    """Edit the user's default connection and optionally add or rotate its key.

    Each provider maps to its setting name, key variable, suggested model and
    official endpoint. A key is saved only after that endpoint lists models for it.
    """
    if not sys.stdin.isatty():
        print("Open settings in an interactive terminal, or set the API key in your environment.", file=sys.stderr)
        return None
    settings_path = _user_directory() / "config.json"
    from .repl import provider_dialog

    try:
        settings = _read_layer(settings_path)
        previous = settings.get("provider") or settings.get("preset")
        focused = preferred if preferred in providers else previous

        def saved_key(name: str) -> str | None:
            # Only a key saved here is known to belong to the official endpoint.
            # An environment key may be meant for a custom base URL, so it is
            # never sent to check it.
            key_name = providers[name][1]
            return (session_keys or {}).get(key_name) or load_saved_key(key_name)

        def prepare(name: str) -> "provider_dialog.ProviderStep":
            key_name = providers[name][1]
            note = (f"{key_name} from the environment is not sent to check it, because it may be meant for a "
                    "custom endpoint." if os.getenv(key_name) else "")
            return provider_dialog.ProviderStep(not saved_key(name), previous in (None, name), note)

        def check(name: str, key: str) -> "provider_dialog.ModelChoice":
            from .providers.model_list import KeyRejected, ListFailed, list_models

            option, _key_name, suggested, endpoint = providers[name]
            kind = "chat-completions" if option == "preset" else name
            current = preferred_model if name == preferred and preferred_model else (
                settings.get("model") if previous == name else None
            )
            try:
                listed = list_models(kind, endpoint, key or saved_key(name) or "")
            except KeyRejected as exc:
                raise provider_dialog.KeyCheckError(str(exc), rejected=True) from None
            except ListFailed as exc:
                raise provider_dialog.KeyCheckError(str(exc), rejected=False) from None
            return _model_choice(kind, endpoint, listed, current, suggested)

        connection = provider_dialog.connection_settings(
            tuple(providers), focused if focused in providers else None, prepare=prepare, check=check,
            first_connection=previous is None, replaces_endpoint=bool(settings.get("base_url")),
            ask_new_chat=ask_new_chat,
        )
        if connection is None:
            return None
        provider = connection.provider
        option, key_name, _suggested, _endpoint = providers[provider]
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
        if not (connection.key or connection.make_default or connection.start_new):
            return None
    except (EOFError, KeyboardInterrupt):
        return None
    except (OSError, ConfigError):
        print("Could not read or write the user configuration.", file=sys.stderr)
        return None
    if connection.make_default:
        print("Saved provider settings.")
    elif connection.key:
        print("Updated the provider credential.")
    if removed:
        print(f"Removed settings for the previous provider or model: {', '.join(removed)}.")
    return SettingsChange(option, provider, connection.model, connection.make_default, connection.start_new)


def _model_choice(kind: str, endpoint: str, listed: Sequence[str], current: str | None, suggested: str):
    """Offer the listed models Wippen knows the context limit of, so the next start succeeds.

    The suggested model comes first. The current model stays available even when
    its limit is unknown, because the user's settings may already provide one.
    """
    from .config import endpoint_origin
    from .providers.limits import MODEL_LIMITS
    from .providers.pricing import model_limits
    from .repl.provider_dialog import ModelChoice

    origin = endpoint_origin(endpoint)
    unique = list(dict.fromkeys(listed))
    known = sorted(model for model in unique if model == current or (kind, model) in MODEL_LIMITS
                   or model_limits(kind, origin, model) is not None)
    offered = tuple(sorted(known, key=lambda model: (model != suggested, model != current)))
    selected = next((model for model in (current, suggested) if model in offered), offered[0] if offered else "")
    return ModelChoice(offered, selected, len(unique) - len(offered), suggested if suggested in offered else None)
