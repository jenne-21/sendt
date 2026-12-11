import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from tkinter import Button, Canvas, Entry, Frame, Label, Menu, StringVar, Tk, Toplevel, filedialog, messagebox

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    HAS_DND = True
except ImportError:
    TkinterDnD = None
    DND_FILES = None
    HAS_DND = False

APP_NAME = "Sendt"
APP_VERSION = "0.2"
POLL_INTERVAL_MS = 1500

DEFAULT_TARGET_DIR = "/sdcard/Download"
TARGET_PRESETS = [
    ("Download", "/sdcard/Download"),
    ("Documents", "/sdcard/Documents"),
    ("Pictures", "/sdcard/Pictures"),
    ("Music", "/sdcard/Music"),
    ("Movies", "/sdcard/Movies"),
    ("DCIM", "/sdcard/DCIM"),
]


def get_app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = get_app_dir()
PARENT_DIR = os.path.dirname(BASE_DIR)
MEIPASS_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
TEMP_DIR = os.path.join(BASE_DIR, "temp_session")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

ICON_CANDIDATES = [
    os.path.join(BASE_DIR, "icon.ico"),
    os.path.join(PARENT_DIR, "icon.ico"),
    os.path.join(MEIPASS_DIR, "icon.ico"),
]
ICON_PATH = next((p for p in ICON_CANDIDATES if os.path.exists(p)), None)

ADB_CANDIDATES = [
    os.path.join(BASE_DIR, "platform-tools", "adb.exe"),
    os.path.join(BASE_DIR, "adb.exe"),
    os.path.join(PARENT_DIR, "platform-tools", "adb.exe"),
    os.path.join(PARENT_DIR, "adb.exe"),
    os.path.join(MEIPASS_DIR, "platform-tools", "adb.exe"),
]
ADB = next((p for p in ADB_CANDIDATES if os.path.exists(p)), ADB_CANDIDATES[0])

_is_checking_status = False
_is_transferring = False
_showing_done_check = False
_spinner_step = 0
_spinner_timer_id = None
_last_conn_state = None
_last_diag_detail = "Checking USB connection..."
_active_file_display = ""


def normalize_remote_dir(raw_dir):
    cleaned = (raw_dir or "").strip().replace("\\", "/")
    if not cleaned:
        return DEFAULT_TARGET_DIR
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    cleaned = cleaned.rstrip("/")
    return cleaned or DEFAULT_TARGET_DIR


def short_target_label(remote_dir):
    norm = normalize_remote_dir(remote_dir)
    if norm == "/sdcard/Download":
        return "Download"
    tail = norm.rstrip("/").split("/")[-1]
    return tail or norm


def load_saved_target_dir():
    if not os.path.exists(CONFIG_PATH):
        return DEFAULT_TARGET_DIR
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return normalize_remote_dir(data.get("target_dir", DEFAULT_TARGET_DIR))
    except Exception:
        return DEFAULT_TARGET_DIR


def save_target_dir(target_dir):
    normalized = normalize_remote_dir(target_dir)
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fp:
            json.dump({"target_dir": normalized}, fp, indent=2)
    except Exception:
        pass


def reset_temp():
    if os.path.exists(TEMP_DIR):
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    os.makedirs(TEMP_DIR, exist_ok=True)


def run_adb(args):
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(
        [ADB] + args,
        capture_output=True,
        text=True,
        creationflags=creation_flags,
    )


def format_bytes(num_bytes):
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{int(round(value))} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return "0 B"


def format_speed(bytes_per_sec):
    if bytes_per_sec <= 0:
        return "-- MB/s"
    if bytes_per_sec >= 1024 * 1024:
        return f"{bytes_per_sec / (1024 * 1024):.1f} MB/s"
    if bytes_per_sec >= 1024:
        return f"{bytes_per_sec / 1024:.0f} KB/s"
    return f"{int(bytes_per_sec)} B/s"


def show_windows_notification(title, message, icon_type="Info"):
    if os.name != "nt":
        return

    def _notify():
        safe_title = title.replace("'", "''")
        safe_msg = message.replace("'", "''")
        icon_map = {
            "Info": "[System.Windows.Forms.ToolTipIcon]::Info",
            "Warning": "[System.Windows.Forms.ToolTipIcon]::Warning",
            "Error": "[System.Windows.Forms.ToolTipIcon]::Error",
        }
        balloon_icon = icon_map.get(icon_type, icon_map["Info"])
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Information; "
            "$n.Visible = $true; "
            f"$n.ShowBalloonTip(3500, '{safe_title}', '{safe_msg}', {balloon_icon}); "
            "Start-Sleep -Milliseconds 3700; "
            "$n.Dispose()"
        )
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            pass

    threading.Thread(target=_notify, daemon=True).start()


