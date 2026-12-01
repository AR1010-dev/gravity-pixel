import json
from pathlib import Path
import time
from resources import rendering as term

current_input = ""
history = []  # Stores tuples of (text, color)
MAX_COLS = 40

COMMANDS_FILE = Path(__file__).parent / "commands.json"

COLOR_MAP = {
    "main": term.TERMINAL_MAIN,
    "info": term.TERMINAL_INFO,
    "amber": term.AMBER,
}

# Shared variables that JSON commands and app.py can both read and change
game_state = {
    "gravity": 1.0,
    "mode": "terminal",
    "power": True,
    "credits": 100,
    "user": "OPERATOR",
}


def _load_commands():
    """Reads commands.json from disk so edits apply immediately without restarting."""
    try:
        with open(COMMANDS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        return {"_error": {"text": f"JSON ERROR: {e}", "color": "amber"}}


def _wrap_text(text, width=MAX_COLS):
    """Splits a string into chunks of `width` characters so nothing goes offscreen."""
    if not text:
        return [""]
    return [text[i : i + width] for i in range(0, len(text), width)]


def _add_response(text, color=term.TERMINAL_MAIN):
    """Replaces {variable} placeholders and wraps long responses onto multiple rows."""
    try:
        formatted = str(text).format(**game_state)
    except KeyError as e:
        formatted = f"MISSING VAR {e} IN: {text}"
    for line in _wrap_text(formatted):
        history.append((line, color))


def handle_key(key):
    """Called every time a key is pressed on the keyboard."""
    global current_input

    if key == "Backspace":
        current_input = current_input[:-1]
    elif key == "Enter":
        cmd = current_input.strip()
        for line in _wrap_text(f"> {current_input}"):
            history.append((line, term.TERMINAL_MAIN))
        current_input = ""
        if cmd:
            run_command(cmd)
    elif len(key) == 1:
        current_input += key


def run_command(cmd):
    """Looks up the command in commands.json, updates variables, and prints text."""
    commands_data = _load_commands()

    if "_error" in commands_data:
        _add_response(commands_data["_error"]["text"], term.AMBER)
        return

    # Split into base command (parts[0]) and optional argument (parts[1])
    parts = cmd.split(maxsplit=1)
    base_cmd = parts[0].lower()
    arg = parts[1] if len(parts) > 1 else None

    entry = commands_data.get(base_cmd)
    if not entry:
        _add_response(f"UNKNOWN CMD: '{cmd}'", term.AMBER)
        return

    # 1. Set exact variables defined in JSON: "set": {"gravity": 0.2, "mode": "game"}
    if "set" in entry:
        for var_name, new_val in entry["set"].items():
            if new_val == "$arg":
                if arg is not None:
                    try:
                        game_state[var_name] = float(arg) if "." in arg else int(arg)
                    except ValueError:
                        game_state[var_name] = arg
                else:
                    _add_response(f"USAGE: {base_cmd.upper()} <VALUE>", term.AMBER)
                    return
            else:
                game_state[var_name] = new_val

    # 2. Add/subtract numbers: "add": {"credits": -10}
    if "add" in entry:
        for var_name, delta in entry["add"].items():
            game_state[var_name] = game_state.get(var_name, 0) + delta

    # 3. Flip True/False booleans: "toggle": "power"
    if "toggle" in entry:
        var_name = entry["toggle"]
        game_state[var_name] = not game_state.get(var_name, False)

    # 4. Special built-in actions
    action = entry.get("action")
    if action == "clear":
        history.clear()
        return
    elif action == "reboot":
        history.clear()
        term.reset_clock()
        return

    # 5. Print response text (with live {variable} values inserted)
    color_key = entry.get("color", "main").lower()
    color = COLOR_MAP.get(color_key, color_key)

    text_data = entry.get("text", "")
    if isinstance(text_data, list):
        for line in text_data:
            _add_response(line, color)
    elif text_data:
        _add_response(text_data, color)


def draw_prompt(start_row):
    """Renders wrapped history, wrapped active typing, and the moving cursor."""
    row = start_row

    for line_text, line_color in history:
        term.print_line(line_text, row=row, color=line_color)
        row += 1

    prompt_text = f"> {current_input}"
    wrapped_lines = _wrap_text(prompt_text)

    for i, line in enumerate(wrapped_lines):
        term.print_line(line, row=row + i, color=term.TERMINAL_MAIN)

    last_line = wrapped_lines[-1]
    cursor_row = row + len(wrapped_lines) - 1
    cursor_col = len(last_line)

    if cursor_col >= MAX_COLS:
        cursor_row += 1
        cursor_col = 0

    if int(time.time() * 2) % 2 == 0:
        term.draw_cursor(row=cursor_row, col=cursor_col)
