"""Run the opt-in cloud worker with python -m box_agent.cloud."""
from __future__ import annotations

import asyncio
import gc
import logging
import os
import signal
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from importlib import import_module
from urllib.parse import urlsplit

from ..config import LLMConfig
from .application import AssistantApplication, AssistantProfile
from .backend import BackendClient
from .context import AssistantContextBuilder
from .database import Database
from .models import hosted_gateway, model_client
from .runtime import AgentRuntime, cloud_config
from .supervisor import RunnerPool, layout, process_budget
from .transport import BIND_SECONDS
from .worker import DEFAULT_CONCURRENCY, Worker


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    backend_url: str
    token: str = field(repr=False)
    llm: LLMConfig = field(repr=False)
    gateway_url: str = ""
    concurrency: int = DEFAULT_CONCURRENCY
    lease_seconds: int = 30
    drain_seconds: int = 30
    port: int = 8080
    memory_enabled: bool = True
    pool_size: int = 3
    bind: str = "0.0.0.0"
    model_auth: str = "key"
    mongo_uri: str = field(default="", repr=False)
    mongo_database: str = ""
    mongo_pool: int = 8
    import_sql: bool = False
    compact_interval: int = 0
    compact_min_events: int = 2000
    gc_grace: int = 86400
    compact_mode: str = "preview"
    collect_retired: bool = False
    cold_read_seconds: int = 120
    grant_slots: int = 1
    tenant_concurrency: int = 0

    @classmethod
    def load(cls) -> Settings:
        def get(name: str, default: str = "") -> str:
            result = os.environ.get("BOX_CLOUD_" + name, default).strip()
            if not result:
                raise ValueError("missing BOX_CLOUD_" + name)
            return result

        def number(name: str, default: int, high: int) -> int:
            n = int(get(name, str(default)))
            if not 1 <= n <= high:
                raise ValueError("invalid BOX_CLOUD_" + name)
            return n

        db = get("DATABASE_URL")
        if urlsplit(db).scheme not in ("postgresql", "postgres"):
            raise ValueError("expected PostgreSQL URL")
        gateway = os.environ.get("BOX_CLOUD_GATEWAY_URL", "").strip()
        if gateway:
            target = urlsplit(gateway)
            if (not target.hostname or target.username is not None or target.fragment or target.query
                    or not (target.scheme == "wss" or target.scheme == "ws"
                            and target.hostname in ("127.0.0.1", "::1", "localhost"))):
                raise ValueError("invalid BOX_CLOUD_GATEWAY_URL, require WSS or loopback")
        backend, base = get("BACKEND_URL"), get("MODEL_URL")
        for url in (backend, base):
            parsed = urlsplit(url)
            if not parsed.hostname or parsed.scheme not in ("http", "https") or parsed.username:
                raise ValueError("invalid service URL")
        provider = get("PROVIDER", "openai")
        if provider not in ("openai", "anthropic"):
            raise ValueError("invalid BOX_CLOUD_PROVIDER")
        auth = get("MODEL_AUTH", "2c" if hosted_gateway(base) else "key")
        if auth not in ("key", "2c"):
            raise ValueError("invalid BOX_CLOUD_MODEL_AUTH")
        if auth == "2c":
            if provider != "openai" or not hosted_gateway(base):
                raise ValueError("expected hosted LiteLLM gateway")
            if urlsplit(backend).scheme != "https" and urlsplit(backend).hostname not in ("127.0.0.1", "::1"):
                raise ValueError("model authorization requires TLS or loopback")
        model = LLMConfig(api_base=base, api_key=get("MODEL_KEY") if auth == "key" else "",
                          model=get("MODEL"), provider=provider)
        log_backend = get("LOG_BACKEND", "mongo")
        if log_backend not in ("mongo", "sql"):
            raise ValueError("invalid BOX_CLOUD_LOG_BACKEND")
        uri = database = ""
        if log_backend == "mongo":
            uri, database = get("MONGO_URI"), get("MONGO_DATABASE")
            if urlsplit(uri).scheme not in ("mongodb", "mongodb+srv") or database in ("admin", "local", "config"):
                raise ValueError("expected a dedicated MongoDB session log database")
        interval = int(get("LOG_COMPACT_INTERVAL", "0"))
        if interval < 0:
            raise ValueError("invalid BOX_CLOUD_LOG_COMPACT_INTERVAL")
        mode = get("LOG_COMPACT_MODE", "preview")
        if mode not in ("preview", "apply"):
            raise ValueError("invalid BOX_CLOUD_LOG_COMPACT_MODE")
        gc = get("LOG_GC", "off")
        migration = get("LOG_IMPORT_SQL", "off")
        if migration not in ("off", "on") or (migration == "on" and not uri):
            raise ValueError("invalid BOX_CLOUD_LOG_IMPORT_SQL")
        if gc not in ("off", "on") or (gc == "on" and (mode != "apply" or not interval or not uri)):
            raise ValueError("invalid BOX_CLOUD_LOG_GC")
        grant_slots = int(get("GRANT_SLOTS", "1"))
        tenant_limit = int(get("TENANT_CONCURRENCY", "0"))
        if not 0 <= grant_slots <= 64 or not 0 <= tenant_limit <= 512:
            raise ValueError("invalid BOX_CLOUD_GRANT_SLOTS or BOX_CLOUD_TENANT_CONCURRENCY")
        return cls(db, backend, get("SERVICE_TOKEN"), model, gateway,
                   number("CONCURRENCY", DEFAULT_CONCURRENCY, 512), number("LEASE_SECONDS", 30, 3600),
                   number("DRAIN_SECONDS", 30, 600), number("PORT", 8080, 65535),
                   get("MEMORY", "on").lower() == "on", number("DB_POOL_SIZE", 3, 128), get("BIND", "0.0.0.0"), auth,
                   mongo_uri=uri, mongo_database=database, mongo_pool=number("MONGO_POOL_SIZE", 8, 128),
                   import_sql=migration == "on", compact_interval=interval,
                   compact_min_events=number("LOG_COMPACT_MIN_EVENTS", 2000, 1000000),
                   gc_grace=number("LOG_GC_GRACE_SECONDS", 86400, 31536000),
                   compact_mode=mode, collect_retired=gc == "on",
                   cold_read_seconds=number("LOG_COLD_READ_SECONDS", 120, 3600),
                   grant_slots=grant_slots, tenant_concurrency=tenant_limit)


