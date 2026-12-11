# Send Me

A lightweight, offline Windows desktop utility built with Python and Tkinter for transferring files and folders from PC to Android (`/sdcard/Download/`) over ADB using a bundled `platform-tools` binary.

## Features

- **100% Offline ADB Execution:** Uses a local `adb.exe` binary from `platform-tools/` without requiring runtime downloads or external tools.
- **Real-Time Connection Monitoring:** Polls `adb devices` in a background thread to report `Connected`, `Unauthorized`, `Disconnected`, or `ADB Missing` states.
- **Multi-File & Folder Support:** Supports drag-and-drop (`tkinterdnd2`) and multi-file selection dialogs for pushing single files, multiple files, or entire directory trees.
- **Live Percentage Progress:** Tracks byte transfer progress against `/sdcard/Download/` and updates the progress bar and status label in real time.
- **Session Cleanup:** Recreates a temporary session directory (`temp_session/`) on startup and cleans it up along with stopping the ADB server when closing the window.

## Usage
1. nable USB Debugging on your Android device, connect it via USB, and approve the RSA debugging prompt on the phone screen.
2. Launch SendMe.exe, wait for the status to show Connected, and click or drop files/folders into the dropzone.


## Project Structure

```text
send-me/
├── platform-tools/       # Bundled Android SDK Platform-Tools (adb.exe + DLLs)
├── SendMe.exe            # Standalone Windows executable (release artifact)
├── app.py                # Main application source code
├── icon.ico              # Application window, taskbar, and executable icon
└── README.md

