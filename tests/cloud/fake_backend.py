"""Unit-test peers for ACP device traffic and HTTP supporting services."""
import asyncio
import inspect
import json

import httpx
from acp.schema import RequestPermissionResponse

from box_agent.cloud.backend import BackendClient, BackendError
from box_agent.cloud.contracts import checked
from box_agent.device_delegation import DeviceDelegations


class FakeBackend(BackendClient):
    def __init__(self, db, callback):
        super().__init__(db, "https://backend.invalid", "test", transport=httpx.MockTransport(self._service))
        self.callback = callback
        self.receipts = {}
        self.recoveries = []

    async def _service(self, request):
        assert request.headers["Authorization"] == "Bearer test"
        op = checked("operation", json.loads(request.content))
        result = self.callback(op)
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json=dict(schemaVersion=1, scope=op["scope"],
                                             operationId=op["operationId"], result=result))

    def acp(self, batch):
        return FakeConnection(self, batch)


class FakeConnection:
    def __init__(self, backend, batch):
        self.backend = backend
        self.batch = batch

    def prepare(self, tx, payload):
        # These unit tests dispatch in process. Transport tests cover the durable outbox.
        pass

    async def ext_method(self, method, payload):
        assert method == "device/request"
        assert payload["version"] == 1
        assert payload["sessionId"] == self.batch.lease.scope.session_id
        assert payload["operationId"]
        # Present the same observations to unit assertions across the two peers.
        params = dict(payload["args"])
        if "deviceId" in payload:
            params["deviceId"] = payload["deviceId"]
        action = payload["operation"]
        op = dict(method="device.list" if action == "list" else action, params=params,
                  operationId=payload["operationId"], runId=self.batch.run_id)
        deadline = DeviceDelegations.dispatch_deadline()
        if deadline is not None:
            op["remaining"] = deadline - asyncio.get_running_loop().time()
        result = self.backend.callback(op)
        return await result if inspect.isawaitable(result) else result

    async def recover(self, operation_id):
        self.backend.recoveries.append(operation_id)
        key = (self.batch.lease.key, operation_id)
        if key not in self.backend.receipts:
            raise BackendError("outcome_unknown", uncertain=True)
        return self.backend.receipts[key]

    async def await_existing(self, operation_id):
        return await self.recover(operation_id)

    async def request_permission(self, **kwargs):
        return RequestPermissionResponse.model_validate({"outcome": {"outcome": "cancelled"}})
