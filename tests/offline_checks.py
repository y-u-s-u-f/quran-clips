"""tests/offline_checks.py -- a model already on disk loads with no request.

    python3 tests/offline_checks.py

Stand-ins for the backends and the hub library, so no model and no network:
each loader records what it was told to load, a folder or a hub id. Only an id
makes a real loader ask the hub.
"""
import functools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "pipeline"))
import align  # noqa: E402
import transcribe  # noqa: E402

STUBS = {
    # the real lookup: the snapshot folder once any file of it is there
    "huggingface_hub": """
import os
def snapshot_download(repo, *, local_files_only=False, allow_patterns=None):
    assert local_files_only, "asked the hub"
    if repo.startswith("/"):
        raise ValueError("not a repo id")
    if not os.path.isdir(os.environ["SNAPSHOT"]):
        raise FileNotFoundError(repo)
    return os.environ["SNAPSHOT"]
""",
    "mlx_whisper": """
def transcribe(wav, path_or_hf_repo, **_):
    return {"segments": [{"start": 0, "end": 1, "text": path_or_hf_repo}]}
""",
    "faster_whisper": """
import types
from huggingface_hub import snapshot_download as download_model
class WhisperModel:
    def __init__(self, model, **_):
        self.model = model
    def transcribe(self, wav, **_):
        return [types.SimpleNamespace(start=0, end=1, text=self.model,
                                      words=[])], None
""",
    "ctc_forced_aligner": """
def load_alignment_model(device, model, dtype):
    return model, None
""",
    "torch": """
import types
float32 = None
cuda = types.SimpleNamespace(is_available=lambda: False)
""",
}


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.snapshot = os.path.join(self.tmp, "snapshot")
        stubs = os.path.join(self.tmp, "stubs")
        os.mkdir(stubs)
        for name, source in STUBS.items():
            with open(os.path.join(stubs, name + ".py"), "w") as f:
                f.write(source)
        env = patch.dict(os.environ, SNAPSHOT=self.snapshot, PYTHONPATH=stubs)
        env.start()
        self.addCleanup(env.stop)
        sys.path.insert(0, stubs)
        self.addCleanup(sys.path.remove, stubs)

    def whisper(self, name, model):
        out = os.path.join(self.tmp, "whisper.json")
        subprocess.run([sys.executable, "-c", transcribe._SNIPPETS[name],
                        "a.wav", out, model], check=True)
        with open(out, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["model"], model)  # the id, wherever it loaded
        return data["segments"][0]["text"]

    def check(self, load, model, files):
        self.assertEqual(load(model), model)  # first run: nothing on disk
        os.mkdir(self.snapshot)
        for name in files:  # a download cut short before each file
            self.assertEqual(load(model), model)
            open(os.path.join(self.snapshot, name), "w").close()
        self.assertEqual(load(model), self.snapshot)

    def test_mlx(self):
        load = functools.partial(self.whisper, "mlx")
        self.check(load, "org/model", ["config.json", "weights.safetensors"])
        self.assertEqual(load("/models/w"), "/models/w")

    def test_faster(self):
        load = functools.partial(self.whisper, "faster")
        self.check(load, "org/model", [
            "config.json", "model.bin", "tokenizer.json", "vocabulary.json"])
        self.assertEqual(load("/models/w"), "/models/w")

    def test_aligner(self):
        self.check(lambda _: align.aligner.__wrapped__()[0], align.MODEL, [
            "config.json", "model.safetensors", "tokenizer_config.json",
            "vocab.json", "special_tokens_map.json"])


if __name__ == "__main__":
    unittest.main()
