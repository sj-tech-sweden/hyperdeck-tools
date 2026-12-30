"""A small Stagewire: what the app uses of its API, with one key for the person and one for the app."""

import asyncio
import contextlib
import json
import threading
import time

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Response, WebSocket, WebSocketDisconnect


class Stagewire:
    def __init__(self):
        self.role = "manager"
        self.allowed: bool | None = None
        self.jobs = {"j1": "Spring Gala", "j2": "Board Meeting"}
        self.plans: dict[str, list[dict]] = {"j1": [], "j2": []}
        self.assignments: dict[str, str] = {}
        self.utilities: dict[str, str] = {}
        self.telemetry: dict[str, dict] = {}
        self.changes: list[dict] = []
        self._sockets: list[WebSocket] = []
        self._server = uvicorn.Server(uvicorn.Config(self._app(), host="127.0.0.1", port=0, log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        while not self._server.started:
            time.sleep(0.01)
        self.port = self._server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def switch_off(self) -> None:
        self._server.should_exit = self._server.force_exit = True
        self._thread.join(10)

    def _snapshot(self, assignment_id: str) -> str:
        job_id = self.assignments[assignment_id]
        snapshot = {"job_id": job_id, "revision": time.time_ns(), "devices": self.plans[job_id]}
        return json.dumps({
            "type": "video.assignment",
            "payload": {"assignment_id": assignment_id, "job_id": job_id, "snapshot": snapshot},
        })

    async def _tell(self, text: str) -> None:
        for ws in list(self._sockets):
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await ws.send_text(text)

    def _app(self) -> FastAPI:
        app = FastAPI()
        api = "/api/v1"

        def session() -> dict:
            return {
                "access_token": "person", "refresh_token": "renew",
                "user": {"full_name": "Sam Planner", "role": self.role},
            }

        def check(authorization: str) -> None:
            if authorization != "Bearer person":
                raise HTTPException(401, "Not signed in")

        @app.post(f"{api}/auth/devices/start")
        async def start():
            self.allowed = None
            return {"device_code": "secret-code", "user_code": "ABCD-2345", "path": "/connect?code=ABCD-2345"}

        @app.post(f"{api}/auth/devices/collect")
        async def collect(body: dict, response: Response):
            assert body == {"device_code": "secret-code"}
            if self.allowed is None:
                response.status_code = 202
                return {}
            if not self.allowed:
                raise HTTPException(403, "Refused")
            return session()

        @app.post(f"{api}/auth/refresh")
        async def refresh(x_refresh_token: str = Header()):
            assert x_refresh_token == "renew"
            return session()

        @app.post(f"{api}/auth/logout", status_code=204)
        async def logout():
            pass

        @app.get(f"{api}/sync/utilities")
        async def utilities(authorization: str = Header("")):
            check(authorization)
            return [{"id": utility_id} for utility_id in self.utilities]

        @app.post(f"{api}/sync/utilities")
        async def register(body: dict, authorization: str = Header("")):
            check(authorization)
            self.utilities["u1"] = body["name"]
            return {"id": "u1", "token": "utility-token"}

        @app.delete(f"{api}/sync/utilities/{{utility_id}}", status_code=204)
        async def remove(utility_id: str):
            del self.utilities[utility_id]
            self.assignments.clear()
            await self._tell('{"type": "sync.revoked"}')

        @app.get(f"{api}/jobs")
        async def jobs(search: str = "", authorization: str = Header("")):
            check(authorization)
            return [self._job(j) for j, title in self.jobs.items() if search.lower() in title.lower()]

        @app.get(f"{api}/jobs/{{job_id}}")
        async def job(job_id: str):
            return self._job(job_id)

        @app.get(f"{api}/sync/video/assignments")
        async def assignments():
            return [{"id": a, "job_id": j} for a, j in self.assignments.items()]

        @app.post(f"{api}/sync/video/assignments")
        async def assign(body: dict):
            assignment_id = f"a-{body['job_id']}"
            self.assignments[assignment_id] = body["job_id"]
            await self._tell(self._snapshot(assignment_id))
            return {"id": assignment_id}

        @app.delete(f"{api}/sync/video/assignments/{{assignment_id}}", status_code=204)
        async def unassign(assignment_id: str):
            del self.assignments[assignment_id]
            await self._tell(json.dumps({"type": "video.unassign", "payload": {"assignment_id": assignment_id}}))

        @app.websocket(f"{api}/ws/sync-utilities")
        async def connection(ws: WebSocket, token: str):
            if token != "utility-token" or not self.utilities:
                await ws.close(1008)
                return
            await ws.accept()
            self._sockets.append(ws)
            try:
                for assignment_id in self.assignments:
                    await ws.send_text(self._snapshot(assignment_id))
                while True:
                    message = await ws.receive_json()
                    if message["type"] == "sync.refresh":
                        for assignment_id in self.assignments:
                            await ws.send_text(self._snapshot(assignment_id))
                    elif message["type"] == "video.telemetry":
                        for device in message["payload"]["devices"]:
                            self.telemetry[device["identifier"]] = device
                            self.changes += device["streaming"]
            except (WebSocketDisconnect, asyncio.CancelledError):
                self._sockets.remove(ws)

        return app

    def _job(self, job_id: str) -> dict:
        return {"id": job_id, "title": self.jobs[job_id], "venue_name": "Town Hall", "start_date": "2027-01-15"}
