"""Private local speech worker. Text travels over stdin, never logs or process argv."""

import json
import sys
import wave


def main():
    from piper import PiperVoice

    voice = PiperVoice.load(sys.argv[1])
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        try:
            request = json.loads(line)
            with wave.open(request["path"], "wb") as wav:
                voice.synthesize_wav(request["text"], wav)
            print(json.dumps({"ok": True}), flush=True)
        except Exception:
            # No user text, paths or model diagnostics on the wire.
            print(json.dumps({"ok": False}), flush=True)


if __name__ == "__main__":
    main()
