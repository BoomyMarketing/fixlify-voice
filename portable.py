"""Prepare or start the portable Windows copy in this checkout."""
from hashlib import sha256
from pathlib import Path
import os
import platform
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "fixlify_voice.py"
PYTHON = Path(sys.executable)
WINDOWLESS = PYTHON.with_name("pythonw.exe")
RUNTIME = (
    "capture/__init__.py", "controls/__init__.py", "controls/keyboard.py",
    "controls/output.py", "controls/win32.py", "engine.py", "fixlify_voice.py",
    "shell.py", "voice.py", "orb.dat",
)


def verify():
    if (os.name != "nt" or platform.python_implementation() != "CPython"
            or sys.version_info[:2] != (3, 11) or sys.maxsize < 2**32
            or platform.machine().lower() not in ("amd64", "x86_64") or not WINDOWLESS.is_file()):
        raise SystemExit("Install 64-bit CPython 3.11 for Windows with the Python launcher.")
    # Detect a partial checkout or files mixed between releases.
    manifest = (ROOT / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    for item in RUNTIME:
        path = ROOT / item
        if not path.is_file() or path.resolve() != path or (
                sha256(path.read_bytes()).hexdigest() + "  " + item not in manifest):
            raise SystemExit("Incomplete checkout. Check git status and restore the correct release.")
    print("Verified 10 Windows runtime files and Python 3.11 x64.")


def yes(prompt):
    return input(prompt + " [y/N] ").strip().lower() in {"y", "yes"}


def setup():
    print("This folder is the app. You can update it using git pull.")
    print("The device test briefly opens your mic and checks the connection to OpenAI.")
    print("It makes no paid transcription request.")
    if not yes("Run that device test now?"):
        print("Setup stopped. No device test or key change.")
        return
    if subprocess.run([str(PYTHON), "-B", "-S", str(SCRIPT), "selftest"], cwd=ROOT).returncode:
        raise SystemExit("Device test failed. See the troubleshooting section, then run setup again.")
    if yes("Save or replace your own OpenAI API key for this Windows account?"):
        if subprocess.run([str(PYTHON), "-B", "-S", str(SCRIPT), "set-key"], cwd=ROOT).returncode:
            raise SystemExit("Key setup did not finish.")
    print("Run Start-Fixlify-Voice.cmd when ready. Dictation uses your OpenAI API balance.")
    print("No startup setting was changed.")


def start():
    if not (Path(os.environ["APPDATA"]) / "FixlifyVoice" / "key.dat").is_file():
        raise SystemExit("Run Setup-Fixlify-Voice.cmd to set your own API key first.")
    subprocess.Popen([str(WINDOWLESS), "-B", "-S", str(SCRIPT)], cwd=ROOT, close_fds=True)


if __name__ == "__main__":
    action = sys.argv[1:]
    if action not in (["setup"], ["start"], ["verify"]):
        raise SystemExit("Choose setup, start or verify.")
    verify()
    if action == ["setup"]:
        setup()
    elif action == ["start"]:
        start()
