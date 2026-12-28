"""One-shot QuickJS process. Only JSON crosses the host boundary."""

import asyncio
import json
import os
import threading
from typing import BinaryIO

import quickjs_rs as js


# Start a call when its Promise is consumed. In particular, a forgotten write
# must not run just because the script awaits an unrelated read.
_PROGRAM = r"""
await (async (invoke, log, finish, names, source) => {
    delete globalThis.__invoke;
    delete globalThis.__log;
    delete globalThis.__finish;
    const {stringify, parse, rawJSON} = JSON;
    // The parsed Number may already be rounded. Read integer tokens from the original JSON.
    const decode = text => parse(text, (_, value, context) =>
        typeof value === 'number' && !Number.isSafeInteger(value) && /^-?\d+$/.test(context.source)
            ? BigInt(context.source) : value);
    class UnsafeIntegerError extends RangeError {}
    const encode = data => stringify(data, (_, value) => {
        if (typeof value === 'bigint') return rawJSON(String(value));
        if (value instanceof Number) value = value.valueOf();
        if (Number.isInteger(value) && !Number.isSafeInteger(value)) {
            throw new UnsafeIntegerError("Unsafe integer Number. Use a BigInt literal like 9007199254740993n " +
                                         "or BigInt('9007199254740993') from the original digits.");
        }
        return value;
    });
    const format = value => {
        if (typeof value === 'string') return value;
        try {
            if (value instanceof Error) return value.name + ': ' + value.message;
            const json = encode(value);
            if (json !== undefined) return json;
        } catch (error) {
            if (error instanceof UnsafeIntegerError) throw error;
        }
        try { return String(value); } catch { return '[unprintable]'; }
    };
    const printLine = (...args) => log(args.map(format).join(' ') + '\n');
    globalThis.console = Object.freeze({log: printLine, info: printLine, warn: printLine, error: printLine});
    let unused = 0, finished = false;
    class ToolPromise extends Promise {
        static get [Symbol.species]() { return Promise; }
        #start;
        constructor(name, args) {
            let run;
            super((resolve, reject) => {
                run = async () => {
                    if (finished) return reject(Error("Script has ended"));
                    unused--;
                    try { resolve(decode(await invoke(name, encode(args)))); }
                    catch (error) { reject(error); }
                };
            });
            unused++;
            this.#start = run;
        }
        then(ok, fail) {
            const start = this.#start;
            this.#start = null;
            if (start) start();
            return super.then(ok, fail);
        }
    }
    const tools = Object.create(null);
    for (const name of names) tools[name] = (...args) => new ToolPromise(name, args);
    globalThis.tools = Object.freeze(tools);
    const AsyncFunction = (async () => {}).constructor;
    const hint = "Missing await: use await tools.name({...}) or await Promise.all([...]).";
    let result;
    try {
        result = await new AsyncFunction('"use strict";\n' + source)();
    } catch (e) {
        if (e instanceof TypeError && e.message === "not a function") {
            // QuickJS points at the method name. AsyncFunction adds two lines
            // before the body and the strict-mode directive adds one more.
            const site = /<input>:(\d+):(\d+)/.exec(e.stack?.split('\n')[0]);
            if (site) {
                const line = source.split('\n')[site[1] - 4] ?? '';
                const col = site[2] - 1;
                const call = line.slice(col);
                const method = /(?:^|[^\w$.])tools\s*\??\.\s*$/.test(line.slice(0, col))
                    ? /^([\w$]+)\s*\(/.exec(call)
                    : /^tools\s*\[\s*["']([\w$]+)["']\s*\]\s*\(/.exec(call);
                if (method && !(method[1] in tools)) {
                    throw Error("CHILD_TOOL_UNAVAILABLE: Changing arguments cannot enable this tool.");
                }
            }
            if (unused) throw TypeError(e.message + '. ' + hint);
        }
        throw e;
    } finally {
        finished = true;
        finish();
    }
    if (unused) throw Error(hint);
    if (result === undefined) return '';
    const output = typeof result === 'string' ? result : encode(result);
    if (output === undefined) throw TypeError('Return a JSON-serializable value.');
    return output;
})(__invoke, __log, __finish, %s, %s)
"""


def send(*items: object) -> None:
    _output.write(json.dumps(items, ensure_ascii=False).encode() + b"\n")
    _output.flush()


async def evaluate(names: list[str], code: str, timeout: int, replies: BinaryIO) -> str:
    loop = asyncio.get_running_loop()
    pending: dict[int, asyncio.Future] = {}
    sequence = 0
    finished = False
    disconnected = False

    def finish() -> None:
        # A caught Promise.all rejection or a race can leave subscribed calls.
        # Release QuickJS's TaskGroup. The parent owns the actual tool tasks.
        nonlocal finished
        finished = True
        for future in pending.values():
            future.cancel()

    def deliver(line: bytes) -> None:
        nonlocal disconnected
        if finished or disconnected:
            return
        try:
            if not line:
                raise EOFError
            key, error, value = json.loads(line)
            future = pending.pop(key)
        except (EOFError, KeyError, ValueError, TypeError):
            disconnected = True
            for waiter in pending.values():
                if not waiter.done():
                    waiter.set_exception(EOFError("Host reply channel closed"))
        else:
            if not future.done():
                future.set_result((error, value))

    def receive() -> None:
        # The one-shot worker can exit while the parent still holds stdin open.
        # Use a private buffer so interpreter shutdown never waits for its lock.
        while not finished and not disconnected:
            try:
                line = replies.readline()
            except OSError:
                line = b""
            try:
                loop.call_soon_threadsafe(deliver, line)
            except RuntimeError:  # The event loop closed while reading.
                return
            if not line:
                return

    async def invoke(name: str, payload: str) -> str:
        nonlocal sequence
        if finished:
            raise asyncio.CancelledError
        if disconnected:
            raise EOFError("Host reply channel closed")
        sequence += 1
        future = loop.create_future()
        pending[sequence] = future
        send("call", sequence, name, payload)
        if sequence == 1:
            threading.Thread(target=receive, daemon=True).start()
        error, value = await future
        if error:
            raise js.JSError(error, value)
        return value

    with js.Runtime(memory_limit=64 * 1024 * 1024) as runtime, runtime.new_context() as ctx:
        ctx.register("__log", lambda text: send("log", text))
        ctx.register("__invoke", invoke)
        ctx.register("__finish", finish)
        try:
            return await ctx.eval_async(_PROGRAM % (json.dumps(names), json.dumps(code)), timeout=timeout)
        finally:
            finish()


async def main() -> None:
    replies = open(0, "rb", closefd=False)
    try:
        result = await evaluate(*json.loads(replies.readline()), replies)
    except js.TimeoutError:
        send("error", "run_code timed out")
    except Exception as exc:
        send("error", f"{type(exc).__name__}: {exc}")
    else:
        send("done", result)


if __name__ == "__main__":
    # WASI inherits fd 1. Reserve a separate descriptor for protocol frames.
    with os.fdopen(os.dup(1), "wb") as _output, open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        asyncio.run(main())