def get_local_size(item_path):
    if os.path.isfile(item_path):
        try:
            return max(1, os.path.getsize(item_path))
        except Exception:
            return 1
    total_size = 0
    for current_root, _, files in os.walk(item_path):
        for filename in files:
            try:
                total_size += os.path.getsize(os.path.join(current_root, filename))
            except Exception:
                pass
    return max(1, total_size)


def escape_shell_path(remote_path):
    return "'" + remote_path.replace("'", "'\\''") + "'"


def get_remote_size(remote_path, is_dir):
    quoted = escape_shell_path(remote_path)
    if is_dir:
        cmd = f"du -sk {quoted} 2>/dev/null || echo 0"
        res = run_adb(["shell", cmd])
        output = (res.stdout or "").strip()
        match = re.search(r"(\d+)", output)
        if not match:
            return 0
        return int(match.group(1)) * 1024
    else:
        cmd = f"stat -c '%s' {quoted} 2>/dev/null || wc -c < {quoted} 2>/dev/null || echo 0"
        res = run_adb(["shell", cmd])
        match = re.search(r"(\d+)", (res.stdout or "").strip())
        return int(match.group(1)) if match else 0


def set_status(text, color="#16a34a"):
    root.after(0, lambda: lbl_status_val.config(text=text, fg=color))


def _tick_spinner():
    global _spinner_step, _spinner_timer_id
    if not _is_transferring:
        _spinner_timer_id = None
        return
    _spinner_step = (_spinner_step + 1) % 8
    render_dropzone()
    _spinner_timer_id = root.after(95, _tick_spinner)


def _start_spinner():
    global _spinner_timer_id
    if _spinner_timer_id is None:
        _spinner_timer_id = root.after(95, _tick_spinner)


def _stop_spinner():
    global _spinner_timer_id
    if _spinner_timer_id is not None:
        try:
            root.after_cancel(_spinner_timer_id)
        except Exception:
            pass
        _spinner_timer_id = None


def set_progress_ui(active, current_file_label="", percent=0, stats_text=""):
    def _apply():
        global _active_file_display
        _active_file_display = current_file_label
        if active:
            clamped = max(0, min(100, int(percent)))
            lbl_prog_title.config(text="Sending...")
            lbl_prog_pct.config(text=f"{clamped}%")
            lbl_prog_stats.config(text=stats_text)
            if not frame_progress.winfo_ismapped():
                frame_progress.pack(fill="x", padx=125, pady=(2, 4))
            draw_progress_bar(clamped)
            canvas_drop.configure(cursor="watch")
            _start_spinner()
        else:
            _stop_spinner()
            frame_progress.pack_forget()
            canvas_drop.configure(cursor="hand2")
        render_dropzone()

    root.after(0, _apply)


def _finish_with_check_and_reset():
    global _showing_done_check, _active_file_display

    def _show_check():
        global _showing_done_check
        _showing_done_check = True
        render_dropzone()
        root.after(1200, _reset_to_idle)

    def _reset_to_idle():
        global _showing_done_check, _active_file_display
        _showing_done_check = False
        _active_file_display = ""
        render_dropzone()
        check_connection_once(schedule_next=False)

    root.after(0, _show_check)


def format_adb_error(raw_err, target_dir=DEFAULT_TARGET_DIR):
    msg = (raw_err or "").lower()
    if "device unauthorized" in msg or "unauthorized" in msg:
        return (
            "Your phone is not authorized for USB debugging yet.\n"
            "Check your phone screen and tap 'Allow' on the USB debugging prompt."
        )
    if "no devices/emulators found" in msg or "device offline" in msg or "not found" in msg:
        return (
            "No connected phone was detected.\n"
            "Make sure the USB cable is plugged in properly and USB Debugging is enabled."
        )
    if "no space left on device" in msg:
        return "Your phone does not have enough free storage space to receive this item."
    if "permission denied" in msg or "read-only file system" in msg:
        return f"Android blocked writing to the target folder ({target_dir}/)."
    clean = (raw_err or "").strip()
    if clean:
        return f"Failed to send item to your phone.\nReason: {clean}"
    return "Failed to send item to your phone. Please check the USB cable and phone connection."


