from __future__ import annotations

import argparse
import curses
import getpass
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import sqlite3
import yaml

from . import __version__
from .path_input import input_path, is_path_key
from .config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    iter_nested_keys,
    load_raw_config,
    resolve_logger_paths,
    resolve_tcp_paths,
    save_raw_config,
    update_nested_value,
)
from .logging_manager import RecorderManager
from .system_monitor import check_system_resources, get_system_resources
from .tcp_transfer import (
    TcpClientConfig,
    TcpServerConfig,
    get_host_ips,
    receive_file,
    send_file,
)

RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
ORANGE = "\033[38;2;255;165;0m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
RED = "\033[31m"
LIGHT_GRAY = "\033[90m"
CLEAR = "\033[2J\033[H"


def _clear_screen() -> None:
    print(CLEAR, end="")


def _print_title() -> None:
    if shutil.get_terminal_size().lines < 34:  # the full banner would push the menu off the screen
        print(f"\n{BOLD}{ORANGE}AGIPIX LOGGER{RESET}  {LIGHT_GRAY}{__version__}{RESET}\n")
        return
    title_lines = [
        "      █████╗  ██████╗ ██╗██████╗ ██╗██╗  ██╗ ",
        "     ██╔══██╗██╔════╝ ██║██╔══██╗██║╚██╗██╔╝ ",
        "     ███████║██║  ███╗██║██████╔╝██║ ╚███╔╝  ",
        "     ██╔══██║██║   ██║██║██╔═══╝ ██║ ██╔██╗  ",
        "     ██║  ██║╚██████╔╝██║██║     ██║██╔╝ ██╗ ",
        "     ╚═╝  ╚═╝ ╚═════╝ ╚═╝╚═╝     ╚═╝╚═╝  ╚═╝ ",
        "",
        "██╗      ██████╗  ██████╗  ██████╗ ███████╗██████╗ ",
        "██║     ██╔═══██╗██╔════╝ ██╔════╝ ██╔════╝██╔══██╗",
        "██║     ██║   ██║██║  ███╗██║  ███╗█████╗  ██████╔╝",
        "██║     ██║   ██║██║   ██║██║   ██║██╔══╝  ██╔══██╗",
        "███████╗╚██████╔╝╚██████╔╝╚██████╔╝███████╗██║  ██║",
        "╚══════╝ ╚═════╝  ╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝",
    ]
    print()
    for line in title_lines:
        print(f"{ORANGE}{line}{RESET}")
    print(f"{CYAN}    Advanced ROS2 logging for Agipix Platform{RESET}\n")


def _load_config(config_path: Path) -> Dict[str, Any]:
    return load_raw_config(config_path)


def _get_manager(config_path: Path) -> RecorderManager:
    config = _load_config(config_path)
    return RecorderManager(config, config_path)


def _print_status(manager: RecorderManager) -> int:
    state = manager.status()
    if not state or not manager.is_recording():
        print("Recording inactive")
        return 0
    print("Recording active")
    print(f"Bag name: {state.bag_name}")
    print(f"Bag path: {state.bag_path}")
    print(f"PID: {state.pid}")
    return 0


def _tcp_allowed(manager: RecorderManager) -> None:
    if manager.is_recording():
        raise RuntimeError("TCP transfer disabled while logging is active")


def _parse_value(raw: str, existing_value: Any = None) -> Any:
    trimmed = raw.strip()
    lowered = trimmed.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "none", "~"}:
        return None

    if isinstance(existing_value, list) or (trimmed.startswith("[") and trimmed.endswith("]")):
        try:
            parsed = yaml.safe_load(trimmed)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except Exception:
            pass
        return [item.strip() for item in trimmed.strip("[]").split(",") if item.strip()]

    try:
        if "." in trimmed:
            return float(trimmed)
        return int(trimmed)
    except ValueError:
        return trimmed


def _format_display_value(value: Any) -> str:
    if isinstance(value, list):
        if len(value) <= 3:
            return f"[{', '.join(str(v) for v in value)}]"
        return f"[{len(value)} items: {', '.join(str(v) for v in value[:2])}, ...]"
    return str(value)


def _get_item_size_str(item_path: Path) -> str:
    try:
        if item_path.is_file():
            size = item_path.stat().st_size
        elif item_path.is_dir():
            size = sum(f.stat().st_size for f in item_path.glob("**/*") if f.is_file())
        else:
            size = 0
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        elif size < 1024 * 1024 * 1024:
            return f"{size / (1024 * 1024):.1f} MB"
        else:
            return f"{size / (1024 * 1024 * 1024):.2f} GB"
    except Exception:
        return "unknown size"


