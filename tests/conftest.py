import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

# Keep tests away from the real ~/Library config, logs and Keychain.
_TMP = Path(tempfile.mkdtemp(prefix="djcrate-tests-"))
os.environ["DJCRATE_APP_SUPPORT"] = str(_TMP / "support")
os.environ["DJCRATE_LOG_DIR"] = str(_TMP / "logs")
os.environ["DJCRATE_LIBRARIES_DIR"] = str(_TMP / "libraries")   # never ~/Music/DJ Crate

import keyring  # noqa: E402
from keyring.backend import KeyringBackend  # noqa: E402


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        self.store = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        if (service, username) not in self.store:
            import keyring.errors
            raise keyring.errors.PasswordDeleteError()
        del self.store[(service, username)]


keyring.set_keyring(MemoryKeyring())


@pytest.fixture
def lib(tmp_path):
    from djcrate.state import state
    from djcrate import api
    api._connected_cache.clear()
    (tmp_path / "Library").mkdir()
    state.open(tmp_path / "Library")
    assert state.status == "ok", state.error
    yield state
    state.release_lock()
    state.read_only = False


@pytest.fixture
def client(lib):
    from fastapi.testclient import TestClient
    from djcrate.api import app
    return TestClient(app)


@pytest.fixture
def make_mp3(tmp_path):
    if not shutil.which("ffmpeg", path=os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"):
        pytest.skip("ffmpeg not installed")
    ffmpeg = shutil.which("ffmpeg", path=os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin")

    def make(path: Path, seconds: float = 3.0) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                        "-b:a", "128k", str(path)], check=True)
        return path

    return make


@pytest.fixture(autouse=True)
def own_config(monkeypatch, tmp_path):
    """Each test has its own settings file, library list and combined Rekordbox file."""
    from djcrate import config
    support = tmp_path / "_support"
    monkeypatch.setattr(config, "APP_SUPPORT_DIR", support)
    monkeypatch.setattr(config, "CONFIG_PATH", support / "config.json")
    monkeypatch.setattr(config, "LIBRARIES_DIR", tmp_path / "_libraries")


@pytest.fixture(autouse=True)
def no_youtube_music(monkeypatch):
    """Tests never talk to YouTube Music; tests that need answers fake Client.post."""
    from djcrate import ytmusic

    def offline(self, endpoint, body):
        raise ytmusic.YTMError("offline in tests")
    monkeypatch.setattr(ytmusic.Client, "post", offline)
    monkeypatch.setattr(ytmusic, "GAP_S", 0)
    ytmusic._search_cache.clear()
    ytmusic._client = None
    ytmusic._interactive = None
