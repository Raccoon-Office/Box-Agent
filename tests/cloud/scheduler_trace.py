"""Opt-in test process wrapper. Record only synthetic turn IDs, timings and transaction sites."""
import asyncio
import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from contextlib import aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path

MODULE = "tests.cloud.scheduler_trace"


def command(args, env, path):
    env["SCHEDULER_TRACE_FILE"] = str(path)
    return tuple(MODULE if value == "box_agent.cloud" else value for value in args)


def main():
    from box_agent.cloud import relay
    from box_agent.cloud.__main__ import main as run_service
    from box_agent.cloud.context import AssistantContextBuilder, ContextClient
    from box_agent.cloud.database import Database, SessionStore, Tx
    from box_agent.cloud.runtime import AgentRuntime
    from box_agent.cloud.transport import EventSource
    from box_agent.cloud.worker import Worker
    from box_agent.llm.llm_wrapper import LLMClient

    path = os.environ["SCHEDULER_TRACE_FILE"]
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)

    def record(kind, tag, value=None):
        os.write(fd, (json.dumps([time.perf_counter(), kind, tag, value]) + "\n").encode())

    spawn = asyncio.create_subprocess_exec

    async def child(*args, **kwargs):
        if "box_agent.cloud" in args:
            args = command(args, kwargs["env"], path)
        return await spawn(*args, **kwargs)

    original_tx, execute = Database.tx, Tx.execute

    def counted(tx, sql, *args):
        tx.statements += 1
        return execute(tx, sql, *args)

    @contextmanager
    def transaction(db, *, single=False):
        f = sys._getframe(1)
        while f and (f.f_code.co_name in ("owned", "snapshot", "__enter__") or
                     f.f_globals.get("__name__") == "contextlib"):
            f = f.f_back
        site = f.f_globals["__name__"].split(".")[-1] + "." + f.f_code.co_name
        if f.f_code.co_name == "emit_many":
            site += "." + f.f_locals["outputs"][0][0]
        if site == "database.reserve":
            site += ".target" if f.f_locals.get("sid") else ".global"
        del f
        with original_tx(db, single=single) as tx:
            tx.statements = 0
            yield tx
        if tx.statements:
            record("tx", site, tx.statements if single else 1)

    admit, start, finish, publish = relay.admit, Database.start, Database.finish, EventSource._publish
    build, open_session = AssistantContextBuilder.build, AgentRuntime.open_session
    commit, generate = SessionStore.commit, ContextClient.generate_stream
    estimate = LLMClient.estimate_text_tokens
    counting = ContextVar("counting", default=None)
    active = {}

    async def context(builder, executor):
        result = await build(builder, executor)
        record("context", executor.batch.events[0]["eventId"])
        return result

    @asynccontextmanager
    async def session(runtime, executor, ctx):
        async with open_session(runtime, executor, ctx) as value:
            sid = executor.batch.lease.key
            active[sid] = executor.batch.events[0]["eventId"]
            record("opened", active[sid])
            token = counting.set([0.0, 0.0, set()])
            try:
                yield value
            finally:
                counting.reset(token)
                active.pop(sid, None)

    def committed(store, start, events):
        eid = active.get(store.lease.key)
        before = time.perf_counter()
        result = commit(store, start, events)
        if eid:
            record("log", eid, [events[0]["type"], time.perf_counter() - before])
        return result

    def measured(client, text):
        stats = counting.get()
        if stats is None:
            return estimate(client, text)
        before = time.thread_time()
        result = estimate(client, text)
        cpu = time.thread_time() - before
        stats[0] += cpu
        if text in stats[2]:
            stats[1] += cpu
        else:
            stats[2].add(text)
        return result

    async def generating(client, **kwargs):
        for eid in client.context.input_ids:
            record("generating", eid)
            if (stats := counting.get()) is not None:
                record("estimate", eid, stats[:2])
        async with aclosing(generate(client, **kwargs)) as stream:
            async for chunk in stream:
                yield chunk

    def received(db, scope, entries):
        result = admit(db, scope, entries)
        for _, event in entries:
            record("admitted", event["eventId"])
        return result

    def started(db, *args, **kwargs):
        batch = start(db, *args, **kwargs)
        if batch:
            record("started", batch.events[0]["eventId"], bool(kwargs.get("continuing")))
        return batch

    def finished(db, batch, *args, **kwargs):
        result = finish(db, batch, *args, **kwargs)
        record("finished", batch.events[0]["eventId"])
        return result

    async def published(bus, events, **kwargs):
        accepted = await publish(bus, events, **kwargs)
        for event in accepted:
            if "result" in event["packet"]:
                record("published", event["packet"]["id"])
        return accepted

    serve, to_thread = Worker.serve, asyncio.to_thread

    async def serving(worker, *args, **kwargs):
        loop = asyncio.get_running_loop()
        role = "runner" if worker.runtime else "relay"

        def sample(deadline):
            nonlocal timer
            now = loop.time()
            record("lag", role, max(0, now - deadline))
            timer = loop.call_at(now + .02, sample, now + .02)

        at = loop.time() + .02
        timer = loop.call_at(at, sample, at)
        try:
            return await serve(worker, *args, **kwargs)
        finally:
            timer.cancel()

    async def threaded(fn, /, *args, **kwargs):
        # Separate pool wait, blocking wall time and thread CPU. A DB call's
        # entire wall time cannot be attributed to the Python scheduler.
        target = getattr(fn, "__func__", fn)
        if target not in (Database.reserve, Database.bind_log, started, received, Database.mark_sent,
                          Database.claim_outputs, Database.release):
            return await to_thread(fn, *args, **kwargs)
        submitted = time.perf_counter()

        def execute_in_pool():
            begin = time.perf_counter()
            cpu = time.thread_time()
            result = fn(*args, **kwargs)
            end = time.perf_counter()
            label = target.__name__
            if (target in (Database.reserve, started) and not result
                    or target is Database.claim_outputs and not result[1]):
                label += "_empty"
            record("pool", label, [begin - submitted, end - begin, time.thread_time() - cpu])
            return result

        return await to_thread(execute_in_pool)

    Worker.serve, asyncio.to_thread = serving, threaded
    asyncio.create_subprocess_exec = child
    Database.tx, Tx.execute = transaction, counted
    SessionStore.commit, ContextClient.generate_stream = committed, generating
    LLMClient.estimate_text_tokens = measured
    AssistantContextBuilder.build, AgentRuntime.open_session = context, session
    relay.admit, Database.start, Database.finish, EventSource._publish = received, started, finished, published
    run_service()


