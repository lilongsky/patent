"""Request process isolation and cross-process model leases for OCR MCPs."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from mcp_workspace import reserve_staged_text, stage_text


class RequestDeadline:
    """One monotonic budget shared by worker, management, and publication."""

    def __init__(self, seconds=None, *, expires=None):
        self.expires = expires if expires is not None else time.monotonic() + seconds

    def remaining(self):
        remaining = self.expires - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("OCR request timed out")
        return remaining

    def check(self):
        self.remaining()

    @classmethod
    def from_worker_environment(cls):
        value = os.environ.get("PATENT_OCR_REQUEST_DEADLINE")
        return cls(expires=float(value)) if value else None


def _process_table() -> dict[int, tuple[int, int, str]]:
    result = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,pgid=,stat="],
        capture_output=True, text=True, check=True, timeout=2,
    )
    return {int(p): (int(parent), int(group), state) for p, parent, group, state
            in (line.split() for line in result.stdout.splitlines() if line.strip())}


def terminate_process_tree(pid: int, grace: float = 0.5) -> None:
    """Stop an owned session and descendants, including request worker sessions.

    Include members of the original group even if its launcher already exited.
    Snapshot descendant groups before terminating their parents so reparenting
    cannot hide a worker. Zombies have exited and cannot publish artifacts.
    """
    groups = {pid}
    owned = {pid}

    def live() -> set[int]:
        table = _process_table()
        changed = True
        while changed:
            changed = False
            for child, (parent, group, _) in table.items():
                if child in owned or parent in owned or group in groups:
                    if child not in owned or group not in groups:
                        owned.add(child)
                        groups.add(group)
                        changed = True
        return {p for p in owned if p in table and not table[p][2].startswith("Z")}

    def send(sig: int) -> None:
        for group in groups:
            if group == os.getpgrp():
                raise RuntimeError("refusing to terminate the caller's process group")
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, sig)

    if not live():
        return
    send(signal.SIGTERM)
    stop = time.monotonic() + grace
    while live() and time.monotonic() < stop:
        time.sleep(0.02)
    if live():
        send(signal.SIGKILL)
        stop = time.monotonic() + 2
        while live() and time.monotonic() < stop:
            time.sleep(0.02)
    if live():
        raise RuntimeError("OCR process tree did not exit")


class UnconfirmedLoadError(RuntimeError):
    """An accepted LOAD has no received instance attribution, not no OCR capacity."""


class ModelLease:
    """Track active processes independently of which one loaded the model.

    Per-lease flock files are held throughout OCR. The registry lock serializes
    load/register/unload; a dead process automatically drops its lease lock.
    The managed instance marker never grants ownership of a preloaded model.
    """

    def __init__(self, endpoint: str, model: str, ensure, unload, *, deadline=None,
                 load=None, inventory=None) -> None:
        key = hashlib.sha256((endpoint + "\0" + model).encode()).hexdigest()
        self.directory = Path(tempfile.gettempdir()) / "patent-lmstudio-leases" / key
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.registry = self.directory / "registry.lock"
        self.marker = self.directory / "managed.json"
        self.pending = self.directory / "submitted-load.json"
        self.model = model
        self.ensure = ensure
        self.unload = unload
        self.handle = None
        self.path = None
        self.instance_id = None
        self.deadline = deadline
        self.load = load
        self.inventory = inventory
        self.broker = None
        self.broker_thread = None
        self.broker_stop = threading.Event()
        self.broker_error = None
        self.broker_directory = None
        self.broker_record = None
        self.borrow_only = False

    @property
    def closed(self):
        return self.handle is None or self.handle.closed

    def _check(self):
        if self.deadline is not None:
            self.deadline.check()

    def _record(self, path, value):
        self._check()
        temporary = self.directory / ("record-" + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("x") as handle:
                json.dump(value, handle)
                handle.flush()
                os.fsync(handle.fileno())
            self._check()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def submitted_load(self, before_instance_ids):
        """Record intent, never grant ownership from an inventory difference."""
        supervisor = int(os.environ.get("PATENT_OCR_SUPERVISOR_PID", "0"))
        expires = self.deadline.expires if self.deadline is not None else None
        for path in self.directory.glob("broker-*.json"):
            record = json.loads(path.read_text())
            if record.get("pid") == supervisor and record.get("expires") == expires:
                break
        else:
            raise RuntimeError("request-owned LM Studio load broker is unavailable")
        submitted = {"request_nonce": uuid.uuid4().hex, "model": self.model,
                     "before_instance_ids": list(before_instance_ids),
                     "loader_lease": self.path.name, "guardian_lease": record["lease"],
                     "socket": record["socket"], "expires": expires}
        self._record(self.pending, submitted)
        return submitted

    def request_load(self, before_instance_ids):
        submitted = self.submitted_load(before_instance_ids)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(self.deadline.remaining())
            channel.connect(submitted["socket"])
            channel.sendall((json.dumps({"request_nonce": submitted["request_nonce"]}) + "\n").encode())
            with channel.makefile("rb") as reader:
                reply = json.loads(reader.readline())
        self._check()
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["instance_id"]

    def _start_broker(self):
        if self.load is None or self.ensure is not None:
            return
        # Only the actual request parent owns this socket and its LOAD HTTP.
        # The private worker can die without losing the parent's response.
        self.broker_directory = Path(tempfile.mkdtemp(prefix="ocr-load-", dir="/private/tmp"))
        self.broker = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.broker.bind(str(self.broker_directory / "socket"))
        self.broker.listen(1)
        self.broker.settimeout(0.02)
        self.broker_record = self.directory / ("broker-" + self.path.name + ".json")
        self._record(self.broker_record, {"pid": os.getpid(), "lease": self.path.name,
                     "expires": self.deadline.expires, "socket": str(self.broker_directory / "socket")})
        original_deadline = self.deadline

        def receive_load():
            try:
                while not self.broker_stop.is_set():
                    try:
                        channel, _ = self.broker.accept()
                        break
                    except socket.timeout:
                        continue
                else:
                    return
                with channel:
                    channel.settimeout(original_deadline.remaining())
                    with channel.makefile("rb") as reader:
                        request = json.loads(reader.readline())
                    submitted = json.loads(self.pending.read_text())
                    nonce = request.get("request_nonce")
                    if (nonce != submitted.get("request_nonce") or
                            submitted.get("guardian_lease") != self.path.name):
                        raise RuntimeError("request-owned LM Studio submission identity changed")
                    instance_id = self.load(deadline=original_deadline)
                    # Persist this same POST's real receipt BEFORE replying to
                    # the worker, which may already have closed its RPC pipe.
                    self._record(self.directory / ("load-response-" + nonce + ".json"),
                                 {"request_nonce": nonce, "guardian_lease": self.path.name,
                                  "instance_id": instance_id})
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        channel.sendall((json.dumps({"instance_id": instance_id}) + "\n").encode())
            except BaseException as exc:
                self.broker_error = exc

        self.broker_thread = threading.Thread(target=receive_load, name="request-owned-lmstudio-load")
        self.broker_thread.start()

    def _stop_broker(self):
        self.broker_stop.set()
        if self.broker_thread is not None:
            # The HTTP callback is bounded by the original absolute deadline.
            # Join before any marker/lease changes; never detach a late writer.
            self.broker_thread.join()
            self.broker_thread = None
        if self.broker is not None:
            self.broker.close()
            self.broker = None
        if self.broker_record is not None:
            self.broker_record.unlink(missing_ok=True)
        if self.broker_directory is not None:
            (self.broker_directory / "socket").unlink(missing_ok=True)
            self.broker_directory.rmdir()
            self.broker_directory = None

    def loaded(self, instance_id):
        self._record(self.marker, {"instance_id": instance_id, "generation": uuid.uuid4().hex})
        if self.pending.exists():
            submitted = json.loads(self.pending.read_text())
            (self.directory / ("load-response-" + submitted["request_nonce"] + ".json")).unlink(missing_ok=True)
        self.pending.unlink(missing_ok=True)

    def _recover_submitted(self):
        if self.pending.exists():
            submitted = json.loads(self.pending.read_text())
            if (submitted.get("model") != self.model or not submitted.get("request_nonce") or
                    self.path.name != submitted.get("guardian_lease")):
                raise RuntimeError("submitted OCR load ownership is not verifiable")
            receipt = self.directory / ("load-response-" + submitted["request_nonce"] + ".json")
            if not receipt.exists():
                raise UnconfirmedLoadError("submitted LM Studio load has no received instance attribution") from self.broker_error
            response = json.loads(receipt.read_text())
            instance_id = response.get("instance_id")
            if (response.get("request_nonce") != submitted["request_nonce"] or
                    response.get("guardian_lease") != self.path.name or
                    not isinstance(instance_id, str) or not instance_id):
                raise RuntimeError("submitted LM Studio load response identity changed")
            self.loaded(instance_id)
            return instance_id
        return None

    def _close_lease(self):
        self.handle.close()
        self.path.unlink(missing_ok=True)
        (self.directory / ("retired-" + self.path.name + ".json")).unlink(missing_ok=True)

    @contextlib.contextmanager
    def _locked(self, *, nonblocking=False):
        with self.registry.open("a+") as registry:
            if nonblocking or self.deadline is None:
                fcntl.flock(registry, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
            else:
                while True:
                    self._check()
                    try:
                        fcntl.flock(registry, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(min(0.02, self.deadline.remaining()))
            try:
                yield
            finally:
                fcntl.flock(registry, fcntl.LOCK_UN)

    def _active(self, *, exclude=None) -> bool:
        active = False
        for path in self.directory.glob("lease-*.lock"):
            if path == exclude:
                continue
            retired = self.directory / ("retired-" + path.name + ".json")
            if retired.exists() and json.loads(retired.read_text()).get("lease") == path.name:
                # Only a completed exact-id unload can retire its recorded
                # cleanup owner. Ordinary active OCR users remain active.
                continue
            with path.open("a+") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    active = True
                else:
                    path.unlink(missing_ok=True)
        return active

    def __enter__(self):
        # A supervisor registers without loading a model. Its live lock keeps
        # ownership continuous if the request worker must be force-killed.
        with self._locked(nonblocking=self.ensure is None):
            self._check()
            if not self._active():
                # An abandoned marker cannot prove who owns a subsequently
                # preloaded instance, even if the provider reuses its id.
                self.marker.unlink(missing_ok=True)
                # An accepted LOAD can still finish after its caller exits.
                # Its unresolved journal survives loss of every live lease;
                # it forbids duplicate LOAD/guessed ownership, not borrowing.
            elif self.ensure is not None and self.marker.exists():
                managed = json.loads(self.marker.read_text())
                if managed.get("phase") == "unloading":
                    # A different healthy server can reconcile a completed
                    # unload without an unrelated business request on A.
                    owner, generation = managed.get("cleanup_owner"), managed.get("generation")
                    if (self.inventory is None or not isinstance(owner, str) or
                            not owner.startswith("lease-") or Path(owner).name != owner or not generation):
                        raise RuntimeError("owned OCR cleanup provenance is not verifiable")
                    if managed["instance_id"] in self.inventory(self.deadline):
                        raise BlockingIOError("owned OCR cleanup is pending")
                    self._record(self.directory / ("retired-" + owner + ".json"),
                                 {"lease": owner, "generation": generation})
                    self.marker.unlink(missing_ok=True)
            # Pending ownership never grants LOAD/UNLOAD authority, but it
            # does not prevent borrowing a freshly verified existing model.
            # Legacy journals without expires receive the same protection.
            self.borrow_only = self.pending.exists()
            self.path = self.directory / ("lease-" + uuid.uuid4().hex + ".lock")
            self.handle = self.path.open("x")
            fcntl.flock(self.handle, fcntl.LOCK_EX)
            self._start_broker()
            if self.ensure is not None:
                try:
                    self.instance_id, owned = self.ensure()
                    if owned:
                        if self.borrow_only:
                            raise UnconfirmedLoadError("unconfirmed LOAD permits only existing-instance OCR")
                        self.loaded(self.instance_id)
                    elif not self.borrow_only and self.marker.exists():
                        try:
                            managed = json.loads(self.marker.read_text()).get("instance_id")
                        except (ValueError, OSError):
                            managed = None
                        if managed != self.instance_id:
                            self.marker.unlink(missing_ok=True)
                except BaseException:
                    self.handle.close()
                    self.path.unlink(missing_ok=True)
                    raise
        return self.instance_id

    def __exit__(self, *_):
        self._stop_broker()
        with self._locked():
            if self.closed:
                return
            retired = self.directory / ("retired-" + self.path.name + ".json")
            if retired.exists() and json.loads(retired.read_text()).get("lease") == self.path.name:
                # B already verified our exact cleanup complete. A must not
                # rewrite/unload B's later generation, even if id is reused.
                self._close_lease()
                return
            if self.borrow_only and self.pending.exists():
                # End this business lease without adopting/closing the old
                # owner's intent or gaining authority over any visible id.
                self._close_lease()
                return
            if self.pending.exists():
                submitted = json.loads(self.pending.read_text())
                if submitted.get("guardian_lease") == self.path.name:
                    # Publish our real response attribution before handing
                    # last-user cleanup to another still-live guardian.
                    self._recover_submitted()
            if self._active(exclude=self.path):
                self._close_lease()
                return
            self._recover_submitted()
            if self.marker.exists():
                managed = json.loads(self.marker.read_text()).get("instance_id")
                if isinstance(managed, str) and managed and (self.ensure is None or managed == self.instance_id):
                    marker = json.loads(self.marker.read_text())
                    self._record(self.marker, {"instance_id": managed, "generation": marker["generation"],
                                               "phase": "unloading", "cleanup_owner": self.path.name})
                    if self.deadline is None:
                        self.unload(managed)
                    else:
                        self.unload(managed, deadline=self.deadline)
                    self._check()
                    self.marker.unlink(missing_ok=True)
                else:
                    raise RuntimeError("managed OCR instance identity is not verifiable")
            self._close_lease()


async def worker_main(handle) -> None:
    def stop(*_):
        # SystemExit makes asyncio.run wait for the synchronous OCR executor
        # thread, which can still be blocked on HTTP. The supervising stdio
        # process owns publication and the live model lease, so this private
        # worker can exit immediately and leave final cleanup to its parent.
        if os.environ.get("PATENT_OCR_SUPERVISOR_PID") == str(os.getppid()):
            os._exit(1)
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, stop)
    request = json.loads(sys.stdin.readline())
    response = await handle(request)
    print(json.dumps(response), flush=True)


async def _run_text_process(operation, *, deadline: RequestDeadline):
    """Await one filesystem operation and confirm its owned process exits."""
    deadline.check()
    read_fd = write_fd = -1
    writer_pid = None
    reaped = False
    ready = None
    loop = asyncio.get_running_loop()

    async def wait_writer(*, stopping=False):
        nonlocal reaped
        if writer_pid is None or reaped:
            return
        if stopping:
            with contextlib.suppress(ProcessLookupError):
                os.kill(writer_pid, signal.SIGKILL)
        stop = time.monotonic() + .25 if stopping else deadline.expires
        while True:
            waited, status = os.waitpid(writer_pid, os.WNOHANG)
            if waited:
                reaped = True
                if not stopping and (not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0):
                    raise RuntimeError("private OCR writer did not finish successfully")
                return
            if time.monotonic() >= stop:
                if stopping:
                    raise RuntimeError("private OCR writer termination was not confirmed")
                raise TimeoutError("OCR request timed out")
            await asyncio.sleep(.005)

    try:
        read_fd, write_fd = os.pipe()
        writer_pid = os.fork()
        if writer_pid == 0:
            try:
                os.close(read_fd)
                os.setsid()
                signal.set_wakeup_fd(-1)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                # Fork retains the actual write/publish callable and syscall seams.
                operation()
                message = {"ready": True}
                exit_code = 0
            except BaseException as exc:
                message = {"error": str(exc)[:1000]}
                exit_code = 1
            try:
                os.write(write_fd, json.dumps(message).encode())
            finally:
                os._exit(exit_code)
        os.close(write_fd)
        write_fd = -1
        os.set_blocking(read_fd, False)
        ready = loop.create_future()
        payload = bytearray()

        def read_status():
            try:
                chunk = os.read(read_fd, 4096)
                if chunk:
                    payload.extend(chunk)
                    if len(payload) > 8192:
                        raise RuntimeError("private OCR writer returned an invalid status")
                    return
                loop.remove_reader(read_fd)
                message = json.loads(payload)
                if message.get("ready") is not True:
                    raise RuntimeError(message.get("error") or "private OCR writer failed")
                if not ready.done():
                    ready.set_result(None)
            except BlockingIOError:
                pass
            except BaseException as exc:
                loop.remove_reader(read_fd)
                if not ready.done():
                    ready.set_exception(exc)

        loop.add_reader(read_fd, read_status)
        await asyncio.wait_for(ready, deadline.remaining())
        await wait_writer()
        deadline.check()
    except BaseException:
        stopping = asyncio.create_task(wait_writer(stopping=True))
        while True:
            try:
                await asyncio.shield(stopping)
                break
            except asyncio.CancelledError:
                continue
        raise
    finally:
        if ready is not None and not ready.done():
            ready.cancel()
        if read_fd >= 0:
            loop.remove_reader(read_fd)
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


async def stage_text_process(path: Path, text: str, *, prefix: str, deadline: RequestDeadline):
    """Stage private bytes in an owned writer, preserving its exact reservation."""
    deadline.check()
    staged = reserve_staged_text(path, prefix=prefix)

    def write():
        result = stage_text(path, text, prefix=prefix, staged=staged)
        if result is not staged:
            raise RuntimeError("private OCR writer changed its reservation")

    try:
        await _run_text_process(write, deadline=deadline)
        return staged
    except BaseException:
        staged.close()
        raise


async def publish_staged_text_process(staged, *, deadline: RequestDeadline):
    """Supervise link and directory flush; rollback only this frozen inode."""
    identity = staged.private_identity()
    try:
        await _run_text_process(
            lambda: staged.publish(before_publish=deadline.check, after_publish=deadline.check),
            deadline=deadline,
        )
    except BaseException:
        # The child has exited, including cancellation after its successful flush.
        staged.rollback(identity)
        raise


async def serve(handle, script: str, validate_path, *, prefix: str, timeout: float,
                lease_factory=None) -> None:
    """Read cancellation while a separate process runs a tool call.

    Workers return text through a private pipe; only this live request's parent
    can publish its immutable candidate or emit a successful response.
    """
    reader = asyncio.StreamReader()
    loop = asyncio.get_running_loop()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    calls: dict[str, asyncio.Task] = {}
    unsettled: dict[str, ModelLease] = {}
    restoration_lock = asyncio.Lock()
    server_task = asyncio.current_task()

    def stop_server():
        if not server_task.cancelling():
            server_task.cancel()

    # Let a launcher/bridge terminate a spawn in progress through asyncio's
    # transport cleanup instead of abandoning its just-created child.
    loop.add_signal_handler(signal.SIGTERM, stop_server)

    def key(value):
        return json.dumps(value, sort_keys=True)

    def emit(response):
        if response is not None:
            print(json.dumps(response), flush=True)

    async def call(request):
        deadline = RequestDeadline(timeout)
        process = None
        lease = None
        restoration = None
        request_id = request.get("id")
        response = None
        cancelled = False
        try:
            arguments = request["params"]["arguments"]
            validate_path(arguments["input_data"], "input_data", arguments["workspace_root"])
            output_file = arguments.get("output_file")
            if output_file:
                validate_path(output_file, "output_file", arguments["workspace_root"])
            worker_request = dict(request)
            worker_request["params"] = dict(request["params"])
            worker_request["params"]["arguments"] = dict(arguments, output_file=None)
            async def run_worker():
                nonlocal process, lease, restoration
                # Failed bounded cleanup keeps a live guardian, never an
                # abandoned ownership marker. Reconcile it under this new
                # request's budget before acquiring another worker lease.
                async with restoration_lock:
                    for lease_key, previous in list(unsettled.items()):
                        previous.deadline = deadline
                        restoration = asyncio.create_task(asyncio.to_thread(previous.__exit__, None, None, None))
                        try:
                            await asyncio.shield(restoration)
                        except UnconfirmedLoadError:
                            # Keep the old guardian and its unchanged intent.
                            # A new worker may safely borrow existing capacity;
                            # its own lease forbids a duplicate LOAD or unload.
                            restoration = None
                            continue
                        except asyncio.CancelledError:
                            # Keep the restoration lock until this bounded
                            # management operation exits. Another request must
                            # not replace its deadline while it is in flight.
                            while True:
                                try:
                                    await asyncio.shield(restoration)
                                    break
                                except asyncio.CancelledError:
                                    continue
                            raise
                        unsettled.pop(lease_key, None)
                if lease_factory is not None:
                    guardian = lease_factory(deadline)
                    while True:
                        try:
                            guardian.__enter__()
                            lease = guardian
                            break
                        except BlockingIOError:
                            await asyncio.sleep(0.02)
                process = await asyncio.create_subprocess_exec(
                    sys.executable, script, "--ocr-worker", stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    env=dict(os.environ, PATENT_OCR_SUPERVISOR_PID=str(os.getpid()),
                             PATENT_OCR_REQUEST_DEADLINE=str(deadline.expires)),
                )
                return await process.communicate((json.dumps(worker_request) + "\n").encode())

            stdout, _ = await asyncio.wait_for(run_worker(), deadline.remaining())
            if process.returncode != 0:
                raise RuntimeError("OCR request process failed")
            response = json.loads(stdout)
        except asyncio.CancelledError:
            # Cancellation notifications have no response. The finally block
            # waits for the actual operation to exit, not just its awaiter.
            cancelled = True
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": request_id, "result": {
                "isError": True, "content": [{"type": "text", "text": json.dumps({
                    "status": "error", "error": str(exc) or "OCR request timed out",
                })}],
            }}
        finally:
            if process is not None or lease is not None or restoration is not None:
                # The parent lease remains active until the whole worker tree
                # exits, then the last live user can unload a proven owned model.
                async def finish_request():
                    if restoration is not None:
                        # A timed-out awaiter must still join its bounded HTTP
                        # operation; it cannot leave a management thread behind.
                        await asyncio.shield(restoration)
                    if process is not None:
                        await asyncio.to_thread(terminate_process_tree, process.pid)
                        await process.wait()
                    if lease is not None:
                        await asyncio.to_thread(lease.__exit__, None, None, None)

                try:
                    cleanup = asyncio.create_task(finish_request())
                    while True:
                        try:
                            await asyncio.shield(cleanup)
                            break
                        except asyncio.CancelledError:
                            cancelled = True
                            response = None
                except Exception as exc:
                    if lease is not None and not lease.closed:
                        unsettled[lease.path.name] = lease
                    response = None if cancelled else {"jsonrpc": "2.0", "id": request_id, "result": {
                        "isError": True, "content": [{"type": "text", "text": json.dumps({
                            "status": "error", "error": str(exc) or "OCR process tree cleanup failed",
                        })}],
                    }}
        # Both filesystem children exit before rollback or private temp cleanup.
        staged = None
        try:
            if response is not None and not response.get("result", {}).get("isError"):
                deadline.check()
            if response is not None and not response.get("result", {}).get("isError") and output_file:
                text = response["result"]["content"][0]["text"]
                output_path = validate_path(output_file, "output_file", arguments["workspace_root"])
                staged = await stage_text_process(output_path, text, prefix=prefix, deadline=deadline)
                await publish_staged_text_process(staged, deadline=deadline)
                # No await separates confirmed durable publication and its receipt.
                response["result"]["content"][0]["text"] = json.dumps({
                    "status": "success", "output_file": output_file, "char_count": len(text),
                }, ensure_ascii=False)
        except asyncio.CancelledError:
            response = None
        except Exception as exc:
            response = None if cancelled else {"jsonrpc": "2.0", "id": request_id, "result": {
                "isError": True, "content": [{"type": "text", "text": json.dumps({
                    "status": "error", "error": str(exc),
                })}],
            }}
        finally:
            if staged is not None:
                staged.close()
        emit(response)
        calls.pop(key(request_id), None)

    try:
        while line := await reader.readline():
            try:
                request = json.loads(line)
                if request.get("method") == "notifications/cancelled":
                    task = calls.get(key(request.get("params", {}).get("requestId")))
                    if task is not None and not task.cancelling():
                        task.cancel()
                elif (request.get("method") == "tools/call" and
                      request.get("params", {}).get("name") == "paddleocr_vl"):
                    call_key = key(request.get("id"))
                    if call_key in calls:
                        emit({"jsonrpc": "2.0", "id": request.get("id"), "error": {
                            "code": -32600, "message": "request id is already active",
                        }})
                    else:
                        calls[call_key] = asyncio.create_task(call(request))
                else:
                    emit(await handle(request))
            except (json.JSONDecodeError, AttributeError):
                continue
    finally:
        pending = list(calls.values())
        for task in pending:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        # EOF/SIGTERM has no business result to publish. Give retained owned
        # cleanup one bounded shutdown attempt, without detaching HTTP work.
        shutdown_deadline = RequestDeadline(timeout)
        for previous in list(unsettled.values()):
            previous.deadline = shutdown_deadline
            try:
                await asyncio.shield(asyncio.to_thread(previous.__exit__, None, None, None))
            except Exception as exc:
                print(f"warning: owned OCR cleanup remains unresolved: {exc}", file=sys.stderr)
        loop.remove_signal_handler(signal.SIGTERM)
