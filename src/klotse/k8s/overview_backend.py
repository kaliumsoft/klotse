"""Local Go process for Kubernetes reads and writes, shared by every cluster."""

import base64
import contextlib
import json
import subprocess
import sys
import time
from concurrent.futures import Future, InvalidStateError
from concurrent.futures import TimeoutError as FutureTimeoutError
from itertools import count
from pathlib import Path
from threading import Lock, Semaphore, Thread
from types import SimpleNamespace

from kubernetes.client.exceptions import ApiException


PER_CLUSTER = 2  # requests one cluster may have in the Go child at once
TOTAL = 8  # requests all clusters together may have there; backend/main.go maxConcurrent must match
MAX_REQUEST = 8 << 20  # bytes in one request line; backend/main.go maxRequest must match
PAGED = ("resource-list", "nodes", "pod-page", "resource-table")  # the helper may reduce their page size
PAGE_SIZES = 256  # reduced page sizes remembered; abandoned lists leave theirs behind


def _api_error(response, reason):
    error = ApiException(status=response["status"], reason=reason)
    if message := response.get("message"):  # assigned: older clients take no body argument
        error.body = json.dumps({"message": message}, ensure_ascii=False)
    return error


def bundled_executable():
    """The helper inside a frozen Windows or macOS app, if present."""
    if not getattr(sys, "frozen", False):
        return None
    name = "klotse-overview-backend.exe" if sys.platform == "win32" else "klotse-overview-backend"
    roots = [Path(sys.executable).parent]
    if bundle_root := getattr(sys, "_MEIPASS", None):
        roots.insert(0, Path(bundle_root))
    for root in roots:
        executable = root / name
        if executable.is_file():
            return str(executable)
    return None


class _GoLogSocket:
    def __init__(self, response):
        self.response = response

    def shutdown(self, _how):
        self.response.close()


class GoLogStream:
    def __init__(self, process, fallback=None):
        self._process = process
        self._fallback = fallback
        self._response = None
        self._closed = False
        self.connection = SimpleNamespace(sock=_GoLogSocket(self))

    def stream(self, amount):
        try:
            line = self._process.stdout.readline((1 << 20) + 1)
            if not line.endswith(b"\n") or len(line) > 1 << 20:
                raise RuntimeError("The Go Pod log stream returned an invalid response")
            response = json.loads(line)
            if response.get("version") != 1 or response.get("id") != 0:
                raise RuntimeError("The Go Pod log stream returned an invalid response")
            if response.get("status"):
                raise _api_error(response, response.get("error", "Pod log request failed"))
            if error := response.get("error"):
                raise RuntimeError(error)
        except (ApiException, OSError, RuntimeError, ValueError, KeyError, AttributeError) as error:
            self._stop_process()
            if self._closed:  # closed before the first line: nothing failed, and nothing is left to read
                return
            if self._fallback is None:
                raise
            self._response = self._fallback(error)  # raises `error` instead of answering in strict mode
            yield from self._response.stream(amount)
            return
        while chunk := self._process.stdout.read1(amount):
            yield chunk
        if self._process.wait() != 0:
            raise RuntimeError("The Go Pod log stream stopped unexpectedly")

    def close(self):
        self._closed = True  # before the process is stopped: the reader then finds its output ended
        if self._response is not None:
            self._response.close()
            return
        self._stop_process()

    def _stop_process(self):
        if self._process.poll() is None:
            self._process.terminate()
        self._process.stdout.close()
        try:
            self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()