def get_connected_device_label(device_line):
    model_match = re.search(r"model:([^\s]+)", device_line)
    if model_match:
        return model_match.group(1).replace("_", " ")
    serial = device_line.split()[0] if device_line.split() else "Android Device"
    return serial


def handle_connection_transition(new_state, detail_msg, device_label=""):
    global _last_conn_state, _last_diag_detail
    _last_diag_detail = detail_msg

    if _last_conn_state == new_state:
        return

    previous_state = _last_conn_state
    _last_conn_state = new_state

    if new_state == "connected":
        target_name = f" ({device_label})" if device_label else ""
        show_windows_notification(
            f"{APP_NAME} - Connected",
            f"Your phone{target_name} is connected.",
            "Info",
        )
    elif new_state == "unauthorized":
        show_windows_notification(
            f"{APP_NAME} - Authorization Required",
            "Phone detected. Tap 'Allow' on the USB debugging prompt on your phone.",
            "Warning",
        )
    elif new_state == "offline":
        show_windows_notification(
            f"{APP_NAME} - Device Offline",
            "USB connection went offline. Reconnect your phone cable.",
            "Warning",
        )
    elif new_state == "adb_missing":
        show_windows_notification(
            f"{APP_NAME} - ADB Missing",
            "Local 'platform-tools/adb.exe' was not found.",
            "Error",
        )
    elif new_state == "disconnected" and previous_state in ("connected", "unauthorized", "offline"):
        show_windows_notification(
            f"{APP_NAME} - Disconnected",
            "Your phone has been disconnected.",
            "Warning",
        )


def show_connection_details(event=None):
    messagebox.showinfo(f"{APP_NAME} - Connection Diagnostics", _last_diag_detail)


def check_connection_once(schedule_next=True):
    global _is_checking_status

    def task():
        global _is_checking_status
        try:
            target_dir = normalize_remote_dir(target_dir_var.get())
            if not os.path.exists(ADB):
                detail = (
                    "Status: ADB Missing\n\n"
                    "Cause: 'platform-tools/adb.exe' could not be found in the application folder.\n"
                    "Fix: Place the 'platform-tools' folder in the same directory as Sendt.exe."
                )
                if not _is_transferring:
                    set_status("ADB Missing", "#dc2626")
                handle_connection_transition("adb_missing", detail)
                return

            res = run_adb(["devices", "-l"])
            if res.returncode != 0:
                raw_err = (res.stderr or res.stdout or "Unable to start ADB daemon.").strip()
                detail = (
                    "Status: Connection Error\n\n"
                    f"Cause: {raw_err}\n"
                    "Fix: Close other tools using ADB or reconnect your phone."
                )
                if not _is_transferring:
                    set_status("Error", "#dc2626")
                handle_connection_transition("disconnected", detail)
                return

            lines = [line.strip() for line in res.stdout.splitlines()[1:] if line.strip()]
            connected_lines = [
                line for line in lines if re.search(r"(^|\s)device(\s|$)", line)
            ]
            unauthorized_lines = [line for line in lines if "unauthorized" in line]
            offline_lines = [line for line in lines if "offline" in line]

            if connected_lines:
                device_label = get_connected_device_label(connected_lines[0])
                detail = (
                    f"Status: Connected ({device_label})\n\n"
                    "Your PC and phone are connected properly.\n"
                    f"Destination folder on phone: {target_dir}/"
                )
                if not _is_transferring:
                    set_status("Connected", "#16a34a")
                handle_connection_transition("connected", detail, device_label)
            elif unauthorized_lines:
                detail = (
                    "Status: Unauthorized\n\n"
                    "Cause: Your PC detected the phone, but USB debugging permission has not been granted.\n"
                    "Fix: Unlock your phone screen and tap 'Allow' on the 'Allow USB debugging?' dialog."
                )
                if not _is_transferring:
                    set_status("Unauthorized", "#d97706")
                handle_connection_transition("unauthorized", detail)
            elif offline_lines:
                detail = (
                    "Status: Device Offline\n\n"
                    "Cause: The phone responded over USB, but the ADB session went offline.\n"
                    "Fix: Unplug and re-plug the USB cable, or toggle USB Debugging off and back on."
                )
                if not _is_transferring:
                    set_status("Offline", "#d97706")
                handle_connection_transition("offline", detail)
            else:
                detail = (
                    "Status: Disconnected\n\n"
                    "Possible Causes:\n"
                    "1. USB cable is unplugged or only supports charging (no data lines).\n"
                    "2. USB Debugging is turned off in Developer Options on your phone.\n"
                    "3. Windows USB driver for your phone is missing or needs reconnecting."
                )
                if not _is_transferring:
                    set_status("Disconnected", "#dc2626")
                handle_connection_transition("disconnected", detail)
        except Exception as exc:
            detail = f"Status: Disconnected\n\nCause: {exc}"
            if not _is_transferring:
                set_status("Disconnected", "#dc2626")
            handle_connection_transition("disconnected", detail)
        finally:
            _is_checking_status = False
            if schedule_next:
                root.after(POLL_INTERVAL_MS, lambda: check_connection_once(True))

    if not _is_checking_status:
        _is_checking_status = True
        threading.Thread(target=task, daemon=True).start()
    elif schedule_next:
        root.after(POLL_INTERVAL_MS, lambda: check_connection_once(True))


