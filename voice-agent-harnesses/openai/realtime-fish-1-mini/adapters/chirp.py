import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from adapters.chirp import main  # noqa: E402

if __name__ == "__main__":
    os.environ.setdefault("REALTIME_URL", "wss://api.fish.audio/v1/realtime?model=realtime-1-mini")
    os.environ.setdefault("REALTIME_API_KEY_ENV", "FISH_API_KEY")
    main(model="realtime-1-mini")
