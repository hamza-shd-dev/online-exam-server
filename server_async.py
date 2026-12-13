"""
server_async.py - V3: EVENT-DRIVEN exam server using asyncio.

HOW IT WORKS
    ONE thread runs an "event loop". The OS tells the loop which sockets are
    ready (epoll on Linux, IOCP "proactor" on Windows). Each connection is a
    *coroutine* (an `async def` function). When a coroutine reaches
    `await something_slow`, for example waiting for the next message or for the
    database commit, it PAUSES and the loop runs other coroutines in the meantime.

        event loop (1 thread)
          |-- coroutine for S0001: await read...      (paused, costs a few KB)
          |-- coroutine for S0002: processing SAVE    (running)
          |-- coroutine for S0003: await db commit... (paused)
          ...

PROS: a paused connection costs only a small Python object (a few KB) instead
      of a thread with its own stack. 2,000 idle students are cheap, with no
      context switches between threads.
CONS: everything runs on one thread, so CPU-heavy work (e.g. password hashing at
      login) blocks ALL connections while it runs. Code must never call a
      blocking function. That's why the database writes run on the store's writer
      thread, and we `await asyncio.wrap_future(future)` for the result.

The protocol logic is the SAME ExamService as the threaded server (service.py).

Run:  python server_async.py --port 9001
"""

import asyncio
import logging
import threading
import time

import protocol as P
from config import parse_args
from server_common import (configure_connection, describe, improve_timer_resolution, make_listen_socket,
                           setup_logging)
from service import ConnInfo, ExamService, Pending

log = logging.getLogger("async")
STORE_WAIT_TIMEOUT = 30.0


