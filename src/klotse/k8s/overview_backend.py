"""Opt-in local process for Overview Pod reads, shared by every cluster."""

import json
import subprocess
from concurrent.futures import Future
from itertools import count
from threading import Lock, Semaphore, Thread

from kubernetes.client.exceptions import ApiException


class OverviewBackend:
    def __init__(self, executable=None):
        self.executable = executable
        self.slots = Semaphore(2)
        self._lock = Lock()
        self._write_lock = Lock()
        self._pending = {}
        self._ids = count(1)
        self._process = None
        self._closed = False

    def _start(self):
        process = subprocess.Popen(  # nosec B603 - opt-in local developer executable, no shell
            [self.executable], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._process = process
        Thread(target=self._read, args=(process,), daemon=True).start()
        return process

    def _read(self, process):
        try:
            while line := process.stdout.readline((32 << 20) + 2):
                if len(line) > (32 << 20) + 1 or not line.endswith(b"\n"):
                    break
                result = json.loads(line)
                if result.get("version") != 1:
                    break
                with self._lock:
                    pending = self._pending.pop(result["id"], None)
                if pending is not None:
                    pending.set_result(result)
        except (OSError, ValueError, KeyError, AttributeError):
            pass
        finally:
            self.close()
            process.wait()
            process.stdout.close()
            process.stdin.close()

    def read(self, op, kubeconfig, context, namespace, page_size, exec_env, field_selector=""):
        """One scan in the child: op "pods" or "events"; returns its result dict or raises like the Kubernetes client."""
        pending = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("The Go overview process is unavailable")
            process = self._process or self._start()
            request_id = next(self._ids)
            request = json.dumps({
                "version": 1, "id": request_id, "op": op, "fieldSelector": field_selector or "", "kubeconfig": kubeconfig or "", "context": context,
                "namespace": namespace or "", "pageSize": page_size, "execEnv": exec_env,
            }).encode() + b"\n"
            if len(request) >= 1 << 20:
                raise ValueError("The Go overview request exceeds its size limit")
            self._pending[request_id] = pending
        try:
            with self._write_lock:
                process.stdin.write(request)
                process.stdin.flush()
        except (OSError, ValueError):
            with self._lock:
                self._pending.pop(request_id, None)
            raise RuntimeError("Could not send request to the Go overview process") from None
        try:
            response = pending.result(timeout=125)
        except TimeoutError:
            with self._lock:
                self._pending.pop(request_id, None)
            raise RuntimeError("The Go overview request timed out") from None
        if status := response.get("status"):
            raise ApiException(status=status, reason=response["error"])
        if error := response.get("error"):
            raise RuntimeError(error)
        return response["result"]

    def close(self):
        with self._lock:
            self._closed = True
            if self._process is not None:
                try:
                    self._process.kill()
                except OSError:
                    pass
            for pending in self._pending.values():
                pending.set_exception(RuntimeError("The Go overview process stopped"))
            self._pending.clear()