def clean_single_path(raw_path):
    p = (raw_path or "").strip()
    while len(p) >= 2 and (
        (p.startswith("{") and p.endswith("}"))
        or (p.startswith('"') and p.endswith('"'))
    ):
        if p.startswith("{") and p.endswith("}"):
            p = p[1:-1].strip()
        elif p.startswith('"') and p.endswith('"'):
            p = p[1:-1].strip()
        else:
            break
    if p.startswith("file:///"):
        p = p[8:].replace("/", "\\")
    return p.strip()


def parse_dropped_paths(raw_data):
    if not raw_data:
        return []
    raw = str(raw_data).strip()
    if not raw:
        return []

    paths = []
    idx = 0
    length = len(raw)

    while idx < length:
        while idx < length and raw[idx].isspace():
            idx += 1
        if idx >= length:
            break

        if raw[idx] == "{":
            depth = 0
            start = idx + 1
            end = start
            while end < length:
                if raw[end] == "{":
                    depth += 1
                elif raw[end] == "}":
                    if depth == 0:
                        break
                    depth -= 1
                end += 1
            paths.append(clean_single_path(raw[start:end]))
            idx = end + 1
        elif raw[idx] == '"':
            end = raw.find('"', idx + 1)
            if end == -1:
                end = length
            paths.append(clean_single_path(raw[idx + 1 : end]))
            idx = end + 1
        else:
            rest = raw[idx:]
            drive_matches = list(re.finditer(r"(?:^|\s)([A-Za-z]:[/\\])", rest))
            if len(drive_matches) > 1:
                second_pos = idx + drive_matches[1].start()
                paths.append(clean_single_path(raw[idx:second_pos]))
                idx = second_pos
            else:
                candidate = clean_single_path(rest)
                if os.path.exists(candidate):
                    paths.append(candidate)
                    break
                space_idx = raw.find(" ", idx)
                if space_idx == -1:
                    paths.append(candidate)
                    break
                paths.append(clean_single_path(raw[idx:space_idx]))
                idx = space_idx + 1

    return [p for p in paths if p]


