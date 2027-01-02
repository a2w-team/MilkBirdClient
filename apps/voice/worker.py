"""Native pet JSON-lines transport. Audio and speculative topic classification stay local."""

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from concierge import Session

output_lock = threading.Lock()


def emit(**message):
    with output_lock:
        print(json.dumps(message, ensure_ascii=False), flush=True)


def load_speech():
    from speech import BUILD, Speech

    if (BUILD / "sense-path").is_file():
        from sense import load_sense

        try:
            return load_sense(BUILD)
        except (RuntimeError, OSError):
            print("SenseVoice unavailable, using X-ASR", file=sys.stderr)

    return Speech()


def main():
    session = Session(out=emit, live="--live" in sys.argv)
    signed_in = False
    if session.rooms.live:
        from campus_login import ensure_login

        signed_in = ensure_login()
        if signed_in:
            session.io.submit(session.rooms.status)
    emit(type="ready", signed_in=signed_in)
    # Prepare the decoder without opening the microphone or blocking typed turns.
    loader = ThreadPoolExecutor(max_workers=1)
    decoder = loader.submit(load_speech)
    session.warm()
    epoch = None

    def recognize(events):
        for event in events:
            if event["type"] == "onset":
                session.begin_speech()
            elif event["type"] == "partial":
                session.partial(event["text"])
            emit(**event, epoch=epoch)

    for line in sys.stdin:
        msg = json.loads(line)
        try:
            if msg["type"] == "start":
                decoder.result().start()
                epoch = msg["epoch"]
                emit(type="listening", epoch=epoch)
            elif msg["type"] == "audio":
                if epoch != msg["epoch"]:
                    continue
                import base64

                import numpy as np

                samples = np.frombuffer(base64.b64decode(msg["pcm"]), dtype="<f4")
                recognize(decoder.result().feed(msg["rate"], samples))
            elif msg["type"] == "finish":
                if epoch == msg["epoch"]:
                    recognize(decoder.result().finish())
                    epoch = None
                emit(type="finished", epoch=msg["epoch"])
            elif msg["type"] == "stop":
                if epoch is not None:
                    decoder.result().start()
                    epoch = None
            else:
                session.handle(msg)
        except Exception as exc:
            print(type(exc).__name__, file=sys.stderr)
            epoch = None
            emit(type="error", text="暂时不可用，请重试。", epoch=msg.get("epoch"))


if __name__ == "__main__":
    main()
