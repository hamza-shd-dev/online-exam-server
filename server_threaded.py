"""
server_threaded.py - V1: THREAD-PER-CONNECTION exam server.

HOW IT WORKS
    main thread:   loop { conn = accept(); start a new thread for conn }
    each thread:   loop { read message; process; write reply }   (blocking calls)

    +-----------+   accept()   +----------+  thread 1 -> student S0001
    | listening |------------->| new conn |  thread 2 -> student S0002
    |  socket   |              +----------+  ...
    +-----------+                            thread 2000 -> student S2000

PROS: very easy to read. Each student's conversation is a simple top-to-bottom
      loop, and blocking calls (recv, waiting for the DB commit) only block that
      student's thread.
CONS: one OS thread per student. Each thread has its own stack (we ask for 512 KB
      of address space), so 2,000 students means 2,000 threads. That costs memory,
      plus context switches and GIL contention as the count grows. A slow client
      ties up a whole thread. This is what experiment E1 measures.

Run:  python server_threaded.py --port 9000
      python server_threaded.py --port 9000 --new-exam 1 --exam-minutes 30
"""

import logging
import queue
import socket
import threading
import time

import protocol as P
from config import parse_args
from server_common import (configure_connection, describe, improve_timer_resolution, lingering_close,
                           make_listen_socket, setup_logging)
from service import ConnInfo, ExamService, Pending

log = logging.getLogger("threaded")
STORE_WAIT_TIMEOUT = 30.0     # never wait forever for the disk


