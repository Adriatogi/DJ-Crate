"""The "port in use" screen: suggest a free port and switch to it."""

import socket

from djcrate import config, main


def test_free_port_near_skips_a_taken_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        taken = s.getsockname()[1]
        assert not main.port_free(taken)
        other = main.free_port_near(taken - 1)
        assert other is not None and other != taken and main.port_free(other)


def test_use_port_saves_and_restarts(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "APP_SUPPORT_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    restarted = []
    monkeypatch.setattr(main.os, "execv", lambda exe, argv: restarted.append(argv))
    main.PortFixApi().use_port(8799)
    assert config.get_port() == 8799 and restarted
    restarted.clear()
    assert main.PortFixApi().use_port(80) is False and not restarted and config.get_port() == 8799