class OverviewBackend:
    def __init__(self, executable=None):
        self.executable = executable
        self.slots = Semaphore(TOTAL)
        self._cluster_slots = {}
        self._proxies = {}
        self._page_sizes = {}  # continue token -> the reduced page size of that list
        self._lock = Lock()
        self._write_lock = Lock()
        self._pending = {}
        self._ids = count(1)
        self._process = None
        self._closed = False

    @contextlib.contextmanager
    def slot(self, context):
        """Hold one of this cluster's request slots and one shared one; yields the seconds spent waiting, rounded for the timing log."""
        began = time.perf_counter()
        with self._lock:
            cluster = self._cluster_slots.setdefault(context, Semaphore(PER_CLUSTER))
        with cluster, self.slots:  # always cluster first, so two waiters cannot hold each other's slot
            yield round(time.perf_counter() - began, 3)

    def set_proxy(self, kubeconfig, context, value):
        """The app's proxy for every later request of this cluster: an address, "direct" for a host that bypasses it, or empty
        for none (the helper then uses the kubeconfig's proxy-url, else the environment)."""
        with self._lock:
            if value:
                self._proxies[kubeconfig or "", context] = value
            else:
                self._proxies.pop((kubeconfig or "", context), None)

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
            # One lock section: no request can be registered for this process after its waiters were failed.
            with self._lock:
                with contextlib.suppress(OSError):
                    process.kill()
                if self._process is process:
                    self._process = None
                    self._fail_pending()
            process.wait()
            process.stdout.close()
            with contextlib.suppress(OSError):  # unsent bytes for a dead process
                process.stdin.close()

    def _fail_pending(self):
        """Fail every waiting request; the caller holds self._lock."""
        for pending in self._pending.values():
            with contextlib.suppress(InvalidStateError):
                pending.set_exception(RuntimeError("The Go overview process stopped"))
        self._pending.clear()

    def summary(self, kubeconfig, context, namespace, page_size, exec_env):
        return self._request(kubeconfig, context, namespace, page_size, exec_env, resource="")["summary"]

    def namespaces(self, kubeconfig, context, page_size, exec_env):
        return self._request(kubeconfig, context, None, page_size, exec_env, resource="namespaces")["namespaces"]

    def nodes(self, kubeconfig, context, page_size, exec_env):
        return self._all_parts("nodes", kubeconfig, context, None, page_size, exec_env, resource="nodes")

    def cordon_node(self, kubeconfig, context, exec_env, name, unschedulable):
        self._request(kubeconfig, context, None, 1, exec_env, resource="node-cordon",
                       name=name, unschedulable=unschedulable)

    def scale(self, kubeconfig, context, exec_env, plural, name, namespace, replicas):
        self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-scale",
                      group="apps", apiVersion="v1", plural=plural, name=name, replicas=replicas)

    def set_cronjob_suspended(self, kubeconfig, context, exec_env, name, namespace, suspend):
        self._request(kubeconfig, context, namespace, 1, exec_env, resource="cronjob-suspend",
                      name=name, suspend=suspend)

    def delete_node(self, kubeconfig, context, exec_env, name, uid, force):
        self._request(kubeconfig, context, None, 1, exec_env, resource="node-delete",
                      name=name, uid=uid, force=force)

    def delete_pod(self, kubeconfig, context, exec_env, name, namespace, force, uid):
        self._request(kubeconfig, context, namespace, 1, exec_env, resource="pod-delete",
                      name=name, force=force, uid=uid)

    def delete_custom(self, kubeconfig, context, exec_env, group, version, plural,
                      namespaced, namespace, name, uid):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="custom-delete",
                                 group=group, apiVersion=version, plural=plural, namespaced=namespaced,
                                 name=name, uid=uid)
        return response.get("object")

    def patch_secret(self, kubeconfig, context, exec_env, namespace, name, patch):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="secret-patch",
                                 name=name, patch=patch)
        return response["object"]

    def replace_custom(self, kubeconfig, context, exec_env, group, version, plural,
                       namespaced, namespace, name, manifest):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="custom-replace",
                                 group=group, apiVersion=version, plural=plural, namespaced=namespaced,
                                 name=name, manifest=manifest)
        return response["object"]

    def create_custom(self, kubeconfig, context, exec_env, group, version, plural,
                      namespaced, namespace, manifest):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="custom-create",
                                 group=group, apiVersion=version, plural=plural, namespaced=namespaced,
                                 manifest=manifest)
        return response.get("object")

    def delete_resource(self, kubeconfig, context, exec_env, kind, namespace, uid, propagation):
        self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-delete",
                      kind=kind, uid=uid, propagationPolicy=propagation)

    def replace_resource(self, kubeconfig, context, exec_env, kind, name, namespace, manifest):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-replace",
                                 kind=kind, name=name, manifest=manifest)
        return response["object"]

    def create_resource(self, kubeconfig, context, exec_env, kind, namespace, manifest):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-create",
                                 kind=kind, manifest=manifest)
        return response["object"]

    def apply_resource(self, kubeconfig, context, exec_env, group, version, plural,
                       namespaced, namespace, name, field_manager, manifest, dry_run):
        self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-apply",
                      group=group, apiVersion=version, plural=plural, namespaced=namespaced,
                      name=name, fieldManager=field_manager, manifest=manifest, dryRun=dry_run)

    def rollback_deployment(self, kubeconfig, context, exec_env, namespace, name, patch):
        self._request(kubeconfig, context, namespace, 1, exec_env, resource="deployment-rollback",
                      group="apps", apiVersion="v1", plural="deployments", namespaced=True,
                      name=name, patch=patch)

    def restart_resource(self, kubeconfig, context, exec_env, kind, name, namespace, timestamp):
        self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-restart",
                      kind=kind, name=name, timestamp=timestamp)

    def events(self, kubeconfig, context, page_size, exec_env, warnings_only, *, namespace=None):
        return self._request(kubeconfig, context, namespace, page_size, exec_env, resource="events",
                             warnings_only=warnings_only)["events"]

    def node_metrics(self, kubeconfig, context, page_size, exec_env):
        return self._request(kubeconfig, context, None, page_size, exec_env, resource="node-metrics")["metrics"]

    def workloads(self, kubeconfig, context, namespace, page_size, exec_env):
        return self._request(kubeconfig, context, namespace, page_size, exec_env, resource="workloads")["workloads"]

    def resources(self, kubeconfig, context, namespace, page_size, exec_env, group, version, plural,
                  label_selector, field_selector, *, metadata_only=False, max_items=0):
        return self._all_parts("items", kubeconfig, context, namespace, page_size, exec_env, resource="resource-list",
                               group=group, apiVersion=version, plural=plural,
                               labelSelector=label_selector or "", fieldSelector=field_selector or "",
                               metadataOnly=metadata_only, max_items=max_items)

    def resource(self, kubeconfig, context, namespace, exec_env, group, version, plural, name):
        return self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-get",
                             group=group, apiVersion=version, plural=plural, name=name)["object"]

    def discovery(self, kubeconfig, context, exec_env, group="", version=None, timeout_seconds=0):
        """`timeout_seconds` (version lists only) is how long the server may take to answer, not counting the sign-in helper."""
        return self._request(kubeconfig, context, None, 1, exec_env,
                             resource="api-groups" if version is None else "api-resources",
                             group=group, apiVersion=version or "", timeoutSeconds=timeout_seconds)["object"]

    def server_metrics(self, kubeconfig, context, exec_env):
        return self._request(kubeconfig, context, None, 1, exec_env, resource="server-metrics")["text"]

    def server_version(self, kubeconfig, context, exec_env):
        return self._request(kubeconfig, context, None, 1, exec_env, resource="server-version")["object"]["gitVersion"]

    def openapi(self, kubeconfig, context, exec_env, group, version):
        return self._request(kubeconfig, context, None, 1, exec_env, resource="openapi",
                             group=group, apiVersion=version)["object"]

    def pod_log(self, kubeconfig, context, exec_env, namespace, pod, container, tail, previous, limit_bytes):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="pod-log",
                                 name=pod, container=container or "", tailLines=tail, previous=previous,
                                 limitBytes=limit_bytes or 0)
        return base64.b64decode(response["log"], validate=True)

    def pod_log_stream(self, kubeconfig, context, exec_env, namespace, pod, container, tail,
                       timestamps, previous, since_seconds, follow, fallback=None):
        request = json.dumps({
            "version": 1, "id": 0, "kubeconfig": kubeconfig or "", "context": context,
            "namespace": namespace, "pageSize": 1, "execEnv": exec_env,
            "resource": "pod-log-stream", "name": pod, "container": container or "",
            "streamTailLines": tail, "timestamps": timestamps, "previous": previous,
            "sinceSeconds": since_seconds, "follow": follow,
            "proxy": self._proxies.get((kubeconfig or "", context), ""),
        }).encode() + b"\n"
        if len(request) >= 1 << 20:
            raise ValueError("The Go Pod log request exceeds its size limit")
        process = subprocess.Popen(  # nosec B603 - local Go helper, no shell
            [self.executable, "--pod-log-stream"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            process.stdin.write(request)
            process.stdin.close()
            return GoLogStream(process, fallback)
        except Exception:
            if process.poll() is None:
                process.terminate()
            process.stdout.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise

    def pod_page(self, kubeconfig, context, namespace, page_size, exec_env, token, options):
        return self._request(kubeconfig, context, namespace, page_size, exec_env, resource="pod-page",
                             **{"continue": token or ""}, labelSelector=options.get("label_selector", ""),
                             fieldSelector=options.get("field_selector", ""))["object"]

    def table_page(self, kubeconfig, context, namespace, page_size, exec_env, plural, query, group="", version="v1"):
        return self._request(kubeconfig, context, namespace, page_size, exec_env, resource="resource-table",
                             group=group, apiVersion=version, plural=plural, **query)["object"]

    def authorization_review(self, kubeconfig, context, namespace, exec_env, mode, timeout_seconds=30, **fields):
        return self._request(kubeconfig, context, namespace, 1, exec_env, resource="authorization-review",
                             authorizationMode=mode, timeoutSeconds=timeout_seconds, **fields)["object"]

    def metadata_page(self, kubeconfig, context, namespace, page_size, exec_env, group, plural, token, selector):
        response = self._request(kubeconfig, context, namespace, page_size, exec_env, resource="resource-list",
                                 group=group, apiVersion="v1", plural=plural, metadataOnly=True, singlePage=True,
                                 labelSelector=selector, **{"continue": token or ""})
        return {"items": response["items"], "metadata": {"continue": response.get("continue")}}

    def watch(self, kubeconfig, context, namespace, exec_env, group, version, plural, resource_version, timeout):
        response = self._request(kubeconfig, context, namespace, 1, exec_env, resource="resource-watch",
                                 group=group, apiVersion=version, plural=plural,
                                 resourceVersion=resource_version or "", timeoutSeconds=timeout)
        return {"type": response.get("watchType"), "resourceVersion": response.get("resourceVersion")}

    def prometheus_get(self, kubeconfig, context, exec_env, mode, path, timeout, *, origin="", scheme="",
                       port=0, insecure=False, authorization="", proxy="", proxy_set=False, use_proxy=False):
        response = self._request(kubeconfig, context, None, 1, exec_env, resource="prometheus-get",
                                 timeoutSeconds=timeout, prometheusMode=mode, prometheusPath=path,
                                 prometheusOrigin=origin, prometheusScheme=scheme, prometheusPort=port,
                                 prometheusInsecure=insecure, prometheusAuthorization=authorization,
                                 prometheusProxy=proxy, prometheusProxySet=proxy_set, prometheusUseProxy=use_proxy)
        return response["text"]

    def _all_parts(self, key, kubeconfig, context, namespace, page_size, exec_env, *, max_items=0, **fields):
        """The `key` list of a request the helper answers in parts, joined. A failed part fails the call: never a short list."""
        items, token = [], ""
        while True:
            response = self._request(kubeconfig, context, namespace, page_size, exec_env, **fields,
                                     maxItems=max_items and max_items - len(items), **{"continue": token})
            items += response[key]
            token = response.get("continue")
            if not token or (max_items and len(items) >= max_items):
                return items

    def _request(self, kubeconfig, context, namespace, page_size, exec_env, *, resource, warnings_only=False, **fields):
        pending = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("The Go overview process is unavailable")
            process = self._process or self._start()
            request_id = next(self._ids)
            asked = page_size  # the rest of a list of large objects keeps its reduced size
            page_size = min(page_size, self._page_sizes.pop(fields.get("continue"), page_size))
            request = json.dumps({
                "version": 1, "id": request_id, "kubeconfig": kubeconfig or "", "context": context,
                "namespace": namespace or "", "pageSize": page_size, "execEnv": exec_env,
                "resource": resource,
                "warningsOnly": warnings_only,
                "proxy": self._proxies.get((kubeconfig or "", context), ""),
                **fields,
            }).encode() + b"\n"
            if len(request) >= MAX_REQUEST:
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
        except FutureTimeoutError:
            with self._lock:
                self._pending.pop(request_id, None)
            raise RuntimeError("The Go overview request timed out") from None
        if response.get("status"):
            raise _api_error(response, response["error"])
        if error := response.get("error"):
            raise RuntimeError(error)
        if resource in PAGED:
            self._keep_page_size(response, asked, response.get("pageSize") or page_size)
        return response

    def _keep_page_size(self, response, asked, used):
        token = response.get("continue") or ((response.get("object") or {}).get("metadata") or {}).get("continue")
        if token and used < asked:
            with self._lock:
                if len(self._page_sizes) >= PAGE_SIZES:
                    self._page_sizes.clear()
                self._page_sizes[token] = used

    def close(self):
        with self._lock:
            self._closed = True
            if self._process is not None:
                with contextlib.suppress(OSError):
                    self._process.kill()
            self._fail_pending()