async def serve(settings: Settings, *, internal: bool = False) -> None:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopping.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stopping.set))
    pool = None
    if not internal:
        slots = layout(settings.concurrency, settings.grant_slots, settings.tenant_concurrency, process_budget())
        if len(slots) > 1:
            pool = RunnerPool(slots)
    async with AsyncExitStack() as resources:
        mongo = None
        if settings.mongo_uri:
            from .mongo_log import MongoLog

            mongo = await asyncio.to_thread(MongoLog, settings.mongo_uri, settings.mongo_database,
                                            pool_size=1 if pool else settings.mongo_pool)
            resources.push_async_callback(asyncio.to_thread, mongo.close)
        db = await asyncio.to_thread(Database, settings.database_url, settings.pool_size, mongo=mongo,
                                     import_sql=settings.import_sql, compact_interval=settings.compact_interval,
                                     compact_min_events=settings.compact_min_events, gc_grace=settings.gc_grace,
                                     compact_mode=settings.compact_mode, collect_retired=settings.collect_retired,
                                     cold_read_seconds=settings.cold_read_seconds)
        resources.push_async_callback(asyncio.to_thread, db.close)
        application = None
        if not pool:
            api = BackendClient(db, settings.backend_url, settings.token)
            resources.push_async_callback(api.close)
            llm = None
            if settings.model_auth == "key":
                llm = model_client(settings.llm)
                resources.push_async_callback(llm.aclose)
            contexts = AssistantContextBuilder(memory_enabled=settings.memory_enabled)
            runtime = AgentRuntime(db, llm, cloud_config(settings.llm), AssistantProfile(contexts))
            application = AssistantApplication(api, runtime)
        worker = Worker(application, gateway_db=db, lease_seconds=min(settings.lease_seconds, BIND_SECONDS),
                        grant_slots=settings.grant_slots, tenant_concurrency=settings.tenant_concurrency,
                        concurrency=settings.concurrency, drain_seconds=settings.drain_seconds)
        worker.stopping = stopping
        if internal:
            await worker.serve_runner()
        else:
            from .server import serve_http

            await serve_http(worker, settings, pool)


def main() -> None:
    os.environ["BOX_AGENT_RUNTIME_LOCATION"] = "cloud"
    logging.basicConfig(level=logging.WARNING)
    internal = sys.argv[1:] == ["--internal-runner"]
    if internal:
        sys.stdout = sys.stderr
    settings = Settings.load()
    if internal:
        # Only the dedicated runner process, before creating the event loop,
        # clients or sessions. Keep the imported module graph out of recurring
        # full collections. All request objects still follow normal GC rules.
        # These clients normally load their SDK lazily. Import just the
        # configured modules, without instantiating clients or reading user data.
        import_module("psycopg_pool")
        if settings.mongo_uri:
            import_module("pymongo")
        if settings.llm.provider == "anthropic":
            import_module("box_agent.llm.anthropic_client")
        else:
            import_module("box_agent.llm.openai_client")
            import_module("openai.resources.chat.completions")
        gc.collect()
        gc.freeze()
    asyncio.run(serve(settings, internal=internal))


if __name__ == "__main__":
    main()