class ThreadedServer:
    """V1 server: the main thread accepts connections, each student gets its own thread."""
    model = "threaded"

    def __init__(self, config):
        """Create the shared ExamService and the helper thread that rejects connections."""
        self.config = config
        self.service = ExamService(config)
        self.metrics = self.service.metrics
        self.listen_sock = None
        self.port = None
        self.running = False
        self.accept_thread = None
        # Rejected sockets are handed to ONE helper thread so the accept loop never waits on them.
        self.reject_queue = queue.Queue(maxsize=2000)
        threading.Thread(target=self._rejector, name="rejector", daemon=True).start()

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        """Open the listening socket and start the metrics reporter; returns the port."""
        self.listen_sock = make_listen_socket(self.config)
        self.port = self.listen_sock.getsockname()[1]
        # accept() wakes up every second so Ctrl+C / stop() is noticed (needed on Windows)
        self.listen_sock.settimeout(1.0)
        self.running = True
        path = self.metrics.start_reporter(self.config.metrics_dir, self.model, self.config.metrics_tag,
                                           self.config.metrics_interval, self.gauges)
        log.info("metrics -> %s", path)
        return self.port

    def start_background(self):
        """Used by tests: run the accept loop in a background thread."""
        port = self.start()
        self.accept_thread = threading.Thread(target=self.serve_forever, name="acceptor", daemon=True)
        self.accept_thread.start()
        return port

    def stop(self):
        """Stop accepting, close the listening socket and the database."""
        self.running = False
        if self.listen_sock:
            self.listen_sock.close()
        if self.accept_thread:
            self.accept_thread.join(timeout=5)
        self.service.close()

    def gauges(self):
        """Current numbers for the metrics CSV (connections, queue, thread count)."""
        values = self.service.gauges()
        values["threads"] = threading.active_count()
        return values

    # ------------------------------------------------------------------ accept loop
    def serve_forever(self):
        """Accept loop: take each new connection off the accept queue and start a thread for it."""
        while self.running:
            try:
                client_sock, (ip, port) = self.listen_sock.accept()   # takes one conn off the accept queue
            except socket.timeout:
                continue
            except OSError as exc:
                if not self.running:
                    break
                # e.g. EMFILE "too many open files": back off briefly instead of spinning
                log.warning("accept failed: %s", exc)
                time.sleep(0.05)
                continue
            self.metrics.inc("accepted")

            ok, reason = self.service.connections.try_open(ip)
            if not ok:
                self.reject(client_sock, reason)
                continue
            worker = threading.Thread(target=self.handle_connection, args=(client_sock, ip, port), daemon=True)
            try:
                worker.start()
            except RuntimeError:                       # the OS refused to create another thread
                self.service.connections.close(ip, False)
                self.reject(client_sock, "server cannot create more threads")

    def reject(self, sock, reason):
        """Graceful rejection: tell the client WHY and WHEN to retry, then close (done by the rejector thread)."""
        self.metrics.inc("rejected_connections")
        try:
            self.reject_queue.put_nowait((sock, reason))
        except queue.Full:                       # under a flood: just drop it
            sock.close()

    def _rejector(self):
        """Helper thread: send BUSY to rejected sockets and close them politely."""
        while True:
            sock, reason = self.reject_queue.get()
            try:
                sock.settimeout(1.0)
                P.write_message(sock, self.service.busy_error() | {"message": reason}, 1.0)
            except OSError:
                pass
            lingering_close(sock)

    # ------------------------------------------------------------------ one connection
    def handle_connection(self, sock, ip, port):
        """Runs in the student's own thread: read a message, process it, send the reply, repeat."""
        config = self.config
        conn = ConnInfo(ip, port)
        configure_connection(sock, config)               # TCP_NODELAY, keep-alive
        try:
            while self.running:
                # Before login the client gets only login_timeout seconds in total.
                wait = config.idle_timeout
                if not conn.authenticated:
                    wait = min(wait, config.login_timeout - (time.monotonic() - conn.opened))
                    if wait <= 0:
                        raise P.IdleTimeout("no LOGIN/RESUME within login timeout")

                # Read one full message (blocks only this student's thread)
                msg = P.read_message(sock, idle_timeout=wait, read_timeout=config.read_timeout)
                started = time.perf_counter()
                # Process it (blocks until the disk commit if it was a SAVE/SUBMIT/new LOGIN)
                reply = self.run_request(msg, conn)
                # Send the reply, then record how long it took
                P.write_message(sock, reply, config.write_timeout)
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
            self.try_send(sock, P.make_error(P.E_TIMEOUT, str(exc)))
        except P.ReadTimeout as exc:
            self.metrics.inc("read_timeouts")             # slow / stuck client (slowloris defence)
            self.try_send(sock, P.make_error(P.E_TIMEOUT, str(exc)))
        except P.FrameTooLarge as exc:
            self.metrics.inc("protocol_errors")
            self.try_send(sock, P.make_error(P.E_TOO_LARGE, str(exc)))
        except P.ProtocolError as exc:
            # We cannot trust the byte stream any more (we may be in the middle of
            # garbage), so we report the error and close the connection.
            self.metrics.inc("protocol_errors")
            self.try_send(sock, P.make_error(P.E_BAD_REQUEST, str(exc)))
        except OSError as exc:                            # reset by peer, write timeout, ...
            log.debug("connection %s:%s error: %s", ip, port, exc)
        finally:
            # Always free this connection's slot in the limiter and close the socket.
            self.service.connections.close(ip, conn.authenticated)
            self.metrics.inc("closed")
            sock.close()

    def run_request(self, msg, conn):
        """Process one request; if it needs a database write, block this thread until the commit is done."""
        if not self.service.inflight.try_acquire():  # too many requests in progress -> fail fast with BUSY
            return self.service.busy_error(msg.get("req_id"))
        try:
            out = self.service.process(msg, conn)    # a reply dict, or Pending = 'wait for the disk first'
            while isinstance(out, Pending):          # a LOGIN can wait twice: password hash, then session commit
                try:
                    # BLOCK this thread until the writer thread has COMMITTED the data.
                    result = out.future.result(timeout=STORE_WAIT_TIMEOUT)
                except Exception as exc:
                    return self.service.store_failed_reply(msg, exc)
                out = out.finish(result)
            return out
        finally:
            self.service.inflight.release()

    @staticmethod
    def try_send(sock, message):
        """Best-effort send of a final error message; ignore failures (the client may be gone)."""
        try:
            P.write_message(sock, message, 1.0)
        except OSError:
            pass


def main():
    """Command-line entry point: parse settings, start the server, run until Ctrl+C."""
    config = parse_args("V1 thread-per-connection exam server")
    setup_logging(config.log_level)
    improve_timer_resolution()
    # Smaller thread stacks -> 2,000+ threads fit in memory more easily.
    threading.stack_size(512 * 1024)
    server = ThreadedServer(config)
    server.start()
    log.info(describe(config, "threaded"))
    log.info("exam ends in %.1f minutes (server clock)", server.service.sessions.remaining_ms() / 60000)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Ctrl+C: shutting down")
    finally:
        server.stop()


if __name__ == "__main__":
    main()
