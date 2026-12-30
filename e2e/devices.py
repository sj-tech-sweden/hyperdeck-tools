"""Simulated devices that the app talks to over real network connections."""

import base64
import http.server
import socket
import socketserver
import threading
from collections.abc import Callable


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        """The app may hang up at any time, for example when a test stops it."""


class _Service:
    """A server that can be switched off and on again, like a device that loses power."""

    def __init__(self, host: str, port: int, serve: Callable[[socketserver.StreamRequestHandler], None]):
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                serve(self)

        self._handler = Handler
        self.address = (host, port)
        self.start()

    def start(self) -> None:
        self._server = _Server(self.address, self._handler)
        self.address = self._server.server_address
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class Deck:
    """A HyperDeck with two slots: its control protocol, and the file server for its cards."""

    def __init__(self, host: str, ftp_port: int):
        self.host = host
        self.status = "stopped"
        self.commands: list[str] = []
        self.refuses: dict[str, str] = {}  # The answer to a command that the deck refuses.
        self.settings = {"file format": "QuickTimeProRes", "video input": "SDI", "audio codec": "PCM"}
        self.cards: dict[str, dict[str, bytes]] = {"1": {}, "2": {}}
        self.may_send_files = threading.Event()  # When cleared, a copy stops halfway.
        self.may_send_files.set()
        self.is_sending = threading.Event()
        self._recording = ""
        self._control = _Service(host, 0, self._serve_control)
        self._files = _Service(host, ftp_port, self._serve_files)
        self.port = self._control.address[1]

    def switch_off(self) -> None:
        self._control.stop()
        self._files.stop()

    def switch_on(self) -> None:
        self._control.start()
        self._files.start()

    # --- The buttons on the front of the deck ---

    def press_record(self) -> None:
        self._recording = f"Clip_{len(self.cards['1']) + 1:04d}.mov"
        self.cards["1"][self._recording] = b"header"
        self.status = "record"

    def press_stop(self) -> None:
        if self._recording:
            self.cards["1"][self._recording] = clip_content(self.host, self._recording)
            self._recording = ""
        self.status = "stopped"

    # --- Control protocol ---

    def _serve_control(self, connection: socketserver.StreamRequestHandler) -> None:
        connection.wfile.write(b"500 connection info:\r\nprotocol version: 1.11\r\n\r\n")
        while command := connection.rfile.readline().decode().strip():
            self.commands.append(command)
            connection.wfile.write(self._answer(command).replace("\n", "\r\n").encode())

    def _answer(self, command: str) -> str:
        if command in self.refuses:
            return f"{self.refuses[command]}\n"
        if command == "record":
            self.press_record()
        elif command == "stop":
            self.press_stop()
        elif command == "play":
            self.status = "play"
        elif command == "transport info":
            return f"208 transport info:\nstatus: {self.status}\nspeed: 0\nslot id: 1\nclip id: 1\n\n"
        elif command == "device info":
            return "204 device info:\nprotocol version: 1.11\nmodel: HyperDeck Studio Mini\nslot count: 2\n\n"
        elif command.startswith("slot info: slot id: "):
            slot = command.rpartition(" ")[2]
            if slot not in self.cards:
                return "109 out of range\n"
            return f"202 slot info:\nslot id: {slot}\nstatus: mounted\nrecording time: 5400\n\n"
        elif command == "clips get":
            clips = [f"{n}: {name} 00:00:00:00 00:00:10:00\n" for n, name in enumerate(self.cards["1"], 1)]
            return f"205 clips info:\nclip count: {len(clips)}\n{''.join(clips)}\n"
        elif command == "configuration":
            return "211 configuration:\n" + "".join(f"{k}: {v}\n" for k, v in self.settings.items()) + "\n"
        elif command.startswith("configuration: "):
            key, _, value = command.removeprefix("configuration: ").partition(": ")
            if not value or value == "?":
                return "102 invalid value\n"
            self.settings[key] = value
        elif " prepare: " in command:
            return "216 format ready:\nabcd1234\n\n"
        elif command == "format: confirm: abcd1234":
            self.cards["1"].clear()
        return "200 ok\n"

    # --- File server ---

    def _serve_files(self, connection: socketserver.StreamRequestHandler) -> None:
        def reply(text: str) -> None:
            connection.wfile.write(f"{text}\r\n".encode())

        card = self.cards["1"]
        listener = None
        reply("220 HyperDeck")
        while line := connection.rfile.readline().decode().strip():
            command, _, argument = line.partition(" ")
            if command == "USER":
                reply("230 Logged in")
            elif command == "TYPE":
                reply("200 OK")
            elif command == "CWD":
                slot = argument.strip("/")
                if slot in self.cards:
                    card = self.cards[slot]
                    reply("250 OK")
                else:
                    reply("550 No such folder")
            elif command == "PASV":
                listener = socket.create_server((self.host, 0))
                listener.settimeout(10)
                port = listener.getsockname()[1]
                reply(f"227 Entering Passive Mode ({self.host.replace('.', ',')},{port >> 8},{port & 255})")
            elif command == "SIZE" and argument in card:
                reply(f"213 {len(card[argument])}")
            elif command in ("NLST", "RETR", "STOR") and listener:
                if command == "RETR" and argument not in card:
                    reply("550 No such file")
                    continue
                reply("150 Opening data connection")
                with listener, listener.accept()[0] as data:
                    if command == "NLST":
                        data.sendall("".join(f"{name}\r\n" for name in card).encode())
                    elif command == "STOR":
                        with data.makefile("rb") as upload:
                            card[argument] = upload.read()
                    else:
                        content = card[argument]
                        half = len(content) // 2
                        data.sendall(content[:half])
                        self.is_sending.set()
                        self.may_send_files.wait(60)
                        data.sendall(content[half:])
                reply("226 Done")
            elif command == "QUIT":
                reply("221 Goodbye")
                return
            else:
                reply("502 Not supported")


