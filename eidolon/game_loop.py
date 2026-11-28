# eidolon/game_loop.py
# Cross-platform curses import
try:
    import curses
    import signal
except ImportError:
    try:
        # Try windows-curses for Windows
        import windows_curses as curses
    except ImportError:
        # Fallback: create a mock curses module for basic functionality
        import sys

        class MockCurses:
            COLOR_CYAN = 1
            COLOR_YELLOW = 2
            COLOR_GREEN = 3
            COLOR_RED = 4
            COLOR_MAGENTA = 5
            COLOR_WHITE = 7
            COLOR_BLACK = 0
            A_BOLD = 1
            A_NORMAL = 0
            A_REVERSE = 2
            KEY_UP = 259
            KEY_DOWN = 258
            KEY_LEFT = 260
            KEY_RIGHT = 261
            KEY_BACKSPACE = 263
            KEY_ENTER = 10
            KEY_NPAGE = 338
            KEY_PPAGE = 339
            KEY_HOME = 262
            KEY_END = 360

            @staticmethod
            def has_colors():
                return False

            @staticmethod
            def start_color():
                pass

            @staticmethod
            def use_default_colors():
                pass

            @staticmethod
            def init_pair(*args):
                pass

            @staticmethod
            def color_pair(n):
                return 0

            @staticmethod
            def curs_set(n):
                pass

            @staticmethod
            def wrapper(func, *args):
                return func(*args)

            curses = MockCurses()


from pathlib import Path
import random
import logging
import time
import signal
from unittest import result
from eidolon.generation.map_generator import MapGenerator
from eidolon.world import sector
from eidolon.world.player import Player
from eidolon.io.input_handler import InputHandler
from eidolon.io.output_renderer import OutputRenderer
from eidolon.io.popup_renderer import PopupRenderer
from eidolon.mechanics.movement import move_player
from eidolon.mechanics import commands as cmdmod
from eidolon.mechanics.events import EventEngine
from eidolon.mechanics.event_loader import load_event_defs
from eidolon.mechanics.game_state import GameState
from eidolon.config import FRAME_TIME, LOG_LEVEL, TICKS_TO_SCAN, FRAME_TIME


