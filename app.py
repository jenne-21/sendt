import os
import re
import shutil
import subprocess
import sys
import threading
import time
from tkinter import Canvas, Frame, Label, Tk, filedialog, messagebox, ttk

# Optional drag-and-drop support for files and folders
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    HAS_DND = True
except ImportError:
    TkinterDnD = None
    DND_FILES = None
    HAS_DND = False

APP_NAME = "Send Me"
APP_VERSION = "0.1"
POLL_INTERVAL_MS = 1500


def get_app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = get_app_dir()
PARENT_DIR = os.path.dirname(BASE_DIR)
MEIPASS_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
TEMP_DIR = os.path.join(BASE_DIR, "temp_session")

ICON_CANDIDATES = [
    os.path.join(BASE_DIR, "icon.ico"),
    os.path.join(PARENT_DIR, "icon.ico"),
    os.path.join(MEIPASS_DIR, "icon.ico"),
]
ICON_PATH = next((p for p in ICON_CANDIDATES if os.path.exists(p)), None)

# Use local bundled platform-tools for offline transfers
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
        cmd = f"du -sk {quoted} 2>/dev/null || stat -c '%s' {quoted} 2>/dev/null || echo 0"
        res = run_adb(["shell", cmd])
        output = (res.stdout or "").strip()
        match = re.search(r"(\d+)", output)
        if not match:
            return 0
        value = int(match.group(1))
        if "du" in cmd and output:
            return value * 1024
        return value
    else:
        cmd = f"stat -c '%s' {quoted} 2>/dev/null || wc -c < {quoted} 2>/dev/null || echo 0"
        res = run_adb(["shell", cmd])
        match = re.search(r"(\d+)", (res.stdout or "").strip())
        return int(match.group(1)) if match else 0


def set_status(text, color="#16a34a"):
    root.after(0, lambda: lbl_status_val.config(text=text, fg=color))


def set_loading(active, info_text="", percent=0):
    def _apply():
        if active:
            clamped = max(0, min(100, int(percent)))
            lbl_loading.config(text=f"{info_text}  {clamped}%")
            progress_bar["value"] = clamped
            if not frame_loading.winfo_ismapped():
                frame_loading.pack(fill="x", padx=80, pady=(2, 6))
            canvas_drop.configure(cursor="watch")
        else:
            progress_bar["value"] = 0
            frame_loading.pack_forget()
            lbl_loading.config(text="")
            canvas_drop.configure(cursor="hand2")

    root.after(0, _apply)


def format_adb_error(raw_err):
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
        return "Android blocked writing to the target folder (/sdcard/Download/)."
    clean = (raw_err or "").strip()
    if clean:
        return f"Failed to send item to your phone.\nReason: {clean}"
    return "Failed to send item to your phone. Please check the USB cable and phone connection."


def check_connection_once(schedule_next=True):
    global _is_checking_status

    def task():
        global _is_checking_status
        try:
            if not os.path.exists(ADB):
                set_status("ADB Missing", "#dc2626")
                return

            res = run_adb(["devices"])
            lines = [line.strip() for line in res.stdout.splitlines()[1:] if line.strip()]

            if any(line.endswith("\tdevice") or line.endswith(" device") for line in lines):
                if not _is_transferring:
                    set_status("Connected", "#16a34a")
            elif any("unauthorized" in line for line in lines):
                if not _is_transferring:
                    set_status("Unauthorized", "#d97706")
            else:
                if not _is_transferring:
                    set_status("Disconnected", "#dc2626")
        except Exception:
            if not _is_transferring:
                set_status("Disconnected", "#dc2626")
        finally:
            _is_checking_status = False
            if schedule_next:
                root.after(POLL_INTERVAL_MS, lambda: check_connection_once(True))

    if not _is_checking_status:
        _is_checking_status = True
        threading.Thread(target=task, daemon=True).start()
    elif schedule_next:
        root.after(POLL_INTERVAL_MS, lambda: check_connection_once(True))


