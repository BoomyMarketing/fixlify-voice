"""Fixlify Voice to text. Windows, CPython 3.11 x64."""
import os
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True

from voice import (NAME, LOG, Failure, Speech, connection, crypt, load_key,
                   read_wav, save_key, settings, setup_log, wipe)


def set_key(home):
    import msvcrt
    buf = bytearray()
    try:
        if sys.stdin is None:
            raise Failure("Use python.exe with a console")
        if sys.stdin.isatty():
            print("API key (hidden): ", end="", flush=True)
            while True:
                char = msvcrt.getwch()
                if char in ("\r", "\n"):
                    break
                if char in ("\x03", "\x1b", "\x1a"):
                    raise KeyboardInterrupt
                if char == "\b":
                    if buf:
                        buf.pop()
                elif char in ("\x00", "\xe0"):
                    msvcrt.getwch()
                elif 33 <= ord(char) <= 126 and len(buf) < 1024:
                    buf.append(ord(char))
                else:
                    raise Failure("Invalid input")
            print()
        else:
            # Supports a private pipe. Never accept a key as an argv option.
            while len(buf) <= 1024:
                ch = sys.stdin.buffer.read(1)
                if ch in (b"", b"\r", b"\n"):
                    break
                buf.extend(ch)
        save_key(home, buf)
        print("Saved for this Windows user.")
    finally:
        wipe(buf)


def selftest():
    from capture import Mic

    def mic_check():
        mic = Mic(lambda pcm: None, lambda: None)
        try:
            mic.start()
            return mic.ready.wait(4)
        finally:
            mic.close()

    def dpapi_check():
        sample = bytearray(os.urandom(32))
        return crypt(crypt(sample, True), False) == sample

    def tls_check():
        conn = connection()
        try:
            conn.connect()
            return True
        finally:
            conn.close()

    ok = True
    for name, check in (("Microphone", mic_check), ("DPAPI", dpapi_check),
                        ("DNS + TLS api.openai.com", tls_check)):
        try:
            passed = check()
        except Exception:
            passed = False
        print("PASS" if passed else "FAIL", name)
        ok = ok and passed
    return 0 if ok else 1


def startup_command(exe, script):
    return subprocess.list2cmdline([str(exe), str(script)])


def registration(install):
    import winreg
    name = "Fixlify Voice"
    path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as run:
            exe = Path(sys.executable).with_name("pythonw.exe")
            command = startup_command(exe, Path(__file__).resolve())
            try:
                current = winreg.QueryValueEx(run, name)[0]
            except FileNotFoundError:
                current = None
            if current is not None and current != command:
                raise Failure("Run value belongs to a different path")
            if install:
                if not exe.is_file() or len(command) > 259:
                    raise Failure("Check Python path or shorten folder name")
                winreg.SetValueEx(run, name, 0, winreg.REG_SZ, command)
            elif current is not None:
                winreg.DeleteValue(run, name)
    except FileNotFoundError:
        if install:
            raise Failure("Windows Run key missing") from None
    print(NAME, "autostart enabled" if install else "autostart disabled")


def run(home):
    from capture import raise_priority
    import controls
    import shell
    from engine import Engine
    with shell.singleton() as first:
        if not first:
            return 0
        setup_log(home)
        if not raise_priority("process"):
            LOG.warning("process priority unchanged")
        cfg = settings(home)
        desktop = shell.Desktop(home)
        try:
            desktop.open()
            api = Speech(cfg, lambda: load_key(home))
            def send(text, target):
                return controls.paste(text, desktop.hwnd, target,
                                      alive=lambda: not controller.stopping.is_set())

            controller = Engine(home, cfg, api, controls.Native().focus, send, desktop.show)
            desktop.controller = controller
            try:
                controller.start()
                LOG.info("started")
                if not (home/"key.dat").is_file():
                    desktop.show("Run set-key", True)
                desktop.loop()
            finally:
                controller.close()
                LOG.info("stopped")
        finally:
            desktop.close()
    return 0


def main(args):
    command, *params = args or ["run"]
    if (command not in ("run", "set-key", "transcribe-file", "selftest", "install", "uninstall")
            or len(params) != int(command == "transcribe-file")):
        print(NAME, "[run | set-key | transcribe-file <wav> | selftest | install | uninstall]")
        return 2
    if command == "selftest":
        return selftest()
    if command in ("install", "uninstall"):
        registration(command == "install")
        return 0
    home = Path(os.environ["APPDATA"])/"FixlifyVoice"
    home.mkdir(parents=True, exist_ok=True)
    if command == "run":
        return run(home)
    if command == "set-key":
        set_key(home)
        return 0
    from capture import MIN_HOLD, prepare
    cfg = settings(home)
    with open(params[0], "rb") as f:
        pcm = read_wav(f)
    audio = prepare(pcm, cfg["silence_floor"]) if len(pcm) >= MIN_HOLD else b""
    if not audio:
        raise Failure("Too short or quiet")
    with Speech(cfg, lambda: load_key(home)) as api:
        print(api.transcribe(audio))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        # Never print/log arbitrary exceptions, paths, response bodies or headers.
        message = str(exc) if isinstance(exc, Failure) else "Failed. Check settings, file format and permissions."
        LOG.error(message)
        if sys.stderr:
            print(NAME, message, file=sys.stderr)
        else:
            import shell
            alert = shell.bind(shell.u, "MessageBoxW", shell.I, shell.H, shell.S, shell.S, shell.D)
            alert(None, message, NAME, 0x10)
        sys.exit(1)
