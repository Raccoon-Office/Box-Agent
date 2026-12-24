from uuid import uuid4

import pytest

from box_agent.cloud.contracts import Scope
from cloud_db import LocalDatabase as Database


@pytest.fixture
def db(tmp_path):
    store = Database(str(tmp_path / "assistant.db"))
    yield store
    store.close()


@pytest.fixture
def scope():
    return Scope(uuid4().hex, "user", "workspace", "main")


@pytest.fixture
def enqueue(db, scope):
    counter = 0

    def insert(kind="user.message", *, eid=None, target=scope, **data):
        nonlocal counter
        counter += 1
        event = dict(schemaVersion=1, scope=target.wire(), eventId=eid or uuid4().hex,
                     type=kind, payload=data or {"text": "hello"})
        db.accept(target, [(f"{counter:020d}", event)])
        return event

    return insert


@pytest.fixture
def batch(db, enqueue):
    enqueue()
    return db.start(db.claim("worker", 60), 5)


def directory():
    return {"devices": [
        {"deviceId": device, "deviceName": name, "online": online, "autoStartOnDispatch": not online,
         "deviceVersion": "mock-1", "authorization": {"execute": True},
         "capabilities": ["session.execute", "session.history", "session.start.title", "session.artifacts",
                          "input.respond"]}
        for device, name, online in (("managed-01", "云沙盒", False), ("d1", "办公电脑", True))
    ]}