def parse_dropped_paths(raw_data):
    if not raw_data:
        return []
    paths = []
    idx = 0
    length = len(raw_data)
    while idx < length:
        while idx < length and raw_data[idx].isspace():
            idx += 1
        if idx >= length:
            break
        if raw_data[idx] == "{":
            end_idx = raw_data.find("}", idx + 1)
            if end_idx != -1:
                paths.append(raw_data[idx + 1 : end_idx].strip())
                idx = end_idx + 1
            else:
                paths.append(raw_data[idx + 1 :].strip().strip("{}"))
                break
        elif raw_data[idx] == '"':
            end_idx = raw_data.find('"', idx + 1)
            if end_idx != -1:
                paths.append(raw_data[idx + 1 : end_idx].strip())
                idx = end_idx + 1
            else:
                paths.append(raw_data[idx + 1 :].strip().strip('"'))
                break
        else:
            end_idx = raw_data.find(" ", idx)
            if end_idx != -1:
                paths.append(raw_data[idx:end_idx].strip())
                idx = end_idx + 1
            else:
                paths.append(raw_data[idx:].strip())
                break
    return [p for p in paths if p]


def handle_items(path_list):
    global _is_transferring
    if _is_transferring or not path_list:
        return

    cleaned_paths = []
    for raw_path in path_list:
        item = raw_path.strip().strip("{}").strip('"')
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

    def task():
        global _is_transferring
        _is_transferring = True
        total_count = len(cleaned_paths)
        succeeded = []
        failed = []

        set_status("Sending...", "#2563eb")
        try:
            os.makedirs(TEMP_DIR, exist_ok=True)
            for index, item_path in enumerate(cleaned_paths, start=1):
                item_name = os.path.basename(os.path.normpath(item_path))
                is_dir = os.path.isdir(item_path)
                remote_target = f"/sdcard/Download/{item_name}"
                total_bytes = get_local_size(item_path)
                progress_label = f"Sending ({index}/{total_count}): '{item_name}'..."

                set_loading(True, progress_label, 0)

                done_event = threading.Event()
                push_state = {"result": None}

                def _push_worker():
                    try:
                        push_state["result"] = run_adb(["push", item_path, remote_target])
                    finally:
                        done_event.set()

                worker = threading.Thread(target=_push_worker, daemon=True)
                worker.start()

                while not done_event.is_set():
                    transferred_bytes = get_remote_size(remote_target, is_dir)
                    percent = int((transferred_bytes / total_bytes) * 100)
                    percent = max(0, min(99, percent))
                    set_loading(True, progress_label, percent)
                    done_event.wait(timeout=0.25)

                worker.join()
                res_push = push_state["result"]

                if res_push is None or res_push.returncode != 0:
                    raw_err = (
                        (res_push.stderr or res_push.stdout)
                        if res_push is not None
                        else "ADB push failed."
                    )
                    reason = format_adb_error(raw_err)
                    failed.append((item_name, reason))
                    continue

                set_loading(True, progress_label, 100)
                succeeded.append(item_name)
                try:
                    temp_target = os.path.join(TEMP_DIR, item_name)
                    if is_dir:
                        if os.path.exists(temp_target):
                            shutil.rmtree(temp_target, ignore_errors=True)
                        shutil.copytree(item_path, temp_target, dirs_exist_ok=True)
                    else:
                        shutil.copy2(item_path, temp_target)
                except Exception:
                    pass
                time.sleep(0.15)

            if succeeded and not failed:
                summary = (
                    f"'{succeeded[0]}' was sent successfully to your phone"
                    if len(succeeded) == 1
                    else f"{len(succeeded)} items were sent successfully to your phone (/sdcard/Download/)."
                )
                root.after(0, lambda m=summary: messagebox.showinfo("Transfer Complete", m))
            elif succeeded and failed:
                err_lines = "\n".join(f"- {name}: {err.splitlines()[0]}" for name, err in failed[:5])
                message = (
                    f"{len(succeeded)} of {total_count} items sent successfully.\n"
                    f"{len(failed)} item(s) failed:\n{err_lines}"
                )
                root.after(0, lambda m=message: messagebox.showwarning("Partial Transfer", m))
            else:
                first_reason = failed[0][1] if failed else "Unknown transfer error."
                root.after(0, lambda m=first_reason: messagebox.showerror("Transfer Failed", m))
        finally:
            _is_transferring = False
            set_loading(False)
            check_connection_once(schedule_next=False)

    threading.Thread(target=task, daemon=True).start()


def choose_files_dialog(event=None):
    if _is_transferring:
        return
    selected = filedialog.askopenfilenames(
        title="Choose One or More Files",
        filetypes=[("All Files", "*.*")],
    )
    if selected:
        handle_items(list(selected))


