"""Starting both services, and what happens when a port is taken."""

import socket

import run_both


def _listener():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    return listener, listener.getsockname()[1]


def test_another_program_on_the_port_is_left_alone(monkeypatch):
    listener, port = _listener()
    with listener:
        monkeypatch.setattr(run_both, "_pids_on_port", lambda _: [4242])
        monkeypatch.setattr(run_both, "_is_ours", lambda _: False)
        monkeypatch.setattr(run_both.os, "kill", lambda *_: (_ for _ in ()).throw(AssertionError("stopped it")))
        assert run_both._is_port_in_use("127.0.0.1", port)
        assert not run_both._free_port("127.0.0.1", port, kill=True)


def test_a_service_left_behind_is_stopped(monkeypatch):
    listener, port = _listener()
    monkeypatch.setattr(run_both, "_pids_on_port", lambda _: [4242])
    monkeypatch.setattr(run_both, "_is_ours", lambda _: True)
    monkeypatch.setattr(run_both.os, "kill", lambda *_: listener.close())
    assert run_both._free_port("127.0.0.1", port, kill=True)