def summarize(path: Path, start, stop, sent, done, models, gate_open, width=8):
    """Count completed service transactions only. Track work beyond the last client ACK separately."""
    marks = defaultdict(dict)
    counters = Counter()
    late = Counter()
    scheduler = defaultdict(list)
    for line in path.read_text().splitlines():
        if not line.endswith("]"):
            continue
        stamp, kind, tag, value = json.loads(line)
        if not start <= stamp <= stop + .35:
            continue
        if kind == "lag" and stamp <= stop:
            scheduler[tag + "_lag"].append(value * 1000)
        elif kind == "pool" and stamp <= stop:
            for field, seconds in zip(("wait", "wall", "cpu"), value):
                scheduler[f"{tag}_{field}"].append(seconds * 1000)
        elif kind == "tx":
            (late if stamp > stop else counters)[tag] += value
        elif kind == "log" and tag in sent:
            marks[tag].setdefault("logs", []).append((stamp, *value))
        elif kind == "estimate" and tag in sent:
            marks[tag].setdefault("estimate", value)
        elif tag in sent:
            marks[tag].setdefault(kind, stamp)
            if kind == "started":
                marks[tag]["reuse"] = value
    timings = defaultdict(lambda: defaultdict(list))
    slow = set(sorted(done, key=done.get, reverse=True)[:math.ceil(len(done) * .05)])
    for eid, t0 in sent.items():
        m = marks[eid]
        model = models[eid]
        ack = t0 + done[eid]
        group = "second" if eid.startswith("overlap-1-") else "first"
        open_at = max(model, gate_open.get(eid, 0))
        intervals = dict(input=m["admitted"] - t0, queue=m["started"] - m["admitted"],
                         context=m["context"] - m["started"], session=m["opened"] - m["context"],
                         prepare=model - m["opened"], gate=open_at - model, settle=m["finished"] - open_at,
                         publish=m["published"] - m["finished"], peer=ack - m["published"], terminal=ack - t0)
        # Another thread can observe a commit just before its marker is written.
        # These components subdivide 'prepare'. Do not add them to it again.
        commits = [(name, duration) for stamp, name, duration in m.get("logs", ()) if stamp <= model]
        for i, (name, duration) in enumerate(commits):
            intervals[f"prepare_log_{i}_{name}"] = duration
        intervals["prepare_logs"] = sum(duration for _, duration in commits)
        intervals["prepare_provider"] = model - m["generating"]
        intervals["prepare_other"] = m["generating"] - m["opened"] - intervals["prepare_logs"]
        if "estimate" in m:
            intervals["estimate_cpu"], intervals["repeat_estimate_cpu"] = m["estimate"]
        for key, seconds in intervals.items():
            timings[group][key].append(seconds * 1000)
            if eid in slow:
                timings["slow"][key].append(seconds * 1000)
        wave = "initial" if int(eid.rsplit("-", 1)[1]) < width else "warm"
        timings[group][wave].append((ack - t0) * 1000)
        if group == "second":
            previous = marks[eid.replace("overlap-1-", "overlap-0-", 1)]
            timings[group]["admit_after_finish"].append(float(m["admitted"] > previous["finished"]))
            timings[group]["reused" if m["reuse"] else "reacquired"].append((ack - t0) * 1000)

    def stats(values):
        return [len(values), round(sum(values) / len(values), 2),
                round(sorted(values)[math.ceil(.95 * len(values)) - 1], 2)]

    return dict(tx=counters, tail=late, scheduler={k: stats(v) for k, v in scheduler.items()},
                timings={group: {key: stats(v) for key, v in fields.items()} for group, fields in timings.items()})


if __name__ == "__main__":
    main()
