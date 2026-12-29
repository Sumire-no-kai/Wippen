"""Connection settings in an alternate terminal screen, outside chat input."""

import contextvars
import threading
from collections.abc import Callable
from typing import NamedTuple

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.filters import Condition, has_focus
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Dimension, DynamicContainer, HSplit, Layout
from prompt_toolkit.widgets import Button, Checkbox, Dialog, Label, RadioList, TextArea

from .console_width import follow_console
from .display import STYLE

_PROVIDER_NAMES = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "gemini": "Google Gemini",
    "deepseek": "DeepSeek",
    "kimi": "Kimi",
}
_MODEL_ROWS = 12


class ConnectionInput(NamedTuple):
    provider: str
    key: str
    model: str
    make_default: bool
    start_new: bool = False

    def __repr__(self) -> str:
        # Keep the key out of tracebacks and debugging output.
        return (f"ConnectionInput(provider={self.provider!r}, key={'<hidden>' if self.key else ''!r}, "
                f"model={self.model!r}, make_default={self.make_default}, start_new={self.start_new})")


class KeyCheckError(Exception):
    """Why a key could not be confirmed. The message never contains the key."""

    def __init__(self, reason: str, *, rejected: bool):
        super().__init__(reason)
        # True when the provider refused the key, rather than not answering.
        self.rejected = rejected


class ProviderStep(NamedTuple):
    """What the key step needs to know about the chosen provider."""

    needs_key: bool
    make_default: bool
    note: str = ""


class ModelChoice(NamedTuple):
    """Models the provider listed for the key, narrowed to those Wippen can start."""

    models: tuple[str, ...]
    selected: str
    hidden: int
    recommended: str | None


def _keys() -> KeyBindings:
    keys = KeyBindings()

    @keys.add("tab")
    def next_control(event):
        event.app.layout.focus_next()

    @keys.add("s-tab")
    def previous_control(event):
        event.app.layout.focus_previous()

    @keys.add("escape", eager=True)
    @keys.add("c-c", eager=True)
    def cancel(event):
        event.app.exit(result=None)

    return keys


def _application(container, keys: KeyBindings, focused=None) -> Application:
    # Mouse reporting stays off. Movement reported while the screen closes
    # would otherwise reach the next prompt as text, as seen on Windows.
    follow_console()
    return Application(layout=Layout(container, focused_element=focused), key_bindings=keys, style=STYLE,
                       full_screen=True)


