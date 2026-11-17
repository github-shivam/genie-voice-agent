"""Slow questions must not use up the threads other requests need."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import anyio.to_thread
import httpx

from app import main
from app.schemas import ChatResponse

from .helpers import OWNER

ANSWER = ChatResponse(answer="a", spoken="s", grounded=False, sources=[])


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")


def test_open_streams_hold_no_default_executor_thread(monkeypatch):
    """With every default-executor thread taken (a t3.small has about 6), streams still finish."""

    def slow(question, context):
        time.sleep(0.3)  # long enough that the stream has to wait for the worker
        return ANSWER

    monkeypatch.setattr(main, "run_chat", slow)

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        blocker = loop.run_in_executor(None, release.wait, 10)  # takes the only default thread
        try:
            async with _client() as client:
                posts = [client.post("/api/chat/stream", json={"message": "hi"}) for _ in range(3)]
                return await asyncio.wait_for(asyncio.gather(*posts), 5)
        finally:
            release.set()
            await blocker

    for res in asyncio.run(scenario()):
        assert res.status_code == 200
        assert '"type": "done"' in res.text


def test_slow_questions_do_not_hold_up_sign_in(monkeypatch, accounts):
    """FastAPI runs every sync route and dependency on one shared set of threads (40 by default,
    2 here). Questions waiting on Bedrock must not take those threads from routes such as /me."""
    release = threading.Event()
    started = threading.Semaphore(0)

    def slow(question, context):
        started.release()
        release.wait(10)
        return ANSWER

    monkeypatch.setattr(main, "run_chat", slow)

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        async with _client() as client:
            signed_in = await client.post(
                "/api/auth/login",
                json={"username": OWNER["username"], "password": OWNER["password"]},
            )
            assert signed_in.status_code == 200
            chats = [
                asyncio.create_task(client.post("/api/chat", json={"message": "hi"}))
                for _ in range(3)
            ]
            try:
                for _ in chats:  # more questions at once than the shared threads
                    assert await asyncio.to_thread(started.acquire, True, 5), "a question never started"
                me = await asyncio.wait_for(client.get("/api/auth/me"), 2)
                assert me.status_code == 200
            finally:
                release.set()
            return await asyncio.wait_for(asyncio.gather(*chats), 5)

    for res in asyncio.run(scenario()):
        assert res.status_code == 200
        assert res.json()["answer"] == "a"