def clip_content(host: str, name: str) -> bytes:
    """What a finished clip holds. It differs per deck and clip, so that a mix-up is noticed."""
    return f"{host} {name} ".encode() * 50_000


class WebPresenter:
    """A Web Presenter that takes over the settings and starts and ends its stream."""

    def __init__(self, host: str):
        self.host = host
        self.status = "Idle"
        self.settings = {
            "Video Mode": "Auto",
            "Current Platform": "Twitch",
            "Current Server": "Primary",
            "Current Quality Level": "Streaming Low",
            "Stream Key": "old-key",
        }
        self._control = _Service(host, 0, self._serve)
        self.port = self._control.address[1]

    def switch_off(self) -> None:
        self._control.stop()

    def _serve(self, connection: socketserver.StreamRequestHandler) -> None:
        connection.wfile.write(b"PROTOCOL PREAMBLE:\r\nVersion: 1.2\r\n\r\nEND PRELUDE:\r\n")
        while True:
            lines = []
            while line := connection.rfile.readline().decode().strip():
                lines.append(line)
            if not lines:
                return
            connection.wfile.write(b"ACK\r\n\r\n")
            header, values = lines[0], dict(line.split(": ", 1) for line in lines[1:])
            if header == "STREAM STATE:" and values:
                self.status = {"Start": "Streaming", "Stop": "Idle"}[values["Action"]]
            elif header == "STREAM SETTINGS:":
                self.settings.update(values)
            if not values:
                block = {
                    "STREAM STATE:": {"Status": self.status, "Duration": "00:00:00:10", "Bitrate": "6000000"},
                    "STREAM SETTINGS:": self.settings,
                    "IDENTITY:": {"Model": "Blackmagic Web Presenter HD", "Label": "Simulated"},
                }.get(header, {})
                answer = "".join(f"{key}: {value}\r\n" for key, value in block.items())
                connection.wfile.write(f"{header}\r\n{answer}\r\n".encode())


class Nextcloud:
    """A Nextcloud server that accepts one app password."""

    PASSWORD = "app-password"

    def __init__(self):
        cloud = self
        self.files: dict[str, bytes] = {}
        login = "Basic " + base64.b64encode(f"crew:{self.PASSWORD}".encode()).decode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.headers.get("Authorization") != login:
                    self.send_response(401)
                elif self.command == "PUT":
                    cloud.files[self.path.removeprefix("/remote.php/dav/files/crew/")] = body
                    self.send_response(201)
                else:
                    self.send_response({"PROPFIND": 207, "MKCOL": 201}[self.command])
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_PUT = do_PROPFIND = do_MKCOL = _handle

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def switch_off(self) -> None:
        self._server.shutdown()
        self._server.server_close()