class AsyncServer:
    """V3 server: one event loop thread serves every student connection."""
    model = "async"

    def __init__(self, config):
        """Create the shared ExamService; the event loop starts later in start()."""
        self.config = config
        self.service = ExamService(config)
        self.metrics = self.service.metrics
        self.server = None
        self.port = None
        self.loop = None
        self.thread = None
        self.stopped = None

    def gauges(self):
        """Current numbers for the metrics CSV (connections, queue, threads, tasks)."""
        values = self.service.gauges()
        values["threads"] = threading.active_count()
        values["tasks"] = len(asyncio.all_tasks(self.loop)) if self.loop else 0
        return values

    # ------------------------------------------------------------------ lifecycle
    async def start(self):
        """Open the listening socket, start asyncio's server and the metrics reporter."""
        self.loop = asyncio.get_running_loop()
        self.stopped = asyncio.Event()
        listen_sock = make_listen_socket(self.config)
        # asyncio calls listen() again on this socket with its own backlog value, so pass ours too
        self.server = await asyncio.start_server(self.handle_connection, sock=listen_sock,
                                                 backlog=self.config.backlog)
        self.port = listen_sock.getsockname()[1]
        path = self.metrics.start_reporter(self.config.metrics_dir, self.model, self.config.metrics_tag,
                                           self.config.metrics_interval, self.gauges)
        log.info("metrics -> %s", path)
        return self.port

    async def serve_until_stopped(self):
        """Keep serving until stop() is called, then close the listening socket."""
        await self.stopped.wait()
        self.server.close()
        await self.server.wait_closed()

    def start_background(self):
        """Used by tests: run the event loop in a background thread, return the port."""
        ready = threading.Event()

        def runner():
            async def main():
                await self.start()
                ready.set()
                await self.serve_until_stopped()
            asyncio.run(main())

        self.thread = threading.Thread(target=runner, name="event-loop", daemon=True)
        self.thread.start()
        if not ready.wait(15):
            raise RuntimeError("async server did not start")
        return self.port

    def stop(self):
        """Stop the event loop (from another thread) and close the database cleanly."""
        if self.loop and self.stopped:
            self.loop.call_soon_threadsafe(self.stopped.set)
        if self.thread:
            self.thread.join(timeout=5)
        self.service.close()

    # ------------------------------------------------------------------ one connection
    async def handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """One coroutine per student: read a message, process it, send the reply, repeat until the connection ends."""
        config = self.config
        ip, port = writer.get_extra_info("peername")[:2]
        self.metrics.inc("accepted")

        # Step 1: may this connection open at all? (global cap + per-IP cap before login)
        ok, reason = self.service.connections.try_open(ip)
        if not ok:
            self.metrics.inc("rejected_connections")
            await self.try_send(writer, self.service.busy_error() | {"message": reason})
            # send FIN, then drain what the client already sent so close() does not become a RST
            # (otherwise the client may never read our BUSY reply; see server_common.lingering_close)
            try:
                if writer.can_write_eof():
                    writer.write_eof()
                await asyncio.wait_for(reader.read(65536), 0.5)
            except (OSError, asyncio.TimeoutError):
                pass
            await self.close_writer(writer)
            return

        # Step 2: set TCP options on this connection (TCP_NODELAY, keep-alive)
        sock = writer.get_extra_info("socket")
        if sock is not None:
            configure_connection(sock, config)
        conn = ConnInfo(ip, port)
        try:
            while True:
                # Step 3: how long may we wait for the next message? (shorter before login)
                wait = config.idle_timeout
                if not conn.authenticated:
                    wait = min(wait, config.login_timeout - (time.monotonic() - conn.opened))
                    if wait <= 0:
                        raise P.IdleTimeout("no LOGIN/RESUME within login timeout")

                # Step 4: read one full message (awaiting lets other students run meanwhile)
                msg = await P.read_message_async(reader, idle_timeout=wait, read_timeout=config.read_timeout)
                started = time.perf_counter()
                # Step 5: process it (waits for the disk commit if it was a SAVE/SUBMIT/new LOGIN)
                reply = await self.run_request(msg, conn)
                # Step 6: send the reply, then record how long it took
                await P.write_message_async(writer, reply, config.write_timeout)
                self.metrics.observe(msg["type"], (time.perf_counter() - started) * 1000)
                if reply.get("type") == P.ERROR:
                    self.metrics.inc("errors_sent")
                if msg.get("close"):
                    # Optional flag (experiment E4): the client asks the SERVER to close first,
                    # so we can compare where TIME_WAIT sockets pile up.
                    break

        except P.ConnectionClosed:
            pass                                          # normal: the client closed first
        except P.IdleTimeout as exc:                      # silent too long (dead peer / no heartbeat)
            self.metrics.inc("idle_timeouts")
            await self.try_send(writer, P.make_error(P.E_TIMEOUT, str(exc)))
        except P.ReadTimeout as exc:                      # started a message but never finished it (slowloris)
            self.metrics.inc("read_timeouts")
            await self.try_send(writer, P.make_error(P.E_TIMEOUT, str(exc)))
        except P.FrameTooLarge as exc:
            self.metrics.inc("protocol_errors")
            await self.try_send(writer, P.make_error(P.E_TOO_LARGE, str(exc)))
        except P.ProtocolError as exc:
            self.metrics.inc("protocol_errors")
            await self.try_send(writer, P.make_error(P.E_BAD_REQUEST, str(exc)))
        except (OSError, asyncio.TimeoutError) as exc:      # reset by peer, write timeout (slow reader)
            log.debug("connection %s:%s error: %r", ip, port, exc)
        finally:
            # Always free this connection's slot in the limiter and close the socket.
            self.service.connections.close(ip, conn.authenticated)
            self.metrics.inc("closed")
            await self.close_writer(writer)

    async def run_request(self, msg, conn):
        """Process one request; if it needs a database write, pause until the commit is done (other students keep running)."""
        if not self.service.inflight.try_acquire():  # too many requests in progress -> fail fast with BUSY
            return self.service.busy_error(msg.get("req_id"))
        try:
            out = self.service.process(msg, conn)    # a reply dict, or Pending = 'wait for the disk first'
            while isinstance(out, Pending):          # a LOGIN can wait twice: password hash, then session commit
                try:
                    # Pause THIS coroutine until the writer thread has committed; others keep running.
                    result = await asyncio.wait_for(asyncio.wrap_future(out.future), STORE_WAIT_TIMEOUT)
                except Exception as exc:
                    return self.service.store_failed_reply(msg, exc)
                out = out.finish(result)
            return out
        finally:
            self.service.inflight.release()

    @staticmethod
    async def try_send(writer, message):
        """Best-effort send of a final error message; ignore failures (the client may be gone)."""
        try:
            await P.write_message_async(writer, message, 1.0)
        except (OSError, asyncio.TimeoutError):
            pass

    @staticmethod
    async def close_writer(writer):
        """Close the connection and wait briefly for the close to finish."""
        try:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), 2.0)
        except (OSError, asyncio.TimeoutError):
            pass


def main():
    """Command-line entry point: parse settings, start the server, run until Ctrl+C."""
    config = parse_args("V3 event-driven (asyncio) exam server")
    setup_logging(config.log_level)
    improve_timer_resolution()
    server = AsyncServer(config)

    async def run():
        await server.start()
        log.info(describe(config, "async"))
        log.info("exam ends in %.1f minutes (server clock)", server.service.sessions.remaining_ms() / 60000)
        await server.serve_until_stopped()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.info("Ctrl+C: shutting down")
    finally:
        server.service.close()


if __name__ == "__main__":
    main()