def _load_topics_catalogue(config_path: Path, current_topics: List[str]) -> List[Tuple[str, str]]:
    topics_file = config_path.parent / "topics_of_interest.yaml"
    if not topics_file.exists():
        fallback = Path(__file__).resolve().parents[1] / "cfg" / "topics_of_interest.yaml"
        if fallback.exists():
            topics_file = fallback

    catalogue: List[Tuple[str, str]] = []
    seen_names: Set[str] = set()

    if topics_file.exists():
        try:
            with topics_file.open("r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            topics_dict = data.get("topics", {})
            for key, val in topics_dict.items():
                if isinstance(val, dict) and "name" in val:
                    t_name = str(val["name"]).strip()
                    t_type = str(val.get("type", ""))
                    if t_name and t_name not in seen_names:
                        catalogue.append((t_name, t_type))
                        seen_names.add(t_name)
        except Exception:
            pass

    # Also include existing active topics so custom topics in configs.yaml are preserved
    for t_name in current_topics:
        t_clean = str(t_name).strip()
        if t_clean and t_clean not in seen_names:
            catalogue.append((t_clean, "active"))
            seen_names.add(t_clean)

    return catalogue


def _curses_topic_multiselect(
    catalogue: List[Tuple[str, str]],
    selected_set: Set[str],
) -> Tuple[str, Set[str]]:
    def _inner(stdscr: "curses._CursesWindow") -> Tuple[str, Set[str]]:
        try:
            curses.curs_set(0)
        except Exception:
            pass
        stdscr.nodelay(False)
        stdscr.keypad(True)

        items = list(catalogue)
        selected = set(selected_set)
        index = 0
        offset = 0

        while True:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            if height < 6 or width < 15:
                time.sleep(0.1)
                continue

            visible = max(1, height - 6)

            try:
                title = "Select Topics to Record (topics_of_interest.yaml)"
                stdscr.addstr(0, 0, title[: width - 1], curses.A_BOLD)
                hint = "Controls: [UP/DOWN] Move | [SPACE] Toggle | [a] Select All | [+] Add Custom | [ENTER] Save | [q] Cancel"
                stdscr.addstr(1, 0, hint[: width - 1])
                summary = f"Selected: {len(selected)} / {len(items)} topic(s)"
                stdscr.addstr(2, 0, summary[: width - 1], curses.A_BOLD)
            except curses.error:
                pass

            if not items:
                try:
                    stdscr.addstr(4, 0, "No topics found in catalogue."[: width - 1])
                except curses.error:
                    pass
            else:
                if index < offset:
                    offset = index
                elif index >= offset + visible:
                    offset = index - visible + 1

                for row in range(visible):
                    opt_index = offset + row
                    if opt_index >= len(items):
                        break
                    t_name, t_type = items[opt_index]
                    is_chk = t_name in selected
                    check_mark = "[x] " if is_chk else "[ ] "
                    type_info = f" ({t_type})" if t_type else ""
                    line = f"{check_mark}{t_name:<44}{type_info}"
                    y = row + 4
                    if y < height - 1:
                        try:
                            if opt_index == index:
                                stdscr.addstr(y, 0, line[: width - 1], curses.A_REVERSE)
                            else:
                                stdscr.addstr(y, 0, line[: width - 1])
                        except curses.error:
                            pass

            stdscr.refresh()
            key = stdscr.getch()

            if key in (curses.KEY_UP, ord("k")):
                if items:
                    index = max(0, index - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                if items:
                    index = min(len(items) - 1, index + 1)
            elif key == ord(" "):
                if items:
                    cur_name = items[index][0]
                    if cur_name in selected:
                        selected.remove(cur_name)
                    else:
                        selected.add(cur_name)
            elif key in (ord("a"), ord("A")):
                all_names = {t[0] for t in items}
                if selected == all_names:
                    selected.clear()
                else:
                    selected = set(all_names)
            elif key in (ord("+"), ord("=")):
                return "add_custom", selected
            elif key in (curses.KEY_ENTER, 10, 13):
                return "confirm", selected
            elif key in (ord("q"), ord("Q"), 27):
                return "cancel", selected_set

    try:
        return curses.wrapper(_inner)
    except Exception as exc:
        print(f"Interactive topic selector unavailable ({exc}).")
        return "cancel", selected_set


def _topics_selection_flow(config_path: Path, config: Dict[str, Any]) -> bool:
    logger_cfg = config.get("agi_logger", {}).get("logger", {})
    current_topics = list(logger_cfg.get("topics", []))
    selected_set = set(current_topics)

    catalogue = _load_topics_catalogue(config_path, current_topics)

    while True:
        action, selected_set = _curses_topic_multiselect(catalogue, selected_set)

        if action == "cancel":
            return False

        if action == "add_custom":
            new_t = input("\nEnter ROS 2 topic name (e.g. /my_sensor/data): ").strip()
            if new_t:
                if not new_t.startswith("/"):
                    new_t = "/" + new_t
                if not any(t[0] == new_t for t in catalogue):
                    catalogue.append((new_t, "custom"))
                selected_set.add(new_t)
            continue

        if action == "confirm":
            new_topics_list = [t[0] for t in catalogue if t[0] in selected_set]
            update_nested_value(config, "agi_logger.logger.topics", new_topics_list)
            save_raw_config(config, config_path)
            print(f"{GREEN}Updated topics list ({len(new_topics_list)} topics) saved to {config_path.name}.{RESET}")
            time.sleep(0.8)
            return True


def _section_entries(config: Dict[str, Any], section_key: str) -> List[Tuple[str, Any]]:
    """Editable (key, value) pairs of a config section."""
    section: Any = config
    for part in section_key.split("."):
        section = section.get(part, {}) if isinstance(section, dict) else {}
    if section_key == "agi_logger.flight_session":  # topic profiles and manifest lists are edited in the file
        return [(f"{section_key}.{k}", v) for k, v in section.items() if not isinstance(v, (dict, list))]
    return list(iter_nested_keys(section, section_key))


def _settings_menu(config_path: Path, start_section: str | None = None) -> None:
    config = _load_config(config_path)
    dirty_keys: Set[str] = set()

    is_shortcut_flow = start_section is not None

    while True:
        _clear_screen()
        if start_section == "logger":
            choice = "1"
        elif start_section == "tcp_server":
            choice = "2_server"
        elif start_section == "tcp_client":
            choice = "2_client"
        else:
            print(f"\n{BOLD}{CYAN}Settings Menu{RESET}")
            print(f"{GREEN}1){RESET} Edit logger settings")
            print(f"{GREEN}2){RESET} Edit TCP transfer settings")
            print(f"{GREEN}3){RESET} Edit flight log settings")
            print(f"{GREEN}4){RESET} Save configuration")
            print(f"{GREEN}5){RESET} Back")
            choice = input(f"{BOLD}Select option:{RESET} ").strip()

        if choice in {"1", "2", "3", "2_server", "2_client"}:
            if choice in {"1", "3"}:
                section_key = "agi_logger.logger" if choice == "1" else "agi_logger.flight_session"
                current_section = "logger" if choice == "1" else "flight_log"
                entries = _section_entries(config, section_key)
            else:
                if choice in {"2_server", "2_client"}:
                    mode_choice = "server" if choice == "2_server" else "client"
                else:
                    mode_choice = input(
                        f"{BOLD}Edit TCP settings for{RESET} [server/client]: "
                    ).strip().lower()
                    if mode_choice not in {"server", "client"}:
                        print(f"{RED}Invalid selection{RESET}")
                        time.sleep(1)
                        continue
                current_section = f"tcp_{mode_choice}"
                section_key = f"agi_logger.tcp_file_communication.{mode_choice}"
                entries = _section_entries(config, section_key)

            if not entries:
                print("No editable keys found in section")
                time.sleep(1)
                if is_shortcut_flow:
                    return
                continue

            while True:
                _clear_screen()
                section_title = current_section.replace("_", " ").title()
                print(f"\n{BOLD}{CYAN}{section_title} Settings:{RESET}")
                display_entries = []
                for full_key, value in entries:
                    display_name = full_key.split(".")[-1]
                    display_entries.append((display_name, full_key, value))

                for idx, (display_name, full_key, value) in enumerate(display_entries, start=1):
                    val_str = _format_display_value(value)
                    color = YELLOW if full_key in dirty_keys else LIGHT_GRAY
                    print(f"{CYAN}{idx:2d}){RESET} {display_name:<24} = {color}{val_str}{RESET}")

                print(f"\n{LIGHT_GRAY}Press Enter to go back to the previous menu.{RESET}")
                raw_index = input(f"{BOLD}Select number to edit:{RESET} ").strip()

                if not raw_index:
                    if is_shortcut_flow:
                        if current_section == "logger":
                            _prompt_record_after_settings(config_path, config, dirty_keys)
                        elif current_section == "tcp_server":
                            _prompt_tcp_after_settings(config_path, config, "server", dirty_keys)
                        elif current_section == "tcp_client":
                            _prompt_tcp_after_settings(config_path, config, "client", dirty_keys)
                        return
                    break

                if not raw_index.isdigit():
                    print(f"{RED}Invalid selection{RESET}")
                    time.sleep(0.8)
                    continue

                index = int(raw_index)
                if index < 1 or index > len(display_entries):
                    print(f"{RED}Selection out of range{RESET}")
                    time.sleep(0.8)
                    continue

                display_name, full_key, current_value = display_entries[index - 1]

                if display_name == "topics":
                    print(f"\n{YELLOW}Topic Selection Mode:{RESET}")
                    print(f"  {GREEN}1){RESET} Interactive Checklist (from topics_of_interest.yaml)")
                    print(f"  {GREEN}2){RESET} Manual text input")
                    mode_choice = input(f"{BOLD}Select mode [1/2, default 1]:{RESET} ").strip()
                    if mode_choice in {"", "1"}:
                        changed = _topics_selection_flow(config_path, config)
                        if changed:
                            dirty_keys.add(full_key)
                            entries = _section_entries(config, section_key)
                        continue

                print(f"\n{YELLOW}Editing{RESET} {BOLD}{display_name}{RESET}")
                if isinstance(current_value, list):
                    print(f"{LIGHT_GRAY}Current list ({len(current_value)} items):{RESET}")
                    for item in current_value:
                        print(f"  - {item}")
                    print(f"{LIGHT_GRAY}(Enter items separated by comma or YAML list format){RESET}")
                else:
                    print(f"Current value: {LIGHT_GRAY}{current_value}{RESET}")

                new_val_str = (input_path("Enter new value (press Enter to keep current, Tab completes paths): ")
                               if is_path_key(display_name) else input("Enter new value (press Enter to keep current): ")).strip()
                if new_val_str == "":
                    print(f"{YELLOW}No change made.{RESET}")
                    time.sleep(0.5)
                    continue

                parsed = _parse_value(new_val_str, existing_value=current_value)
                update_nested_value(config, full_key, parsed)
                dirty_keys.add(full_key)

                # Refresh entries with updated values
                entries = _section_entries(config, section_key)
                print(f"{GREEN}Value updated successfully.{RESET}")
                time.sleep(0.5)

            if is_shortcut_flow:
                return

        elif choice == "4":
            save_raw_config(config, config_path)
            dirty_keys.clear()
            print(f"{GREEN}Saved changes to {config_path}{RESET}")
            time.sleep(1)
        elif choice == "5":
            if dirty_keys:
                save_prompt = input(f"{YELLOW}You have unsaved changes. Save before returning? [Y/n]:{RESET} ").strip().lower()
                if save_prompt in {"", "y", "yes"}:
                    save_raw_config(config, config_path)
                    print(f"{GREEN}Saved changes.{RESET}")
                    time.sleep(0.8)
            return
        else:
            print(f"{RED}Invalid selection{RESET}")
            time.sleep(0.8)

        start_section = None


def run_manual_recording(config_path: Path) -> str:
    config = _load_config(config_path)
    logger_cfg = resolve_logger_paths(config, config_path)
    bag_path = str(logger_cfg.get("bag_path", "/workspaces/logging/test_bags"))
    manager = RecorderManager(config, config_path)

    if manager.is_recording():
        print(f"{RED}Recording already active! Stop existing recording first.{RESET}")
        return "exit"

    state = manager.start_recording(verbose=True, foreground=False)
    print(f"\nStarted recording: {BOLD}{GREEN}{state.bag_name}{RESET} (PID {state.pid})")
    print(
        f"\n{BOLD}{CYAN}[Recording Active]{RESET} "
        f"Press {BOLD}{GREEN}'m'{RESET} for main menu | {BOLD}{RED}'q'{RESET} to quit | or wait for recording to finish..."
    )

    action: Optional[str] = None
    is_tty = sys.stdin.isatty()
    old_settings = None
    if is_tty:
        try:
            old_settings = termios.tcgetattr(sys.stdin.fileno())
            tty.setcbreak(sys.stdin.fileno())
        except Exception:
            old_settings = None

    last_monitor_time = time.time()
    try:
        while manager.is_recording():
            current_time = time.time()
            if current_time - last_monitor_time >= 10.0:
                last_monitor_time = current_time
                status, _ = check_system_resources(bag_path, print_output=True)
                if status == "critical":
                    print(f"\n{BOLD}{RED}Emergency stop triggered by critical resource limit.{RESET}")
                    manager.stop_recording()
                    break

            if is_tty:
                readable, _, _ = select.select([sys.stdin], [], [], 0.1)
                if readable:
                    char = sys.stdin.read(1)
                    if char in ("m", "M"):
                        print(f"\n{BOLD}{GREEN}Option 'm' pressed: returning to main menu...{RESET}")
                        manager.stop_recording()
                        action = "menu"
                        break
                    elif char in ("q", "Q"):
                        print(f"\n{BOLD}{RED}Option 'q' pressed: exiting recording...{RESET}")
                        manager.stop_recording()
                        action = "exit"
                        break
            else:
                time.sleep(0.1)

        # If recording ended naturally or via critical resource stop without explicit keypress
        if action is None:
            print(f"\n{BOLD}{GREEN}Recording completed/stopped.{RESET}")
            if is_tty:
                print(
                    f"\n{BOLD}{YELLOW}[Recording Stopped]{RESET} "
                    f"Press {BOLD}{GREEN}'m'{RESET} for main menu | {BOLD}{RED}'q'{RESET} to quit..."
                )
                while True:
                    readable, _, _ = select.select([sys.stdin], [], [], 0.1)
                    if readable:
                        char = sys.stdin.read(1)
                        if char in ("m", "M"):
                            print(f"\n{BOLD}{GREEN}Option 'm' pressed: returning to main menu...{RESET}")
                            action = "menu"
                            break
                        elif char in ("q", "Q", "\n", "\r"):
                            print(f"\n{BOLD}{RED}Option 'q' pressed: exiting...{RESET}")
                            action = "exit"
                            break
            else:
                action = "exit"
    except KeyboardInterrupt:
        print(f"\n{YELLOW}Keyboard interrupt received: stopping recording...{RESET}")
        if manager.is_recording():
            try:
                manager.stop_recording()
            except Exception:
                pass
        action = "exit"
    finally:
        if old_settings is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_settings)
            except Exception:
                pass
        if manager.is_recording():
            try:
                manager.stop_recording()
            except Exception:
                pass

    return action or "exit"


def _record_start(args: argparse.Namespace) -> int:
    if args.background:
        manager = _get_manager(args.config)
        state = manager.start_recording(verbose=True, foreground=False)
        print(f"Started recording: {state.bag_name} (PID {state.pid})")
        return 0

    result = run_manual_recording(args.config)
    if result == "menu":
        parser = build_parser()
        return _interactive_menu(parser, args.config)
    return 0


def _record_preview(args: argparse.Namespace) -> int:
    while True:
        _clear_screen()
        config = _load_config(args.config)
        logger_cfg = config.get("agi_logger", {}).get("logger", {})
        print(f"\n{BOLD}{CYAN}Record Settings Preview{RESET}")
        for key, value in logger_cfg.items():
            val_str = _format_display_value(value)
            print(f"{CYAN}- {key:<20}{RESET}: {LIGHT_GRAY}{val_str}{RESET}")

        action = input(
            f"\n{BOLD}Action:{RESET} [Enter = Start / t = Select Topics / e = Edit / a = Autostart node / n = Cancel]: "
        ).strip().lower()

        if action in {"t", "topics", "topic"}:
            _topics_selection_flow(args.config, config)
            continue
        if action == "e":
            _settings_menu(args.config, start_section="logger")
            continue
        if action == "a":
            args = build_parser().parse_args(["--config", str(args.config), "ros2", "autostart"])
            return args.func(args)
        if action in {"", "y", "start"}:
            args = build_parser().parse_args(["--config", str(args.config), "record", "start"])
            return args.func(args)
        return 0


def _prompt_record_after_settings(
    config_path: Path, config: Dict[str, Any], highlight_keys: Set[str] | None = None
) -> bool:
    while True:
        _clear_screen()
        logger_cfg = config.get("agi_logger", {}).get("logger", {})
        print(f"\n{BOLD}{CYAN}Record Settings Preview{RESET}")
        for key, value in logger_cfg.items():
            val_str = _format_display_value(value)
            full_key = f"agi_logger.logger.{key}"
            color = YELLOW if highlight_keys and full_key in highlight_keys else LIGHT_GRAY
            print(f"{CYAN}- {key:<20}{RESET}: {color}{val_str}{RESET}")

        action = input(
            f"\n{BOLD}Continue?{RESET} [Enter = Start Recording / t = Select Topics / e = Edit / a = Autostart node / s = Save & Return / n = Discard]: "
        ).strip().lower()

        if action in {"t", "topics", "topic"}:
            _topics_selection_flow(config_path, config)
            if highlight_keys is not None:
                highlight_keys.add("agi_logger.logger.topics")
            continue
        if action == "e":
            _settings_menu(config_path, start_section="logger")
            return True
        if action == "s":
            save_raw_config(config, config_path)
            if highlight_keys is not None:
                highlight_keys.clear()
            print(f"{GREEN}Settings saved.{RESET}")
            time.sleep(1)
            return False
        if action == "a":
            save_raw_config(config, config_path)
            if highlight_keys is not None:
                highlight_keys.clear()
            args = build_parser().parse_args(["--config", str(config_path), "ros2", "autostart"])
            args.func(args)
            return False
        if action in {"", "y", "start"}:
            save_raw_config(config, config_path)
            if highlight_keys is not None:
                highlight_keys.clear()
            args = build_parser().parse_args(["--config", str(config_path), "record", "start"])
            args.func(args)
            return False
        return False


def _prompt_tcp_after_settings(
    config_path: Path, config: Dict[str, Any], mode: str, highlight_keys: Set[str] | None = None
) -> bool:
    _clear_screen()
    tcp_cfg = config.get("agi_logger", {}).get("tcp_file_communication", {})
    mode_cfg = tcp_cfg.get(mode, {})
    print(f"\n{BOLD}{CYAN}TCP {mode.title()} Settings Preview{RESET}")
    if mode == "server":
        host_ip_str = ", ".join(get_host_ips())
        print(f"{CYAN}- {'server_host_ip':<20}{RESET}: {BOLD}{GREEN}{host_ip_str}{RESET}")
    for key, value in mode_cfg.items():
        val_str = _format_display_value(value)
        full_key = f"agi_logger.tcp_file_communication.{mode}.{key}"
        color = YELLOW if highlight_keys and full_key in highlight_keys else LIGHT_GRAY
        print(f"{CYAN}- {key:<20}{RESET}: {color}{val_str}{RESET}")
    if mode == "server":
        print(f"\n{LIGHT_GRAY}Notice: If the host IP cannot be bound, fallback to Bind Host: 0.0.0.0 (listens on all interfaces).{RESET}")

    action = input(
        f"\n{BOLD}Continue?{RESET} [Enter = Start Transfer / e = Edit / s = Save & Return / n = Back]: "
    ).strip().lower()
    if action == "e":
        _settings_menu(config_path, start_section=f"tcp_{mode}")
        return True
    if action == "s":
        save_raw_config(config, config_path)
        if highlight_keys is not None:
            highlight_keys.clear()
        print(f"{GREEN}Settings saved.{RESET}")
        time.sleep(1)
        return False
    if action in {"", "y", "start"}:
        save_raw_config(config, config_path)
        cmd = "send" if mode == "server" else "receive"
        args = build_parser().parse_args(["--config", str(config_path), "tcp", cmd])
        args.func(args)
    return False


def _record_stop(args: argparse.Namespace) -> int:
    manager = _get_manager(args.config)
    manager.stop_recording()
    print("Recording stopped successfully.")
    return 0


def _record_status(args: argparse.Namespace) -> int:
    manager = _get_manager(args.config)
    return _print_status(manager)


def _get_bag_topics(bag_path: Path | str) -> List[Tuple[str, str, int]]:
    p = Path(bag_path).expanduser().resolve()
    bag_dir = p if p.is_dir() else p.parent
    metadata_file = bag_dir / "metadata.yaml"
    if metadata_file.exists():
        try:
            with open(metadata_file, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
            info = data.get("rosbag2_bagfile_information", {})
            topics_list = info.get("topics_with_message_count", [])
            results = []
            for item in topics_list:
                meta = item.get("topic_metadata", {})
                name = meta.get("name", "")
                msg_type = meta.get("type", "")
                count = item.get("message_count", 0)
                if name:
                    results.append((name, msg_type, count))
            if results:
                return results
        except Exception:
            pass

    # Fallback to sqlite3 if metadata.yaml was missing or empty
    db_files = list(bag_dir.glob("*.db3"))
    if db_files:
        try:
            conn = sqlite3.connect(f"file:{db_files[0]}?mode=ro", uri=True)
            cur = conn.cursor()
            cur.execute("SELECT id, name, type FROM topics")
            db_topics = cur.fetchall()
            results = []
            for tid, tname, ttype in db_topics:
                cur.execute("SELECT count(*) FROM messages WHERE topic_id = ?", (tid,))
                count_row = cur.fetchone()
                cnt = count_row[0] if count_row else 0
                results.append((tname, ttype, cnt))
            conn.close()
            if results:
                return results
        except Exception:
            pass

    return []


def _bag_play(args: argparse.Namespace) -> int:
    cmd = ["ros2", "bag", "play", args.bag]
    if getattr(args, "topics", None):
        cmd += ["--topics"] + list(args.topics)
    if getattr(args, "clock", True):
        cmd += ["--clock"]
    if getattr(args, "rate", None):
        cmd += ["--rate", str(args.rate)]
    if getattr(args, "loop", False):
        cmd += ["--loop"]
    if getattr(args, "read_ahead_queue_size", None):
        cmd += ["--read-ahead-queue-size", str(args.read_ahead_queue_size)]
    print("Running: " + " ".join(cmd))
    return _run_command(cmd)


def _list_bag_dirs(path: str) -> List[str]:
    base = Path(path).expanduser().resolve()
    if not base.exists() or not base.is_dir():
        return []
    return sorted([p.name for p in base.iterdir() if p.is_dir()])


def _has_bag(path: Path) -> bool:
    return (path / "metadata.yaml").exists() or any(path.glob("*.mcap")) or any(path.glob("*.db3"))


def _curses_multiselect(
    options: List[str],
    sizes: List[str],
    title: str,
    current_dir: str,
    selected_set: Set[int] | None = None,
) -> Tuple[str, Set[int]]:
    def _inner(stdscr: "curses._CursesWindow") -> Tuple[str, Set[int]]:
        try:
            curses.curs_set(0)
        except Exception:
            pass
        stdscr.nodelay(False)
        stdscr.keypad(True)

        index = 0
        offset = 0
        selected = set(selected_set or [])

        while True:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            if height < 6 or width < 15:
                time.sleep(0.1)
                continue

            visible = max(1, height - 7)

            try:
                stdscr.addstr(0, 0, title[: width - 1], curses.A_BOLD)
                dir_line = f"Directory: {current_dir}"
                stdscr.addstr(1, 0, dir_line[: width - 1])
                hint = "Controls: [UP/DOWN] Move | [SPACE] Toggle | [a] Select All | [c] Change Dir | [ENTER] Confirm | [q] Back"
                stdscr.addstr(2, 0, hint[: width - 1])
                summary = f"Selected: {len(selected)} / {len(options)} item(s)"
                stdscr.addstr(3, 0, summary[: width - 1])
            except curses.error:
                pass

            if not options:
                try:
                    stdscr.addstr(5, 0, "No bags found in directory."[: width - 1])
                    stdscr.addstr(6, 0, "Press 'c' to change directory or 'q' to go back."[: width - 1])
                except curses.error:
                    pass
            else:
                if index < offset:
                    offset = index
                elif index >= offset + visible:
                    offset = index - visible + 1

                for row in range(visible):
                    opt_index = offset + row
                    if opt_index >= len(options):
                        break
                    label = options[opt_index]
                    sz = sizes[opt_index] if opt_index < len(sizes) else ""
                    is_chk = opt_index in selected
                    check_mark = "[x] " if is_chk else "[ ] "
                    line = f"{check_mark}{label:<42} ({sz})"
                    y = row + 5
                    if y < height - 1:
                        try:
                            if opt_index == index:
                                stdscr.addstr(y, 0, line[: width - 1], curses.A_REVERSE)
                            else:
                                stdscr.addstr(y, 0, line[: width - 1])
                        except curses.error:
                            pass

            stdscr.refresh()
            key = stdscr.getch()

            if key in (curses.KEY_UP, ord("k")):
                if options:
                    index = max(0, index - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                if options:
                    index = min(len(options) - 1, index + 1)
            elif key == ord(" "):
                if options:
                    if index in selected:
                        selected.remove(index)
                    else:
                        selected.add(index)
            elif key in (ord("a"), ord("A")):
                if len(selected) == len(options):
                    selected.clear()
                else:
                    selected = set(range(len(options)))
            elif key in (ord("c"), ord("C")):
                return "change", selected
            elif key in (curses.KEY_ENTER, 10, 13):
                if options:
                    if not selected:
                        selected.add(index)
                    return "confirm", selected
            elif key in (ord("q"), ord("Q"), 27):
                return "cancel", set()

    try:
        return curses.wrapper(_inner)
    except Exception as exc:
        print(f"Interactive checklist unavailable ({exc}).")
        return "cancel", set()


def _choose_transfer_root(config: Dict[str, Any], default_dir: str) -> str:
    """With flight sessions enabled, ask whether to send rosbags or flight sessions; both are directories and
    go through the same streaming tar transfer."""
    fs_cfg = config.get("agi_logger", {}).get("flight_session", {}) or {}
    if not fs_cfg.get("enabled") or not sys.stdin.isatty():
        return default_dir
    session_dir = str(Path(str(fs_cfg.get("session_path", "~/agi_flights"))).expanduser())
    choice = input(f"\nSend [b]ags ({default_dir}) or [f]light sessions ({session_dir})? [b/f]: ").strip().lower()
    return session_dir if choice.startswith("f") else default_dir


def _select_bags_interactive(initial_dir: str) -> Tuple[List[Path], str]:
    current_dir = str(Path(initial_dir).expanduser().resolve())
    selected_indices: Set[int] = set()

    while True:
        options = _list_bag_dirs(current_dir)
        sizes = [_get_item_size_str(Path(current_dir) / opt) for opt in options]
        title = "Select Bag(s) to Send over TCP (Server)"
        action, selected_indices = _curses_multiselect(
            options, sizes, title, current_dir, selected_indices
        )

        if action == "cancel":
            return [], current_dir
        if action == "change":
            new_path = input_path("\nEnter bag directory path (Tab completes): ").strip()
            if new_path:
                expanded = str(Path(new_path).expanduser().resolve())
                if Path(expanded).exists() and Path(expanded).is_dir():
                    current_dir = expanded
                    selected_indices.clear()
                else:
                    print(f"{RED}Directory not found: {expanded}{RESET}")
                    time.sleep(1)
            continue
        if action == "confirm":
            selected_paths = [Path(current_dir) / options[i] for i in sorted(selected_indices) if i < len(options)]
            return selected_paths, current_dir


def _tcp_send(args: argparse.Namespace) -> int:
    manager = _get_manager(args.config)
    _tcp_allowed(manager)

    config = _load_config(args.config)
    tcp_cfg = config["agi_logger"]["tcp_file_communication"]
    server_cfg = tcp_cfg.get("server", {})
    logger_cfg = config.get("agi_logger", {}).get("logger", {})

    file_paths: List[str] = []
    if getattr(args, "files", None):
        file_paths = [str(f) for f in args.files]
    elif getattr(args, "file", None):
        if isinstance(args.file, list):
            file_paths = [str(f) for f in args.file]
        else:
            file_paths = [str(args.file)]

    if not file_paths:
        default_dir = str(logger_cfg.get("bag_path") or server_cfg.get("file_path") or "/workspaces/logging/test_bags")
        selected_paths, chosen_dir = _select_bags_interactive(_choose_transfer_root(config, default_dir))
        if not selected_paths:
            print("No bags selected for transfer.")
            return 0
        file_paths = [str(p) for p in selected_paths]

    server = TcpServerConfig(
        host=args.host or server_cfg.get("host", "0.0.0.0"),
        port=args.port or int(server_cfg.get("port", 6000)),
        file_paths=file_paths,
    )
    send_file(server)
    return 0


def _tcp_receive(args: argparse.Namespace) -> int:
    manager = _get_manager(args.config)
    _tcp_allowed(manager)

    config = _load_config(args.config)
    tcp_cfg = config["agi_logger"]["tcp_file_communication"]
    client_cfg = tcp_cfg.get("client", {})

    client = TcpClientConfig(
        host=args.host or client_cfg.get("host", "localhost"),
        port=args.port or int(client_cfg.get("port", 6000)),
        destination_path=args.dest or client_cfg.get("destination_path", "."),
    )
    receive_file(client)
    return 0


def _tcp_run(args: argparse.Namespace) -> int:
    manager = _get_manager(args.config)
    _tcp_allowed(manager)

    config = _load_config(args.config)
    tcp_cfg = config["agi_logger"]["tcp_file_communication"]
    mode = str(tcp_cfg.get("mode", "ask")).lower()

    if mode == "ask":
        choice = input("Start as server or client? [server/client]: ").strip().lower()
        mode = choice or "ask"

    if mode == "server":
        args.host = args.host or tcp_cfg.get("server", {}).get("host")
        args.port = args.port or tcp_cfg.get("server", {}).get("port")
        return _tcp_send(args)

    if mode == "client":
        args.host = args.host or tcp_cfg.get("client", {}).get("host")
        args.port = args.port or tcp_cfg.get("client", {}).get("port")
        args.dest = args.dest or tcp_cfg.get("client", {}).get("destination_path")
        return _tcp_receive(args)

    raise RuntimeError(f"Unsupported tcp mode: {mode}")


def _tcp_server_flow(config_path: Path, preselected: Optional[List[Path]] = None) -> None:
    config = _load_config(config_path)
    logger_cfg = config.get("agi_logger", {}).get("logger", {})
    tcp_cfg = config.get("agi_logger", {}).get("tcp_file_communication", {})
    server_cfg = tcp_cfg.get("server", {})

    host = str(server_cfg.get("host", "0.0.0.0"))
    port = int(server_cfg.get("port", 6000))
    default_dir = str(logger_cfg.get("bag_path") or server_cfg.get("file_path") or "/workspaces/logging/test_bags")

    if preselected:
        selected_paths, chosen_dir = preselected, str(preselected[0].parent)
    else:
        selected_paths, chosen_dir = _select_bags_interactive(_choose_transfer_root(config, default_dir))
    if not selected_paths:
        return

    is_dirty = False
    host_ips = get_host_ips()
    host_ip_str = ", ".join(host_ips)

    while True:
        try:
            _clear_screen()
            print(f"\n{BOLD}{CYAN}TCP Server Transfer Preview{RESET}")
            print(f"{CYAN}Server/Host IP:{RESET} {BOLD}{GREEN}{host_ip_str}{RESET}")
            print(f"{CYAN}1) Bind Host  :{RESET} {YELLOW if is_dirty else LIGHT_GRAY}{host}{RESET}")
            print(f"{CYAN}2) Port       :{RESET} {YELLOW if is_dirty else LIGHT_GRAY}{port}{RESET}")
            print(f"{CYAN}3) Directory  :{RESET} {LIGHT_GRAY}{chosen_dir}{RESET}")
            print(f"{CYAN}Selected ({len(selected_paths)} item(s)):{RESET}")
            for idx, sp in enumerate(selected_paths, start=1):
                sz = _get_item_size_str(sp)
                print(f"  {idx}. {GREEN}{sp.name}{RESET} ({sz})")

            print(f"\n{LIGHT_GRAY}Notice: If the host IP cannot be bound, fallback to Bind Host: 0.0.0.0 (listens on all network interfaces).{RESET}")
            print(f"{BOLD}Options:{RESET} [Enter = Start / 1 = Change Host / 2 = Change Port / r = Reselect Bags / s = Save Config / n = Back]")
            action = input(f"{BOLD}Select action:{RESET} ").strip().lower()

            if action in {"1", "h", "host"}:
                new_host = input(f"Enter bind host IP [{host}] (detected host IP: {host_ip_str}): ").strip()
                if new_host:
                    host = new_host
                    is_dirty = True
                continue

            if action in {"2", "p", "port"}:
                new_port_str = input(f"Enter server port [{port}]: ").strip()
                if new_port_str:
                    try:
                        port = int(new_port_str)
                        is_dirty = True
                    except ValueError:
                        print(f"{RED}Invalid port number{RESET}")
                        time.sleep(0.8)
                continue

            if action in {"r", "e", "reselect"}:
                new_selected, chosen_dir = _select_bags_interactive(chosen_dir)
                if new_selected:
                    selected_paths = new_selected
                continue

            if action in {"s", "save"}:
                update_nested_value(config, "agi_logger.tcp_file_communication.server.host", host)
                update_nested_value(config, "agi_logger.tcp_file_communication.server.port", port)
                save_raw_config(config, config_path)
                is_dirty = False
                print(f"{GREEN}Settings saved to config.{RESET}")
                time.sleep(0.8)
                continue

            if action in {"n", "q", "back"}:
                break

            if action in {"", "y", "start"}:
                if is_dirty:
                    update_nested_value(config, "agi_logger.tcp_file_communication.server.host", host)
                    update_nested_value(config, "agi_logger.tcp_file_communication.server.port", port)
                    save_raw_config(config, config_path)

                server = TcpServerConfig(
                    host=host,
                    port=port,
                    file_paths=[str(p) for p in selected_paths],
                )
                try:
                    send_file(server)
                except Exception as exc:
                    print(f"\n{RED}Transfer error: {exc}{RESET}")
                try:
                    input(f"\n{LIGHT_GRAY}Press Enter to continue...{RESET}")
                except KeyboardInterrupt:
                    pass
                break
        except KeyboardInterrupt:
            break


def _tcp_client_flow(config_path: Path) -> None:
    config = _load_config(config_path)
    tcp_cfg = config.get("agi_logger", {}).get("tcp_file_communication", {})
    client_cfg = tcp_cfg.get("client", {})

    host = str(client_cfg.get("host", "localhost"))
    port = int(client_cfg.get("port", 6000))
    dest = str(client_cfg.get("destination_path", "."))

    is_dirty = False
    host_ips = get_host_ips()
    host_ip_str = ", ".join(host_ips)

    while True:
        try:
            _clear_screen()
            print(f"\n{BOLD}{CYAN}TCP Client (Receive) Settings Preview{RESET}")
            print(f"{CYAN}Client Host IP     :{RESET} {BOLD}{GREEN}{host_ip_str}{RESET}")
            print(f"{CYAN}1) Server Host IP  :{RESET} {YELLOW if is_dirty else LIGHT_GRAY}{host}{RESET}")
            print(f"{CYAN}2) Server Port     :{RESET} {YELLOW if is_dirty else LIGHT_GRAY}{port}{RESET}")
            print(f"{CYAN}3) Destination Path:{RESET} {YELLOW if is_dirty else LIGHT_GRAY}{dest}{RESET}")

            print(f"\n{BOLD}Options:{RESET} [Enter = Start / 1 = Change Host / 2 = Change Port / 3 = Change Dest / e = Settings Menu / s = Save Config / n = Back]")
            action = input(f"{BOLD}Select action:{RESET} ").strip().lower()

            if action in {"1", "h", "host"}:
                new_host = input(f"Enter server host IP [{host}]: ").strip()
                if new_host:
                    host = new_host
                    is_dirty = True
                continue

            if action in {"2", "p", "port"}:
                new_port_str = input(f"Enter server port [{port}]: ").strip()
                if new_port_str:
                    try:
                        port = int(new_port_str)
                        is_dirty = True
                    except ValueError:
                        print(f"{RED}Invalid port number{RESET}")
                        time.sleep(0.8)
                continue

            if action in {"3", "d", "dest"}:
                new_dest = input_path(f"Enter destination path [{dest}] (Tab completes): ").strip()
                if new_dest:
                    dest = str(Path(new_dest).expanduser().resolve())
                    is_dirty = True
                continue

            if action == "e":
                _settings_menu(config_path, start_section="tcp_client")
                config = _load_config(config_path)
                tcp_cfg = config.get("agi_logger", {}).get("tcp_file_communication", {})
                client_cfg = tcp_cfg.get("client", {})
                host = str(client_cfg.get("host", "localhost"))
                port = int(client_cfg.get("port", 6000))
                dest = str(client_cfg.get("destination_path", "."))
                is_dirty = False
                continue

            if action in {"s", "save"}:
                update_nested_value(config, "agi_logger.tcp_file_communication.client.host", host)
                update_nested_value(config, "agi_logger.tcp_file_communication.client.port", port)
                update_nested_value(config, "agi_logger.tcp_file_communication.client.destination_path", dest)
                save_raw_config(config, config_path)
                is_dirty = False
                print(f"{GREEN}Settings saved to config.{RESET}")
                time.sleep(0.8)
                continue

            if action in {"n", "q", "back"}:
                break

            if action in {"", "y", "start"}:
                if is_dirty:
                    update_nested_value(config, "agi_logger.tcp_file_communication.client.host", host)
                    update_nested_value(config, "agi_logger.tcp_file_communication.client.port", port)
                    update_nested_value(config, "agi_logger.tcp_file_communication.client.destination_path", dest)
                    save_raw_config(config, config_path)

                client = TcpClientConfig(
                    host=host,
                    port=port,
                    destination_path=dest,
                )
                try:
                    receive_file(client)
                except Exception as exc:
                    print(f"\n{RED}Transfer error: {exc}{RESET}")
                try:
                    input(f"\n{LIGHT_GRAY}Press Enter to continue...{RESET}")
                except KeyboardInterrupt:
                    pass
                break
        except KeyboardInterrupt:
            break


def _ros2_autostart(args: argparse.Namespace) -> int:
    from .ros2_node import run_autostart_node

    overrides = {}
    if getattr(args, "flight_only", False):
        overrides["logger.auto_start"] = False
    if getattr(args, "diagnostic", False):
        overrides["flight_session.diagnostic"] = True
    if getattr(args, "no_flight_session", False):
        overrides["flight_session.enabled"] = False
    if getattr(args, "namespace", None):
        overrides["flight_session.namespace"] = args.namespace
    if getattr(args, "session_path", None):
        overrides["flight_session.session_path"] = args.session_path
    result = run_autostart_node(args.config, overrides)
    if result == "menu":
        parser = build_parser()
        return _interactive_menu(parser, args.config)
    return 0


def _run_command(cmd: List[str]) -> int:
    try:
        process = subprocess.run(cmd, check=False)
        return process.returncode
    except FileNotFoundError:
        print("Command not found. Ensure ROS 2 is installed and available in PATH.")
        return 1


def _curses_select(
    options: List[str],
    title: str,
    hint: str,
    initial_index: int | None = None,
    last_played_index: int | None = None,
    clock_enabled: bool = True,
) -> Tuple[str, int | None, bool]:
    def _inner(stdscr: "curses._CursesWindow") -> Tuple[str, int | None, bool]:
        try:
            curses.curs_set(0)
        except Exception:
            pass
        stdscr.nodelay(False)
        stdscr.keypad(True)

        index = initial_index or 0
        offset = 0
        current_clock = clock_enabled

        while True:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            if height < 4 or width < 10:
                time.sleep(0.1)
                continue

            visible = max(1, height - 5)

            clock_status = "[Clock (--clock): ON]" if current_clock else "[Clock (--clock): OFF]"
            full_title = f"{title} | {clock_status}"
            full_hint = "UP/DOWN: select | Enter: play | t: toggle clock | c: change dir | q: back"

            try:
                stdscr.addstr(0, 0, full_title[: width - 1])
                stdscr.addstr(1, 0, full_hint[: width - 1])
            except curses.error:
                pass

            if not options:
                try:
                    stdscr.addstr(3, 0, "No bags found in directory."[: width - 1])
                    stdscr.addstr(4, 0, "Press 'c' to change directory or 'q' to go back."[: width - 1])
                except curses.error:
                    pass
            else:
                if index < offset:
                    offset = index
                elif index >= offset + visible:
                    offset = index - visible + 1

                for row in range(visible):
                    opt_index = offset + row
                    if opt_index >= len(options):
                        break
                    label = options[opt_index]
                    prefix = "* " if last_played_index == opt_index else "  "
                    line = f"{prefix}{label}"
                    y = row + 3
                    if y < height - 1:
                        try:
                            if opt_index == index:
                                stdscr.addstr(y, 0, line[: width - 1], curses.A_REVERSE)
                            else:
                                stdscr.addstr(y, 0, line[: width - 1])
                        except curses.error:
                            pass

            stdscr.refresh()
            key = stdscr.getch()

            if key in (curses.KEY_UP, ord("k")):
                if options:
                    index = max(0, index - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                if options:
                    index = min(len(options) - 1, index + 1)
            elif key in (curses.KEY_ENTER, 10, 13):
                if options:
                    return "play", index, current_clock
            elif key in (ord("t"), ord("T")):
                current_clock = not current_clock
            elif key in (ord("c"), ord("C")):
                return "change", None, current_clock
            elif key in (ord("q"), ord("Q"), 27):
                return "cancel", None, current_clock

    try:
        return curses.wrapper(_inner)
    except Exception as exc:
        print(f"Interactive selector unavailable ({exc}).")
        return "cancel", None, clock_enabled


def _run_rosbag_play_with_quit(cmd: List[str]) -> int:
    try:
        master_fd, slave_fd = pty.openpty()
        process = subprocess.Popen(cmd, stdin=slave_fd)
    except FileNotFoundError:
        print("Command not found. Ensure ROS 2 is installed and available in PATH.")
        return 1

    os.close(slave_fd)

    try:
        tty_handle = open("/dev/tty", "rb")
    except OSError:
        os.close(master_fd)
        return process.wait()

    fd = tty_handle.fileno()
    try:
        old_settings = termios.tcgetattr(fd)
    except termios.error:
        os.close(master_fd)
        tty_handle.close()
        return process.wait()

    try:
        tty.setcbreak(fd)
        while process.poll() is None:
            readable, _, _ = select.select([tty_handle], [], [], 0.1)
            if readable:
                data = os.read(fd, 1024)
                if not data:
                    continue
                if b"q" in data or b"Q" in data:
                    process.send_signal(signal.SIGINT)
                    break
                os.write(master_fd, data)
        return process.wait()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        tty_handle.close()
        os.close(master_fd)


def _curses_play_topics_checklist(
    topics: List[Tuple[str, str, int]],
    bag_name: str,
    clock_enabled: bool = True,
) -> Tuple[str, Set[str], bool]:
    def _inner(stdscr: "curses._CursesWindow") -> Tuple[str, Set[str], bool]:
        try:
            curses.curs_set(0)
        except Exception:
            pass
        stdscr.nodelay(False)
        stdscr.keypad(True)

        items = list(topics)
        all_topic_names = {t[0] for t in items}
        selected = set(all_topic_names)
        index = 0
        offset = 0
        current_clock = clock_enabled
        warning_msg = ""

        while True:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            if height < 6 or width < 15:
                time.sleep(0.1)
                continue

            visible = max(1, height - 6)

            clock_status = "[Clock (--clock): ON]" if current_clock else "[Clock (--clock): OFF]"
            title = f"Filter Topics to Play: {bag_name} | {clock_status}"
            hint = "Controls: [UP/DOWN] Move | [SPACE] Toggle | [a] Toggle All | [t] Clock | [ENTER] Play | [q] Back"
            summary = f"Selected: {len(selected)} / {len(items)} topic(s)"
            if warning_msg:
                summary += f"  -- {warning_msg}"

            try:
                stdscr.addstr(0, 0, title[: width - 1], curses.A_BOLD)
                stdscr.addstr(1, 0, hint[: width - 1])
                stdscr.addstr(2, 0, summary[: width - 1], curses.A_BOLD)
            except curses.error:
                pass

            if not items:
                try:
                    stdscr.addstr(4, 0, "No topic metadata found in bag."[: width - 1])
                except curses.error:
                    pass
            else:
                if index < offset:
                    offset = index
                elif index >= offset + visible:
                    offset = index - visible + 1

                for row in range(visible):
                    opt_index = offset + row
                    if opt_index >= len(items):
                        break
                    t_name, t_type, t_count = items[opt_index]
                    is_chk = t_name in selected
                    check_mark = "[x] " if is_chk else "[ ] "
                    info_str = f" ({t_type}, {t_count} msgs)" if t_type else f" ({t_count} msgs)"
                    line = f"{check_mark}{t_name:<38}{info_str}"
                    y = row + 4
                    if y < height - 1:
                        try:
                            if opt_index == index:
                                stdscr.addstr(y, 0, line[: width - 1], curses.A_REVERSE)
                            else:
                                stdscr.addstr(y, 0, line[: width - 1])
                        except curses.error:
                            pass

            stdscr.refresh()
            key = stdscr.getch()

            if key in (curses.KEY_UP, ord("k")):
                if items:
                    index = max(0, index - 1)
                warning_msg = ""
            elif key in (curses.KEY_DOWN, ord("j")):
                if items:
                    index = min(len(items) - 1, index + 1)
                warning_msg = ""
            elif key == ord(" "):
                if items:
                    cur_name = items[index][0]
                    if cur_name in selected:
                        selected.remove(cur_name)
                    else:
                        selected.add(cur_name)
                warning_msg = ""
            elif key in (ord("a"), ord("A")):
                if len(selected) == len(all_topic_names):
                    selected.clear()
                else:
                    selected = set(all_topic_names)
                warning_msg = ""
            elif key in (ord("t"), ord("T")):
                current_clock = not current_clock
            elif key in (curses.KEY_ENTER, 10, 13):
                if not selected:
                    warning_msg = "Please select at least 1 topic (or press 'q' to cancel)"
                    continue
                return "confirm", selected, current_clock
            elif key in (ord("q"), ord("Q"), 27):
                return "cancel", selected, current_clock

    try:
        return curses.wrapper(_inner)
    except Exception as exc:
        print(f"Interactive topic filter unavailable ({exc}).")
        return "confirm", {t[0] for t in topics}, clock_enabled


def _play_menu(
    config_path: Path,
    initial_path: str | None = None,
    read_ahead_queue_size: int | None = None,
    clock: bool = True,
    filter_topics: List[str] | None = None,
) -> int:
    config = _load_config(config_path)
    logger_cfg = config.get("agi_logger", {}).get("logger", {})
    bag_path = initial_path or str(logger_cfg.get("bag_path", "."))
    queue_size = read_ahead_queue_size or int(logger_cfg.get("read_ahead_queue_size", 10000))
    clock_enabled = clock
    last_played: str | None = None

    while True:
        options = [d for d in _list_bag_dirs(bag_path) if _has_bag(Path(bag_path).expanduser() / d)]
        title = f"Select a bag to play (path: {bag_path})"
        hint = "UP/DOWN: select | Enter: select bag | t: toggle clock | c: change dir | q: back (press 'q' during play to stop)"
        last_index = options.index(last_played) if last_played in options else None
        action, index, clock_enabled = _curses_select(
            options, title, hint, last_index, last_index, clock_enabled=clock_enabled
        )

        if action == "cancel":
            return 0
        if action == "change":
            new_path = input_path("\nEnter absolute bag directory path (Tab completes): ").strip()
            if new_path:
                expanded = str(Path(new_path).expanduser().resolve())
                if Path(expanded).exists():
                    bag_path = expanded
                else:
                    print(f"{RED}Directory does not exist: {expanded}{RESET}")
                    time.sleep(1)
            continue
        if action == "play" and index is not None:
            selected = options[index]
            full_path = Path(bag_path).expanduser() / selected
            
            bag_topics = _get_bag_topics(full_path)
            
            if filter_topics is not None:
                selected_topics = list(filter_topics)
            elif bag_topics:
                t_action, chosen_topics, clock_enabled = _curses_play_topics_checklist(
                    bag_topics,
                    bag_name=selected,
                    clock_enabled=clock_enabled,
                )
                if t_action != "confirm" or not chosen_topics:
                    continue
                selected_topics = sorted(chosen_topics)
            else:
                selected_topics = []

            cmd = ["ros2", "bag", "play", str(full_path), "--read-ahead-queue-size", str(queue_size)]
            if bag_topics and len(selected_topics) < len(bag_topics) and len(selected_topics) > 0:
                cmd.extend(["--topics", *selected_topics])
            elif not bag_topics and selected_topics:
                cmd.extend(["--topics", *selected_topics])
                
            if clock_enabled:
                cmd.append("--clock")

            topic_summary = f"{len(selected_topics)}/{len(bag_topics)} topics" if bag_topics else "all topics"
            print(f"\n{CYAN}Playing {selected} ({topic_summary}, Clock: {'ON' if clock_enabled else 'OFF'})...{RESET}")
            if bag_topics and len(selected_topics) < len(bag_topics):
                print(f"{LIGHT_GRAY}Filtered topics: {', '.join(selected_topics)}{RESET}")

            _run_rosbag_play_with_quit(cmd)
            last_played = selected
            continue


def _play_command(args: argparse.Namespace) -> int:
    clock = getattr(args, "clock", True)
    if clock is None:
        clock = True
    return _play_menu(
        args.config,
        args.path,
        getattr(args, "read_ahead_queue_size", None),
        clock=clock,
        filter_topics=getattr(args, "topics", None),
    )


def _flights_root(config_path: Path) -> Path:
    cfg = _load_config(config_path)["agi_logger"].get("flight_session") or {}
    return Path(str(cfg.get("session_path", "~/agi_flights"))).expanduser()


def _flights_command(args: argparse.Namespace) -> int:
    from . import flight_views as views
    from .flights_ui import FlightsUI, is_interactive, print_list, print_session, start_screen

    root = Path(args.root).expanduser() if args.root else _flights_root(args.config)
    sdir = views.find_session(root, args.session) if args.session else None
    if args.session and sdir is None:
        print(f"{RED}No flight '{args.session}' in {root}{RESET}")
        return 1
    if args.plain or not is_interactive():
        if sdir:
            print_session(views.load_session(sdir))
        else:
            print_list(views.load_sessions(root), root)
        return 0

    ui = FlightsUI(root, sdir)
    while True:
        action = start_screen(ui)
        if action is None:
            return 0
        chosen = ui.selected_dirs()
        print("\033[2J\033[H", end="", flush=True)
        try:
            if action == "send":
                _tcp_server_flow(args.config, chosen)
            elif action == "play":
                _play_menu(args.config, str(chosen[0]))
            elif action == "web":
                _open_web_page(ui.root, chosen[0].name)
            elif action == "folder":
                new = input_path("\nFolder with flights (Tab completes): ").strip()
                if new and Path(new).expanduser().is_dir():
                    ui = FlightsUI(Path(new).expanduser().resolve())
                elif new:
                    print(f"{RED}Not a folder: {new}{RESET}")
                    time.sleep(1)
        except KeyboardInterrupt:
            pass


def _open_web_page(root: Path, session: str = "") -> None:
    try:
        from .reader.server import serve
    except ImportError:
        print(f"{YELLOW}The optional web page is not installed.{RESET}")
        time.sleep(1.5)
        return
    print(f"\n{BOLD}{CYAN}Web page for the flights (optional, adds the camera pictures){RESET}")
    lan = input("Allow other computers on the network to open it? [y/N]: ").strip().lower().startswith("y")
    try:
        serve(root, "0.0.0.0" if lan else "127.0.0.1", session=session)
    except OSError as exc:
        print(f"{RED}Could not start it: {exc}{RESET}")
        time.sleep(2)


def _check_command(args: argparse.Namespace) -> int:
    try:
        from .topic_check import run_check
    except ImportError as exc:
        print(f"{RED}ROS 2 is not available here ({exc}). Run this in the ROS container.{RESET}")
        return 1
    return run_check(args.config, args.seconds, args.diagnostic, args.namespace, args.session_path)


def _reader_command(args: argparse.Namespace) -> int:
    try:
        from .reader.server import serve
    except ImportError:
        print(f"{YELLOW}The optional web page is not installed. Use: agi-logger flights{RESET}")
        return 1
    root = Path(args.root).expanduser() if args.root else _flights_root(args.config)
    if not root.is_dir():
        print(f"{RED}No flight sessions folder: {root}{RESET}")
        return 1
    if args.host not in ("127.0.0.1", "localhost"):
        print(f"{YELLOW}Serving on all interfaces: anyone on this network can read the flight logs.{RESET}")
    serve(root, args.host, args.port)
    return 0


def _print_menu_status(config_path: Path) -> None:
    """What is going on, above the menu. Never stops the menu from opening."""
    from .flight_views import print_lines, status_lines
    try:
        manager = _get_manager(config_path)
        bag = manager.status().bag_name if manager.is_recording() else None
        print_lines(status_lines(_flights_root(config_path), bag))
    except Exception as exc:
        print(f"{LIGHT_GRAY}status not available: {exc}{RESET}")
    print()


def _interactive_menu(parser: argparse.ArgumentParser, config_path: Path) -> int:
    while True:
        try:
            _clear_screen()
            _print_title()
            _print_menu_status(config_path)
            print(f"{GREEN}1){RESET} Record a bag        {LIGHT_GRAY}manual recording, or wait for arming{RESET}")
            print(f"{GREEN}2){RESET} Transfer            {LIGHT_GRAY}send or receive bags and flights{RESET}")
            print(f"{GREEN}3){RESET} Play a bag")
            print(f"{GREEN}4){RESET} Flights             {LIGHT_GRAY}verdict, charts, events, topics{RESET}")
            print(f"{GREEN}5){RESET} Check before flight {LIGHT_GRAY}are the logged topics there and steady?{RESET}")
            print(f"{GREEN}6){RESET} Settings")
            print(f"{GREEN}7){RESET} Exit")
            choice = input(f"\n{BOLD}Select option:{RESET} ").strip()
        except KeyboardInterrupt:
            print("\nExiting.")
            return 0

        if choice == "1":
            _record_preview(parser.parse_args(["--config", str(config_path), "record"]))
            continue

        if choice == "2":
            while True:
                try:
                    _clear_screen()
                    print(f"\n{BOLD}{CYAN}TCP Transfer Menu{RESET}")
                    print(f"{GREEN}1){RESET} Server (Select & Send Bags)")
                    print(f"{GREEN}2){RESET} Client (Receive Bags)")
                    print(f"{GREEN}3){RESET} Back")
                    sub = input(f"\n{BOLD}Select option:{RESET} ").strip()
                except KeyboardInterrupt:
                    break

                if sub == "3" or sub == "":
                    break
                if sub not in {"1", "2"}:
                    print(f"{RED}Invalid selection{RESET}")
                    time.sleep(0.8)
                    continue

                if sub == "1":
                    _tcp_server_flow(config_path)
                    continue

                if sub == "2":
                    _tcp_client_flow(config_path)
                    continue

        if choice == "3":
            args = parser.parse_args(["--config", str(config_path), "play"])
            args.func(args)
            continue

        if choice in {"4", "5"}:
            args = parser.parse_args(["--config", str(config_path), "flights" if choice == "4" else "check"])
            try:
                args.func(args)
                if choice == "5":
                    input(f"\n{LIGHT_GRAY}Press Enter to continue...{RESET}")
            except KeyboardInterrupt:
                pass
            continue

        if choice == "6":
            args = parser.parse_args(["--config", str(config_path), "settings"])
            args.func(args)
            continue

        if choice == "7" or choice.lower() in {"q", "exit", "quit"}:
            return 0

        continue


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agi-logger", description="AGI logger CLI")
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Config file path (default: {DEFAULT_CONFIG_PATH})",
    )

    subparsers = parser.add_subparsers(dest="command")

    record_parser = subparsers.add_parser("record", help="Manage bag recording")
    record_sub = record_parser.add_subparsers(dest="record_cmd")

    record_start = record_sub.add_parser("start", help="Start recording")
    record_start.add_argument(
        "--background",
        action="store_true",
        help="Run in background (use 'agi-logger record stop' to terminate)",
    )
    record_start.set_defaults(func=_record_start)

    record_stop = record_sub.add_parser("stop", help="Stop recording")
    record_stop.set_defaults(func=_record_stop)

    record_status = record_sub.add_parser("status", help="Show recording status")
    record_status.set_defaults(func=_record_status)

    record_parser.set_defaults(func=_record_preview)

    bag_parser = subparsers.add_parser("bag", help="Bag utilities")
    bag_sub = bag_parser.add_subparsers(dest="bag_cmd", required=True)
    bag_play = bag_sub.add_parser("play", help="Play a bag")
    bag_play.add_argument("bag", help="Bag path")
    bag_play.add_argument("--rate", type=float, default=1.0, help="Playback rate")
    bag_play.add_argument("--loop", action="store_true", help="Loop playback")
    bag_play.add_argument(
        "--read-ahead-queue-size",
        type=int,
        default=10000,
        help="Queue size for pre-fetching messages to prevent starvation on compressed bags (default: 10000)",
    )
    bag_play.add_argument(
        "--clock",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Publish clock topic (default: True)",
    )
    bag_play.add_argument(
        "--topics",
        nargs="*",
        help="Filter specific topics to play",
    )
    bag_play.set_defaults(func=_bag_play)

    play_parser = subparsers.add_parser("play", help="Select and play a bag")
    play_parser.add_argument("--path", help="Override bag directory path")
    play_parser.add_argument(
        "--read-ahead-queue-size",
        type=int,
        default=10000,
        help="Queue size for pre-fetching messages (default: 10000)",
    )
    play_parser.add_argument(
        "--clock",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Publish clock topic (default: True)",
    )
    play_parser.add_argument(
        "--topics",
        nargs="*",
        help="Filter specific topics to play (skips interactive filter checklist)",
    )
    play_parser.set_defaults(func=_play_command)

    flights_parser = subparsers.add_parser("flights", help="Browse the recorded flights: verdict, charts, events, topics")
    flights_parser.add_argument("session", nargs="?", help="open this flight: 'last', a name or the start of one, or a folder")
    flights_parser.add_argument("--plain", action="store_true", help="print instead of the interactive view")
    flights_parser.add_argument("--root", type=Path, help="flight-session folder (default: flight_session.session_path)")
    flights_parser.set_defaults(func=_flights_command)

    reader_parser = subparsers.add_parser("reader", help="Optional web page for the flights (adds camera pictures)")
    reader_parser.add_argument("--root", type=Path, help="flight-session folder (default: flight_session.session_path)")
    reader_parser.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to allow other computers")
    reader_parser.add_argument("--port", type=int, default=8080)
    reader_parser.set_defaults(func=_reader_command)

    check_parser = subparsers.add_parser("check", help="Before a flight: are the logged topics there and steady?")
    check_parser.add_argument("--seconds", type=float, default=10.0, help="how long to watch")
    check_parser.add_argument("--diagnostic", action="store_true", help="also check the diagnostic log's topics")
    check_parser.add_argument("--namespace", help="drone namespace (overrides flight_session.namespace)")
    check_parser.add_argument("--session-path", help="flight-session folder (overrides flight_session.session_path)")
    check_parser.set_defaults(func=_check_command)

    tcp_parser = subparsers.add_parser("tcp", help="TCP file transfer")
    tcp_sub = tcp_parser.add_subparsers(dest="tcp_cmd", required=True)

    tcp_send = tcp_sub.add_parser("send", help="Send file(s) or bag directory(ies) over TCP")
    tcp_send.add_argument("--file", nargs="*", help="Path(s) to file or bag directory to send")
    tcp_send.add_argument("--host", help="Server bind host")
    tcp_send.add_argument("--port", type=int, help="Server port")
    tcp_send.set_defaults(func=_tcp_send)

    tcp_receive = tcp_sub.add_parser("receive", help="Receive file(s) or bag directory(ies) over TCP")
    tcp_receive.add_argument("--host", help="Server host")
    tcp_receive.add_argument("--port", type=int, help="Server port")
    tcp_receive.add_argument("--dest", help="Destination directory")
    tcp_receive.set_defaults(func=_tcp_receive)

    tcp_run = tcp_sub.add_parser("run", help="Use configured TCP mode")
    tcp_run.add_argument("--file", nargs="*", help="File or bag directory path(s) (server mode)")
    tcp_run.add_argument("--host", help="Host override")
    tcp_run.add_argument("--port", type=int, help="Port override")
    tcp_run.add_argument("--dest", help="Destination directory (client mode)")
    tcp_run.set_defaults(func=_tcp_run)

    settings_parser = subparsers.add_parser("settings", help="Open settings menu")
    settings_parser.set_defaults(func=lambda args: _settings_menu(args.config) or 0)

    ros2_parser = subparsers.add_parser("ros2", help="ROS 2 utilities")
    ros2_sub = ros2_parser.add_subparsers(dest="ros2_cmd", required=True)
    ros2_autostart = ros2_sub.add_parser("autostart", help="Run autostart node (bag autostart + flight sessions)")
    ros2_autostart.add_argument("--flight-only", action="store_true",
                                help="flight session only: no rosbag recording on arm (overrides logger.auto_start)")
    ros2_autostart.add_argument("--diagnostic", action="store_true",
                                help="also record the full-rate diagnostic log in each flight session")
    ros2_autostart.add_argument("--no-flight-session", action="store_true", help="disable flight sessions")
    ros2_autostart.add_argument("--namespace", help="drone namespace (overrides flight_session.namespace)")
    ros2_autostart.add_argument("--session-path", help="flight-session folder (overrides flight_session.session_path)")
    ros2_autostart.set_defaults(func=_ros2_autostart)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if not args.command:
        exit_code = _interactive_menu(parser, args.config)
        raise SystemExit(exit_code)

    try:
        exit_code = args.func(args)
    except (ConfigError, RuntimeError) as exc:
        print(f"{RED}Error: {exc}{RESET}")
        exit_code = 1
    except KeyboardInterrupt:
        print("\nInterrupted.")
        exit_code = 130

    raise SystemExit(exit_code)