class Game:
    def __init__(
        self,
        stdscr=None,
        map_width=None,
        map_height=None,
        map_seed=None,
        base_density=None,
        min_distance=None,
    ):
        """
        Initialize game state.
        Optional args:
        - stdscr: curses screen (or None)
        - map_width/map_height: override generator size
        - map_seed: optional seed passed to MapGenerator (None => config.SEED or system randomness)
        - base_density/min_distance: optional generator tuning
        """
        self.logger = logging.getLogger(__name__)
        logging.basicConfig(filename="eidolon.log", encoding="utf-8", level=LOG_LEVEL)
        try:
            import pygame
            pygame.init()
            pygame.joystick.init()
            # optional: print debug
            self.logger.debug("pygame init in Game: joysticks=%d", pygame.joystick.get_count())
        except Exception:
            self.logger.debug("pygame not available, gamepad support disabled")
            pass
        self.stdscr = stdscr

        # --- create generator and map (keep generator reference) ---
        # create MapGenerator with optional tuning; MapGenerator handles seed fallback
        gen = MapGenerator(
            width=map_width,
            height=map_height,
            seed=map_seed,
            base_density=base_density,
            min_distance=min_distance,
        )
        game_map = gen.generate(width=map_width, height=map_height)
        # keep generator reference on the map for later use (spawning, instantiation)
        setattr(game_map, "generator", gen)
        self.map = game_map

        # reuse generator RNG for game-level randomness (consistent seeding)
        self.rng = getattr(gen, "rng", random.Random())

        # --- find player start (prefer AIRLOCK) ---
        start = None
        try:
            for (x, y), s in self.map.grid.items():
                if getattr(s, "type", "").upper() == "AIRLOCK":
                    start = (x, y)
                    break
        except Exception:
            start = None
        if start is None:
            # fallback: try map.get_sector if available, else (0,0)
            try:
                sec = self.map.get_sector(0, 0)
                if sec:
                    start = (sec.x, sec.y)
                else:
                    start = (0, 0)
            except Exception:
                start = (0, 0)

        # --- player and core systems ---
        self.player = Player(x=start[0], y=start[1])
        self.input_handler = InputHandler(self, stdscr)
        self.renderer = None
        self.running = True
        self.gameState = GameState.RUNNING
        self.popup = PopupRenderer()

        # score tracking
        self.logs_found = 0
        self._start_time = time.time()

        # messages buffer and debug push helper
        self.messages = []
        # event system
        self.event_defs = load_event_defs()
        self.event_engine = EventEngine(self, event_defs=self.event_defs)

        # last position for linger logic
        self._last_pos = (self.player.x, self.player.y)

        # tick and ambient systems
        self.tick_counter = 0
        # ambient tuning (can be overridden later)
        self.ambient_spawn_interval = getattr(self, "ambient_spawn_interval", 3000)
        self.ambient_message_interval = getattr(self, "ambient_message_interval", 200)
        self.current_ambient_message = None

        # load ambient messages (non-fatal)
        try:
            # expects Game._load_ambient_messages(path) to exist; if not, this is a no-op
            if hasattr(self, "_load_ambient_messages"):
                self._load_ambient_messages("data/ambient_messages.json")
            else:
                # minimal fallback: empty list
                self.ambient_messages = []
        except Exception:
            self.ambient_messages = []

        if getattr(self, "ambient_messages", None):
            self.current_ambient_message = self.ambient_messages[0]

        # expose map generator on game for convenience (some code expects game.map.generator)
        self.map.generator = gen

        # hull integrity
        self.hull_integrity = 100
        self._hull_tick_counter = 0

        # startup flavor messages
        self.push_message(
            "Distress call received from vessel 'Eidolon'. You answered. Objective: reach the Command Module and use the escape pod."
        )
        ih = getattr(self, "input_handler", None)
        joystick_connected = False
        if ih is not None:
            joystick_connected = bool(getattr(ih, "_using_controller", False) or getattr(ih, "_pygame_joystick", None))
        if joystick_connected:
            self.push_message("Controller detected. Use face buttons for actions and D-pad/Left Stick for movement.")
            self.push_message("Action buttons: X=Primary, Circle=Secondary")
        else:    
            self.push_message("Actions: [I/Enter] Interact, [H/?] Help, [C/ ESC] Cancel/Back")
        

    def push_message(self, text):
        if not hasattr(self, "messages"):
            self.messages = []

        self.messages.append(str(text))
        if len(self.messages) > 200:
            self.messages = self.messages[-200:]

        try:
            with open("eidolon_messages.log", "a", encoding="utf-8") as f:
                f.write(str(text).replace("\n", " ") + "\n")
        except Exception:
            pass

    def frame_limiter(self):
        self._last_frame = getattr(self, "_last_frame", 0)
        now = time.time()
        if now - self._last_frame < FRAME_TIME:
            time.sleep(FRAME_TIME - (now - self._last_frame))
        self._last_frame = now    

    
    def run(self, stdscr=None):
       

        def _sigint_handler(signum, frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGINT, _sigint_handler)

        try:
            while True:

                # --- FRAME LIMITER ---
                self.frame_limiter()

                # ----------------------------------------------------
                # 1) RENDER
                # ----------------------------------------------------
                if self.renderer:
                    try:
                        self.renderer.render()
                    except Exception as e:
                        self.push_message(f"[debug] renderer.render error: {e}")

                # popup overlay
                if self.popup and self.popup.active:
                    try:
                        self.popup.render(self.stdscr)
                    except Exception as e:
                        self.push_message(f"[debug] popup.render error: {e}")

                # ----------------------------------------------------
                # 2) INPUT
                # ----------------------------------------------------
                token = None
                if self.input_handler:
                    token = self.input_handler.process_once(0.2)
                else:
                    self.logger.error("No input handler")

                # ----------------------------------------------------
                # 3) STATE MACHINE
                # ----------------------------------------------------

                # QUIT
                if self.gameState == GameState.QUIT_CONFIRM:
                    self._handle_quit_confirm()
                    break
                if self.gameState == GameState.ESCAPE:
                    self._show_escape_dialog()
                    break
                if self.gameState == GameState.QUIT:
                    break

                # SCANNING
                if self.gameState == GameState.SCANNING:
                    if self.popup.tick():
                        sector = self.map.get_sector(self.player.x, self.player.y)
                        sector.scanned = True
                        self.gameState = GameState.INTERACT
                        self.popup.open_interact(self._build_interact_options(sector))
                    # scanning ignores input
                    self.frame_limiter()
                    continue

                # INTERACT / CONFIRM
                if self.gameState in (GameState.INTERACT, GameState.CONFIRM):
                    pop_result = None
                    if token and token.get("type") == "action":
                        action = token["name"]
                        pop_result = self.popup.handle_input(action)
                    if pop_result:
                        self.logger.debug("Popup result: %s", pop_result)
                        self._process_popup_result(pop_result)
                    self.frame_limiter()
                    continue


                # RUNNING
                if self.gameState == GameState.RUNNING:
                    if token == "QUIT_REQUEST":
                        self.gameState = GameState.QUIT_CONFIRM
                        self._handle_quit_confirm()
                        continue

                    if token is not None:
                        self.handle_token(token)

                    self.tick()
                    self.frame_limiter()

        except KeyboardInterrupt:
            self.gameState = GameState.QUIT_CONFIRM
            self._handle_quit_confirm()


    def handle_token(self, token):
        # token může být None nebo dict
        if not token:
            # nic k zpracování
            pass
        else:
            ttype = token.get("type")

            # --- COMMANDS ----------------------------------------------------
            if ttype == "command":
                cmd = token.get("cmd", "").strip()
                if cmd:
                    result = cmdmod.handle_command(self, cmd)
                    # handle_command může vrátit:
                    # - None (renderer/pager handled display)
                    # - string (text to push)
                    # - list of lines (push each)
                    if result is None:
                        # pager handled it or nothing to show
                        pass
                    elif isinstance(result, list):
                        for line in result:
                            self.push_message(line)
                    else:
                        # string
                        self.push_message(str(result))
                # tick after command
                self.tick(action_type="command")
                return

            # --- ACTIONS (face buttons, help, ...) --------------------------
            if ttype == "action":
                name = token.get("name")
                if name == "use":
                    # call existing use logic (example)
                    result = cmdmod.handle_command(self, "use")

                elif name == "scan":
                    result = cmdmod.handle_command(self, "scan")
                    if result:
                        if isinstance(result, list):
                            for l in result:
                                self.push_message(l)
                        else:
                            self.push_message(result)
                elif name == "logs":
                    result = cmdmod.handle_command(self, "logs")
                    if result:
                        if isinstance(result, list):
                            for l in result:
                                self.push_message(l)
                        else:
                            self.push_message(result)
                elif name == "inspect":
                    # inspect bez argumentu -> může otevřít UI nebo pushnout hint
                    # adaptuj podle toho, jak inspect má být voláno
                    result = cmdmod.handle_command(self, "inspect")
                    if result:
                        if isinstance(result, list):
                            for l in result:
                                self.push_message(l)
                    else:
                        self.push_message(result)
                elif name == "help":
                    # pomocná akce
                    result = cmdmod.handle_command(self, "help")
                    if result:
                        if isinstance(result, list):
                            for l in result:
                                self.push_message(l)
                        else:
                            self.push_message(result)
                elif name == "interact":
                    sector = self.map.get_sector(self.player.x, self.player.y)
                    self.logger.debug("Opening interact menu for sector at (%d, %d)", self.player.x, self.player.y)
                    if not sector.scanned:
                        self.gameState = GameState.SCANNING
                        self.popup.open_scanning(TICKS_TO_SCAN)
                    else:
                        self.gameState = GameState.INTERACT
                        self.popup.open_interact(self._build_interact_options(sector))                
                else:
                    # další akce
                    self.logger.debug("Unhandled action token: %s", token)
                self.tick(action_type="action")
                return

            # --- MOVEMENT (analog vector) ------------------------------------
            if ttype == "move":
                x = float(token.get("x", 0.0))
                y = float(token.get("y", 0.0))
                # kvantizuj na čtyři směry nebo použij analogové pohyby
                # jednoduchý příklad: pokud absolutní hodnota > 0.5 považuj za směr
                if abs(x) < 0.2 and abs(y) < 0.2:
                    # drobné posuny ignoruj
                    moved = False
                else:
                    # preferuj osu s větší absolutní hodnotou pro diskretní pohyb
                    if abs(x) > abs(y):
                        dir_token = "RIGHT" if x > 0 else "LEFT"
                    else:
                        dir_token = "DOWN" if y > 0 else "UP"
                    moved = move_player(self.map, self.player, dir_token)
                if moved:
                    sec = self.map.get_sector(self.player.x, self.player.y)
                else:
                    # pokud se nepohnul, můžeš ignorovat nebo pushnout zprávu
                    # self.push_message("Cannot move there.")
                    pass
                self.tick(action_type="move")
                return

            # --- MOVEMENT (discrete dpad) -------------------------------------
            if ttype == "move_dir":
                dir_token = token.get("dir")
                if dir_token in ("UP", "DOWN", "LEFT", "RIGHT"):
                    moved = move_player(self.map, self.player, dir_token)
                    if not moved:
                        self.push_message("Cannot move there.")
                    self.tick(action_type="move")
                    return

            # --- CONTROL (e.g. Ctrl+C) ---------------------------------------
            if ttype == "control":
                key = token.get("key")
                if key == "SIGINT" or key == "QUIT":
                    # zachovej původní chování pro Ctrl+C
                    self.gameState = GameState.QUIT_CONFIRM
                    self._handle_quit_confirm()
                    return

            # --- fallback -----------------------------------------------------
            self.logger.debug("Unknown token received: %r", token)

    def tick(self, action_type="move"):
        sector = self.map.get_sector(self.player.x, self.player.y)
        if sector is None:
            return

        if getattr(self, "_last_pos", None) == (self.player.x, self.player.y):
            sector.linger_counter = getattr(sector, "linger_counter", 0) + 1
        else:
            sector.linger_counter = 0

        self._last_pos = (self.player.x, self.player.y)

        thresholds = getattr(sector, "linger_thresholds", {}) or {}
        for th, event_list in list(thresholds.items()):
            if sector.linger_counter >= int(th):
                for event_id in (
                    event_list if isinstance(event_list, list) else [event_list]
                ):
                    event_def = self.event_defs.get(event_id)
                    if event_def:
                        self.event_engine.trigger(event_def, sector)
                sector.linger_counter = 0
        # --- SANITY HANDLING ---

        # 1) sanity decay over time (slow, atmospheric)
        if not hasattr(self, "_sanity_tick_counter"):
            self._sanity_tick_counter = 0

        self._sanity_tick_counter += 1

        # lose 1 sanity every 70 ticks
        if self._sanity_tick_counter >= 70:
            self.player.lose_sanity(1)
            self._sanity_tick_counter = 0

        # 2) anomaly proximity
        sector = self.map.get_sector(self.player.x, self.player.y)
        if sector and any(o.get("type") == "anomaly" for o in sector.objects):
            self.player.lose_sanity(1)
            self.push_message("You feel a pressure in your skull...")

        # 3) optional: dark sectors
        if sector and getattr(sector, "dark", False):
            if random.random() < 0.05:  # 5% chance per tick
                self.player.lose_sanity(1)

        # --- SANITY RECOVERY: MEDBAY ---
        if not hasattr(self, "_sanity_medbay_counter"):
            self._sanity_medbay_counter = 0

        sector = self.map.get_sector(self.player.x, self.player.y)

        if sector and sector.type == "MEDBAY":
            # medbay slowly restores sanity

            self._sanity_medbay_counter += 1

        # restore 1 sanity every 5 ticks
        if self._sanity_medbay_counter >= 5:
            self.player.gain_sanity(1)
            self._sanity_medbay_counter = 0
            self.push_message("You feel calmer here.")

        # --- AMBIENT MESSAGE UPDATE ---
        if not hasattr(self, "_ambient_message_tick_counter"):
            self._ambient_message_tick_counter = 0

        self._ambient_message_tick_counter += 1
        if self._ambient_message_tick_counter >= self.ambient_message_interval:
            if getattr(self, "ambient_messages", None):
                self.current_ambient_message = (
                    self.rng.choice(self.ambient_messages)
                    if getattr(self, "rng", None)
                    else self.ambient_messages[0]
                )
            self._ambient_message_tick_counter = 0

        # --- AMBIENT SPAWNING ---
        # Call ambient spawning on a configurable interval
        if not hasattr(self, "_ambient_tick_counter"):
            self._ambient_tick_counter = 0

        self._ambient_tick_counter += 1
        if self._ambient_tick_counter >= self.ambient_spawn_interval:
            self.tick_spawn_ambient()
            self._ambient_tick_counter = 0

        # --- HULL INTEGRITY ---
        self._hull_tick_counter += 1
        if self._hull_tick_counter >= 150:
            self.hull_integrity = max(0, self.hull_integrity - 1)
            self._hull_tick_counter = 0
            if self.hull_integrity <= 20 and self.hull_integrity % 5 == 0:
                self.push_message(f"WARNING: Hull integrity critical — {self.hull_integrity}%")
            if self.hull_integrity == 0:
                self.handle_death("HULL BREACH: catastrophic decompression.")
                return

        self.popup.tick()  # allow popup to update if needed (e.g. scanning countdown)

    def handle_command(self, cmd):
        try:
            return cmdmod.handle_command(self, cmd)
        except Exception as e:
            self.push_message(f"[debug] game.handle_command error: {e}")
            return f"Command error: {e}"

    def handle_death(self, reason="You died."):
        if not (self.gameState == GameState.DEATH):
            self.gameState = GameState.DEATH

        self._show_death_dialog()            

    # in Game class
    def tick_spawn_ambient(self):
        # called on the ambient spawn interval
        if not getattr(self, "map", None):
            return
        attempts = 8
        for _ in range(self.rng.randint(1, 2)):
            rx = self.rng.randrange(0, self.map.width)
            ry = self.rng.randrange(0, self.map.height)
            sec = self.map.grid.get((rx, ry))
            if not sec:
                continue
            # prefer empty or low-object sectors
            if getattr(sec, "objects", None) and len(sec.objects) >= 2:
                continue
            # choose a filler template id list (match ids you added)
            filler_ids = ["debris_small", "battery_pack", "note_scrap"]
            tpl = self.map.generator.template_index.get(self.rng.choice(filler_ids))
            if not tpl:
                # fallback: pick any template with small weight
                candidates = [
                    t
                    for t in self.map.generator.templates
                    if t.get("kind") == "template"
                    and t.get("type") in ("debris", "item", "log")
                ]
                if not candidates:
                    continue
                tpl = self.rng.choice(candidates)
            obj = self.map.generator._instantiate_from_template(tpl, sec)
            sec.objects.append(obj)

    def _load_ambient_messages(self, path: str = None):
        """
        Robustní loader ambientních zpráv.
        - path: může být absolutní nebo relativní; pokud None, zkusíme několik standardních míst.
        - výstup: self.ambient_messages = list[str]
        - debug: vypisuje do stderr, co našel / proč selhal.
        """
        from pathlib import Path
        import json
        import sys

        self.ambient_messages = []

        # candidate paths (in order)
        candidates = []
        if path:
            candidates.append(Path(path))
        # data/ sibling of the eidolon package directory (installed layout)
        candidates.append(
            Path(__file__).resolve().parent / "data" / "ambient_messages.json"
        )
        # one level above the package (source tree / legacy installed layout)
        candidates.append(
            Path(__file__).resolve().parent.parent / "data" / "ambient_messages.json"
        )
        # cwd/data (fallback for running from project root)
        candidates.append(Path.cwd() / "data" / "ambient_messages.json")

        tried = []
        for p in candidates:
            try:
                p = p.resolve()
            except Exception:
                # ignore resolution errors, keep original Path
                pass
            tried.append(str(p))
            if not p.exists():
                continue
            try:
                with p.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    msgs = [
                        str(s).strip() for s in data if isinstance(s, str) and s.strip()
                    ]
                    if msgs:
                        self.ambient_messages = msgs
                        print(
                            f"[debug] loaded {len(msgs)} ambient messages from {p}",
                            file=sys.stderr,
                        )
                        return
                    else:
                        print(
                            f"[debug] file {p} parsed but contains no valid strings",
                            file=sys.stderr,
                        )
                else:
                    print(
                        f"[debug] file {p} parsed but top-level JSON is not a list",
                        file=sys.stderr,
                    )
            except Exception as e:
                print(f"[debug] failed to read/parse {p}: {e}", file=sys.stderr)

        # nothing found
        print(f"[debug] ambient messages not found. Tried: {tried}", file=sys.stderr)
        self.ambient_messages = []


    def _handle_quit_confirm(self):
        if not (self.gameState == GameState.QUIT_CONFIRM):
            self.gameState = GameState.QUIT_CONFIRM
        self._show_quit_dialog()

    def _show_quit_dialog(self):
        """
        Vykreslí modální quit dialog doprostřed obrazovky.
        Blokuje, dokud hráč nezmáčkne Y nebo N.
        """
        h, w = self.stdscr.getmaxyx()

        dialog_w = 32
        dialog_h = 5

        x0 = (w - dialog_w) // 2
        y0 = (h - dialog_h) // 2

        win = curses.newwin(dialog_h, dialog_w, y0, x0)
        win.border()

        win.addstr(1, (dialog_w - len("Quit the game?")) // 2, "Quit the game?")
        win.addstr(3, (dialog_w - len("[Y]es   [N]o")) // 2, "[Y]es   [N]o")

        win.refresh()

        while True:
            ch = self.stdscr.getch()
            if ch in (ord("y"), ord("Y")):
                self.gameState = GameState.QUIT
                return
            if ch in (ord("n"), ord("N")):
                self.gameState = GameState.RUNNING
                self.run(self.stdscr)
                return

    # ------------------------------------------------------------------ SCORE --

    def _compute_score(self):
        elapsed = max(1, int(time.time() - getattr(self, "_start_time", time.time())))
        time_penalty = elapsed // 10
        return max(
            0,
            self.player.sanity * 2
            + self.player.health
            + getattr(self, "logs_found", 0) * 10
            - time_penalty,
        )

    def _load_scores(self):
        import json
        from pathlib import Path
        path = Path.home() / ".eidolon_scores.json"
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception:
            pass
        return []

    def _save_score(self, name, score, escaped):
        import json
        from pathlib import Path
        path = Path.home() / ".eidolon_scores.json"
        scores = self._load_scores()
        scores.append({"name": name, "score": score, "escaped": escaped})
        scores.sort(key=lambda s: s["score"], reverse=True)
        scores = scores[:10]
        try:
            with path.open("w", encoding="utf-8") as f:
                json.dump(scores, f)
        except Exception:
            pass
        return scores

    def _enter_name_curses(self, win, y, x, max_w):
        """Inline 5-char arcade name entry. Returns uppercase string."""
        name = []
        curses.curs_set(1)
        while True:
            display = "".join(name).ljust(5, "_")
            try:
                win.addstr(y, x, display[:5], curses.A_REVERSE)
                win.refresh()
            except Exception:
                pass
            try:
                ch = win.getch()
            except Exception:
                break
            if ch in (10, 13):
                break
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                if name:
                    name.pop()
            elif ch != -1:
                c = chr(ch) if 32 <= ch <= 126 else ""
                if c.isalpha() or c == " ":
                    if len(name) < 5:
                        name.append(c.upper())
        curses.curs_set(0)
        result = "".join(name).strip() or "?????"
        return result[:5].upper()

    def _draw_scoreboard(self, win, scores, highlight_name, highlight_score, dialog_w):
        """Draws top-5 score table into win starting at row offset. Returns next y."""
        header = f"{'NAME':<6}{'SCORE':>7}  {'ESC':>3}"
        try:
            win.addstr(1, 2, header[: dialog_w - 4], curses.A_BOLD)
            win.addstr(2, 2, "-" * min(len(header), dialog_w - 4), curses.A_DIM)
        except Exception:
            pass
        for i, entry in enumerate(scores[:5]):
            row_y = 3 + i
            ename = entry.get("name", "?????")[:5]
            escore = entry.get("score", 0)
            eesc = "YES" if entry.get("escaped") else "NO "
            line = f"{ename:<6}{escore:>7}  {eesc:>3}"
            attr = curses.A_BOLD if (ename == highlight_name and escore == highlight_score) else curses.A_NORMAL
            try:
                win.addstr(row_y, 2, line[: dialog_w - 4], attr)
            except Exception:
                pass
        return 3 + min(len(scores[:5]), 5)

    # ------------------------------------------------------------------ SCORE end --

    def _show_escape_dialog(self):
        """Escape pod — zobrazí skóre, zadání jména, žebříček."""
        score = self._compute_score()
        try:
            h, w = self.stdscr.getmaxyx()
        except Exception:
            self.push_message("You escaped! Score: " + str(score))
            self.gameState = GameState.QUIT
            return

        # Phase 1: name entry
        dialog_w = min(50, w - 4)
        dialog_h = 7
        x0 = (w - dialog_w) // 2
        y0 = (h - dialog_h) // 2
        win = curses.newwin(dialog_h, dialog_w, y0, x0)
        try:
            win.keypad(True)
        except Exception:
            pass
        win.border()
        title = " Escape Pod "
        try:
            win.addstr(0, max(1, (dialog_w - len(title)) // 2), title, curses.A_BOLD)
        except Exception:
            pass
        try:
            win.addstr(1, 2, "YOU ESCAPED!", curses.A_BOLD)
            win.addstr(2, 2, f"Score: {score}  |  Logs: {self.logs_found}  |  Hull: {self.hull_integrity}%")
            win.addstr(3, 2, f"Health: {self.player.health}  Sanity: {self.player.sanity}")
            win.addstr(5, 2, "Enter name (5 chars):  ")
        except Exception:
            pass
        win.refresh()
        name = self._enter_name_curses(win, 5, 24, 5)

        # Phase 2: save + leaderboard
        scores = self._save_score(name, score, escaped=True)
        dialog_h2 = 12
        y0b = (h - dialog_h2) // 2
        win2 = curses.newwin(dialog_h2, dialog_w, y0b, x0)
        try:
            win2.keypad(True)
        except Exception:
            pass
        win2.border()
        try:
            win2.addstr(0, max(1, (dialog_w - len(" High Scores ")) // 2), " High Scores ", curses.A_BOLD)
        except Exception:
            pass
        self._draw_scoreboard(win2, scores, name, score, dialog_w)
        try:
            win2.addstr(dialog_h2 - 2, 2, "[ Press Enter to exit ]", curses.A_DIM)
        except Exception:
            pass
        win2.refresh()
        while True:
            try:
                ch = win2.getch()
            except KeyboardInterrupt:
                continue
            except Exception:
                break
            if ch in (10, 13) or ch != -1:
                break
        self.gameState = GameState.QUIT
        
    def _show_death_dialog(self):
        """Game Over — zobrazí skóre, zadání jména, žebříček."""
        score = self._compute_score()
        try:
            h, w = self.stdscr.getmaxyx()
        except Exception:
            self.push_message("Game over. Score: " + str(score))
            self.gameState = GameState.QUIT
            return

        dialog_w = min(50, w - 4)
        dialog_h = 7
        x0 = (w - dialog_w) // 2
        y0 = (h - dialog_h) // 2
        win = curses.newwin(dialog_h, dialog_w, y0, x0)
        try:
            win.keypad(True)
        except Exception:
            pass
        win.border()
        title = " Game Over "
        try:
            win.addstr(0, max(1, (dialog_w - len(title)) // 2), title, curses.A_BOLD)
        except Exception:
            pass
        try:
            win.addstr(1, 2, "YOU DIED.", curses.A_BOLD)
            win.addstr(2, 2, f"Score: {score}  |  Logs: {self.logs_found}  |  Hull: {self.hull_integrity}%")
            win.addstr(3, 2, f"Health: {self.player.health}  Sanity: {self.player.sanity}")
            win.addstr(5, 2, "Enter name (5 chars):  ")
        except Exception:
            pass
        win.refresh()
        name = self._enter_name_curses(win, 5, 24, 5)

        scores = self._save_score(name, score, escaped=False)
        dialog_h2 = 12
        y0b = (h - dialog_h2) // 2
        win2 = curses.newwin(dialog_h2, dialog_w, y0b, x0)
        try:
            win2.keypad(True)
        except Exception:
            pass
        win2.border()
        try:
            win2.addstr(0, max(1, (dialog_w - len(" High Scores ")) // 2), " High Scores ", curses.A_BOLD)
        except Exception:
            pass
        self._draw_scoreboard(win2, scores, name, score, dialog_w)
        try:
            win2.addstr(dialog_h2 - 2, 2, "[ Press Enter to exit ]", curses.A_DIM)
        except Exception:
            pass
        win2.refresh()
        while True:
            try:
                ch = win2.getch()
            except KeyboardInterrupt:
                continue
            except Exception:
                break
            if ch in (10, 13) or ch != -1:
                break
        self.gameState = GameState.QUIT

    def _handle_escape_confirm(self):
        """
        Spustí escape dialog pokud jsou splněny všechny podmínky.
        Po návratu nastaví QUIT pouze pokud dialog skutečně proběhl.
        """
        self.logger.debug("escape function called")

        # --- kontrola modulů ---
        if not getattr(self, "override_captain", False):
            self.push_message("You cannot escape without the Captain's override code.")
            self.gameState = GameState.RUNNING
            return

        if not getattr(self, "override_stabilizer", False):
            self.push_message("Escape pod locked: Engineering Stabilizer missing.")
            self.gameState = GameState.RUNNING
            return

        if not getattr(self, "override_biometric", False):
            self.push_message("Escape pod locked: Biometric Seal from medbay missing.")
            self.gameState = GameState.RUNNING
            return

        # --- všechny podmínky splněny → spustíme dialog ---
        self.gameState = GameState.ESCAPE

        try:
            self._show_escape_dialog()   # blokující
        except KeyboardInterrupt:
            self.logger.debug("[debug] escape dialog interrupted by Ctrl+C")
        finally:
            # escape dialog proběhl → ukončíme hru
            self.logger.debug("escape dialog finished, resetting gameState to QUIT")
            self.gameState = GameState.QUIT

    def _is_escape_ready(self):
        return (
            getattr(self, "override_captain", False)
            and getattr(self, "override_stabilizer", False)
            and getattr(self, "override_biometric", False)
        )        


    def _build_interact_options(self, sector):
        options = []

        # environment
        if sector.environment:
            options.append(("Environment details", ("env", sector.environment)))

        # objects
        for obj in sector.objects:
            if obj["type"] == "item":
                options.append((f"Use {obj['title']}", ("use", obj)))
                options.append((f"Inspect {obj['title']}", ("inspect", obj)))

            if obj["type"] == "log":
                options.append((f"Inspect log", ("inspect", obj)))
                options.append((f"Inspect full log", ("inspect_full", obj)))
                if obj.get("encrypted"):
                    options.append((f"Decrypt log", ("decrypt", obj)))

        options.append(("Cancel", ("cancel", None)))
        self.logger.debug("Built interact options: %s", options)
        return options
    
    def _process_popup_result(self, result):
        action, payload = result

        # zavřít popup jako první
        self.popup.close()
        self.gameState = GameState.RUNNING

        if action == "use":
            out = cmdmod._use_object(self, payload)
            if out:
                self.push_message(out)
            return
        
        if action == "inspect":
            out = cmdmod._inspect_object(self, payload, full=False)
            if out:
                self.push_message(out)
            return
        
        if action == "inspect_full":
            if isinstance(payload, dict) and payload.get("type") == "log":
                log_id = payload.get("id", "")
                if not hasattr(self, "_seen_logs"):
                    self._seen_logs = set()
                if log_id not in self._seen_logs:
                    self._seen_logs.add(log_id)
                    self.logs_found += 1
            out = cmdmod._inspect_object(self, payload, full=True)
            if out:
                self.push_message(out)
            return

        # příkazy, které vrací text
        if action == "decrypt":
            cmd = f"{action} {payload['id']}"
            out = cmdmod.handle_command(self, cmd)
            if out:
                self.push_message(out)
            return

        if action == "env":
            lines = ["Environment details:"]
            for k, v in payload.items():
                if isinstance(v, list):
                    lines.append(f"{k}:")
                    for item in v:
                        lines.append(f"  - {item}")
                else:
                    lines.append(f"{k}: {v}")

            for line in lines:
                self.push_message(line)
            return


        # cancel = nic
        if action == "cancel":
            return

        self.logger.debug(f"Unknown popup result: {result}")

                    
