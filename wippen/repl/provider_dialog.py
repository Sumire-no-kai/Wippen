"""Connection settings in an alternate terminal screen, outside chat input."""

from typing import NamedTuple

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.filters import has_focus
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout
from prompt_toolkit.widgets import Button, Checkbox, Dialog, Label, RadioList, TextArea

from .display import STYLE

_PROVIDER_NAMES = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "gemini": "Google Gemini",
    "deepseek": "DeepSeek",
    "kimi": "Kimi",
}


class ConnectionInput(NamedTuple):
    key: str
    model: str
    make_default: bool

    def __repr__(self) -> str:
        # Keep the key out of tracebacks and debugging output.
        return f"ConnectionInput(key={'<hidden>' if self.key else ''!r}, model={self.model!r}, make_default={self.make_default})"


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


def choose_provider(names: tuple[str, ...], current: str | None) -> str | None:
    """Ask which provider issued the user's key."""
    selection = RadioList([(name, _PROVIDER_NAMES[name]) for name in names], default=current, select_on_focus=True)
    keys = _keys()

    def choose():
        get_app().exit(result=selection.current_value)

    @keys.add("enter", filter=has_focus(selection), eager=True)
    def choose_focused(_event):
        choose()

    dialog = Dialog(
        title="API settings · Choose a provider",
        body=HSplit([Label("Choose the company that issued your API key."), selection,
                     Label("↑/↓ to choose · Enter to continue · Esc to cancel", style="class:dim")], padding=1),
        buttons=[Button("Continue", handler=choose), Button("Cancel", handler=lambda: get_app().exit(result=None))],
        with_background=True,
    )
    return Application(layout=Layout(dialog, focused_element=selection), key_bindings=keys, style=STYLE,
                       full_screen=True, mouse_support=True).run()


def enter_connection(
    provider: str, model: str, make_default: bool, *, require_key: bool,
    replaces_endpoint: bool, first_connection: bool = False,
) -> ConnectionInput | None:
    """Focus the masked key field. The suggested model can be accepted as-is."""
    keys = _keys()
    error = Label("", style="class:bad")
    key_input = TextArea(multiline=False, password=True, focus_on_click=True)
    model_input = TextArea(text=model, multiline=False, focus_on_click=True)
    default = Checkbox(text="Use this provider as my default", checked=make_default)

    def save():
        key = key_input.text.strip()
        selected_model = model_input.text.strip() or model
        if require_key and not key:
            error.text = "Paste an API key to connect."
            get_app().layout.focus(key_input)
            return
        if any(not 33 <= ord(character) <= 126 for character in key):
            error.text = "Paste the API key again without spaces or line breaks."
            get_app().layout.focus(key_input)
            return
        if "\0" in selected_model:
            error.text = "Enter a valid model ID."
            get_app().layout.focus(model_input)
            return
        get_app().exit(result=ConnectionInput(key, selected_model, first_connection or default.checked))

    def accept(_buffer) -> bool:
        save()
        return True

    key_input.buffer.accept_handler = accept
    model_input.buffer.accept_handler = accept
    detail = "Paste the key from your provider account. It stays hidden." if require_key else "Paste a new key, or leave blank to keep the current key."
    fields = [Label(detail), Label("API key"), key_input, Label("Model ID"), model_input]
    if not first_connection:
        fields.append(default)
    if replaces_endpoint:
        fields.append(Label("Setting this as default replaces your current custom API URL."))
    fields.extend([error, Label("Tab to move · Enter to save · Esc to cancel", style="class:dim")])
    dialog = Dialog(
        title=f"API settings · {_PROVIDER_NAMES[provider]}",
        body=HSplit(fields),
        buttons=[Button("Save", handler=save), Button("Cancel", handler=lambda: get_app().exit(result=None))],
        with_background=True,
    )
    return Application(layout=Layout(dialog, focused_element=key_input), key_bindings=keys, style=STYLE,
                       full_screen=True, mouse_support=True).run()


def confirm(title: str, question: str, yes: str, no: str, *, default_no: bool = False) -> bool:
    """Return True only for the first button. Esc and Ctrl-C answer no."""
    accept = Button(yes, handler=lambda: get_app().exit(result=True))
    decline = Button(no, handler=lambda: get_app().exit(result=False))
    dialog = Dialog(
        title=title, body=Label(question), buttons=[accept, decline],
        with_background=True,
    )
    return bool(Application(layout=Layout(dialog, focused_element=decline if default_no else accept),
                            key_bindings=_keys(), style=STYLE,
                            full_screen=True, mouse_support=True).run())