def handle_items(path_list):
    global _is_transferring, _showing_done_check
    if _is_transferring or not path_list:
        return

    cleaned_paths = []
    for raw_path in path_list:
        item = clean_single_path(raw_path)
        if item and item not in cleaned_paths:
            cleaned_paths.append(item)

    if not cleaned_paths:
        return

    missing_items = [p for p in cleaned_paths if not os.path.exists(p)]
    if missing_items:
        messagebox.showerror(
            "Transfer Failed",
            "Some selected files or folders could not be found on your PC:\n"
            + "\n".join(missing_items[:5]),
        )
        return

    if not os.path.exists(ADB):
        messagebox.showerror(
            "Transfer Failed",
            "Offline ADB files were not found in the 'platform-tools' folder.",
        )
        return

    chosen_target_dir = normalize_remote_dir(target_dir_var.get())
    target_dir_var.set(chosen_target_dir)
    save_target_dir(chosen_target_dir)
    render_dropzone()

    def task():
        global _is_transferring, _showing_done_check
        _is_transferring = True
        _showing_done_check = False
        total_count = len(cleaned_paths)
        succeeded = []
        failed = []

        set_status("Sending...", "#2563eb")
        try:
            os.makedirs(TEMP_DIR, exist_ok=True)
            run_adb(["shell", f"mkdir -p {escape_shell_path(chosen_target_dir)}"])

            for index, item_path in enumerate(cleaned_paths, start=1):
                norm_path = os.path.normpath(item_path)
                item_name = os.path.basename(norm_path)
                is_dir = os.path.isdir(norm_path)
                remote_target = f"{chosen_target_dir}/{item_name}"
                total_bytes = get_local_size(norm_path)
                total_size_str = format_bytes(total_bytes)
                file_title = (
                    f"({item_name})"
                    if total_count == 1
                    else f"({item_name}) [{index}/{total_count}]"
                )

                set_progress_ui(True, file_title, 0, f"0 B / {total_size_str} • -- MB/s")

                done_event = threading.Event()
                push_state = {"result": None}
                start_time = time.monotonic()

                def _push_worker():
                    try:
                        push_state["result"] = run_adb(["push", norm_path, remote_target])
                    finally:
                        done_event.set()

                worker = threading.Thread(target=_push_worker, daemon=True)
                worker.start()

                while not done_event.is_set():
                    transferred_bytes = min(total_bytes, get_remote_size(remote_target, is_dir))
                    elapsed = max(0.05, time.monotonic() - start_time)
                    speed_str = format_speed(transferred_bytes / elapsed)
                    sent_str = format_bytes(transferred_bytes)
                    percent = int((transferred_bytes / total_bytes) * 100)
                    percent = max(0, min(99, percent))
                    stats = f"{sent_str} / {total_size_str} • {speed_str}"
                    set_progress_ui(True, file_title, percent, stats)
                    done_event.wait(timeout=0.25)

                worker.join()
                res_push = push_state["result"]

                if res_push is None or res_push.returncode != 0:
                    raw_err = (
                        (res_push.stderr or res_push.stdout)
                        if res_push is not None
                        else "ADB push failed."
                    )
                    reason = format_adb_error(raw_err, chosen_target_dir)
                    failed.append((item_name, reason))
                    continue

                total_elapsed = max(0.05, time.monotonic() - start_time)
                final_speed = format_speed(total_bytes / total_elapsed)
                final_stats = f"{total_size_str} / {total_size_str} • {final_speed}"
                set_progress_ui(True, file_title, 100, final_stats)
                succeeded.append(item_name)

                try:
                    temp_target = os.path.join(TEMP_DIR, item_name)
                    if is_dir:
                        if os.path.exists(temp_target):
                            shutil.rmtree(temp_target, ignore_errors=True)
                        shutil.copytree(norm_path, temp_target, dirs_exist_ok=True)
                    else:
                        shutil.copy2(norm_path, temp_target)
                except Exception:
                    pass
                time.sleep(0.15)

            if failed:
                err_lines = "\n".join(f"- {name}: {err.splitlines()[0]}" for name, err in failed[:5])
                if succeeded:
                    msg = f"{len(succeeded)} of {total_count} item(s) sent.\nFailed:\n{err_lines}"
                    root.after(0, lambda m=msg: messagebox.showwarning("Partial Transfer", m))
                else:
                    first_reason = failed[0][1] if failed else "Unknown transfer error."
                    root.after(0, lambda m=first_reason: messagebox.showerror("Transfer Failed", m))
                set_progress_ui(False)
                check_connection_once(schedule_next=False)
            elif succeeded:
                set_progress_ui(False)
                _finish_with_check_and_reset()
        finally:
            _is_transferring = False

    threading.Thread(target=task, daemon=True).start()


def apply_new_target_dir(new_dir):
    normalized = normalize_remote_dir(new_dir)
    target_dir_var.set(normalized)
    save_target_dir(normalized)
    render_dropzone()
    if not _is_transferring:
        check_connection_once(schedule_next=False)