def on_drop_items(event):
    if _is_transferring:
        return
    dropped = parse_dropped_paths(event.data)
    if dropped:
        handle_items(dropped)


def draw_rounded_rect(canvas, x1, y1, x2, y2, r=26, fill="#5887a6", outline=""):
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
    w, h, fold = 44, 58, 12
    x1, y1 = cx - w // 2, cy - h // 2
    x2, y2 = cx + w // 2, cy + h // 2

    poly = [
        x1, y1,
        x2 - fold, y1,
        x2, y1 + fold,
        x2, y2,
        x1, y2,
    ]
    canvas.create_polygon(poly, fill="#ffffff", outline="#ffffff", width=2)
    canvas.create_polygon(
        [x2 - fold, y1, x2 - fold, y1 + fold, x2, y1 + fold],
        fill="#436c87",
        outline="#ffffff",
        width=1,
    )
    canvas.create_line(x1 + 11, y1 + 27, x2 - 11, y1 + 27, fill="#5887a6", width=4, capstyle="round")
    canvas.create_line(x1 + 11, y1 + 39, x2 - 15, y1 + 39, fill="#5887a6", width=4, capstyle="round")


def on_close():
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

root = TkinterDnD.Tk() if HAS_DND else Tk()
root.title(APP_NAME.upper())
root.geometry("640x430")
root.minsize(520, 360)
root.configure(bg="#ffffff")
root.option_add("*Font", "{Segoe UI} 11 bold")
root.protocol("WM_DELETE_WINDOW", on_close)
apply_window_icon(root)

frame_top = Frame(root, bg="#ffffff")
frame_top.pack(fill="x", padx=24, pady=(16, 6))

Label(frame_top, text="Status :", font=("Segoe UI", 11, "bold"), bg="#ffffff", fg="#111827").pack(side="left")
lbl_status_val = Label(frame_top, text="Checking...", font=("Segoe UI", 11, "bold"), bg="#ffffff", fg="#16a34a")
lbl_status_val.pack(side="left", padx=(4, 0))

canvas_drop = Canvas(root, bg="#ffffff", highlightthickness=0, cursor="hand2")
canvas_drop.pack(fill="both", expand=True, padx=80, pady=8)

frame_loading = Frame(root, bg="#ffffff")
lbl_loading = Label(frame_loading, text="", font=("Segoe UI", 10, "bold"), bg="#ffffff", fg="#2563eb")
lbl_loading.pack()

style_progress = ttk.Style()
style_progress.theme_use("default")
style_progress.configure(
    "SendMe.Horizontal.TProgressbar",
    troughcolor="#e5e7eb",
    background="#2563eb",
    bordercolor="#e5e7eb",
    lightcolor="#2563eb",
    darkcolor="#2563eb",
    thickness=10,
)
progress_bar = ttk.Progressbar(
    frame_loading,
    style="SendMe.Horizontal.TProgressbar",
    mode="determinate",
    maximum=100,
    length=240,
)
progress_bar.pack(pady=(4, 0))


def render_dropzone(event=None):
    canvas_drop.delete("all")
    w = canvas_drop.winfo_width()
    h = canvas_drop.winfo_height()
    if w < 40 or h < 40:
        return

    box_w = min(360, max(240, w - 20))
    box_h = min(210, max(150, h - 16))
    x1 = (w - box_w) // 2
    y1 = (h - box_h) // 2
    x2 = x1 + box_w
    y2 = y1 + box_h

    draw_rounded_rect(canvas_drop, x1, y1, x2, y2, r=26, fill="#5887a6")
    canvas_drop.create_text(
        w // 2,
        y1 + 52,
        text="Drop/Choose Your File",
        font=("Segoe UI", 17, "bold"),
        fill="#ffffff",
    )
    draw_doc_icon(canvas_drop, w // 2, y1 + 128)


canvas_drop.bind("<Configure>", render_dropzone)
canvas_drop.bind("<Button-1>", choose_files_dialog)

if HAS_DND:
    for widget in (root, canvas_drop):
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", on_drop_items)
        except Exception:
            pass

frame_bottom = Frame(root, bg="#ffffff")
frame_bottom.pack(fill="x", padx=32, pady=(4, 18))

Label(frame_bottom, text=f"Version : {APP_VERSION}", font=("Segoe UI", 11, "bold"), bg="#ffffff", fg="#111827").pack(
    side="left"
)

check_connection_once(schedule_next=True)
root.mainloop()