class _SettingsScreen:
    """Every settings step in one screen, so the terminal does not reappear between them."""

    def __init__(
        self, names: tuple[str, ...], focused: str | None, *,
        prepare: Callable[[str], ProviderStep], check: Callable[[str, str], ModelChoice],
        first_connection: bool, replaces_endpoint: bool, ask_new_chat: bool,
    ):
        self.prepare, self.check = prepare, check
        self.first_connection, self.replaces_endpoint, self.ask_new_chat = first_connection, replaces_endpoint, ask_new_chat
        self.provider = ""
        self.key = ""
        self.step = ProviderStep(True, True)
        self.models: RadioList | None = None
        self.choice: ModelChoice | None = None
        self.checking: object | None = None
        self.error = Label("", style="class:bad")
        self.status = Label("", style="class:dim")
        self.providers = RadioList([(name, _PROVIDER_NAMES[name]) for name in names], default=focused,
                                   select_on_focus=True)
        self.key_input = TextArea(multiline=False, password=True)
        self.key_input.buffer.accept_handler = self._accept_key
        self.default = Checkbox(text="Use this provider as my default")
        self.dialog_kind = "provider"
        self.dialog = self._provider_dialog()

        self.keys = _keys()

        @self.keys.add("enter", filter=has_focus(self.providers), eager=True)
        def choose_focused(_event):
            self._choose_provider()

        @self.keys.add("enter", filter=Condition(self._models_focused), eager=True)
        def save_focused(_event):
            self._save()

        # Added last, so it takes precedence over the general cancel binding.
        @self.keys.add("escape", filter=Condition(lambda: self.dialog_kind == "new_chat"), eager=True)
        @self.keys.add("c-c", filter=Condition(lambda: self.dialog_kind == "new_chat"), eager=True)
        def keep_chat(_event):
            # The settings are already chosen; only the new conversation is declined.
            self._finish(start_new=False)

    def application(self) -> Application:
        return _application(DynamicContainer(lambda: self.dialog), self.keys, self.providers)

    def _models_focused(self) -> bool:
        return self.models is not None and self.dialog_kind == "models" and get_app().layout.has_focus(self.models)

    def _show(self, kind: str, dialog: Dialog, focus) -> None:
        self.dialog_kind, self.dialog = kind, dialog
        get_app().layout.focus(focus)

    def _provider_dialog(self) -> Dialog:
        return Dialog(
            title="API settings · Choose a provider",
            body=HSplit([Label("Choose the company that issued your API key."), self.providers,
                         Label("↑/↓ to choose · Enter to continue · Esc to cancel", style="class:dim")], padding=1),
            buttons=[Button("Continue", handler=self._choose_provider),
                     Button("Cancel", handler=lambda: get_app().exit(result=None))],
            with_background=True,
        )

    def _choose_provider(self) -> None:
        self.provider = self.providers.current_value
        self.step = self.prepare(self.provider)
        self.default.checked = self.step.make_default
        self.key_input.text = ""
        self.error.text = self.status.text = ""
        self.checking = None
        self._show_key_step()

    def _show_key_step(self) -> None:
        detail = ("Paste the key from your provider account. It stays hidden." if self.step.needs_key
                  else "Paste a new key, or leave blank to check and keep the current key.")
        name = _PROVIDER_NAMES[self.provider]
        dialog = Dialog(
            title=f"API settings · {name}",
            body=HSplit([
                Label(detail), *([Label(self.step.note, style="class:dim")] if self.step.note else []),
                Label("API key"), self.key_input, self.status, self.error,
                Label(f"Enter asks {name} which models the key can use · Esc to cancel", style="class:dim"),
            ]),
            buttons=[Button("Check key", handler=self._check_key), Button("Back", handler=self._back_to_providers),
                     Button("Cancel", handler=lambda: get_app().exit(result=None))],
            with_background=True,
        )
        self._show("key", dialog, self.key_input)

    def _back_to_providers(self) -> None:
        self.checking = None
        self._show("provider", self._provider_dialog(), self.providers)

    def _accept_key(self, _buffer) -> bool:
        self._check_key()
        return True

    def _check_key(self) -> None:
        if self.checking is not None:
            return
        key = self.key_input.text.strip()
        if self.step.needs_key and not key:
            self.error.text = "Paste an API key to connect."
            return
        if any(not 33 <= ord(character) <= 126 for character in key):
            self.error.text = "Paste the API key again without spaces or line breaks."
            return
        self.error.text = ""
        self.status.text = f"Checking the key with {_PROVIDER_NAMES[self.provider]}…"
        token = self.checking = object()
        provider, loop = self.provider, get_app().loop
        # The result is applied on the screen's own loop, where get_app() works.
        context = contextvars.copy_context()

        def work():
            try:
                outcome = self.check(provider, key)
            except KeyCheckError as exc:
                outcome = exc
            except Exception as exc:  # noqa: BLE001 - reported on screen; nothing is saved
                outcome = KeyCheckError(f"unexpected {type(exc).__name__}", rejected=False)
            try:
                loop.call_soon_threadsafe(self._checked, token, key, outcome, context=context)
            except RuntimeError:
                pass  # The screen was closed during the request; nothing waits for this result.

        # A daemon thread, so cancelling during a slow request does not wait for it.
        threading.Thread(target=work, name="wippen-key-check", daemon=True).start()

    def _checked(self, token: object, key: str, outcome) -> None:
        if token is not self.checking:
            return
        self.checking = None
        self.status.text = ""
        name = _PROVIDER_NAMES[self.provider]
        if isinstance(outcome, KeyCheckError) and outcome.rejected:
            self.error.text = f"{name} rejected this key ({outcome}). Paste the key again."
        elif isinstance(outcome, KeyCheckError):
            self.error.text = f"Could not check the key with {name}: {outcome}. Press Enter to try again."
        elif not outcome.models:
            self.error.text = (f"The key works, but {name} lists no model whose context limit Wippen knows. "
                               "Update Wippen, or set the model and context_window in your settings.")
        else:
            self.key, self.choice = key, outcome
            self._show_model_step()
        get_app().invalidate()

    def _show_model_step(self) -> None:
        choice = self.choice
        values = [(model, f"{model}  (recommended)" if model == choice.recommended else model)
                  for model in choice.models]
        self.models = RadioList(values, default=choice.selected, select_on_focus=True)
        self.models.window.height = Dimension(max=_MODEL_ROWS)
        fields = [Label("The key works. Choose a model."), self.models]
        if choice.hidden:
            fields.append(Label(f"{choice.hidden} more models for this key are not shown because Wippen "
                                "does not know their context limits.", style="class:dim"))
        if not self.first_connection:
            fields.append(self.default)
        if self.replaces_endpoint:
            fields.append(Label("Setting this as default replaces your current custom API URL."))
        fields.append(Label("↑/↓ to choose · Enter to save · Esc to cancel", style="class:dim"))
        dialog = Dialog(
            title=f"API settings · {_PROVIDER_NAMES[self.provider]}",
            body=HSplit(fields),
            buttons=[Button("Save", handler=self._save), Button("Back", handler=self._show_key_step),
                     Button("Cancel", handler=lambda: get_app().exit(result=None))],
            with_background=True,
        )
        self._show("models", dialog, self.models)

    def _save(self) -> None:
        if not self.ask_new_chat:
            self._finish(start_new=False)
            return
        dialog = Dialog(
            title="Apply provider settings", body=Label(f"Start a new conversation with {self.models.current_value}?"),
            buttons=[Button("New chat", handler=lambda: self._finish(start_new=True)),
                     Button("Keep chat", handler=lambda: self._finish(start_new=False))],
            with_background=True,
        )
        self._show("new_chat", dialog, dialog)

    def _finish(self, *, start_new: bool) -> None:
        get_app().exit(result=ConnectionInput(
            self.provider, self.key, self.models.current_value, self.first_connection or self.default.checked, start_new,
        ))


def connection_settings(
    names: tuple[str, ...], focused: str | None, *,
    prepare: Callable[[str], ProviderStep], check: Callable[[str, str], ModelChoice],
    first_connection: bool, replaces_endpoint: bool, ask_new_chat: bool = False,
) -> ConnectionInput | None:
    """Choose a provider, check its key by listing models, and choose one of them.

    `check` receives the provider and the typed key, which is empty when the
    current key should be checked, and raises `KeyCheckError` when it cannot confirm it.
    With `ask_new_chat`, the last step asks whether to start a new conversation.
    """
    return _SettingsScreen(
        names, focused, prepare=prepare, check=check, first_connection=first_connection,
        replaces_endpoint=replaces_endpoint, ask_new_chat=ask_new_chat,
    ).application().run()


def confirm(title: str, question: str, yes: str, no: str, *, default_no: bool = False) -> bool:
    """Return True only for the first button. Esc and Ctrl-C answer no."""
    accept = Button(yes, handler=lambda: get_app().exit(result=True))
    decline = Button(no, handler=lambda: get_app().exit(result=False))
    dialog = Dialog(
        title=title, body=Label(question), buttons=[accept, decline],
        with_background=True,
    )
    return bool(_application(dialog, _keys(), decline if default_no else accept).run())