def prompt_custom_target():
    if _is_transferring:
        return
    popup = Toplevel(root)
    popup.title("Send To Folder")
    popup.geometry("340x120")
    popup.resizable(False, False)
    popup.configure(bg="#ffffff")
    popup.transient(root)
    popup.grab_set()
    apply_window_icon(popup)

    Label(
        popup,
        text="Android destination folder:",
        font=("Segoe UI", 9),
        bg="#ffffff",
        fg="#111827",
    ).pack(anchor="w", padx=16, pady=(14, 4))

    entry = Entry(popup, font=("Segoe UI", 9), bg="#f9fafb", fg="#111827", relief="solid", bd=1)
    entry.insert(0, target_dir_var.get())
    entry.select_range(0, "end")
    entry.focus_set()
    entry.pack(fill="x", padx=16)

    def _save(event=None):
        apply_new_target_dir(entry.get())
        popup.destroy()

    entry.bind("<Return>", _save)

    btn_frame = Frame(popup, bg="#ffffff")
    btn_frame.pack(fill="x", padx=16, pady=(10, 0))
    Button(
        btn_frame,
        text="Reset",
        font=("Segoe UI", 8),
        command=lambda: (entry.delete(0, "end"), entry.insert(0, DEFAULT_TARGET_DIR)),
    ).pack(side="left")
    Button(btn_frame, text="Save", font=("Segoe UI", 8), command=_save).pack(side="right")


def choose_files_dialog(event=None):
    if _is_transferring or _showing_done_check:
        return
    selected = filedialog.askopenfilenames(
        title="Choose One or More Files",
        filetypes=[("All Files", "*.*")],
    )
    if selected:
        handle_items(list(selected))


def on_drop_items(event):
    if _is_transferring or _showing_done_check:
        return
    dropped = parse_dropped_paths(event.data)
    if dropped:
        handle_items(dropped)


def draw_rounded_rect(canvas, x1, y1, x2, y2, r=24, fill="#5887a6", outline=""):
    points = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1, x2, y1 + r,
        x2, y2 - r,
        x2, y2, x2 - r, y2,
        x1 + r, y2,
        x1, y2, x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, fill=fill, outline=outline)


def draw_doc_icon(canvas, cx, cy):
    w, h, fold = 42, 54, 12
    x1, y1 = cx - w // 2, cy - h // 2
    x2, y2 = cx + w // 2, cy + h // 2

    canvas.create_polygon(
        [x1, y1, x2 - fold, y1, x2, y1 + fold, x2, y2, x1, y2],
        fill="#ffffff",
        outline="#ffffff",
        width=2,
    )
    canvas.create_polygon(
        [x2 - fold, y1, x2 - fold, y1 + fold, x2, y1 + fold],
        fill="#436c87",
        outline="#ffffff",
        width=1,
    )
    canvas.create_line(x1 + 10, y1 + 25, x2 - 10, y1 + 25, fill="#5887a6", width=4, capstyle="round")
    canvas.create_line(x1 + 10, y1 + 36, x2 - 14, y1 + 36, fill="#5887a6", width=4, capstyle="round")


def draw_spinner(canvas, cx, cy, step):
    inner_r = 13
    outer_r = 25
    for i in range(8):
        angle = math.radians(-90 + i * 45)
        cos_a = math.cos(angle)
        sin_a = math.sin(angle)
        x1 = cx + inner_r * cos_a
        y1 = cy + inner_r * sin_a
        x2 = cx + outer_r * cos_a
        y2 = cy + outer_r * sin_a

        dist = (i - step) % 8
        if dist == 0:
            color = "#ffffff"
        elif dist in (1, 7):
            color = "#e2e8f0"
        elif dist in (2, 6):
            color = "#cbd5e1"
        elif dist in (3, 5):
            color = "#94a3b8"
        else:
            color = "#7aa2bc"

        canvas.create_line(x1, y1, x2, y2, fill=color, width=6, capstyle="round")


def draw_check_icon(canvas, cx, cy):
    canvas.create_oval(cx - 28, cy - 28, cx + 28, cy + 28, fill="#ffffff", outline="#ffffff", width=2)
    canvas.create_line(
        cx - 12, cy + 1,
        cx - 3, cy + 10,
        cx + 14, cy - 9,
        fill="#5887a6",
        width=5,
        capstyle="round",
        joinstyle="round",
    )


def draw_progress_bar(percent):
    canvas_prog.delete("all")
    w = canvas_prog.winfo_width()
    h = canvas_prog.winfo_height()
    if w < 20 or h < 8:
        w = 360
    bar_h = 12
    y1 = (h - bar_h) // 2
    y2 = y1 + bar_h
    r = bar_h // 2

    draw_rounded_rect(canvas_prog, 0, y1, w, y2, r=r, fill="#d1d5db")
    clamped = max(0, min(100, int(percent)))
    if clamped > 0:
        fill_w = max(bar_h, int((w * clamped) / 100))
        draw_rounded_rect(canvas_prog, 0, y1, fill_w, y2, r=r, fill="#387ea8")


