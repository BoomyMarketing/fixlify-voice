# Fixlify Voice

Push-to-talk dictation for **Windows x64**. Use **Ctrl + Space** to speak into your editor. The app stays in the tray. This portable build uses CPython 3.11 and its standard library.

## First use

1. In PowerShell, choose a permanent folder and run the following commands.

```powershell
git clone https://github.com/BoomyMarketing/fixlify-voice.git
cd fixlify-voice
```

2. Install [Python 3.11 for Windows](https://www.python.org/downloads/windows/) with the **64-bit installer** and the **Python launcher**. Confirm that `py -3.11 --version` works. No pip packages or administrator access are needed for the app.
3. Double-click **Setup-Fixlify-Voice.cmd**. The device check briefly opens the default microphone and tests Windows encryption and HTTPS connectivity to OpenAI. It does not transcribe anything. Enter your own API key only in the hidden console prompt. It needs access to audio transcription and an available API balance. Never send the key in chat or commit it. The app stores it with Windows user protection (DPAPI). Keys from another computer are not included.
4. Quit other tools that use Ctrl + Space. Double-click **Start-Fixlify-Voice.cmd**. You can create a desktop shortcut to that file. Keep the checkout in place.
5. In a blank, non-sensitive editor hold Ctrl, then Space, and speak. Release both, keep the same text field focused, and wait. Press Escape to cancel before insertion. Quit from the tray when done.

**Costs and privacy.** The default microphone stays open while the app runs. Capture includes up to 300 ms before the press and 180 ms after release. By default, eligible audio goes to OpenAI after a hold ends. Each transcription can cost money. Cancellation cannot recall data already sent or reverse a charge. An optional split mode can upload before you release. Up to 20 transcripts are kept locally in plain text under `%APPDATA%\FixlifyVoice`. Audio retention is off by default. Avoid sensitive fields, shared clipboards and cloud-synced profile folders. Review that data separately before disposing of the computer.

## Animated microphone

Hold Ctrl + Space to see the animated orb. Its centre reacts to the input level. A separate animation runs while processing. If the previous design remains, quit the old tray instance and start this copy from its own folder. Keep orb.dat beside shell.py.

## Later updates

Quit the app in the tray. Open PowerShell in this checkout and run the following commands. The key stays with your Windows account.

```powershell
git pull --ff-only
py -3.11 -I -B -S portable.py verify
.\Start-Fixlify-Voice.cmd
```

The verify command checks the interpreter and ten runtime files including orb.dat without opening the microphone, reading keys or contacting OpenAI. The included offline suite runs with `py -3.11 -B -S -W error -m unittest discover`. It uses generated audio, temporary files, fakes and loopback HTTP. This package has not been tested with your device or account.

## Troubleshooting

- If Python cannot be found, install the x64 launcher and open a fresh terminal. Do not copy a virtual environment from another computer.
- For a failed microphone check, choose the correct Windows input and allow microphone access for desktop apps. For a failed network check, check access to api.openai.com.
- If the checks pass and dictation fails, check your key's audio permissions, project balance and model access. The default model is `gpt-4o-transcribe`. Each hold is capped at 120 seconds. Check hotkey conflicts and keep the target editor focused until insertion.
- The two launchers do not enable startup. After a successful personal test, `py -3.11 -B -S fixlify_voice.py install` enables logon startup for your current Windows account. To remove it, run `py -3.11 -B -S fixlify_voice.py uninstall` from the same directory and interpreter before moving the folder. Both commands leave your private data in place.
