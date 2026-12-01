from nicegui import ui
from resources import commands
from resources import rendering as term

# 1. Initialize the 256x256 low-res CRT terminal screen and keyboard listener
term.init_terminal(width=256, height=256, scanlines=True, glow=True)
term.bind_keyboard(commands.handle_key)


def update_frame():
    mode = commands.game_state.get("mode", "terminal")

    # --- MODE 1: TERMINAL BOOT & COMMAND PROMPT ---
    if mode == "terminal":
        term.print_timed("Loading...", row=0, delay=0.0, type_speed=0.05, color=term.TERMINAL_INFO)
        term.print_timed("NBJAT v0.01c [READY]", row=term.last_row, delay=1.0, type_speed=0.04, color=term.TERMINAL_INFO)
        term.print_timed("------------------------", row=term.last_row + 1, delay=0.2, type_speed=0.01, color=term.TERMINAL_INFO)
        term.print_timed("> INIT NBJAT...", row=term.last_row + 2, delay=0.4, type_speed=0.04)
        done = term.print_timed("> STATUS: ONLINE", row=term.last_row + 1, delay=0.5, type_speed=0.04)

        # Hand control to your commands.py prompt once boot finishes
        if done:
            commands.draw_prompt(start_row=term.last_row + 2)

    # --- MODE 2: TRIGGERED WHEN PLAYER TYPES "launch" ---
    elif mode == "game":
        grav = commands.game_state.get("gravity", 1.0)
        user = commands.game_state.get("user", "OPERATOR")

        term.print_line(f"SIMULATION ACTIVE [{user}]", row=0, color=term.AMBER)
        term.print_line(f"GRAVITY SETTING: {grav}G", row=1, color=term.TERMINAL_MAIN)
        term.print_line("------------------------", row=2, color=term.TERMINAL_INFO)

        # Allow typing commands even inside game mode (e.g., typing "exit" or changing gravity)
        commands.draw_prompt(start_row=4)

    # Push the entire frame to the low-res screen
    term.render()


ui.timer(0.016, update_frame)
ui.run(port=8000, show=False)