def _get_dropzone_geometry(w, h):
    box_w = min(400, max(240, w - 12))
    box_h = min(210, max(140, h - 40))
    x1 = (w - box_w) // 2
    y1 = max(2, (h - box_h - 42) // 2)
    x2 = x1 + box_w
    y2 = y1 + box_h

    dest_y = y2 + 20
    lbl_x = x1 + 6
    pill_x1 = lbl_x + 62
    pill_x2 = pill_x1 + 74
    more_x1 = pill_x2 + 2
    more_x2 = more_x1 + 26
    top_y = dest_y - 10
    bot_y = dest_y + 10

    return {
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
        "dest_y": dest_y,
        "lbl_x": lbl_x,
        "pill_x1": pill_x1,
        "pill_x2": pill_x2,
        "more_x1": more_x1,
        "more_x2": more_x2,
        "top_y": top_y,
        "bot_y": bot_y,
    }


def render_dropzone(event=None):
    canvas_drop.delete("all")
    w = canvas_drop.winfo_width()
    h = canvas_drop.winfo_height()
    if w < 40 or h < 40:
        return

    g = _get_dropzone_geometry(w, h)
    x1, y1, x2, y2 = g["x1"], g["y1"], g["x2"], g["y2"]

    draw_rounded_rect(canvas_drop, x1, y1, x2, y2, r=24, fill="#5887a6")

    if _is_transferring:
        label_txt = _active_file_display or "(File)"
        canvas_drop.create_text(
            w // 2,
            y1 + 56,
            text=label_txt,
            font=("Segoe UI", 18, "bold"),
            fill="#ffffff",
        )
        draw_spinner(canvas_drop, w // 2, y1 + 132, _spinner_step)
    elif _showing_done_check:
        canvas_drop.create_text(
            w // 2,
            y1 + 56,
            text="Sent",
            font=("Segoe UI", 18, "bold"),
            fill="#ffffff",
        )
        draw_check_icon(canvas_drop, w // 2, y1 + 130)
    else:
        canvas_drop.create_text(
            w // 2,
            y1 + 56,
            text="Drop/Choose Your File",
            font=("Segoe UI", 18, "bold"),
            fill="#ffffff",
        )
        draw_doc_icon(canvas_drop, w // 2, y1 + 132)

    dest_y = g["dest_y"]
    short_name = short_target_label(target_dir_var.get())
    canvas_drop.create_text(
        g["lbl_x"],
        dest_y,
        text="Send To :",
        font=("Segoe UI", 9, "bold"),
        fill="#1f2937",
        anchor="w",
    )

    draw_rounded_rect(
        canvas_drop,
        g["pill_x1"],
        g["top_y"],
        g["pill_x2"],
        g["bot_y"],
        r=6,
        fill="#f3f4f6",
        outline="#6b7280",
    )
    canvas_drop.create_text(
        (g["pill_x1"] + g["pill_x2"]) // 2,
        dest_y,
        text=short_name,
        font=("Segoe UI", 8),
        fill="#111827",
    )

    draw_rounded_rect(
        canvas_drop,
        g["more_x1"],
        g["top_y"],
        g["more_x2"],
        g["bot_y"],
        r=6,
        fill="#5887a6",
        outline="#4b5563",
    )
    canvas_drop.create_text(
        (g["more_x1"] + g["more_x2"]) // 2,
        dest_y - 1,
        text="•••",
        font=("Segoe UI", 8, "bold"),
        fill="#ffffff",
    )


def on_canvas_drop_click(event):
    if _is_transferring or _showing_done_check:
        return
    w = canvas_drop.winfo_width()
    h = canvas_drop.winfo_height()
    if w < 40 or h < 40:
        return

    g = _get_dropzone_geometry(w, h)
    if g["top_y"] - 2 <= event.y <= g["bot_y"] + 2:
        if g["more_x1"] <= event.x <= g["more_x2"] + 4:
            menu = Menu(root, tearoff=0, font=("Segoe UI", 9))
            current = normalize_remote_dir(target_dir_var.get())
            for label_text, path_val in TARGET_PRESETS:
                mark = "✓ " if current == path_val else "   "
                menu.add_command(
                    label=f"{mark}{label_text} ({path_val})",
                    command=lambda p=path_val: apply_new_target_dir(p),
                )
            menu.add_separator()
            menu.add_command(label="   Custom path...", command=prompt_custom_target)
            sx = canvas_drop.winfo_rootx() + g["more_x1"]
            sy = canvas_drop.winfo_rooty() + g["bot_y"] + 2
            menu.tk_popup(sx, sy)
            return
        if g["pill_x1"] <= event.x <= g["pill_x2"]:
            prompt_custom_target()
            return

    if g["x1"] <= event.x <= g["x2"] and g["y1"] <= event.y <= g["y2"]:
        choose_files_dialog(event)


def on_close():
    save_target_dir(target_dir_var.get())
    if os.path.exists(TEMP_DIR):
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    try:
        run_adb(["kill-server"])
    except Exception:
        pass
    root.destroy()


def apply_window_icon(window):
    if ICON_PATH and os.path.exists(ICON_PATH):
        try:
            window.iconbitmap(ICON_PATH)
        except Exception:
            pass


reset_temp()
initial_target_dir = load_saved_target_dir()

root = TkinterDnD.Tk() if HAS_DND else Tk()
root.title(APP_NAME.upper())
root.geometry("680x440")
root.minsize(560, 380)
root.configure(bg="#ffffff")
root.protocol("WM_DELETE_WINDOW", on_close)
apply_window_icon(root)

target_dir_var = StringVar(value=initial_target_dir)

frame_top = Frame(root, bg="#ffffff", cursor="hand2")
frame_top.pack(fill="x", padx=32, pady=(20, 4))

lbl_status_key = Label(
    frame_top,
    text="Status :",
    font=("Segoe UI", 11, "bold"),
    bg="#ffffff",
    fg="#111827",
)
lbl_status_key.pack(side="left")

lbl_status_val = Label(
    frame_top,
    text="Checking...",
    font=("Segoe UI", 11, "bold"),
    bg="#ffffff",
    fg="#16a34a",
)
lbl_status_val.pack(side="left", padx=(4, 0))

for w in (frame_top, lbl_status_key, lbl_status_val):
    w.bind("<Button-1>", show_connection_details)

canvas_drop = Canvas(root, bg="#ffffff", highlightthickness=0, cursor="hand2")
canvas_drop.pack(fill="both", expand=True, padx=125, pady=(4, 2))
canvas_drop.bind("<Configure>", render_dropzone)
canvas_drop.bind("<Button-1>", on_canvas_drop_click)

frame_progress = Frame(root, bg="#ffffff")

frame_prog_header = Frame(frame_progress, bg="#ffffff")
frame_prog_header.pack(fill="x")

lbl_prog_title = Label(
    frame_prog_header,
    text="Sending...",
    font=("Segoe UI", 9, "bold"),
    bg="#ffffff",
    fg="#3b82b6",
)
lbl_prog_title.pack(side="left")

lbl_prog_pct = Label(
    frame_prog_header,
    text="0%",
    font=("Segoe UI", 9, "bold"),
    bg="#ffffff",
    fg="#3b82b6",
)
lbl_prog_pct.pack(side="right")

canvas_prog = Canvas(frame_progress, height=16, bg="#ffffff", highlightthickness=0)
canvas_prog.pack(fill="x", pady=(1, 1))
canvas_prog.bind(
    "<Configure>",
    lambda e: draw_progress_bar(int(lbl_prog_pct.cget("text").rstrip("%") or 0)),
)

lbl_prog_stats = Label(
    frame_progress,
    text="",
    font=("Segoe UI", 8),
    bg="#ffffff",
    fg="#6b7280",
)
lbl_prog_stats.pack()

frame_bottom = Frame(root, bg="#ffffff")
frame_bottom.pack(fill="x", padx=24, pady=(2, 14))

Label(
    frame_bottom,
    text=f"Version : {APP_VERSION}",
    font=("Segoe UI", 9),
    bg="#ffffff",
    fg="#111827",
).pack(side="right")

if HAS_DND:
    for widget in (root, canvas_drop):
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", on_drop_items)
        except Exception:
            pass

check_connection_once(schedule_next=True)
root.mainloop()
