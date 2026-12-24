import base64
import contextlib
import datetime
import functools
import http.client
import os
import ssl
import itertools
import inspect
import json
import threading
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit
import time
from concurrent.futures import ThreadPoolExecutor
from heapq import heappush, heapreplace
from types import SimpleNamespace

from kubernetes import client, config, watch
from kubernetes.client.exceptions import ApiException
from kubernetes.client.rest import should_bypass_proxies
from kubernetes.utils import parse_quantity
from urllib3.exceptions import MaxRetryError

from . import connect_help, disable, helm, metrics_history, preflight, prometheus, process_env, related, rollout, search, trivy, workload_navigation
from .timing import name_of, timings
from .models import DeploymentRow, NamespaceRow, NodeRow, PodRow, ReplicaSetRow, StatefulSetRow
from .api_index import ApiResource
from .resources import MIN_TS, SPEC_BY_KEY, SPEC_BY_KIND, WORKLOAD_DELETE_KINDS, UNKNOWN as UNKNOWN_CELL, map_custom_object, map_helm_release, map_secret, map_secret_metadata, NOT_APPLICABLE
from .util import format_age, to_dict as _raw  # format_age is re-exported for callers/tests
from .selectors import cronjob_job_uids, cronjob_pod_info, selector_text


# pod states that mean a pod will not become ready without intervention
FAILING_STATES = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "InvalidImageName", "CreateContainerConfigError",
                  "CreateContainerError", "RunContainerError", "Error", "OOMKilled", "Failed", "Evicted"}


HUGE_PODS = 5000  # big-cluster mode: from this many pods the Overview counts by pod phase instead of reading every pod
MAX_PROMETHEUS_BODY = 64 * 1024 * 1024  # most bytes read from a Prometheus answer through a port-forward


class MetricsRedirectPolicy(urllib.request.HTTPRedirectHandler):
    """Keep credentials on their original origin and never downgrade TLS, on every redirect hop."""

    @staticmethod
    def _refuse(fp, message):
        if fp is not None:
            fp.close()
        raise prometheus.PrometheusError(message) from None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            old, new = urlsplit(req.full_url), urlsplit(newurl)
            old_origin = (old.scheme.lower(), old.hostname, old.port or (443 if old.scheme == "https" else 80))
            new_origin = (new.scheme.lower(), new.hostname, new.port or (443 if new.scheme == "https" else 80))
        except ValueError:
            self._refuse(fp, "the metrics source redirected to an invalid address")
        authenticated = any(key.lower() == "authorization" for key in req.headers)
        if (new.scheme not in ("http", "https") or not new.hostname or new.username is not None
                or (old.scheme == "https" and new.scheme != "https")
                or (authenticated and old_origin != new_origin)):
            self._refuse(fp, "the metrics source redirected outside the allowed origin or transport")
        return super().redirect_request(req, fp, code, msg, headers, newurl)
OVERVIEW_LIST_CAP = 500  # most rows the overview keeps per drill-down list (pending pods, failed pods, warnings)


def pod_bucket(status):
    """running | pending | failed | done for a mapped pod status; completed pods are 'done'."""
    if status == "Running":
        return "running"
    if status in ("Succeeded", "Completed"):
        return "done"
    if status in ("Pending", "ContainerCreating", "PodInitializing", "Terminating") or status.startswith("Init:"):
        return "pending"
    return "failed"


def pod_buckets(pods):
    """(running, pending, failed) from mapped pod rows; completed pods count as none of them."""
    counts = {"running": 0, "pending": 0, "failed": 0, "done": 0}
    for p in pods:
        counts[pod_bucket(p.status)] += 1
    return counts["running"], counts["pending"], counts["failed"]


def keep_newest(heap, cap, ts, seq, item):
    """Bounded min-heap of the `cap` newest (ts, seq, item); seq breaks ties so items are never compared."""
    entry = (ts, seq, item)
    if len(heap) < cap:
        heappush(heap, entry)
    elif ts > heap[0][0]:
        heapreplace(heap, entry)


def map_namespace(ns):
    labels = ",".join(f"{k}={v}" for k, v in (ns.metadata.labels or {}).items())
    return NamespaceRow(ns.metadata.name, ns.status.phase or "", format_age(ns.metadata.creation_timestamp), labels, _raw(ns))


def map_pod(p, include_raw=True):
    statuses = p.status.container_statuses or []
    ready = sum(1 for c in statuses if c.ready)
    total = len(p.spec.containers or [])
    status = p.status.phase or ""
    for c in statuses:
        w = c.state.waiting if c.state else None
        if w and w.reason:
            status = w.reason
            break
    if p.metadata.deletion_timestamp:
        status = "Terminating"
    return PodRow(
        p.metadata.name, p.metadata.namespace, f"{ready}/{total}", status,
        sum(c.restart_count for c in statuses), p.spec.node_name or "",
        format_age(p.metadata.creation_timestamp), _raw(p) if include_raw else {},
    )


def map_node(n, include_raw=True):
    labels = n.metadata.labels or {}
    roles = ",".join(sorted(k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/"))) or "<none>"
    conditions = n.status.conditions or []
    ready = next((c.status for c in conditions if c.type == "Ready"), "Unknown")
    statuses = [{"True": "Ready", "False": "NotReady"}.get(ready, "Unknown")]
    if n.spec and n.spec.unschedulable:
        statuses.append("SchedulingDisabled")
    for condition in conditions:
        if condition.type == "Ready":
            continue
        if condition.status == "True":
            statuses.append(condition.type)
        elif condition.status not in ("True", "False"):
            statuses.append(f"{condition.type}=Unknown")
    ip = next((a.address for a in n.status.addresses or [] if a.type == "InternalIP"), "")
    alloc = n.status.allocatable or {}
    pod_capacity = int(parse_quantity(alloc["pods"])) if alloc.get("pods") else -1
    return NodeRow(
        n.metadata.name, ",".join(statuses), roles,
        n.status.node_info.kubelet_version if n.status.node_info else "", ip,
        float(parse_quantity(alloc.get("cpu", 0))), float(parse_quantity(alloc.get("memory", 0))) / 2**30,
        format_age(n.metadata.creation_timestamp), _raw(n) if include_raw else {},
        pod_capacity=pod_capacity,
    )


def map_replicaset(r):
    owner = next((f"{o.kind}/{o.name}" for o in r.metadata.owner_references or []), "")
    return ReplicaSetRow(
        r.metadata.name, r.metadata.namespace, r.spec.replicas or 0, r.status.replicas or 0,
        r.status.ready_replicas or 0, owner, format_age(r.metadata.creation_timestamp), _raw(r),
    )


def map_deployment(d):
    st = d.status
    return DeploymentRow(
        d.metadata.name, d.metadata.namespace, f"{st.ready_replicas or 0}/{d.spec.replicas or 0}",
        st.updated_replicas or 0, st.available_replicas or 0, format_age(d.metadata.creation_timestamp), _raw(d),
    )


def map_statefulset(s):
    return StatefulSetRow(
        s.metadata.name, s.metadata.namespace, f"{s.status.ready_replicas or 0}/{s.spec.replicas or 0}",
        format_age(s.metadata.creation_timestamp), _raw(s),
    )


class ReadOnlyError(RuntimeError):
    """A change was asked of a cluster that is in read-only mode."""


READ_ONLY_MESSAGE = "This cluster is in read-only mode, so nothing was changed. View > Read-only mode turns it off."


_GO_FAILURES = (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError)  # the Go helper failed: ask the Python client


_dry = threading.local()  # `on` is true on a worker thread while it makes a dry-run save
_WRITES = ("POST", "PUT", "PATCH", "DELETE")


def install_dry_run(api_client):
    """Make `api_client` add `dryRun=All` to every write request sent by a thread that has `_dry.on` set, so the ordinary create and replace
    code can be run as a server-side dry run: the server validates, applies defaults and admission and answers with the object it *would*
    store, and stores nothing. Works with both call signatures of the Kubernetes client (url in `call_api(method, url, ...)` since v30,
    `query_params` before). If a write cannot be given the parameter it is **not sent**: a preview must never become a real write."""
    if getattr(api_client, "_klotse_dry_run", False):
        return
    original = api_client.call_api
    new_style = (list(inspect.signature(original).parameters) or [""])[0] == "method"

    def call_api(*args, **kwargs):
        if getattr(_dry, "on", False):
            args = list(args)
            marked = False
            if new_style:
                method = args[0] if args else kwargs.get("method")
                if str(method).upper() in _WRITES:
                    key, position = ("url", 1) if len(args) > 1 else ("url", None)
                    url = args[position] if position is not None else kwargs.get(key, "")
                    if isinstance(url, str) and url:
                        url = url + ("&" if "?" in url else "?") + "dryRun=All"
                        if position is not None:
                            args[position] = url
                        else:
                            kwargs[key] = url
                        marked = True
            else:
                method = args[1] if len(args) > 1 else kwargs.get("method")
                if str(method).upper() in _WRITES:
                    if len(args) > 3:
                        args[3] = list(args[3] or []) + [("dryRun", "All")]
                    else:
                        kwargs["query_params"] = list(kwargs.get("query_params") or []) + [("dryRun", "All")]
                    marked = True
            if str(method).upper() in _WRITES and not marked:
                raise RuntimeError("The dry run could not be set up, so nothing was sent.")
        return original(*args, **kwargs)

    api_client.call_api = call_api
    api_client._klotse_dry_run = True


def mutating(method):
    """Marks a KubeService method that changes the cluster: it refuses to run while `read_only` is set. This is the safety
    net under the UI, which already refuses earlier and explains; nothing that reaches the service can slip past it."""
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        if getattr(self, "read_only", False):
            raise ReadOnlyError(READ_ONLY_MESSAGE)
        try:
            result = method(self, *args, **kwargs)
        except Exception as error:
            _audit(self, method.__name__, args, "failed", f"{type(error).__name__}: {error}")
            raise
        _audit(self, method.__name__, args, "ok")
        return result
    return guarded


def _audit(service, action, args, result, detail=""):
    """Tell the change log (service.audit, set by the workspace) what was done. Only the action and the objects' identity go
    in: see ui/audit_log.describe. Never raises."""
    record = getattr(service, "audit", None)
    if record is None:
        return
    try:
        from .audit import target_of
        record(action, target_of(args), result, detail)
    except Exception:  # noqa: BLE001 - the log must never break or hide a change
        pass


PAGE_SIZE = 500
BIG_PAGE_SIZE = 2000  # big-cluster mode: fewer round trips (each costs 0.3 to 0.4 s through a proxy)


class _PagedList:
    """`KubeService._iter_list`: `self._iter_list(fn, ...)` pages with the service's own page size (bigger in big-cluster mode);
    `KubeService._iter_list(fn, ...)` (no instance) uses the default."""

    def __get__(self, obj, owner=None):
        return functools.partial(KubeService._paged, getattr(obj, "page_size", PAGE_SIZE))


PARALLEL_READS = 6  # big-cluster mode: namespaces whose pods are read at the same time
NODE_COUNT_READS = 4  # visible-node counts: bound concurrent API requests per workspace
PARALLEL_MIN_NAMESPACES = 4  # with fewer namespaces one list is as fast
PODS_PAGE = 2000  # pods per page in the paged Pods list of a huge cluster


class PodPager:
    """The Pods list of a huge cluster, a page at a time: `next()` returns the next `limit` pod rows (the first call also gives
    `total`, the exact count for the API server query, including any selectors). Metrics are asked once, with the first page, and reused
    for the others, so the usage columns do not cost a request per page."""

    def __init__(self, service, namespace=None, limit=PODS_PAGE, label_selector=None, field_selector=None):
        self.service, self.namespace, self.limit = service, namespace or None, limit
        self.label_selector, self.field_selector = label_selector or None, field_selector or None
        self.token, self.started, self.total, self.loaded, self.usage = None, False, None, 0, None

    @property
    def done(self):
        return self.started and not self.token

    def next(self):
        if self.done:
            return []
        service = self.service
        began = time.perf_counter()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="usage") as pool:
            usage_f = pool.submit(service.pod_usage, self.namespace, self.label_selector) if self.usage is None else None
            options = {k: v for k, v in (("label_selector", self.label_selector), ("field_selector", self.field_selector)) if v}
            page = service._pod_page(self.namespace, self.limit, self.token, options)
            rows = [map_pod(p) for p in page.items or []]
            if usage_f is not None:
                self.usage = usage_f.result()
        service._with_usage(rows, self.namespace, self.usage)
        self.token = (page.metadata._continue if page.metadata else None) or None
        if not self.started:
            remaining = getattr(page.metadata, "remaining_item_count", None) if page.metadata else None
            self.total = len(rows) + remaining if remaining is not None else None
        self.started = True
        self.loaded += len(rows)
        timings.record("api-list", "PodPager.next", time.perf_counter() - began, items=len(rows), loaded=self.loaded, total=self.total)
        return rows


class KubeService:
    """Thin wrapper over the kubernetes client; returns plain row objects the UI can render."""

    big = False  # class defaults, so a service made without __init__ (tests) still works
    page_size = PAGE_SIZE
    overview_backend = None

    def __init__(self, kubeconfig=None, *, overview_backend=None):
        self.overview_backend = overview_backend
        self.read_only = False  # set by the workspace: every @mutating method refuses while this is true
        self.big = False  # big-cluster mode (see set_big): fewer, larger and parallel reads; the same results, a lighter Overview
        self.page_size = PAGE_SIZE
        self.audit = None  # set by the workspace: fn(action, target, result, detail) writes the local change log
        self.kubeconfig = kubeconfig or None  # path of a custom kubeconfig; None = KUBECONFIG / ~/.kube/config
        self._secrets = {}  # file path -> (modification time, value), see _secret
        self.proxy, self.no_proxy = None, []  # the app's proxy (Preferences > Network), used when the kubeconfig names none
        self._core = None
        self._apps = None
        self._custom = None
        self._api_client = None

    def _go_backend(self):
        """The Go helper if this request may use it, else None. Never during a dry run (`_dry.on`): its requests carry no dryRun
        parameter, so they would really write."""
        backend = getattr(self, "overview_backend", None)
        if backend is None or not backend.executable or getattr(_dry, "on", False):
            return None
        return backend

    def _go_failed(self, label, error=None, cluster=None):
        """Record in the timing log that Python takes over from the Go helper; True in strict mode (`KLOTSE_GO_STRICT`), when the
        caller must raise instead. Never the error's text: server messages hold object names."""
        strict = os.environ.get("KLOTSE_GO_STRICT", "") not in ("", "0")
        timings.record("go-fallback", label, 0.0, cluster=cluster or getattr(self, "_overview_context", None),
                       error=None if error is None else type(error).__name__, status=getattr(error, "status", None),
                       strict=strict or None)
        return strict

    def _ask_go(self, call, kind=None, label=None, *, then=None, fallback=True, api_raises=True):
        """(True, the answer of `call(helper)`, passed through `then`), asked in one of the cluster's request slots and timed as
        `kind`/`label`; (False, None) when the Python client has to do it. `api_raises` says which ApiExceptions reach the caller
        instead: True all, False none, or a tuple of statuses. With `fallback=False` every failure reaches the caller, and so does every
        failure in strict mode (see `_go_failed`)."""
        backend = self._go_backend()
        if backend is None:
            return False, None
        try:
            with backend.slot(self._overview_context) as wait, (
                    timings.timed(kind, label, cluster=self._overview_context, wait=wait) if kind else contextlib.nullcontext()):
                answer = call(backend)
            return True, then(answer) if then else answer
        except (ApiException, *_GO_FAILURES) as error:
            # `fallback=False` is for writes that must not be sent twice: a lost answer does not mean that nothing happened, so a
            # second request through Python could create a second object or start a second rollout.
            if not fallback or (isinstance(error, ApiException) and (api_raises is True or error.status in (api_raises or ()))):
                raise
            if self._go_failed(label, error):
                raise
        return False, None

    def _raw_items(self, fn, *args, **kwargs):
        """Items of a paged list as plain dicts, straight from the JSON: the Kubernetes client's model deserialization costs about
        3 ms per pod (14 s against 1.3 s for `json.loads` on 18,000 pods), and the analysis windows only read dicts anyway."""
        log = kwargs.pop("log", True)  # the per-namespace reads of a parallel read are summed up by the caller instead
        token, pages, items, spent = None, 0, 0, 0.0
        while True:
            began = time.perf_counter()
            response = fn(*args, limit=self.page_size, _continue=token, _request_timeout=60, _preload_content=False, **kwargs)
            if isinstance(response, dict):
                body = response
            else:
                data = response.data if getattr(response, "data", None) is not None else response.read()
                body = json.loads(data)
            spent += time.perf_counter() - began
            batch = body.get("items") or []
            pages += 1
            items += len(batch)
            yield from batch
            token = (body.get("metadata") or {}).get("continue")
            if not token:
                break
        if log:
            timings.record("api-list", "raw:" + getattr(fn, "__name__", "list"), spent, pages=pages, items=items)

    def _raw_pods(self, namespace, full):
        """Pod manifests (dicts; slim unless `full`) of one namespace or of the whole cluster. For the whole cluster in big-cluster
        mode the namespaces are read `PARALLEL_READS` at a time: one long list costs about 1.3 ms per pod of transfer (22 to 25 s
        for 18,000 pods) and its pages cannot be fetched side by side, but separate namespaces can. Any failure of a namespace
        (no permission to list it, say) falls back to the single list of everything, which is the same data."""
        keep = (lambda pod: pod) if full else self._slim_pod
        single = lambda: [keep(p) for p in self._raw_pod_items(None)]
        if namespace:
            return [keep(p) for p in self._raw_pod_items(namespace)]
        try:
            names = self._cluster_overview_namespaces()
        except Exception:  # noqa: BLE001 - no right to list namespaces: the list of everything may still be allowed
            return single()
        if len(names) < PARALLEL_MIN_NAMESPACES:
            return single()
        read = lambda name: [keep(p) for p in self._raw_pod_items(name, log=False)]
        began = time.perf_counter()
        try:
            with ThreadPoolExecutor(max_workers=PARALLEL_READS, thread_name_prefix="pods") as pool:
                pods = [p for chunk in pool.map(read, names) for p in chunk]
        except Exception as error:  # noqa: BLE001 - same data from the single list
            timings.record("fallback", "parallel pod read failed", time.perf_counter() - began, error=type(error).__name__,
                           detail=(str(error).splitlines() or [""])[0][:160])
            return single()
        timings.record("api-list", "raw:parallel list_namespaced_pod", time.perf_counter() - began, namespaces=len(names), items=len(pods),
                       workers=PARALLEL_READS)
        return pods

    def _raw_pod_items(self, namespace, *, log=True):
        if namespace:
            reader, args = self._core.list_namespaced_pod, (namespace,)
        else:
            reader, args = self._core.list_pod_for_all_namespaces, ()

        def page(**options):
            answered, found = self._ask_go(lambda go: go.pod_page(
                self.kubeconfig, self._overview_context, namespace, options["limit"], self._overview_exec_env, options["_continue"], {}),
                api_raises=False, label="go:pods.raw")
            return found if answered else reader(*args, **options)

        return self._raw_items(page, log=log)

    @staticmethod
    def _slim_pod(pod):
        """What Capacity and Right-sizing read of a pod manifest (name, namespace, owner, node, phase, container resources):
        18,000 full manifests are hundreds of megabytes, this keeps a small fraction."""
        meta, spec, status = pod.get("metadata") or {}, pod.get("spec") or {}, pod.get("status") or {}
        return {"metadata": {k: meta[k] for k in ("name", "namespace", "uid", "ownerReferences") if k in meta},
                "spec": {"nodeName": spec.get("nodeName"),
                         "containers": [{"name": c.get("name"), "resources": c.get("resources") or {}} for c in spec.get("containers") or []],
                         "initContainers": [{k: c[k] for k in ("name", "resources", "restartPolicy") if k in c}
                                            for c in spec.get("initContainers") or []],
                         **{k: spec[k] for k in ("resources", "overhead") if k in spec}},
                "status": {"phase": status.get("phase")}}

    def list_pods_for_analysis(self, namespace=None, full=False):
        """Pod rows for the windows that analyse pods (Health check, Capacity, Right-sizing, Export diagnostics), which read manifests
        and need no table columns. In big-cluster mode they are built from the plain JSON without model objects (`_raw_items`):
        `full=True` keeps the whole manifest (Health check, diagnostics), otherwise only what Capacity and Right-sizing use. Rows
        carry name, namespace, node, the phase as status and the metrics usage; ready, restarts and age are not filled. Small
        clusters get the ordinary `list_pods`."""
        if not self.big:
            return self.list_pods(namespace)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="usage") as pool:
            usage_f = pool.submit(self.pod_usage, namespace)
            rows = []
            for raw in self._raw_pods(namespace, full):
                meta, spec = raw.get("metadata") or {}, raw.get("spec") or {}
                rows.append(PodRow(meta.get("name", ""), meta.get("namespace", ""), "", (raw.get("status") or {}).get("phase", ""), 0,
                                   spec.get("nodeName") or "", "", raw))
            usage = usage_f.result()
        return self._with_usage(rows, namespace, usage)

    def pod_pager(self, namespace=None, label_selector=None, field_selector=None):
        """A `PodPager` for the paged Pods list of a huge cluster."""
        return PodPager(self, namespace, label_selector=label_selector, field_selector=field_selector)

    def set_big(self, on):
        """Big-cluster mode: bigger list pages, the Overview reads only Warning events (server-side filter) instead of every event,
        and Health check, Capacity and pod lists read their kinds side by side. Small clusters keep the plain behaviour."""
        self.big = bool(on)
        self.page_size = BIG_PAGE_SIZE if on else PAGE_SIZE

    def api_client(self):
        """The kubernetes ApiClient of the connected cluster (for plugins, which may use the official client)."""
        if self._api_client is None:
            raise RuntimeError("not connected to a cluster")
        return self._api_client

    def load_contexts(self):
        """Returns (context names, active context name or None)."""
        try:
            contexts, active = config.list_kube_config_contexts(config_file=self.kubeconfig)
        except config.ConfigException:
            return [], None
        return [c["name"] for c in contexts], (active or {}).get("name")

    def is_connected(self):
        """True once connect() has succeeded for this service."""
        return self._core is not None

    def connect(self, context, variables=None):
        """Connect to a context. A failure is put into plain words (`connect_help.explain`): a sign-in helper that needs a terminal,
        a helper that is not installed, or an unreachable server (naming the kubeconfig's proxy-url when there is one).
        `variables` are the enabled plugins' variables for this cluster (`ClusterWorkspace.process_variables`); they reach the
        kubeconfig's sign-in helper (for example `aws eks get-token`) and nothing else."""
        connect_help.guard_helper_stdin()
        info = connect_help.auth_info(self.kubeconfig, context)
        if connect_help.missing_helper(info):  # say what to install; do not send a request that the cluster would refuse with 401
            raise ConnectionError(connect_help.explain(FileNotFoundError(2, "No such file or directory", info["exec"]), info))
        try:
            with timings.timed("connect", "connect"):
                self._connect(context, variables or {})
        except Exception as error:  # noqa: BLE001 - re-raised, only the wording changes
            text = connect_help.explain(error, connect_help.auth_info(self.kubeconfig, context))
            if text == str(error):
                raise
            raise ConnectionError(text) from error

    def apply_proxy(self, cfg, context):
        """Use the app's proxy for this context, unless its kubeconfig cluster names a proxy-url of its own (that one wins)."""
        if not self.proxy or connect_help.auth_info(self.kubeconfig, context).get("proxy"):
            return
        cfg.proxy = self.proxy
        cfg.no_proxy = ",".join(self.no_proxy or []) or None

    def _go_proxy(self, context):
        """`apply_proxy`'s decision for the Go helper: "" (no app proxy, or the kubeconfig names its own), "direct" (the server is
        in the bypass list) or the app proxy's address."""
        if not self.proxy:
            return ""
        info = connect_help.auth_info(self.kubeconfig, context)
        if info.get("proxy"):
            return ""
        return "direct" if should_bypass_proxies(info["server"], ",".join(self.no_proxy or [])) else self.proxy

    def _load_kube_config(self, context, cfg, variables):
        """Load `context` from the kubeconfig into `cfg`. The kubernetes client starts an exec helper with a copy of this
        process's environment, so the variables are added to the helper's `env` entries of this context's user instead: they
        reach no other process, are never written back to the file and never logged. Without an exec helper (or without
        variables) the kubeconfig is loaded as before."""
        path = self.kubeconfig or config.kube_config.KUBE_CONFIG_DEFAULT_LOCATION
        merged = config.kube_config.KubeConfigMerger(path).config if variables else None  # a ConfigNode, as the client reads it
        exec_block = None
        if merged is not None and merged.safe_get("contexts") and merged.safe_get("users"):
            ctx = merged["contexts"].get_with_name(context, safe=True)
            user_name = ctx["context"].safe_get("user") if ctx else None
            user = merged["users"].get_with_name(user_name, safe=True) if user_name else None
            exec_block = user["user"].safe_get("exec") if user else None  # the dict itself: changing it changes the kubeconfig data
        if exec_block is None:
            config.load_kube_config(config_file=self.kubeconfig, context=context, client_configuration=cfg)
            return
        env = [item for item in exec_block.get("env") or [] if item.get("name") not in variables]
        exec_block["env"] = env + [{"name": name, "value": value} for name, value in variables.items()]
        config.load_kube_config_from_dict(merged, context=context, client_configuration=cfg, persist_config=False)

    def _connect(self, context, variables=None):
        def unauthenticated(error):
            helper = connect_help.auth_info(self.kubeconfig, context).get("exec") or ""
            how = (f"Sign in to the cluster again with its sign-in helper (`{helper}`), then connect"
                   if helper else "Sign in to the cluster again, then connect")
            raise ConnectionError(f"The cluster did not accept the credentials (401 Unauthorized). {how}. "
                                  "Klotse does not run the sign-in: run it in a terminal first.") from error

        # Discovery can answer without a token on some clusters, so a rejected token would only show on the first list.
        # An access review needs a valid token and no extra rights (every signed-in user may create one), so a 401 here
        # fails the connection and the user sees the sign-in advice. Other answers are not treated as failures.
        go_discovered = checked_by_go = False
        if self.overview_backend is not None:  # also clears the value of an earlier connection
            self.overview_backend.set_proxy(self.kubeconfig, context, self._go_proxy(context))
        # Go goes before Python reads the kubeconfig, so a sign-in that fails for Go is not hidden behind Python's own failure.
        backend = self._go_backend()
        if backend is not None:
            try:
                with backend.slot(context) as wait, timings.timed("connect", "go:api-discovery", cluster=context, wait=wait):
                    backend.discovery(self.kubeconfig, context, variables or {}, "", "v1", timeout_seconds=10)
                go_discovered = True
            except (ApiException, *_GO_FAILURES) as error:
                if self._go_failed("go:api-discovery", error, context):
                    if getattr(error, "status", None) == 401:
                        unauthenticated(error)
                    raise
        if go_discovered:  # not after a failure: a dead server or a failing sign-in helper would be tried twice
            try:
                with backend.slot(context) as wait, timings.timed("connect", "go:credentials-review", cluster=context, wait=wait):
                    backend.authorization_review(self.kubeconfig, context, "", variables or {}, "check",
                                                 timeout_seconds=10,
                                                 authorizationVerb="list", authorizationResource="namespaces")
                checked_by_go = True
            except ApiException as e:
                if e.status == 401:
                    unauthenticated(e)
                checked_by_go = True
            except _GO_FAILURES as error:
                if self._go_failed("go:credentials-review", error, context):
                    raise
        cfg = client.Configuration()
        with connect_help.helper_failures() as failures:
            self._load_kube_config(context, cfg, variables or {})
        if failures:  # the client only logged it and carried on without credentials: report the helper, not the later error
            raise failures[0]
        self.apply_proxy(cfg, context)
        cfg.retries = 1  # the default (3 retries with backoff) makes a dead cluster take ~9s to report
        api = client.ApiClient(cfg)
        # Pod manifests (especially managedFields) can make list responses huge.
        # urllib3 decodes gzip automatically, but does not request it by default.
        api.set_default_header("Accept-Encoding", "gzip")
        core = client.CoreV1Api(api)
        if not go_discovered:
            try:
                core.get_api_resources(_request_timeout=10)  # fail fast on bad creds/unreachable
            except MaxRetryError as e:
                raise ConnectionError(f"Cannot reach the API server at {cfg.host}") from e
        if not checked_by_go:
            try:
                client.AuthorizationV1Api(api).create_self_subject_access_review(
                    {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
                     "spec": {"resourceAttributes": {"verb": "list", "resource": "namespaces"}}}, _request_timeout=10)
            except ApiException as e:
                if e.status == 401:
                    unauthenticated(e)
        if self.overview_backend is not None:
            self._overview_context = context
            self._overview_exec_env = dict(variables or {})
        self._api_client = api
        self._core = core
        self._apps = client.AppsV1Api(api)
        self._apis = {"core": core, "apps": self._apps, "batch": client.BatchV1Api(api),
                      "net": client.NetworkingV1Api(api), "storage": client.StorageV1Api(api),
                      "ext": client.ApiextensionsV1Api(api), "rbac": client.RbacAuthorizationV1Api(api),
                      "autoscaling": client.AutoscalingV2Api(api), "policy": client.PolicyV1Api(api),
                      "scheduling": client.SchedulingV1Api(api), "admission": client.AdmissionregistrationV1Api(api),
                      "discovery": client.DiscoveryV1Api(api), "coordination": client.CoordinationV1Api(api)}
        self._custom = client.CustomObjectsApi(api)

    @mutating
    def create_namespace(self, body):
        if (body.get("metadata") or {}).get("name"):
            answered, result = self._ask_go(lambda go: go.create_resource(
                self.kubeconfig, self._overview_context, self._overview_exec_env, "Namespace", None, body),
                "api-write", "go:namespace.create", fallback=False)
            if answered:
                return map_namespace(self._deserialize_go_object(result, "V1Namespace")) if result is not None else None
        return map_namespace(self._core.create_namespace(body))

    @mutating
    def create(self, kind, body):
        """Create a Deployment, DaemonSet, StatefulSet, Pod, ConfigMap or Secret from a manifest (like `kubectl create`);
        returns the stored row."""
        ns = (body.get("metadata") or {}).get("namespace") or "default"
        metadata = body.get("metadata") or {}
        if metadata.get("name") and not metadata.get("generateName"):
            result = self._ask_go(lambda go: go.create_resource(
                self.kubeconfig, self._overview_context, self._overview_exec_env, kind, ns, body), "api-write", "go:resource.create", fallback=False)[1]
            if result is not None:
                obj = self._deserialize_go_object(result, f"V1{kind}")
                if kind == "Pod":
                    return map_pod(obj)
                if kind == "Deployment":
                    return map_deployment(obj)
                if kind == "StatefulSet":
                    return map_statefulset(obj)
                return SPEC_BY_KIND[kind].mapper(obj)
        if kind == "Pod":
            return map_pod(self._core.create_namespaced_pod(ns, body))
        if kind == "Deployment":
            return map_deployment(self._apps.create_namespaced_deployment(ns, body))
        if kind == "StatefulSet":
            return map_statefulset(self._apps.create_namespaced_stateful_set(ns, body))
        if kind == "DaemonSet":
            return SPEC_BY_KIND["DaemonSet"].mapper(self._apps.create_namespaced_daemon_set(ns, body))
        if kind == "Service":
            return SPEC_BY_KIND["Service"].mapper(self._core.create_namespaced_service(ns, body))
        if kind in ("Ingress", "NetworkPolicy"):
            net = self._apis["net"]
            create = net.create_namespaced_ingress if kind == "Ingress" else net.create_namespaced_network_policy
            return SPEC_BY_KIND[kind].mapper(create(ns, body))
        if kind in ("Job", "CronJob"):
            batch = self._apis["batch"]
            create = batch.create_namespaced_job if kind == "Job" else batch.create_namespaced_cron_job
            return SPEC_BY_KIND[kind].mapper(create(ns, body))
        if kind == "ConfigMap":
            return SPEC_BY_KIND["ConfigMap"].mapper(self._core.create_namespaced_config_map(ns, body))
        if kind == "Secret":
            return SPEC_BY_KIND["Secret"].mapper(self._core.create_namespaced_secret(ns, body))
        raise ValueError(f"Creating {kind} is not supported")

    @mutating
    def patch_secret(self, namespace, name, patch):
        """Change a Secret with a merge patch that holds only what changed (a key set to None is removed). The values that
        were not touched are never sent back."""
        result = self._ask_go(lambda go: go.patch_secret(
            self.kubeconfig, self._overview_context, self._overview_exec_env, namespace, name, patch), "api-write", "go:secret.patch")[1]
        if result is not None:
            return SPEC_BY_KIND["Secret"].mapper(self._deserialize_go_object(result, "V1Secret"))
        return SPEC_BY_KIND["Secret"].mapper(self._core.patch_namespaced_secret(name, namespace, patch))

    @mutating
    def replace(self, kind, body):
        """Replace a resource with an edited manifest (like `kubectl replace`); returns the stored row."""
        meta, api = body["metadata"], self._core
        spec = SPEC_BY_KIND.get(kind)
        can_replace = kind in {"Namespace", "Pod", "Node", "ReplicaSet", "Deployment", "StatefulSet"} or (
            spec is not None and spec.editable)
        if can_replace:
            result = self._ask_go(lambda go: go.replace_resource(
                self.kubeconfig, self._overview_context, self._overview_exec_env, kind, meta["name"], meta.get("namespace") or None, body),
                "api-write", "go:resource.replace")[1]
            if result is not None:
                obj = self._deserialize_go_object(result, f"V1{kind}")
                if kind == "Namespace":
                    return map_namespace(obj)
                if kind == "Pod":
                    return map_pod(obj)
                if kind == "Node":
                    return map_node(obj)
                if kind == "Deployment":
                    return map_deployment(obj)
                if kind == "StatefulSet":
                    return map_statefulset(obj)
                if kind == "ReplicaSet":
                    return map_replicaset(obj)
                return spec.mapper(obj)
        if kind == "Namespace":
            return map_namespace(api.replace_namespace(meta["name"], body))
        if kind == "Pod":
            return map_pod(api.replace_namespaced_pod(meta["name"], meta["namespace"], body))
        if kind == "Node":
            return map_node(api.replace_node(meta["name"], body))
        apps = self._apps
        ns = meta.get("namespace")
        if kind == "ReplicaSet":
            return map_replicaset(apps.replace_namespaced_replica_set(meta["name"], ns, body))
        if kind == "Deployment":
            return map_deployment(apps.replace_namespaced_deployment(meta["name"], ns, body))
        if kind == "StatefulSet":
            return map_statefulset(apps.replace_namespaced_stateful_set(meta["name"], ns, body))
        spec = SPEC_BY_KIND.get(kind)
        if spec is None or not spec.editable:
            raise ValueError(f"Editing {kind} is not supported")
        api = self._apis[spec.api]
        if spec.namespaced:
            return spec.mapper(getattr(api, f"replace_namespaced_{spec.snake}")(meta["name"], ns, body))
        return spec.mapper(getattr(api, f"replace_{spec.snake}")(meta["name"], body))

    def dry_run_save(self, kind, body, creating=False, custom=None):
        """What the server would do with this manifest, without storing it: `{"ok": True, "stored": manifest}` (the object as the server
        would keep it, defaults and admission included) or `{"ok": False, "message": text}` (the server's own reason). It runs the same
        create / replace code as the real save with `dryRun=All` added to the request (`install_dry_run`), so it is not a change: not
        refused on a read-only cluster and not written to the change log. `custom` = (group, version, plural, namespaced) for a Gateway API kind."""
        install_dry_run(self._api_client)
        cls = type(self)
        if custom is not None:
            group, version, plural, namespaced = custom
            ns = (body.get("metadata") or {}).get("namespace") or ""
            name = (body.get("metadata") or {}).get("name", "")
            call = ((lambda: cls.create_custom.__wrapped__(self, group, version, plural, namespaced, body)) if creating else
                    (lambda: cls.replace_custom.__wrapped__(self, group, version, plural, namespaced, ns, name, body)))
        else:
            call = ((lambda: cls.create.__wrapped__(self, kind, body)) if creating else (lambda: cls.replace.__wrapped__(self, kind, body)))
        _dry.on = True
        try:
            stored = call()
        except ApiException as error:
            message = ""
            try:
                message = json.loads(error.body or "{}").get("message", "")
            except (ValueError, TypeError, AttributeError):
                pass
            return {"ok": False, "message": message or f"{error.status} {error.reason}"}
        except Exception as error:  # noqa: BLE001 - the user is told, nothing was stored
            return {"ok": False, "message": f"{type(error).__name__}: {error}"}
        finally:
            _dry.on = False
        raw = stored if isinstance(stored, dict) else getattr(stored, "raw", None)
        return {"ok": True, "stored": raw or {}}

    @mutating
    def scale(self, kind, name, namespace, replicas):
        """Set spec.replicas via the scale subresource."""
        resources = {"Deployment": ("deployments", "patch_namespaced_deployment_scale"),
                     "ReplicaSet": ("replicasets", "patch_namespaced_replica_set_scale"),
                     "StatefulSet": ("statefulsets", "patch_namespaced_stateful_set_scale")}
        resource = resources.get(kind)
        if resource is None:
            raise ValueError(f"Scaling {kind} is not supported")
        plural, method = resource
        if self._ask_go(lambda go: go.scale(
                self.kubeconfig, self._overview_context, self._overview_exec_env, plural, name, namespace, replicas), "api-write", "go:scale")[0]:
            return
        body = {"spec": {"replicas": replicas}}
        apps = self._apps
        getattr(apps, method)(name, namespace, body)

    FIELD_MANAGER = "klotse"

    def _dynamic_client(self):
        """A dynamic client for the connected cluster (it discovers the served kinds once, so it is built on first use and
        kept for as long as the connection is the same)."""
        from kubernetes import dynamic
        cached = getattr(self, "_dynamic", None)
        if cached is None or cached[0] is not self._api_client:
            self._dynamic = cached = (self._api_client, dynamic.DynamicClient(self._api_client))
        return cached[1]

    def apply_documents(self, docs, default_namespace="", dry_run=False):
        """Server-side apply of each manifest (what `kubectl apply --server-side` does) under the field manager `klotse`;
        conflicts with another manager are reported, never forced. A namespaced object without a namespace goes to
        `default_namespace`. dry_run=True asks the server to validate and report without storing anything.
        Returns [(kind, namespace, name, ok, message)], one per document in order: one failing document does not stop
        the others."""
        if not dry_run and getattr(self, "read_only", False):
            raise ReadOnlyError(READ_ONLY_MESSAGE)  # a dry run changes nothing, so a read-only cluster still allows it
        dyn = self._dynamic_client()
        results = []
        for doc in docs:
            meta = doc.get("metadata") or {}
            kind, name, ns = doc.get("kind", "?"), meta.get("name", "?"), meta.get("namespace") or ""
            try:
                resource = dyn.resources.get(api_version=doc["apiVersion"], kind=doc["kind"])
                ns = (ns or default_namespace) if resource.namespaced else ""
                answered = False
                if not resource.namespaced or ns:
                    api_version = doc["apiVersion"]
                    group, version = api_version.split("/", 1) if "/" in api_version else ("", api_version)
                    answered = self._ask_go(lambda go: go.apply_resource(
                        self.kubeconfig, self._overview_context, self._overview_exec_env, group, version, resource.name,
                        resource.namespaced, ns, name, self.FIELD_MANAGER, doc, dry_run),
                        "api-write", "go:manifest.apply", fallback=False)[0]
                if not answered:
                    options = {"dry_run": "All"} if dry_run else {}
                    dyn.server_side_apply(resource, body=doc, name=name, namespace=ns or None, force_conflicts=False,
                                          field_manager=self.FIELD_MANAGER, **options)
                results.append((kind, ns, name, True, "valid (dry run, nothing stored)" if dry_run else "applied"))
                if not dry_run:
                    _audit(self, "apply", [f"{kind} {ns + '/' if ns else ''}{name}"], "ok")
            except Exception as e:  # report every document's own outcome; the server's message says what is wrong
                results.append((kind, ns, name, False, getattr(e, "summary", None) and e.summary() or f"{type(e).__name__}: {e}"))
                if not dry_run:
                    _audit(self, "apply", [f"{kind} {ns + '/' if ns else ''}{name}"], "failed", results[-1][4])
        return results

    def my_permissions(self, namespace):
        """What the signed-in user may do in `namespace` (SelfSubjectRulesReview). The answer can be incomplete: some
        authorizers cannot list their rules, so `incomplete` is passed on and the "Can I?" check is the definite one."""
        result = self._ask_go(lambda go: go.authorization_review(
            self.kubeconfig, self._overview_context, namespace, self._overview_exec_env, "rules"), "api-read", "go:permissions.rules")[1]
        if result is None:
            api = client.AuthorizationV1Api(self._api_client)
            review = client.V1SelfSubjectRulesReview(spec=client.V1SelfSubjectRulesReviewSpec(namespace=namespace))
            status = api.create_self_subject_rules_review(review, _request_timeout=30).status
            resource_rules = [{"verbs": r.verbs or [], "groups": r.api_groups or [], "resources": r.resources or [],
                               "names": r.resource_names or []} for r in status.resource_rules or []]
            non_resource_rules = [{"verbs": r.verbs or [],
                                   "urls": getattr(r, "non_resource_urls", None) or getattr(r, "non_resource_ur_ls", None) or []}
                                  for r in status.non_resource_rules or []]
            incomplete, error = bool(status.incomplete), status.evaluation_error or ""
        else:
            status = result.get("status") or {}
            resource_rules = [{"verbs": r.get("verbs") or [], "groups": r.get("apiGroups") or [],
                               "resources": r.get("resources") or [], "names": r.get("resourceNames") or []}
                              for r in status.get("resourceRules") or []]
            non_resource_rules = [{"verbs": r.get("verbs") or [], "urls": r.get("nonResourceURLs") or []}
                                  for r in status.get("nonResourceRules") or []]
            incomplete, error = bool(status.get("incomplete")), status.get("evaluationError") or ""
        return {
            "resources": resource_rules, "urls": non_resource_rules, "incomplete": incomplete, "error": error}

    def can_i(self, verb, group, resource, namespace, name=""):
        """(allowed, reason) for one verb on one resource (`pods`, or `pods/log` for a subresource) in `namespace`
        (SelfSubjectAccessReview)."""
        resource, _, subresource = resource.partition("/")
        result = self._ask_go(lambda go: go.authorization_review(
            self.kubeconfig, self._overview_context, namespace, self._overview_exec_env, "check", authorizationVerb=verb,
            authorizationGroup=group, authorizationResource=resource, authorizationSubresource=subresource, authorizationName=name),
            "api-read", "go:permissions.check")[1]
        if result is None:
            attributes = client.V1ResourceAttributes(namespace=namespace or None, verb=verb, group=group, resource=resource,
                                                     subresource=subresource or None, name=name or None)
            review = client.V1SelfSubjectAccessReview(spec=client.V1SelfSubjectAccessReviewSpec(resource_attributes=attributes))
            status = client.AuthorizationV1Api(self._api_client).create_self_subject_access_review(review, _request_timeout=30).status
            return bool(status.allowed), status.reason or status.evaluation_error or ""
        status = result.get("status") or {}
        return bool(status.get("allowed")), status.get("reason") or status.get("evaluationError") or ""

    def _workload_api(self, kind):
        """(read, patch) for the kinds that can be disabled."""
        suffix = {"Deployment": "deployment", "DaemonSet": "daemon_set"}.get(kind)
        if suffix is None:
            raise ValueError(f"Disabling {kind} is not supported")
        return getattr(self._apps, f"read_namespaced_{suffix}"), getattr(self._apps, f"patch_namespaced_{suffix}")

    @mutating
    def disable_workload(self, kind, name, namespace, key, value):
        read, patch = self._workload_api(kind)
        patch(name, namespace, disable.disable_patch(kind, _raw(read(name, namespace)), key, value))

    @mutating
    def enable_workload(self, kind, name, namespace, key, value):
        read, patch = self._workload_api(kind)
        patch(name, namespace, disable.enable_patch(kind, _raw(read(name, namespace)), key, value))

    @mutating
    def set_hpa_bounds(self, name, namespace, minimum, maximum):
        api = self._apis["autoscaling"]
        live = _raw(api.read_namespaced_horizontal_pod_autoscaler(name, namespace))
        api.patch_namespaced_horizontal_pod_autoscaler(name, namespace, disable.bounds_patch(live, minimum, maximum))

    @mutating
    def restore_hpa_bounds(self, name, namespace):
        api = self._apis["autoscaling"]
        live = _raw(api.read_namespaced_horizontal_pod_autoscaler(name, namespace))
        api.patch_namespaced_horizontal_pod_autoscaler(name, namespace, disable.restore_bounds_patch(live))

    RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"

    @mutating
    def restart(self, kind, name, namespace):
        """Rollout restart, like `kubectl rollout restart`: stamp the pod template so the controller replaces the pods
        one by one with its normal update strategy."""
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"spec": {"template": {"metadata": {"annotations": {self.RESTART_ANNOTATION: stamp}}}}}
        method = {"Deployment": "patch_namespaced_deployment", "StatefulSet": "patch_namespaced_stateful_set",
                  "DaemonSet": "patch_namespaced_daemon_set"}.get(kind)
        if method is None:
            raise ValueError(f"Restarting {kind} is not supported")
        # A second restart with a fresh timestamp would trigger another rollout after an ambiguous response.
        if self._ask_go(lambda go: go.restart_resource(
                self.kubeconfig, self._overview_context, self._overview_exec_env, kind, name, namespace, stamp), "api-write", "go:resource.restart", fallback=False)[0]:
            return
        getattr(self._apps, method)(name, namespace, body)

    @staticmethod
    def manual_job_body(cronjob, stamp):
        """The Job `kubectl create job --from=cronjob/NAME` would make, as a manifest dict: the CronJob's job template, owned by
        the CronJob and marked as started by hand. The name is cut so it stays within Kubernetes' 63 characters."""
        meta, spec = cronjob.get("metadata") or {}, cronjob.get("spec") or {}
        template = spec.get("jobTemplate") or {}
        suffix = f"-manual-{stamp}"
        tmeta = template.get("metadata") or {}
        annotations = dict(tmeta.get("annotations") or {})
        annotations["cronjob.kubernetes.io/instantiate"] = "manual"
        body_meta = {"name": meta.get("name", "")[:63 - len(suffix)] + suffix, "namespace": meta.get("namespace"),
                     "labels": dict(tmeta.get("labels") or {}), "annotations": annotations}
        if meta.get("uid"):
            body_meta["ownerReferences"] = [{"apiVersion": "batch/v1", "kind": "CronJob", "name": meta.get("name"),
                                             "uid": meta["uid"], "controller": True, "blockOwnerDeletion": True}]
        return {"apiVersion": "batch/v1", "kind": "Job", "metadata": body_meta, "spec": template.get("spec") or {}}

    @mutating
    def trigger_cronjob(self, name, namespace):
        """Run a CronJob once now. Returns the new Job's name."""
        batch = self._apis["batch"]
        cronjob = _raw(self._read_typed_object("batch", "cronjobs", "CronJob", name, namespace,
                                              batch.read_namespaced_cron_job, timeout=None))
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%y%m%d%H%M%S")
        body = self.manual_job_body(cronjob, stamp)
        # The deterministic Job name prevents duplicate creation if the request outcome is ambiguous.
        if not self._ask_go(lambda go: go.create_resource(
                self.kubeconfig, self._overview_context, self._overview_exec_env, "Job", namespace, body), "api-write", "go:cronjob.run", fallback=False)[0]:
            batch.create_namespaced_job(namespace, body)
        return body["metadata"]["name"]

    @mutating
    def set_cronjob_suspended(self, name, namespace, suspend):
        if not self._ask_go(lambda go: go.set_cronjob_suspended(
                self.kubeconfig, self._overview_context, self._overview_exec_env, name, namespace, bool(suspend)), "api-write", "go:cronjob.suspend")[0]:
            self._apis["batch"].patch_namespaced_cron_job(name, namespace, {"spec": {"suspend": bool(suspend)}})

    def deployment_history(self, namespace, name):
        """The revisions of a Deployment, newest first (see k8s.rollout.history): its ReplicaSets, found through the
        Deployment's selector and kept only if it owns them."""
        deployment = _raw(self._read_typed_object("apps", "deployments", "Deployment", name, namespace,
                                                 self._apps.read_namespaced_deployment, timeout=None))
        selector = rollout.match_selector(((deployment.get("spec") or {}).get("selector") or {}).get("matchLabels"))
        items = self._go_typed_list("apps", "v1", "replicasets", "V1ReplicaSetList", namespace, {"label_selector": selector})
        if items is None:
            items = self._iter_list(self._apps.list_namespaced_replica_set, namespace, label_selector=selector)
        sets = [_raw(rs) for rs in items]
        return rollout.history(deployment, sets)

    @mutating
    def rollback_deployment(self, namespace, name, replica_set_name):
        """`kubectl rollout undo --to-revision`: put the pod template of one of the Deployment's own ReplicaSets back on the
        Deployment (a JSON patch replacing /spec/template, as kubectl does), which starts a normal rollout and becomes a
        new revision. A ReplicaSet the Deployment does not own is refused."""
        deployment = _raw(self._read_typed_object("apps", "deployments", "Deployment", name, namespace,
                                                 self._apps.read_namespaced_deployment, timeout=None))
        replica_set = _raw(self._read_typed_object("apps", "replicasets", "ReplicaSet", replica_set_name, namespace,
                                                  self._apps.read_namespaced_replica_set, timeout=None))
        if not rollout.owned_by(replica_set, deployment):
            raise ValueError(f"ReplicaSet {replica_set_name} does not belong to Deployment {name}.")
        template = rollout.rollback_template(replica_set)
        patch = [{"op": "replace", "path": "/spec/template", "value": template}]
        if not self._ask_go(lambda go: go.rollback_deployment(
                self.kubeconfig, self._overview_context, self._overview_exec_env, namespace, name, patch), "api-write", "go:deployment.rollback", fallback=False)[0]:
            self._apps.patch_namespaced_deployment(name, namespace, patch)

    def pods_by_selector(self, namespace, selector):
        """[(pod name, [container names], phase)] of the pods in `namespace` that match a label selector, for the multi-pod log
        view. Regular containers only. An empty selector is refused: it would match every pod."""
        if not str(selector).strip():
            raise ValueError("A label selector is needed.")
        found = []
        for pod in self._pod_items(namespace, label_selector=selector):
            names = [c.name for c in (pod.spec.containers or [])]
            found.append((pod.metadata.name, names, (pod.status.phase if pod.status else "") or ""))
        return sorted(found)

    def cronjob_pods(self, namespace, name, uid):
        """Find pods through CronJob -> Job -> Pod owner UIDs in one namespace, including old runs."""
        jobs = (_raw(job) for job in self._resource_items("jobs", namespace))
        owned = cronjob_job_uids(namespace, name, uid, jobs)
        if not owned:
            return []
        pods = (_raw(pod) for pod in self._pod_items(namespace))
        return cronjob_pod_info(namespace, owned, pods)

    def open_log_stream(self, namespace, pod, container=None, tail=500, timestamps=False, previous=False, since_seconds=None,
                        follow=True):
        """Returns a streaming urllib3 response; the caller reads and closes it. Following is off for the previous
        instance (that container has ended, there is nothing more to follow)."""
        extra = {"since_seconds": int(since_seconds)} if since_seconds else {}

        def python_stream():
            return self._core.read_namespaced_pod_log(pod, namespace, container=container,
                                                      follow=follow and not previous, tail_lines=tail,
                                                      timestamps=timestamps, previous=previous,
                                                      _preload_content=False, **extra)

        def fallback(error):
            if self._go_failed("go:pod-log-stream", error):
                raise error
            return python_stream()

        backend = self._go_backend()
        if backend is not None:
            try:
                return backend.pod_log_stream(self.kubeconfig, self._overview_context, self._overview_exec_env,
                                              namespace, pod, container, tail, timestamps, previous,
                                              int(since_seconds) if since_seconds else None, follow and not previous,
                                              fallback=fallback)
            except (ApiException, *_GO_FAILURES) as error:
                if self._go_failed("go:pod-log-stream", error):
                    raise
        return python_stream()

    @mutating
    def delete_pod(self, name, namespace, force=False, uid=""):
        """Delete one pod. With the `uid` of the pod the user chose, the server refuses to delete a replacement that took
        its name since the list was read (#651)."""
        # A retry without a UID could delete a replacement after a lost response.
        if uid and self._ask_go(lambda go: go.delete_pod(
                self.kubeconfig, self._overview_context, self._overview_exec_env, name, namespace, force, uid), "api-write", "go:pod.delete")[0]:
            return
        body = {}
        if force:
            body = {"grace_period_seconds": 0, "propagation_policy": "Background"}
        if uid:
            body["preconditions"] = client.V1Preconditions(uid=uid)
        options = {"body": client.V1DeleteOptions(**body)} if body else {}
        self._core.delete_namespaced_pod(name, namespace, _request_timeout=15, **options)

    # ---- API discovery (for the role editor's pickers) --------------------
    def _go_discovery(self, group="", version=None):
        model = "V1APIGroupList" if version is None else "V1APIResourceList"
        return self._ask_go(lambda go: go.discovery(self.kubeconfig, self._overview_context, self._overview_exec_env, group, version), "api-read", "go:api-discovery",
                            then=lambda payload: self._deserialize_go_object(payload, model), api_raises=False)[1]

    def discovery_groups(self):
        """[(group, preferred version)] for the core group and every API group the cluster serves (one call)."""
        found = self._go_discovery()
        if found is None:
            found = client.ApisApi(self._api_client).get_api_versions(_request_timeout=30)
        groups = found.groups or []
        return [("", "v1")] + [(g.name, g.preferred_version.version) for g in groups if g.preferred_version]

    def discovery_resources(self, group, version):
        """ApiResource entries of one group/version, subresources (`pods/log`) included."""
        found = self._go_discovery(group, version if group else "v1")
        if found is None:
            if group:
                found = self._custom.get_api_resources(group, version, _request_timeout=30)
            else:
                found = self._core.get_api_resources(_request_timeout=30)
        return [ApiResource(group, r.name, r.kind or "", bool(r.namespaced), version) for r in found.resources or []]

    @staticmethod
    def is_karpenter_group(group):
        """karpenter.sh and the cloud providers' groups (karpenter.k8s.aws, karpenter.azure.com, ...)."""
        return "karpenter" in (group or "").split(".")

    def karpenter_resources(self):
        """The Karpenter kinds this cluster serves, [ApiResource] (no subresources), NodePool and NodeClaim first. Empty
        when Karpenter is not installed. Two cheap discovery calls per Karpenter group, nothing else."""
        found = []
        for group, version in self.discovery_groups():
            if self.is_karpenter_group(group):
                found += [r for r in self.discovery_resources(group, version) if "/" not in r.name and r.kind]
        first = {"NodePool": 0, "NodeClaim": 1}
        return sorted(found, key=lambda r: (first.get(r.kind, 2), r.kind))

    def gateway_resources(self):
        """The Gateway API kinds this cluster serves, [ApiResource] (no subresources), GatewayClass, Gateway, HTTPRoute and GRPCRoute
        first. Empty when the Gateway API is not installed. One discovery call per version of the group, nothing else."""
        from .gateway import GROUP, order
        found = []
        for group, version in self.discovery_groups():
            if group == GROUP:
                found += [r for r in self.discovery_resources(group, version) if "/" not in r.name and r.kind]
        return order(found)

    def list_service_account_names(self):
        """[(namespace, name)] of every service account, for the binding editor's picker (names only, paged)."""
        items = self._go_metadata_list("serviceaccounts", None, None, None)
        if items is not None:
            return [(item["metadata"].get("namespace") or "", item["metadata"]["name"]) for item in items]
        return [(a.metadata.namespace or "", a.metadata.name)
                for a in self._iter_list(self._core.list_service_account_for_all_namespaces)]

    def list_secret_names(self, namespace):
        """Names of the secrets in a namespace, for the service account editor's pickers. Only metadata is requested
        from the API server (PartialObjectMetadataList), so no secret data is transferred. A client that cannot send
        the header makes this fail rather than download the secrets."""
        return self._metadata_names("secrets", self._core.list_namespaced_secret, namespace)

    def list_configmap_names(self, namespace):
        """Names of the config maps in a namespace (metadata only, like the secret names)."""
        return self._metadata_names("configmaps", self._core.list_namespaced_config_map, namespace)

    def _metadata_names(self, plural, list_fn, namespace, *, group=""):
        items = self._go_metadata_list(plural, namespace, None, None, group=group)
        if items is not None:
            return [item["metadata"]["name"] for item in items]
        accept = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"
        names, token = [], None
        while True:
            reply = list_fn(namespace, limit=500, _continue=token, _request_timeout=30,
                            _preload_content=False, _headers={"Accept": accept})
            page = json.loads(reply.data)
            names += [item["metadata"]["name"] for item in page.get("items") or []]
            token = (page.get("metadata") or {}).get("continue")
            if not token:
                return names

    def crd_group_names(self):
        """{API group: number of CRDs} for the navigator's Custom Resources > Groups sub items. Only metadata is requested
        (PartialObjectMetadataList): a CRD object carries its whole OpenAPI schema and can be very large, but its name is
        `<plural>.<group>`, which is all this needs."""
        api = self._apis["ext"]
        names = self._metadata_names("customresourcedefinitions",
                                     lambda _ns, **kw: api.list_custom_resource_definition(**kw), None,
                                     group="apiextensions.k8s.io")
        groups = {}
        for name in names:
            group = name.partition(".")[2]
            if group:
                groups[group] = groups.get(group, 0) + 1
        return groups

    def list_helm_releases(self, namespace=None):
        """The Helm releases of a namespace (or all), one row each with its newest revision, from the labels of their storage
        Secrets only: the Secrets are requested as PartialObjectMetadataList, so no release data (values, manifests) is
        transferred. Needs permission to list secrets."""
        items = []
        for item in self._secret_metadata(namespace, helm.LABEL_SELECTOR):
            meta = item.get("metadata") or {}
            items.append({"name": meta.get("name"), "namespace": meta.get("namespace", ""), "labels": meta.get("labels") or {},
                          "creationTimestamp": meta.get("creationTimestamp", "")})
        return [map_helm_release(row) for row in helm.release_rows(items)]

    def _search_metadata_page(self, api, infix, namespace, token, options):
        def ask(go):
            group = {"core": "", "apps": "apps", "batch": "batch", "net": "networking.k8s.io"}[api]
            plural = infix.replace("_", "") + ("es" if infix == "ingress" else "s")
            return go.metadata_page(self.kubeconfig, self._overview_context, namespace, search.PAGE_LIMIT, self._overview_exec_env,
                                    group, plural, token, options.get("label_selector", ""))

        return self._ask_go(ask, api_raises=False, label="go:search.metadata")[1]

    def search_objects(self, text, namespace=None, cancel=None, limit=search.HIT_LIMIT):
        """Find objects by name, label, kind or namespace across the common kinds (see `k8s/search.py` for the query words).
        Only metadata is requested (PartialObjectMetadataList), so no Secret data and no pod spec is transferred, a label term
        is also sent as a label selector, and nothing is kept. Bounded: at most `limit` hits, `search.MAX_PAGES` pages of
        `search.PAGE_LIMIT` objects per kind. Returns ([Hit], [note]); a kind that cannot be listed (no permission) is
        left out with a note, never an error. `cancel` is an object with is_set(), checked between pages."""
        query = search.parse_query(text)
        notes = [f"'{w}' is not a kind that is searched." for w in query.unknown_kinds]
        if query.empty:
            return [], notes
        if namespace:
            query.namespaces = [namespace] if not query.namespaces else query.namespaces
        accept = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"
        hits = []
        for kind, api, infix, namespaced in search.kinds_for(query):
            if cancel is not None and cancel.is_set():
                break
            client_api = self._apis[api]
            if not namespaced:
                calls = [(getattr(client_api, f"list_{infix}"), ())]
            elif len(query.namespaces) == 1:
                calls = [(getattr(client_api, f"list_namespaced_{infix}"), (query.namespaces[0],))]
            else:  # all namespaces; several `ns:` terms are filtered here
                calls = [(getattr(client_api, f"list_{infix}_for_all_namespaces"), ())]
            extra = {"label_selector": query.label_selector} if query.labels else {}
            for fn, args in calls:
                token, pages = None, 0
                try:
                    while True:
                        page = self._search_metadata_page(api, infix, args[0] if args else None, token, extra)
                        if page is None:
                            reply = fn(*args, limit=search.PAGE_LIMIT, _continue=token, _request_timeout=30,
                                       _preload_content=False, _headers={"Accept": accept}, **extra)
                            page = json.loads(reply.data)
                        for item in page.get("items") or []:
                            meta = item.get("metadata") or {}
                            if search.matches(meta, query):
                                hits.append(search.Hit(kind, meta.get("namespace", ""), meta.get("name", ""),
                                                       meta.get("creationTimestamp", ""), meta.get("labels") or {}))
                                if len(hits) >= limit:
                                    notes.append(f"Showing the first {limit} matches: narrow the search to see others.")
                                    return hits, notes
                        token = (page.get("metadata") or {}).get("continue")
                        pages += 1
                        if not token:
                            break
                        if pages >= search.MAX_PAGES or (cancel is not None and cancel.is_set()):
                            if pages >= search.MAX_PAGES:
                                notes.append(f"{kind}: only the first {pages * search.PAGE_LIMIT} objects were searched.")
                            break
                except ApiException as e:
                    notes.append(f"{kind}: not searched ({'no permission' if e.status == 403 else f'error {e.status}'}).")
                except (ValueError, OSError) as e:
                    notes.append(f"{kind}: not searched ({type(e).__name__}).")
        return hits, notes

    def helm_release(self, namespace, name):
        """One release in detail: {summary of the newest revision, values_user, values_all, history (newest first), skipped}.
        Reads the storage Secrets of this release only (its few revisions) and decodes them here; nothing is logged and the
        values are returned for the dialog to hide until the user reveals them."""
        if not helm.VALID_NAME.fullmatch(name or ""):
            raise helm.HelmError(f"'{name}' is not a release name.")
        found, skipped = [], 0
        selector = f"{helm.LABEL_SELECTOR},name={name}"
        if self._go_backend() is not None:
            revisions = self._secret_metadata(namespace, selector)
            secrets = []
            prefix = f"sh.helm.release.v1.{name}.v"
            for item in revisions:
                secret_name = ((item.get("metadata") or {}).get("name"))
                revision = secret_name[len(prefix):] if isinstance(secret_name, str) and secret_name.startswith(prefix) else ""
                if not revision.isascii() or not revision.isdigit():
                    skipped += 1
                    continue
                secrets.append(self._read_typed_object("", "secrets", "Secret", secret_name, namespace,
                                                       self._core.read_namespaced_secret, timeout=30))
        else:
            secrets = self._iter_list(self._core.list_namespaced_secret, namespace, label_selector=selector)
        for secret in secrets:
            try:
                found.append(helm.decode_release((secret.data or {}).get("release", "")))
            except helm.HelmError:
                skipped += 1
        if not found:
            raise helm.HelmError(f"No readable revision of release {name} in {namespace}.")
        found.sort(key=lambda r: r.get("version", 0), reverse=True)
        user, everything = helm.values_of(found[0])
        return {"summary": helm.summarize(found[0]), "values_user": user, "values_all": everything,
                "history": [helm.summarize(r) for r in found], "skipped": skipped}

    # (api, method infix, namespaced) of the kinds the Related view looks at; the rest comes from the registry
    _RELATED_BUILT_IN = {"Pod": ("core", "pod", True), "Node": ("core", "node", False), "Deployment": ("apps", "deployment", True),
                         "ReplicaSet": ("apps", "replica_set", True), "StatefulSet": ("apps", "stateful_set", True),
                         "DaemonSet": ("apps", "daemon_set", True)}

    def _related_api(self, kind):
        if kind in self._RELATED_BUILT_IN:
            api, snake, namespaced = self._RELATED_BUILT_IN[kind]
            return self._apis[api], snake, namespaced
        spec = SPEC_BY_KIND.get(kind)
        return (self._apis[spec.api], spec.snake, spec.namespaced) if spec is not None else None

    def read_workload_owner(self, owner):
        """Read the named owner in its namespace and reject a replacement with the same name."""
        api, snake, _ = self._related_api(owner.kind)
        reader = getattr(api, f"read_namespaced_{snake}")
        try:
            obj = self._read_typed_object("apps" if owner.kind != "Job" else "batch", snake.replace("_", "") + "s",
                                          owner.kind, owner.name, owner.namespace, reader)
        except ApiException as error:
            if error.status != 404:
                raise
            raise ValueError(f"{owner.kind} {owner.name} no longer exists in {owner.namespace}.") from None
        if workload_navigation.identity(owner.kind, {"metadata": _raw(obj.metadata)}) != owner:
            raise ValueError(f"{owner.kind} {owner.name} in {owner.namespace} no longer has the referenced UID.")
        mapper = {"Deployment": map_deployment, "ReplicaSet": map_replicaset, "StatefulSet": map_statefulset}.get(owner.kind)
        return [mapper(obj) if mapper else SPEC_BY_KIND[owner.kind].mapper(obj)]

    def list_workload_children(self, owner):
        """List all direct children in the owner's namespace, including across rollout revisions."""
        kind = workload_navigation.CHILD_KIND[owner.kind]
        api, snake, _ = self._related_api(kind)
        mapper = {"Pod": map_pod, "ReplicaSet": map_replicaset, "Job": SPEC_BY_KIND["Job"].mapper}[kind]
        if kind == "Pod":
            items = self._pod_items(owner.namespace)
        else:
            group, plural = ("apps", "replicasets") if kind == "ReplicaSet" else ("batch", "jobs")
            items = self._go_typed_list(group, "v1", plural, f"V1{kind}List", owner.namespace, {})
            if items is None:
                items = self._iter_list(getattr(api, f"list_namespaced_{snake}"), owner.namespace)
        return [mapper(obj) for obj in items
                if workload_navigation.directly_owned(kind, {"metadata": _raw(obj.metadata)}, owner)]

    def related_objects(self, kind, raw):
        """The objects related to one object (owners, what it owns, uses or is used by; see k8s.related), found by reading the
        manifests of the objects around it. Secrets are never fetched: only which pods name them is looked at, so no secret data
        is read. A kind or call that cannot be read (no permission, gone) just leaves its relations out."""
        service = self

        class Fetch:
            def get(self, kind, namespace, name):
                found = service._related_api(kind) if kind != "Secret" else None
                if found is None or not name:
                    return None
                api, snake, namespaced = found
                try:
                    reader = getattr(api, f"read_namespaced_{snake}") if namespaced else getattr(api, f"read_{snake}")
                    if kind in service._RELATED_BUILT_IN:
                        api_key = service._RELATED_BUILT_IN[kind][0]
                        return _raw(service._read_typed_object(
                            "" if api_key == "core" else api_key, snake.replace("_", "") + "s",
                            kind, name, namespace if namespaced else None, reader,
                        ))
                    spec = SPEC_BY_KIND[kind]
                    group, version, plural = service._resource_address(spec)
                    return _raw(service._read_typed_object(group, plural, kind, name,
                                                          namespace if namespaced else None, reader, version=version))
                except ApiException:
                    return None

            def list(self, kind, namespace, label_selector=None, field_selector=None):
                found = service._related_api(kind) if kind != "Secret" else None
                if found is None:
                    return []
                api, snake, namespaced = found
                options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
                try:
                    if kind == "Pod":
                        return [_raw(i) for i in itertools.islice(service._pod_items(namespace, **options),
                                                                   related.SCAN_LIMIT + 1)]
                    spec = SPEC_BY_KIND.get(kind)
                    if spec is not None:
                        return [_raw(i) for i in itertools.islice(
                            service._resource_items(spec.key, namespace, max_items=related.SCAN_LIMIT + 1, **options),
                            related.SCAN_LIMIT + 1,
                        )]
                    if not namespaced:
                        fn, args = getattr(api, f"list_{snake}"), ()
                    elif namespace:
                        fn, args = getattr(api, f"list_namespaced_{snake}"), (namespace,)
                    else:
                        fn, args = getattr(api, f"list_{snake}_for_all_namespaces"), ()
                    return [_raw(i) for i in itertools.islice(service._iter_list(fn, *args, **options), related.SCAN_LIMIT + 1)]
                except ApiException:
                    return []

        return related.related(kind, raw, Fetch())

    def list_service_names(self, namespace):
        """Names of the services of a namespace, for the Ingress editor's backend boxes."""
        items = self._go_typed_list("", "v1", "services", "V1ServiceList", namespace, {})
        if items is None:
            items = self._iter_list(self._core.list_namespaced_service, namespace)
        return [s.metadata.name for s in items]

    def list_pod_labels(self, namespace):
        """[(key, value)] of the labels on the pods of a namespace, for the selector boxes (metadata only, paged)."""
        accept = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"
        pairs, token = set(), None
        items = self._go_metadata_list("pods", namespace, None, None)
        if items is not None:
            return sorted({pair for item in items for pair in ((item.get("metadata") or {}).get("labels") or {}).items()})
        while True:
            reply = self._core.list_namespaced_pod(namespace, limit=500, _continue=token, _request_timeout=30,
                                                   _preload_content=False, _headers={"Accept": accept})
            page = json.loads(reply.data)
            for item in page.get("items") or []:
                pairs.update(((item.get("metadata") or {}).get("labels") or {}).items())
            token = (page.get("metadata") or {}).get("continue")
            if not token:
                return sorted(pairs)

    def list_ingress_class_names(self):
        """[(name, is_default)] of the cluster's IngressClasses, for the Ingress editor's class box."""
        flag = "ingressclass.kubernetes.io/is-default-class"
        items = self._go_typed_list("networking.k8s.io", "v1", "ingressclasses", "V1IngressClassList", None, {})
        if items is None:
            items = self._apis["net"].list_ingress_class(_request_timeout=30).items
        return [(c.metadata.name, ((c.metadata.annotations or {}).get(flag) == "true"))
                for c in items or []]

    @mutating
    def delete_resource(self, kind, name, namespace, uid, propagation=None):
        """Delete a deletable registry kind. The UID precondition keeps a replacement object that reused the name from being
        deleted. `propagation` ("Background", "Foreground" or "Orphan") says what happens to the objects it owns: a Job's pods
        are kept by default ("Orphan") unless the user asked for them to go too."""
        spec = SPEC_BY_KIND.get(kind)
        if spec is not None and spec.deletable:
            api_key, snake, namespaced = spec.api, spec.snake, spec.namespaced
        elif kind in WORKLOAD_DELETE_KINDS:
            api_key, snake, namespaced = "apps", {"Deployment": "deployment", "StatefulSet": "stateful_set",
                                                  "ReplicaSet": "replica_set"}[kind], True
        else:
            raise ValueError(f"Deleting {kind} is not supported")
        if not uid:
            raise ValueError(f"{kind} UID is missing; refresh the list first")
        if self._ask_go(lambda go: go.delete_resource(
                self.kubeconfig, self._overview_context, self._overview_exec_env, kind, namespace if namespaced else None, uid, propagation),
                "api-write", "go:resource.delete")[0]:
            return
        api = self._apis[api_key]
        body = client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=uid), propagation_policy=propagation)
        if namespaced:
            getattr(api, f"delete_namespaced_{snake}")(name, namespace, body=body, _request_timeout=15)
        else:
            getattr(api, f"delete_{snake}")(name, body=body, _request_timeout=15)

    @mutating
    def create_custom(self, group, version, plural, namespaced, body):
        """Create an instance of a custom resource from a manifest (the Gateway API kinds are edited this way)."""
        namespace = (body.get("metadata") or {}).get("namespace") or "default"
        metadata = body.get("metadata") or {}
        if metadata.get("name") and not metadata.get("generateName"):
            answered, result = self._ask_go(lambda go: go.create_custom(
                self.kubeconfig, self._overview_context, self._overview_exec_env, group, version, plural, namespaced, namespace if namespaced else None, body),
                "api-write", "go:custom.create", fallback=False)
            if answered:
                return result
        if namespaced:
            return self._custom.create_namespaced_custom_object(group, version, namespace, plural, body)
        return self._custom.create_cluster_custom_object(group, version, plural, body)

    @mutating
    def replace_custom(self, group, version, plural, namespaced, namespace, name, body):
        """Replace an instance with the edited manifest. The manifest carries the resourceVersion it was read with, so an
        object changed by someone else meanwhile is refused (409) instead of overwritten."""
        result = self._ask_go(lambda go: go.replace_custom(
            self.kubeconfig, self._overview_context, self._overview_exec_env, group, version, plural, namespaced, namespace if namespaced else None, name, body),
            "api-write", "go:custom.replace")[1]
        if result is not None:
            return result
        if namespaced:
            return self._custom.replace_namespaced_custom_object(group, version, namespace, plural, name, body)
        return self._custom.replace_cluster_custom_object(group, version, plural, name, body)

    @mutating
    def delete_custom(self, group, version, plural, namespaced, namespace, name, uid):
        """Delete an instance of a custom resource; the UID precondition keeps a replacement with the same name from being deleted."""
        if not uid:
            raise ValueError("The UID is missing; refresh the list first")
        answered, result = self._ask_go(lambda go: go.delete_custom(
            self.kubeconfig, self._overview_context, self._overview_exec_env, group, version, plural, namespaced, namespace if namespaced else None, name, uid),
            "api-write", "go:custom.delete")
        if answered:
            # The server answers a Status, or the object itself while finalizers hold it: that one is no V1Status.
            if result and result.get("kind") == "Status":
                return self._deserialize_go_object(result, "V1Status")
            return result or None
        body = client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=uid))
        if namespaced:
            return self._custom.delete_namespaced_custom_object(group, version, namespace, plural, name, body=body, _request_timeout=15)
        return self._custom.delete_cluster_custom_object(group, version, plural, name, body=body, _request_timeout=15)

    @mutating
    def cordon_node(self, name, unschedulable):
        if not self._ask_go(lambda go: go.cordon_node(
                self.kubeconfig, self._overview_context, self._overview_exec_env, name, unschedulable), "api-write", "go:node.cordon")[0]:
            self._core.patch_node(name, {"spec": {"unschedulable": unschedulable}}, _request_timeout=15)

    @mutating
    def delete_node(self, name, uid, force=False):
        if self._ask_go(lambda go: go.delete_node(
                self.kubeconfig, self._overview_context, self._overview_exec_env, name, uid, force), "api-write", "go:node.delete")[0]:
            return
        # Do not delete a replacement node that reused the selected node's name.
        self._core.delete_node(name, body=client.V1DeleteOptions(
            preconditions=client.V1Preconditions(uid=uid),
            grace_period_seconds=0 if force else None,
            propagation_policy="Background" if force else None), _request_timeout=15)

    _iter_list = _PagedList()

    @staticmethod
    def _paged(size, fn, *args, **kwargs):
        """Bound each API response and release each page before fetching the next."""
        token = None
        pages = items = 0
        spent = 0.0
        while True:
            began = time.perf_counter()
            page = fn(*args, limit=size, _continue=token, _request_timeout=30, **kwargs)
            spent += time.perf_counter() - began
            pages += 1
            items += len(page.items or [])
            yield from page.items
            token = page.metadata._continue if page.metadata else None
            del page
            if not token:
                break
        timings.record("api-list", getattr(fn, "__name__", "list"), spent, pages=pages, items=items)

    # ---- change watches: the UI reloads the visible list when one of these fires -------
    def watch_targets(self, key, namespace=None):
        """List calls to watch for a view: [(list_fn, args)]. Empty for views that are only polled."""
        core, apps = self._core, self._apps
        scoped = lambda api, snake: ((getattr(api, f"list_namespaced_{snake}"), (namespace,)) if namespace
                                     else (getattr(api, f"list_{snake}_for_all_namespaces"), ()))
        if key == "overview":
            return [(core.list_node, ()), scoped(core, "pod")]
        if key == "workloads":
            return [scoped(core, "pod")]
        if key == "nodes":
            return [(core.list_node, ())]
        if key == "namespaces":
            return [(core.list_namespace, ())]
        if key == "pods":
            return [scoped(core, "pod")]
        simple = {"deployments": "deployment", "replicasets": "replica_set", "statefulsets": "stateful_set"}
        if key in simple:
            return [scoped(apps, simple[key])]
        spec = SPEC_BY_KEY.get(key)
        if spec is None:
            return []
        api = self._apis[spec.api]
        if not spec.namespaced:
            return [(getattr(api, f"list_{spec.snake}"), ())]
        return [scoped(api, spec.snake)]

    def watch_changes_for_view(self, fn, args, stop, timeout=20):
        backend = self._go_backend()
        target = self._go_watch_target(fn, args) if backend is not None else None
        if target is None:
            if backend is not None:
                self._go_failed("go:watch.target")  # Go has no watch for this list: Python in strict mode too
            return self.watch_changes(fn, args, stop, timeout)
        group, version, plural, namespace = target

        def watch_go(resource_version, seconds):
            return backend.watch(self.kubeconfig, self._overview_context, namespace, self._overview_exec_env,
                                 group, version, plural, resource_version, seconds)

        return self.watch_changes(fn, args, stop, timeout, go_watch=watch_go,
                                  go_failed=lambda error: self._go_failed("go:watch", error))

    def _go_watch_target(self, fn, args):
        api = getattr(fn, "__self__", None)
        if api is getattr(self, "_custom", None):
            if getattr(fn, "__name__", "") == "list_namespaced_custom_object" and len(args) >= 4:
                return args[0], args[1], args[3], args[2]
            if getattr(fn, "__name__", "") == "list_cluster_custom_object" and len(args) >= 3:
                return args[0], args[1], args[2], None
            return None

        api_key = next((key for key, candidate in self._apis.items() if candidate is api), None)
        groups = {"core": "", "apps": "apps", "batch": "batch", "net": "networking.k8s.io",
                  "storage": "storage.k8s.io", "ext": "apiextensions.k8s.io", "rbac": "rbac.authorization.k8s.io",
                  "autoscaling": "autoscaling", "policy": "policy", "scheduling": "scheduling.k8s.io",
                  "admission": "admissionregistration.k8s.io", "discovery": "discovery.k8s.io",
                  "coordination": "coordination.k8s.io"}
        if api_key not in groups:
            return None

        method = getattr(fn, "__name__", "")
        namespace = None
        if method.startswith("list_namespaced_"):
            snake, namespace = method[len("list_namespaced_"):], args[0] if args else None
        elif method.startswith("list_") and method.endswith("_for_all_namespaces"):
            snake = method[len("list_"):-len("_for_all_namespaces")]
        elif method.startswith("list_"):
            snake = method[len("list_"):]
        else:
            return None

        plural = {"node": "nodes", "namespace": "namespaces", "pod": "pods",
                  "deployment": "deployments", "replica_set": "replicasets", "stateful_set": "statefulsets"}.get(snake)
        if plural is None:
            plural = next((key for key, spec in SPEC_BY_KEY.items()
                           if spec.api == api_key and spec.snake == snake), None)
        if plural is None:
            return None
        return groups[api_key], {"autoscaling": "v2"}.get(api_key, "v1"), plural, namespace

    @staticmethod
    def watch_changes(fn, args, stop, timeout=20, *, go_watch=None, go_failed=None):
        """Yield one item per change event of fn(*args) until `stop` is set. Starts from the current list
        version, resumes after each server-side timeout, and restarts from a fresh version after a 410 Gone."""
        if go_watch is not None:
            version = None
            while not stop.is_set():
                try:
                    event = go_watch(version, timeout)
                except Exception as error:
                    if stop.is_set():
                        return
                    if go_failed is not None and go_failed(error):  # strict mode: stay on Go; raising would end the watcher thread
                        if stop.wait(5):
                            return
                        version = None
                        continue
                    yield from KubeService.watch_changes(fn, args, stop, timeout)
                    return
                if stop.is_set():
                    return
                if event.get("type") == "ERROR":
                    version = None
                    continue
                version = event.get("resourceVersion") or version
                if event.get("type") and event["type"] != "BOOKMARK":
                    yield event["type"]
            return
        version = None
        while not stop.is_set():
            try:
                if version is None:
                    version = fn(*args, limit=1, _request_timeout=15).metadata.resource_version
                stream = watch.Watch()
                for event in stream.stream(fn, *args, resource_version=version, timeout_seconds=timeout,
                                           _request_timeout=timeout + 10):
                    if stop.is_set():
                        stream.stop()
                        return
                    obj = event.get("object")
                    if event.get("type") == "ERROR" or isinstance(obj, dict):
                        version = None
                        break
                    version = obj.metadata.resource_version or version
                    if event["type"] != "BOOKMARK":
                        yield event["type"]
            except ApiException:
                version = None
                if stop.wait(2):
                    return
            except Exception:
                version = None
                if stop.wait(5):  # network trouble: back off, then start over
                    return

    # ---- metrics-server (optional): every call degrades to "no data" ------
    def _metrics(self, plural, namespace=None, label_selector=None):
        """Items of metrics.k8s.io/v1beta1 <plural>, optionally narrowed by labels, or [] when unavailable."""
        try:
            answered, items = self._ask_go(lambda go: go.resources(
                self.kubeconfig, self._overview_context, namespace, self.page_size, self._overview_exec_env,
                "metrics.k8s.io", "v1beta1", plural, label_selector, None),
                "api-list", "go:metrics." + plural, api_raises=(403, 404))
            if answered:
                return items
        except ApiException:  # no metrics API, or no right to read it
            return []
        try:
            options = {"label_selector": label_selector} if label_selector else {}
            if namespace:
                page = self._custom.list_namespaced_custom_object(
                    "metrics.k8s.io", "v1beta1", namespace, plural, _request_timeout=10, **options)
            else:
                page = self._custom.list_cluster_custom_object("metrics.k8s.io", "v1beta1", plural, _request_timeout=10, **options)
            return page.get("items") or []
        except Exception:
            return []

    def openapi_document(self, path):
        """One OpenAPI v3 document of this cluster (for example `/openapi/v3/apis/apps/v1`) as a dict: the descriptions and field types the API
        server itself serves, for the YAML editor's schema help. Raises when the cluster has no OpenAPI v3 (before Kubernetes 1.24) or the account
        may not read it. Looking only."""
        parts = path.split("/")
        if len(parts) == 5 and parts[:4] == ["", "openapi", "v3", "api"]:
            group, version = "", parts[4]
        elif len(parts) == 6 and parts[:4] == ["", "openapi", "v3", "apis"] and parts[4]:
            group, version = parts[4:]
        else:
            return json.loads(self._get_text(path, "application/json", 60))
        answered, document = self._ask_go(lambda go: go.openapi(
            self.kubeconfig, self._overview_context, self._overview_exec_env, group, version), "api-read", "go:openapi", api_raises=False)
        return document if answered else json.loads(self._get_text(path, "application/json", 60))

    def find_prometheus(self):
        """Services that look like a Prometheus or VictoriaMetrics query endpoint, best first (`k8s.prometheus.candidates`), from the Services
        of every namespace (small objects). [] when none is found or Services may not be listed. Looking only."""
        try:
            services = [row.raw for row in self.list_resource("services")]
        except Exception:  # noqa: BLE001 - not permitted: the user can type the service by hand
            return []
        return prometheus.candidates(services)

    def _prometheus_lines(self, ref, promql, start, end, step, label):
        """One range query through the API server's service proxy: {line: [(t, value)]}."""
        return prometheus.parse_matrix(self._prometheus_get(ref, prometheus.range_path(ref, promql, start, end, step), 60), label)

    def _secret(self, source):
        """The token or password a URL source names. `source` is an environment variable name, or `file:` + a path. An environment
        variable is read on each request (an in-memory lookup). A file is read on first use and kept with its modification time; it is
        read again only when that time changes. The value is never stored in the settings or logged."""
        if source.startswith("file:"):
            path = source[len("file:"):]
            try:
                stamp = os.stat(path).st_mtime_ns
            except OSError as error:
                raise prometheus.PrometheusError(f"the secret file {path} cannot be read ({error.strerror or error})") from error
            kept = self._secrets.get(path)
            if kept is not None and kept[0] == stamp:
                return kept[1]
            try:
                with open(path, encoding="utf-8") as handle:
                    value = handle.read().strip()
            except (OSError, UnicodeDecodeError) as error:
                raise prometheus.PrometheusError(f"the secret file {path} cannot be read ({getattr(error, 'strerror', None) or error})") from error
            self._secrets[path] = (stamp, value)
            return value
        return os.environ.get(source, "")

    def _direct_get(self, ref, path, timeout):
        """A GET from this computer to a URL source (`origin` + path), with its authentication (see _secret). The app's HTTP(S) proxy is used
        unless the address is on its bypass list. Raises PrometheusError saying which step failed."""
        headers = {"Accept": "application/json"}
        if authorization := self._prometheus_authorization(ref):
            headers["Authorization"] = authorization
        url = ref["origin"] + path
        proxy, bypass = process_env.app_proxy()
        if proxy and proxy.lower().startswith("socks"):
            raise prometheus.PrometheusError("a SOCKS proxy is not used for URL sources (use an HTTP(S) proxy, or none)")
        if proxy and not should_bypass_proxies(url, ",".join(bypass)):
            handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        else:
            handler = urllib.request.ProxyHandler({}) if proxy else urllib.request.ProxyHandler()
        opener = urllib.request.build_opener(handler, MetricsRedirectPolicy())
        try:
            # nosec B310 - the address is the one the user typed for this source; only http and https are allowed (prometheus.parse_url)
            with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
                body = response.read(MAX_PROMETHEUS_BODY + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise prometheus.PrometheusError(f"{ref['origin']} refused the query (HTTP {error.code}); check the authentication and the path prefix") from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            # Transport errors may quote server-controlled text or credential-bearing redirect URLs.
            raise prometheus.PrometheusError(f"could not reach {ref['origin']} ({type(error).__name__})") from None
        if len(body) > MAX_PROMETHEUS_BODY:
            raise prometheus.PrometheusError("the answer is too large")
        return body.decode("utf-8", "replace")

    def _prometheus_authorization(self, ref):
        kind, source = ref.get("auth", ""), ref.get("auth_env", "")
        if not kind:
            return ""
        if not source:
            raise prometheus.PrometheusError("no secret is named for this source's authentication")
        secret = self._secret(source)
        if not secret:
            where = source[len("file:"):] if source.startswith("file:") else f"the environment variable {source}"
            raise prometheus.PrometheusError(f"{where} is empty or not set, so the source cannot be asked")
        if kind == "bearer":
            return f"Bearer {secret}"
        pair = f"{ref.get('auth_user', '')}:{secret}".encode("utf-8")
        return "Basic " + base64.b64encode(pair).decode("ascii")

    def _prometheus_get(self, ref, path, timeout):
        """The answer text for `path`: through the API server proxy, or, for a ref with `local_port` (a port-forward Klotse started), a GET to
        127.0.0.1 on that port: plain HTTP, or https when `scheme` is "https" (certificate errors are ignored only when `insecure` is set).
        Raises PrometheusError saying which step failed."""
        backend = self._go_backend()
        if backend is not None:
            try:
                if ref.get("url"):
                    mode, origin = "url", ref["origin"]
                    authorization = self._prometheus_authorization(ref)
                    proxy, bypass = process_env.app_proxy()
                    if proxy and proxy.lower().startswith("socks"):
                        return self._direct_get(ref, path, timeout)
                    proxy_set = bool(proxy)
                    use_proxy = bool(proxy and not should_bypass_proxies(origin + path, ",".join(bypass)))
                    return backend.prometheus_get(
                        self.kubeconfig, self._overview_context, self._overview_exec_env, mode, path, timeout,
                        origin=origin, insecure=ref.get("insecure", False), authorization=authorization,
                        proxy=proxy or "", proxy_set=proxy_set, use_proxy=use_proxy,
                    )
                if ref.get("local_port"):
                    return backend.prometheus_get(
                        self.kubeconfig, self._overview_context, self._overview_exec_env, "local", path, timeout,
                        scheme=ref.get("scheme") or "http", port=int(ref["local_port"]),
                        insecure=ref.get("insecure", False),
                    )
                return backend.prometheus_get(
                    self.kubeconfig, self._overview_context, self._overview_exec_env, "api", path, timeout,
                )
            except (ApiException, *_GO_FAILURES) as error:
                if self._go_failed("go:prometheus", error):
                    if isinstance(error, ApiException):
                        raise
                    raise prometheus.PrometheusError(f"the Go helper could not query the source: {error}") from error
        if ref.get("url"):
            return self._direct_get(ref, path, timeout)
        port = ref.get("local_port")
        if not port:
            return self._get_text(path, "application/json", timeout)
        if ref.get("scheme") == "https":
            context = ssl.create_default_context()
            if ref.get("insecure"):
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE  # nosec B501 - the user chose to ignore certificate errors for this forward
            connection = http.client.HTTPSConnection("127.0.0.1", int(port), timeout=timeout, context=context)
        else:
            connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            try:
                connection.request("GET", path, headers={"Accept": "application/json"})
                response = connection.getresponse()
                body = response.read(MAX_PROMETHEUS_BODY + 1)
            except ssl.SSLError as error:
                raise prometheus.PrometheusError(f"the certificate of 127.0.0.1:{port} was refused ({error.reason or error}); "
                                                 "tick Ignore certificate errors for this source to accept it") from error
            except OSError as error:
                raise prometheus.PrometheusError(f"could not connect to the port-forward on 127.0.0.1:{port}: {error}") from error
            if response.status != 200:
                raise prometheus.PrometheusError(f"connected to 127.0.0.1:{port}, but the query was refused (HTTP {response.status}); check the path prefix")
            if len(body) > MAX_PROMETHEUS_BODY:
                raise prometheus.PrometheusError("the answer is too large")
            return body.decode("utf-8", "replace")
        finally:
            connection.close()

    def prometheus_check(self, ref):
        """Raises when the service does not answer the Prometheus API through the API server proxy (no such service, no endpoints, no
        permission on services/proxy, not Prometheus); returns True when it does."""
        body = json.loads(self._prometheus_get(ref, prometheus.instant_path(ref, "up"), 30))
        if body.get("status") != "success":
            raise prometheus.PrometheusError(str(body.get("error") or "the source returned an error"))
        return True

    def prometheus_query_range(self, ref, promql, seconds):
        """{series: [(epoch seconds, value)]} of a PromQL query over the last `seconds`, one line per series, for a graph. Looking only."""
        end = time.time()
        start, step = end - seconds, prometheus.step_for(seconds)
        return prometheus.parse_matrix_series(self._prometheus_get(ref, prometheus.range_path(ref, promql, start, end, step), 60))

    def prometheus_metric_names(self, ref):
        """The metric names of the source for autocomplete, at most METRIC_NAMES_LIMIT. Asked once per query window, and only when the
        Preferences setting is on. Looking only."""
        return prometheus.parse_names(self._prometheus_get(ref, prometheus.metric_names_path(ref), 60))

    def prometheus_query(self, ref, promql):
        """[(labels, value)] of an instant PromQL query on the service `ref` (through the proxy, or a port-forward Klotse started). Looking only."""
        return prometheus.parse_vector(self._prometheus_get(ref, prometheus.instant_path(ref, promql), 30))

    def prometheus_history(self, ref, kind, namespace="", name="", selector="", seconds=3600):
        """({line: [(t, cores)]}, {line: [(t, MiB)]}) of a Pod (a line per container, and a total), a workload (a total and a line per current
        pod) or a Node, from the last `seconds`, read from the Prometheus / VictoriaMetrics service `ref`. Looking only."""
        end = time.time()
        start, step = end - seconds, prometheus.step_for(seconds)
        pods, nodes, label = (), (), ("container" if kind == "Pod" else "pod")
        if kind == "Pod":
            pods = [name]
        elif kind == "Node":
            node = self._read_typed_object("", "nodes", "Node", name, None, self._core.read_node)
            addresses = node.status.addresses or []
            nodes = [name] + [a.address for a in addresses if a.type == "InternalIP"]
            label = None
        else:
            pods = [p[0] for p in self.pods_by_selector(namespace, selector)]
            if not pods:
                return {}, {}
        window = "2m" if seconds <= 3600 else "5m"
        q = prometheus.queries(kind, namespace, pods, nodes, window)
        cpu = self._prometheus_lines(ref, q["cpu"], start, end, step, label)
        mem = self._prometheus_lines(ref, q["mem"], start, end, step, label)
        if kind == "Node" and not (cpu or mem):  # no `instance` match: try the `node` label
            cpu = self._prometheus_lines(ref, q["cpu_alt"], start, end, step, label)
            mem = self._prometheus_lines(ref, q["mem_alt"], start, end, step, label)
        return prometheus.to_chart(prometheus.with_total(cpu), prometheus.with_total(mem))

    def metrics_available(self):
        """True when this cluster serves the metrics.k8s.io API (metrics-server is installed and registered)."""
        try:
            self.discovery_resources("metrics.k8s.io", "v1beta1")
            return True
        except Exception:  # noqa: BLE001 - missing or not permitted: no metrics
            return False

    def metrics_sample(self, kind, namespace="", name="", selector=""):
        """One metrics-server reading for the usage chart: {line: (timestamp, cores, MiB)} for a Pod (a line per container, and a total),
        a Node (one line) or a set of pods picked by a label `selector` (a workload: a total and a line per pod). One small request, not
        a list of all pods. An object metrics-server has no reading for yet gives {}. Looking only."""
        def ask(go):
            if kind == "Node":
                return metrics_history.node_sample(go.resource(
                    self.kubeconfig, self._overview_context, None, self._overview_exec_env, "metrics.k8s.io", "v1beta1", "nodes", name))
            if kind == "Pod":
                return metrics_history.pod_sample(go.resource(
                    self.kubeconfig, self._overview_context, namespace, self._overview_exec_env, "metrics.k8s.io", "v1beta1", "pods", name))
            return metrics_history.workload_sample(go.resources(
                self.kubeconfig, self._overview_context, namespace, self.page_size, self._overview_exec_env,
                "metrics.k8s.io", "v1beta1", "pods", selector, None))

        try:
            answered, sample = self._ask_go(ask, "api-list", "go:metrics.sample")
            if answered:
                return sample
            api = self._custom
            if kind == "Node":
                return metrics_history.node_sample(api.get_cluster_custom_object("metrics.k8s.io", "v1beta1", "nodes", name, _request_timeout=15))
            if kind == "Pod":
                return metrics_history.pod_sample(api.get_namespaced_custom_object("metrics.k8s.io", "v1beta1", namespace, "pods", name, _request_timeout=15))
            found = api.list_namespaced_custom_object("metrics.k8s.io", "v1beta1", namespace, "pods", label_selector=selector, _request_timeout=15)
            return metrics_history.workload_sample(found.get("items") or [])
        except ApiException as error:
            if error.status == 404:
                return {}
            raise

    def node_usage(self, label_selector=None):
        """{node name: (cores, GiB)} currently in use. Usage is optional: a malformed sample is left out rather than failing
        the list it belongs to (#653)."""
        return self._node_usage_from_metrics(self._metrics("nodes", label_selector=label_selector))

    @staticmethod
    def _node_usage_from_metrics(items):
        usage = {}
        for i in items:
            try:
                usage[i["metadata"]["name"]] = (float(parse_quantity(i["usage"].get("cpu", 0))),
                                                float(parse_quantity(i["usage"].get("memory", 0))) / 2**30)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return usage

    def pod_usage(self, namespace=None, label_selector=None):
        """{(namespace, pod): (cores, MiB)} summed over containers."""
        usage = {}
        for i in self._metrics("pods", namespace, label_selector):
            try:  # a malformed sample is left out, not allowed to fail the list (#653)
                containers = i.get("containers") or []
                usage[(i["metadata"].get("namespace", ""), i["metadata"]["name"])] = (
                    sum(float(parse_quantity(c["usage"].get("cpu", 0))) for c in containers),
                    sum(float(parse_quantity(c["usage"].get("memory", 0))) for c in containers) / 2**20)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return usage

    def list_namespaces(self, label_selector=None, field_selector=None):
        options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
        items = self._go_typed_list("", "v1", "namespaces", "V1NamespaceList", None, options)
        if items is None:
            items = self._iter_list(self._core.list_namespace, **options)
        return [map_namespace(n) for n in items]

    def _pod_page(self, namespace, limit, token, options):
        answered, page = self._ask_go(lambda go: go.pod_page(
            self.kubeconfig, self._overview_context, namespace, limit, self._overview_exec_env, token, options),
            "api-list", "go:pods.page", then=lambda found: self._deserialize_go_object(found, "V1PodList"), api_raises=False)
        if answered:
            return page
        if namespace:
            return self._core.list_namespaced_pod(namespace, limit=limit, _continue=token, _request_timeout=30, **options)
        return self._core.list_pod_for_all_namespaces(limit=limit, _continue=token, _request_timeout=30, **options)

    def _pod_items(self, namespace=None, **options):
        if self._go_backend() is None:
            if namespace:
                return self._iter_list(self._core.list_namespaced_pod, namespace, **options)
            return self._iter_list(self._core.list_pod_for_all_namespaces, **options)

        def page(*, limit, _continue, _request_timeout, **selectors):
            return self._pod_page(namespace, limit, _continue, selectors)

        return self._iter_list(page, **options)

    def list_pods(self, namespace=None, label_selector=None, field_selector=None):
        options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
        items = self._pod_items(namespace, **options)
        if self.big:  # the metrics call follows the same label subset while the pages come in
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="usage") as pool:
                usage_f = pool.submit(self.pod_usage, namespace, label_selector)
                rows = [map_pod(p) for p in items]
                return self._with_usage(rows, namespace, usage_f.result())
        return self._with_usage([map_pod(p) for p in items], namespace, label_selector=label_selector)

    def _with_usage(self, rows, namespace=None, usage=None, label_selector=None):
        """Fill cpu_used/mem_used from metrics-server where it has data; rows it does not know stay -1."""
        usage = self.pod_usage(namespace, label_selector) if usage is None else usage
        if usage:
            for r in rows:
                if (r.namespace, r.name) in usage:
                    r.cpu_used, r.mem_used = usage[(r.namespace, r.name)]
        return rows

    def list_nodes(self, label_selector=None, field_selector=None):
        options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
        items = self._go_typed_list("", "v1", "nodes", "V1NodeList", None, options)
        if items is None:
            items = self._iter_list(self._core.list_node, **options)
        rows = [map_node(n) for n in items]
        usage = self.node_usage(label_selector)
        for r in rows:
            if r.name in usage:
                r.cpu_used, r.mem_used = usage[r.name]
        return rows

    def _get_text(self, path, accept="*/*", timeout=30):
        """The body of a GET on an API server path as text (for /metrics), with the client's own authentication. Raises on any error."""
        api = self._api_client
        cfg = api.configuration
        headers = dict(getattr(api, "default_headers", {}) or {})
        headers["Accept"] = accept
        for setting in cfg.auth_settings().values():
            if setting.get("in") == "header" and setting.get("value"):
                headers[setting["key"]] = setting["value"]
        response = api.rest_client.request("GET", f"{cfg.host}{path}", headers=headers, _request_timeout=timeout)
        status = getattr(response, "status", 200)
        if status and status >= 400:
            raise ApiException(status=status, reason=getattr(response, "reason", ""))
        data = response.data if getattr(response, "data", None) is not None else response.read()
        return data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)

    def _server_metrics(self):
        answered, text = self._ask_go(lambda go: go.server_metrics(
            self.kubeconfig, self._overview_context, self._overview_exec_env), "api-read", "go:server-metrics", api_raises=False)
        return text if answered else self._get_text("/metrics", timeout=60)

    def _server_version(self):
        answered, version = self._ask_go(lambda go: go.server_version(
            self.kubeconfig, self._overview_context, self._overview_exec_env), "api-read", "go:server-version", api_raises=False)
        return version if answered else client.VersionApi(self._api_client).get_code(_request_timeout=15).git_version

    def served_api_versions(self):
        """Every (group, version) the cluster serves, not only the preferred versions (the core group is ("", "v1"))."""
        found = self._go_discovery()
        if found is None:
            found = client.ApisApi(self._api_client).get_api_versions(_request_timeout=30)
        groups = found.groups or []
        return [("", "v1")] + [(g.name, v.version) for g in groups for v in g.versions or []]

    def trivy_reports(self, key):
        """The Trivy Operator's reports of one kind (a key of `k8s.trivy.KINDS`) as rows (`trivy.parse_table`), or None when the operator's
        custom resources are not in this cluster. Read as the server-side Table (the operator's own count columns), so the findings inside
        each report are not transferred; one report is read in full by `trivy_report`. Looking only."""
        plural = trivy.KINDS[key][0]
        path = f"/apis/{trivy.GROUP}/{trivy.VERSION}/{plural}"
        names, rows = [], []
        try:
            for page_names, page_rows in self._table_pages(path, {}, 500, with_meta=True):
                names = page_names
                rows += page_rows
        except ApiException as error:
            if error.status == 404:
                return None
            raise
        return trivy.parse_table(names, rows)

    def trivy_report(self, key, namespace, name):
        """One report in full (its vulnerabilities, checks or secrets), as the dict the operator wrote."""
        answered, report = self._ask_go(lambda go: go.resource(
            self.kubeconfig, self._overview_context, namespace, self._overview_exec_env,
            trivy.GROUP, trivy.VERSION, trivy.KINDS[key][0], name), "api-read", "go:trivy.report")
        if answered:
            return report
        return self._custom.get_namespaced_custom_object(trivy.GROUP, trivy.VERSION, namespace, trivy.KINDS[key][0], name, _request_timeout=60)

    def preflight_data(self):
        """(data, problems) for `k8s.preflight.check`: the server version, the API versions served, the server's deprecated-API request
        counts (None when /metrics may not be read), PodDisruptionBudgets, nodes and cert-manager Certificates. Looking only; a part
        that cannot be read is left out and named in `problems`, never fatal."""
        data, problems = {"served": [], "deprecated": None, "pdbs": [], "nodes": [], "certificates": [], "server_version": None}, []

        def attempt(label, read):
            try:
                return read()
            except Exception as error:  # noqa: BLE001 - one forbidden part must not hide the others
                problems.append(f"{label} ({type(error).__name__})")
                return None

        data["server_version"] = attempt("server version", self._server_version)
        data["served"] = attempt("API versions", self.served_api_versions) or []
        text = attempt("deprecated API requests (/metrics)", self._server_metrics)
        data["deprecated"] = preflight.parse_deprecated_metrics(text) if text is not None else None
        data["pdbs"] = attempt("PodDisruptionBudgets", lambda: [r.raw for r in self.list_resource("poddisruptionbudgets")]) or []
        data["nodes"] = attempt("nodes", lambda: [r.raw for r in self.list_nodes()]) or []

        def certificates():
            try:
                return list(self._custom_items("cert-manager.io", "v1", "certificates", None))
            except ApiException as error:
                if error.status == 404:  # cert-manager is not installed: nothing to check
                    return []
                raise

        data["certificates"] = attempt("certificates", certificates) or []
        return data, problems

    def _table_pages(self, path, params, limit, with_meta=False):
        """Pages of a server-side **Table** (what `kubectl get` asks for): yields (column names, rows) where a row is a list of cell
        strings. The API server sends a few short cells per object instead of the whole manifest, and nothing goes through the
        Kubernetes client's model deserialization, which costs about 3 ms per pod (18,000 pods: 59 s as pods, a fraction as a table).
        Raises on any problem (an old server, a proxy that strips the Accept header): callers fall back to the plain list."""
        api = self._api_client
        cfg = api.configuration
        headers = dict(getattr(api, "default_headers", {}) or {})
        headers["Accept"] = "application/json;as=Table;g=meta.k8s.io;v=v1"
        for setting in cfg.auth_settings().values():  # token (with the client's refresh hook) for exec / OIDC helpers
            if setting.get("in") == "header" and setting.get("value"):
                headers[setting["key"]] = setting["value"]
        token, pages, items, spent = None, 0, 0, 0.0
        parts = path.split("/")
        group, version, namespace = "", "", None
        if len(parts) == 4 and parts[1] == "api":
            version = parts[2]
        elif len(parts) == 6 and parts[1] == "api" and parts[3] == "namespaces":
            version, namespace = parts[2], parts[4]
        elif len(parts) == 5 and parts[1] == "apis":
            group, version = parts[2], parts[3]
        elif len(parts) == 7 and parts[1] == "apis" and parts[4] == "namespaces":
            group, version, namespace = parts[2], parts[3], parts[5]
        else:
            group, version = None, None
        use_go = group is not None and version is not None and not params.keys() - {"labelSelector", "fieldSelector"}
        while True:
            query = {**params, "limit": limit}
            if token:
                query["continue"] = token
            began = time.perf_counter()
            table = None
            if use_go:  # once the helper failed or is not in use, the remaining pages are read by Python
                use_go, table = self._ask_go(lambda go: go.table_page(
                    self.kubeconfig, self._overview_context, namespace, limit, self._overview_exec_env, parts[-1],
                    {k: v for k, v in query.items() if k != "limit"}, group, version), api_raises=False, label="go:table.page")
            if table is None:
                response = api.rest_client.request("GET", f"{cfg.host}{path}?{urlencode(query)}", headers=headers, _request_timeout=60)
                data = response.data if getattr(response, "data", None) is not None else response.read()
                table = json.loads(data)
            spent += time.perf_counter() - began
            if table.get("kind") != "Table":
                raise ValueError("the server did not answer with a Table")
            names = [c.get("name", "") for c in table.get("columnDefinitions") or []]
            if with_meta:  # (cells, the object's metadata) so a row can be tied to its object (labels, namespace)
                rows = [(r.get("cells") or [], (r.get("object") or {}).get("metadata") or {}) for r in table.get("rows") or []]
            else:
                rows = [r.get("cells") or [] for r in table.get("rows") or []]
            pages += 1
            items += len(rows)
            yield names, rows
            token = (table.get("metadata") or {}).get("continue")
            if not token:
                break
        timings.record("api-list", "table:" + path, spent, pages=pages, items=items)

    def _node_pod_counts_table(self):
        counts = {}
        selector = {"fieldSelector": "status.phase!=Succeeded,status.phase!=Failed"}
        for names, rows in self._table_pages("/api/v1/pods", selector, BIG_PAGE_SIZE * 2):
            column = names.index("Node")
            for cells in rows:
                node = cells[column] if column < len(cells) else None
                if node and node != "<none>":
                    counts[node] = counts.get(node, 0) + 1
        return counts

    def all_node_pod_counts(self):
        """{node: unfinished pods} for every node that has any, from one pass over all pods (nothing is serialized). In big-cluster
        mode the pass reads the server-side Table (see `_table_pages`); if that fails the plain pass below is used."""
        if self.big:
            try:
                return self._node_pod_counts_table()
            except Exception as error:  # noqa: BLE001 - fall back to the plain list
                # the timing log says why (error type and its first line, no URL parts beyond what the client puts in its message)
                timings.record("fallback", "node pod counts: table failed", 0.0, error=type(error).__name__,
                               detail=(str(error).splitlines() or [""])[0][:160])
        counts = {}
        for pod in self._pod_items(field_selector="status.phase!=Succeeded,status.phase!=Failed"):
            node = pod.spec.node_name
            if node:
                counts[node] = counts.get(node, 0) + 1
        return counts

    def node_pod_counts(self, names):
        """Count visible nodes concurrently, keeping each node's failure independent."""
        names = list(dict.fromkeys(names))
        if not names:
            return {}

        def count(name):
            selector = f"spec.nodeName={name},status.phase!=Succeeded,status.phase!=Failed"
            try:
                return name, sum(1 for _ in self._pod_items(field_selector=selector))
            except Exception:
                return name, None  # leave that node uncounted rather than failing the others

        with ThreadPoolExecutor(max_workers=min(NODE_COUNT_READS, len(names)), thread_name_prefix="node-count") as pool:
            return {name: value for name, value in pool.map(count, names) if value is not None}

    def read_pod(self, name, namespace):
        """One pod, freshly read (for a pod's own tab)."""
        row = map_pod(self._read_typed_object("", "pods", "Pod", name, namespace, self._core.read_namespaced_pod))
        try:  # just this pod's metrics; any failure leaves usage unknown
            item = self._pod_metrics(name, namespace)
            containers = item.get("containers") or []
            row.cpu_used = sum(float(parse_quantity(c["usage"].get("cpu", 0))) for c in containers)
            row.mem_used = sum(float(parse_quantity(c["usage"].get("memory", 0))) for c in containers) / 2**20
        except Exception:
            pass
        return row

    def read_persistent_volume(self, name):
        """Raw PersistentVolume manifest for plugin enrichment."""
        volume = self._read_typed_object("", "persistentvolumes", "PersistentVolume", name, None,
                                         self._core.read_persistent_volume)
        return self._api_client.sanitize_for_serialization(volume)

    def _pod_metrics(self, name, namespace):
        answered, item = self._ask_go(lambda go: go.resource(
            self.kubeconfig, self._overview_context, namespace, self._overview_exec_env, "metrics.k8s.io", "v1beta1", "pods", name),
            "api-read", "go:metrics.pod", api_raises=(403, 404))
        if answered:
            return item
        return self._custom.get_namespaced_custom_object(
            "metrics.k8s.io", "v1beta1", namespace, "pods", name, _request_timeout=10)

    def list_node_pods(self, node, label_selector=None, field_selector=None):
        selectors = [f"spec.nodeName={node}"]
        if field_selector:
            selectors.append(field_selector)
        options = {"label_selector": label_selector} if label_selector else {}
        rows = [map_pod(p) for p in self._pod_items(field_selector=",".join(selectors), **options)]
        return self._with_usage(rows, label_selector=label_selector) if rows else rows

    def read_pod_log(self, namespace, pod, container, tail=500, previous=False, *, limit_bytes=None):
        """The last `tail` lines of one container's log as text (not streamed), or of its previous run. Looking only."""
        if limit_bytes is not None and (not isinstance(limit_bytes, int) or limit_bytes <= 0):
            raise ValueError("limit_bytes must be a positive integer")
        if type(tail) is int:
            answered, text = self._ask_go(lambda go: go.pod_log(
                self.kubeconfig, self._overview_context, self._overview_exec_env, namespace, pod, container, tail, previous, limit_bytes),
                "api-read", "go:pod-log", then=lambda data: self._pod_log_text(data, limit_bytes), api_raises=False)
            if answered:
                return text
        options = dict(container=container, tail_lines=tail, previous=previous, _request_timeout=60)
        if limit_bytes is None:
            return self._core.read_namespaced_pod_log(pod, namespace, **options) or ""
        response = self._core.read_namespaced_pod_log(pod, namespace, limit_bytes=limit_bytes,
                                                      _preload_content=False, **options)
        try:
            # Even a server ignoring limit_bytes must not make the client allocate an unbounded body.
            data = response.read(limit_bytes + 1)
            return self._pod_log_text(data, limit_bytes)
        finally:
            response.close()
            response.release_conn()

    @staticmethod
    def _pod_log_text(data, limit_bytes):
        text = data[:limit_bytes].decode("utf-8", "replace")
        if limit_bytes is not None and len(data) > limit_bytes:
            text += "\n[later bytes cut: the server exceeded the log limit]\n"
        return text

    def rbac_data(self):
        """{roles, clusterroles, rolebindings, clusterrolebindings: [manifests], missing: [kinds that could not be read]} for the
        RBAC lookup, across all namespaces. Looking only."""
        keys = {"roles": "roles", "clusterroles": "clusterroles", "rolebindings": "rolebindings",
                "clusterrolebindings": "clusterrolebindings"}
        data, missing = {}, []
        for name, key in keys.items():
            try:
                data[name] = [row.raw for row in self.list_resource(key)]
            except Exception as error:  # noqa: BLE001 - one forbidden kind must not hide the others
                data[name] = []
                missing.append(f"{name} ({type(error).__name__})")
        data["missing"] = missing
        return data

    def health_data(self, namespace=None):
        """({kind key: [manifests]}, [what could not be read]) for `k8s.health.check`: pods, nodes, Deployments, StatefulSets,
        DaemonSets, claims and Services of one namespace (or all). Looking only; a kind the user may not list is left out and
        named, never fatal."""
        readers = {"pods": lambda: self.list_pods_for_analysis(namespace, full=True), "nodes": self.list_nodes,
                   "deployments": lambda: self.list_deployments(namespace), "statefulsets": lambda: self.list_statefulsets(namespace),
                   "daemonsets": lambda: self.list_resource("daemonsets", namespace),
                   "pvcs": lambda: self.list_resource("persistentvolumeclaims", namespace),
                   "services": lambda: self.list_resource("services", namespace)}
        data, problems = {}, []

        def run(read):
            try:
                return [row.raw for row in read()], None
            except Exception as error:  # noqa: BLE001 - one forbidden kind must not hide the others
                return None, type(error).__name__

        if self.big:  # seven reads that only wait for the API server: side by side (19.7 s one after another on 103 nodes / 2,700 pods)
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="health") as pool:
                answers = {key: pool.submit(run, read) for key, read in readers.items()}
                results = {key: future.result() for key, future in answers.items()}
        else:
            results = {key: run(read) for key, read in readers.items()}
        for key, (rows, error) in results.items():
            if error is None:
                data[key] = rows
            else:
                problems.append(f"{key} ({error})")
        return data, problems

    def _metadata_list(self, list_fn, *args):
        """[{"metadata": {...}}] of a list read as PartialObjectMetadataList: names, labels, annotations and owners only, so no Secret
        data is transferred (a client that cannot send the header makes this fail rather than download the objects)."""
        accept = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"
        items, token = [], None
        while True:
            reply = list_fn(*args, limit=500, _continue=token, _request_timeout=30, _preload_content=False, _headers={"Accept": accept})
            page = json.loads(reply.data)
            items += [{"metadata": item.get("metadata") or {}} for item in page.get("items") or []]
            token = (page.get("metadata") or {}).get("continue")
            if not token:
                return items

    def pod_security_data(self, namespace=None):
        """({"pods": [manifests], "namespaces": [manifests]}, problems) for `k8s.pod_security.check`. Whole manifests, since the securityContext
        of every container is judged (plain JSON in big-cluster mode); a part that cannot be read is named, never fatal. Looking only."""
        data, problems = {"pods": [], "namespaces": []}, []
        try:
            data["pods"] = [row.raw for row in self.list_pods_for_analysis(namespace, full=True)]
        except Exception as error:  # noqa: BLE001
            problems.append(f"pods ({type(error).__name__})")
        try:
            data["namespaces"] = [row.raw for row in self.list_namespaces()]
        except Exception as error:  # noqa: BLE001 - the pods can still be judged
            problems.append(f"namespaces ({type(error).__name__})")
        return data, problems

    def unused_data(self, namespace=None):
        """(data, problems, missing) for `k8s.unused.find_unused`: the manifests that *refer* to ConfigMaps, Secrets and claims (pods,
        workloads, Ingresses, Service Accounts) and the objects to judge (ConfigMaps and Secrets as metadata only, claims). Looking
        only. `problems` names what could not be read; `missing` lists the reference sources among them: without those the answer
        would wrongly call used objects unused, so the caller must not show a list."""
        core = self._core
        def metadata(plural, one, every):
            items = self._go_metadata_list(plural, namespace, None, None)
            if items is not None:
                return items
            return self._metadata_list(one, namespace) if namespace else self._metadata_list(every)

        readers = {
            "pods": lambda: [row.raw for row in self.list_pods_for_analysis(namespace, full=True)],
            "deployments": lambda: [row.raw for row in self.list_deployments(namespace)],
            "statefulsets": lambda: [row.raw for row in self.list_statefulsets(namespace)],
            "daemonsets": lambda: [row.raw for row in self.list_resource("daemonsets", namespace)],
            "jobs": lambda: [row.raw for row in self.list_resource("jobs", namespace)],
            "cronjobs": lambda: [row.raw for row in self.list_resource("cronjobs", namespace)],
            "ingresses": lambda: [row.raw for row in self.list_resource("ingresses", namespace)],
            "serviceaccounts": lambda: [row.raw for row in self.list_resource("serviceaccounts", namespace)],
            "configmaps": lambda: metadata("configmaps", core.list_namespaced_config_map, core.list_config_map_for_all_namespaces),
            "secrets": lambda: metadata("secrets", core.list_namespaced_secret, core.list_secret_for_all_namespaces),
            "pvcs": lambda: [row.raw for row in self.list_resource("persistentvolumeclaims", namespace)],
        }

        def run(read):
            try:
                return read(), None
            except Exception as error:  # noqa: BLE001 - one forbidden kind must not hide the others
                return None, type(error).__name__

        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="unused") as pool:
            answers = {key: pool.submit(run, read) for key, read in readers.items()}
            results = {key: future.result() for key, future in answers.items()}
        data, problems = {}, []
        for key, (items, error) in results.items():
            if error is None:
                data[key] = items
            else:
                problems.append(f"{key} ({error})")
        judged = ("configmaps", "secrets", "pvcs")
        missing = [key for key in readers if key not in judged and key not in data]
        return data, problems, missing

    def capacity_data(self):
        """(nodes, pods) for the Capacity window; in big-cluster mode the two lists are read side by side."""
        if not self.big:
            return self.list_nodes(), self.list_pods(None)
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="capacity") as pool:
            nodes_f, pods_f = pool.submit(self.list_nodes), pool.submit(self.list_pods_for_analysis, None)
            return nodes_f.result(), pods_f.result()

    def drain_preview_data(self, node):
        """(pod manifests on the node, PodDisruptionBudget manifests of the cluster) for `k8s.drain_plan.plan`. Looking only.
        The budgets are None when they cannot be read, which is not the same as a cluster without budgets."""
        pods = [r.raw for r in self.list_node_pods(node)]
        try:
            budgets = [r.raw for r in self.list_resource("poddisruptionbudgets")]
        except Exception:  # noqa: BLE001 - no permission to read budgets: the preview says that it does not know them
            budgets = None
        return pods, budgets

    def _list_apps(self, all_fn, ns_fn, mapper, namespace, label_selector, field_selector, plural, model):
        options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
        items = self._go_typed_list("apps", "v1", plural, model, namespace, options)
        if items is None:
            items = self._iter_list(ns_fn, namespace, **options) if namespace else self._iter_list(all_fn, **options)
        return [mapper(i) for i in items]

    def list_replicasets(self, namespace=None, label_selector=None, field_selector=None):
        a = self._apps
        return self._list_apps(a.list_replica_set_for_all_namespaces, a.list_namespaced_replica_set, map_replicaset, namespace,
                               label_selector, field_selector, "replicasets", "V1ReplicaSetList")

    def list_deployments(self, namespace=None, label_selector=None, field_selector=None):
        a = self._apps
        return self._list_apps(a.list_deployment_for_all_namespaces, a.list_namespaced_deployment, map_deployment, namespace,
                               label_selector, field_selector, "deployments", "V1DeploymentList")

    def list_statefulsets(self, namespace=None, label_selector=None, field_selector=None):
        a = self._apps
        return self._list_apps(a.list_stateful_set_for_all_namespaces, a.list_namespaced_stateful_set, map_statefulset, namespace,
                               label_selector, field_selector, "statefulsets", "V1StatefulSetList")

    SECRET_METADATA_ACCEPT = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"

    def _go_metadata_list(self, plural, namespace, label_selector, field_selector, *, group=""):
        return self._ask_go(lambda go: go.resources(
            self.kubeconfig, self._overview_context, namespace, 500, self._overview_exec_env, group, "v1", plural,
            label_selector, field_selector, metadata_only=True), "api-list", "go:metadata." + plural, api_raises=False)[1]

    def _secret_metadata(self, namespace, label_selector=None, field_selector=None):
        """The Secrets' metadata (names, labels, annotations, owners, creation time) as plain dicts: requested as
        PartialObjectMetadataList, so no Secret data or type is transferred. Paged like the other lists."""
        items = self._go_metadata_list("secrets", namespace, label_selector, field_selector)
        if items is not None:
            return items
        core = self._core
        fn, args = ((core.list_namespaced_secret, (namespace,)) if namespace else (core.list_secret_for_all_namespaces, ()))
        options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
        items, token = [], None
        while True:
            reply = fn(*args, limit=500, _continue=token, _request_timeout=30, _preload_content=False,
                       _headers={"Accept": self.SECRET_METADATA_ACCEPT}, **options)
            page = json.loads(reply.data)
            items += page.get("items") or []
            token = (page.get("metadata") or {}).get("continue")
            if not token:
                return items

    def _secret_table(self, namespace, label_selector=None, field_selector=None):
        """Secrets as the server's Table, the columns `kubectl get secrets` prints: name, type, data count, age. The API server
        reads each object but sends only these cells, never the data. Returns [{"metadata", "type", "keys"}]; raises when the
        Table cannot be read (the caller falls back to the metadata list)."""
        path = f"/api/v1/namespaces/{namespace}/secrets" if namespace else "/api/v1/secrets"
        params = {k: v for k, v in (("labelSelector", label_selector), ("fieldSelector", field_selector)) if v}
        entries = []
        for names, rows in self._table_pages(path, params, 500, with_meta=True):
            column = {name: index for index, name in enumerate(names)}
            for cells, metadata in rows:
                entries.append({"metadata": metadata, "type": cells[column["Type"]], "keys": cells[column["Data"]]})
        return entries

    def _secret_rows(self, namespace, **options):
        """The Secret rows of a list: type and key count from the server's Table when it can be read, else the metadata list
        (where they show as --). The data itself is never transferred for the list."""
        try:
            entries = self._secret_table(namespace, **options)
        except (ApiException, ValueError, KeyError):  # an old server, or a proxy that strips the Table Accept header: the metadata list
            return [map_secret_metadata(item) for item in self._secret_metadata(namespace, **options)]
        rows = []
        for entry in entries:
            row = map_secret_metadata({"metadata": entry["metadata"]})
            row.type = str(entry["type"] or "")
            row.keys = int(entry["keys"]) if str(entry["keys"]).isdigit() else UNKNOWN_CELL
            if row.type != "kubernetes.io/tls":  # known from the type alone, so it stays n/a after the Secret is opened too
                row.expires = row.subject = NOT_APPLICABLE
            rows.append(row)
        return rows

    def read_secret(self, namespace, name):
        """One Secret in full (data and type), for Details, decode and edit. The list only has the metadata."""
        secret = self._read_typed_object("", "secrets", "Secret", name, namespace,
                                         self._core.read_namespaced_secret, timeout=30)
        return map_secret(secret)

    def list_resource(self, key, namespace=None, label_selector=None, field_selector=None):
        """Generic list for the specs in resources.py; events come back newest first."""
        spec = SPEC_BY_KEY[key]
        options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
        if key == "secrets":  # the list reads metadata only; a Secret's data is read when it is opened (read_secret)
            return self._secret_rows(namespace, **options)
        rows = [spec.mapper(i) for i in self._resource_items(key, namespace, **options)]
        if key == "events":
            rows.sort(key=lambda r: r.ts, reverse=True)
        return rows

    EVENTS_SHOWN = 200

    def list_object_events(self, namespace, uid):
        """The events about one object (matched by its UID, so a recreated object does not show its predecessor's),
        newest first, at most EVENTS_SHOWN. `namespace` is empty for cluster-scoped objects (Node events live in
        `default`, so those are searched in every namespace)."""
        if not uid:
            raise ValueError("The object has no UID; refresh the list first.")
        options = {"field_selector": f"involvedObject.uid={uid}"}
        model = "CoreV1EventList" if hasattr(client, "CoreV1EventList") else "V1EventList"
        items = self._go_typed_list("", "v1", "events", model, namespace, options)
        if items is None:
            core = self._core
            fn, args = ((core.list_namespaced_event, (namespace,)) if namespace else (core.list_event_for_all_namespaces, ()))
            items = self._iter_list(fn, *args, **options)
        rows = [SPEC_BY_KEY["events"].mapper(e) for e in items]
        rows.sort(key=lambda r: r.ts, reverse=True)
        return rows[:self.EVENTS_SHOWN]

    def _go_typed_list(self, group, version, plural, model, namespace, options, *, max_items=0):
        return self._ask_go(lambda go: go.resources(
            self.kubeconfig, self._overview_context, namespace, self.page_size, self._overview_exec_env, group, version, plural,
            options.get("label_selector"), options.get("field_selector"), max_items=max_items),
            "api-list", "go:list." + plural, then=lambda items: self._deserialize_overview(items, model), api_raises=False)[1]

    @staticmethod
    def _resource_address(spec):
        group = {
                "core": "", "apps": "apps", "batch": "batch",
                "net": "networking.k8s.io", "storage": "storage.k8s.io",
                "ext": "apiextensions.k8s.io", "rbac": "rbac.authorization.k8s.io",
                "policy": "policy", "scheduling": "scheduling.k8s.io",
                "discovery": "discovery.k8s.io", "coordination": "coordination.k8s.io",
                "autoscaling": "autoscaling", "admission": "admissionregistration.k8s.io",
        }.get(spec.api)
        version = "v2" if spec.api == "autoscaling" else "v1"
        plural = "customresourcedefinitions" if spec.key == "crds" else spec.key
        return group, version, plural

    def _resource_items(self, key, namespace=None, *, max_items=0, **options):
        spec = SPEC_BY_KEY[key]
        if key != "secrets":
            group, version, plural = self._resource_address(spec)
            if group is not None:
                list_type = version.upper() + spec.kind + "List"
                if key == "events" and hasattr(client, "CoreV1EventList"):
                    list_type = "CoreV1EventList"
                items = self._go_typed_list(group, version, plural, list_type,
                                            namespace if spec.namespaced else None, options, max_items=max_items)
                if items is not None:
                    return iter(items)
        api = self._apis[spec.api]
        if not spec.namespaced:
            return self._iter_list(getattr(api, f"list_{spec.snake}"), **options)
        if namespace:
            return self._iter_list(getattr(api, f"list_namespaced_{spec.snake}"), namespace, **options)
        return self._iter_list(getattr(api, f"list_{spec.snake}_for_all_namespaces"), **options)

    def list_custom_objects(self, group, version, plural, namespaced, namespace=None, kind=None,
                            label_selector=None, field_selector=None):
        """Instances of a custom resource: one namespace, or every namespace for a namespaced kind. `kind` lets a
        well-known resource (Karpenter's NodePool, NodeClaim) fill the extra columns it has."""
        items = self._custom_items(group, version, plural, namespace if namespaced else None,
                                   label_selector, field_selector)
        return [map_custom_object(i, group=group, kind=kind) for i in items]

    def _custom_items(self, group, version, plural, namespace, label_selector=None, field_selector=None):
        answered, found = self._ask_go(lambda go: go.resources(
            self.kubeconfig, self._overview_context, namespace, 500, self._overview_exec_env, group, version, plural,
            label_selector, field_selector), "api-list", "go:custom-resources", api_raises=(403, 404))
        if answered:
            return found
        api = self._custom
        if namespace:
            fn, args = api.list_namespaced_custom_object, (group, version, namespace, plural)
        else:  # cluster-scoped kinds, or a namespaced kind across all namespaces
            fn, args = api.list_cluster_custom_object, (group, version, plural)
        options = {k: v for k, v in (("label_selector", label_selector), ("field_selector", field_selector)) if v}
        return self._iter_dicts(fn, *args, **options)

    @staticmethod
    def _iter_dicts(fn, *args, **kwargs):
        """Like _iter_list, but custom objects come back as plain dicts."""
        token = None
        while True:
            page = fn(*args, limit=500, _continue=token, _request_timeout=30, **kwargs)
            yield from page.get("items") or []
            token = (page.get("metadata") or {}).get("continue")
            if not token:
                break

    def _overview_events(self, namespace=None):
        """One streaming pass: (newest 25 events, warning count, newest warnings for the drill-down)."""
        mapper = SPEC_BY_KEY["events"].mapper
        recent, warned = [], []
        count = 0
        # big-cluster mode asks the server for Warning events only (a cluster with ~8,000 events took ~5 s to list); the recent
        # list then shows the newest warnings, not every type
        selector = {"field_selector": "type=Warning"} if self.big else {}
        for seq, event in enumerate(self._resource_items("events", namespace, **selector)):
            ts = event.last_timestamp or event.event_time or event.metadata.creation_timestamp or MIN_TS
            keep_newest(recent, 25, ts, seq, event)
            if event.type == "Warning":
                count += 1
                keep_newest(warned, OVERVIEW_LIST_CAP, ts, seq, event)

        def rows(heap, **kw):
            return [mapper(e, **kw) for _, _, e in sorted(heap, key=lambda x: (x[0], x[1]), reverse=True)]

        # the 25 recent rows are shown at once; the (up to 500) warnings only serialize when a row is selected
        return rows(recent), count, rows(warned, lazy=True)

    def _overview_pods_by_phase(self, namespace=None):
        """Overview pod numbers for a huge cluster without decoding every pod, or None when this does not apply. The API server
        gives the exact total for an unfiltered `limit=1` list (`remainingItemCount`), so only the pods that are Pending, Failed or
        Succeeded (few) are listed, with a field selector, and the rest is "running". This counts by pod **phase**: a pod that
        is crash-looping or terminating is still phase Running here (the Health check finds those). `counts["by_phase"]` is set so the
        UI can say so. Returns None (use the full pass) when the cluster is smaller than HUGE_PODS or the server gives no count."""
        first = self._pod_page(namespace, 1, None, {})
        remaining = getattr(first.metadata, "remaining_item_count", None) if first.metadata else None
        if remaining is None:
            return None
        total = len(first.items or []) + remaining
        if total < HUGE_PODS:
            return None
        counts = {"pods": total, "running": 0, "pending": 0, "failed": 0, "by_phase": True}
        lists = {}
        for bucket, phase in (("pending", "Pending"), ("failed", "Failed")):
            kept, number = [], 0
            for pod in self._pod_items(namespace, field_selector=f"status.phase={phase}"):
                number += 1
                if len(kept) < OVERVIEW_LIST_CAP:
                    kept.append(map_pod(pod))
            counts[bucket], lists[bucket] = number, kept
        finished = sum(1 for _ in self._pod_items(namespace, field_selector="status.phase=Succeeded"))
        counts["running"] = max(0, total - counts["pending"] - counts["failed"] - finished)
        return counts, lists

    def _overview_pods(self, namespace=None, include_namespace_counts=False):
        """One streaming pass: (counts, {"pending": [...], "failed": [...]}); only problem pods keep their raw object."""
        if self.big:
            counted = self._overview_pods_by_phase(namespace)
            if counted is not None:
                return (*counted, None) if include_namespace_counts else counted
        items = self._pod_items(namespace)
        counts = {"pods": 0, "running": 0, "pending": 0, "failed": 0}
        problems = {"pending": [], "failed": []}
        namespace_counts = {"namespaces": {}, "nodes": {}} if include_namespace_counts else None
        for pod in items:
            counts["pods"] += 1
            row = map_pod(pod, include_raw=False)
            if namespace_counts is not None:
                by_namespace = namespace_counts["namespaces"]
                by_namespace[row.namespace] = by_namespace.get(row.namespace, 0) + 1
            bucket = pod_bucket(row.status)
            if (namespace_counts is not None and row.node
                    and getattr(pod.status, "phase", None) not in ("Succeeded", "Failed")):
                by_node = namespace_counts["nodes"]
                by_node[row.node] = by_node.get(row.node, 0) + 1
            if bucket in counts:
                counts[bucket] += 1
            if bucket in problems and len(problems[bucket]) < OVERVIEW_LIST_CAP:
                problems[bucket].append(pod)
        result = (counts, {b: [map_pod(p) for p in pods] for b, pods in problems.items()})
        return (*result, namespace_counts) if include_namespace_counts else result

    def _cluster_overview_pods(self, namespace=None):
        backend = self.overview_backend
        if backend is None or not backend.executable:
            if backend is None:
                return self._overview_pods(namespace, include_namespace_counts=True)
            with backend.slot(self._overview_context):
                return self._overview_pods(namespace, include_namespace_counts=True)
        if self.big:
            counted = self._overview_pods_by_phase(namespace)
            if counted is not None:
                return (*counted, None)
        with backend.slot(self._overview_context) as wait:
            with timings.timed("api-list", "go:overview.pods", cluster=self._overview_context, wait=wait) as extra:
                result = backend.summary(self.kubeconfig, self._overview_context, namespace, self.page_size,
                                         self._overview_exec_env)
                extra.update(pages=result["pages"], items=result["counts"]["pods"])
            lists = {bucket: [map_pod(pod) for pod in self._deserialize_overview(problems, "V1PodList")]
                     for bucket, problems in result["problems"].items()}
            return result["counts"], lists, {"namespaces": result["namespaces"], "nodes": result["nodes"]}

    def _read_typed_object(self, group, plural, kind, name, namespace, reader, *, timeout=15, version="v1"):
        if group is not None:
            answered, found = self._ask_go(lambda go: go.resource(
                self.kubeconfig, self._overview_context, namespace, self._overview_exec_env, group, version, plural, name),
                "api-read", "go:get." + plural, then=lambda item: self._deserialize_go_object(item, version.upper() + kind),
                api_raises=False)
            if answered:
                return found
        args = (name,) if namespace is None else (name, namespace)
        if timeout is None:
            return reader(*args)
        return reader(*args, _request_timeout=timeout)

    def _deserialize_overview(self, items, list_type):
        return self._deserialize_go_object({"items": items}, list_type).items

    def _deserialize_go_object(self, payload, model):
        deserialize = self._api_client.deserialize
        data = json.dumps(payload)
        if "content_type" in inspect.signature(deserialize).parameters:
            return deserialize(data, model, "application/json")
        return deserialize(SimpleNamespace(data=data), model)

    def _cluster_overview_nodes(self):
        def rows(nodes):
            return [map_node(node, include_raw=False) for node in self._deserialize_overview(nodes, "V1NodeList")]

        answered, nodes = self._ask_go(lambda go: go.nodes(self.kubeconfig, self._overview_context, self.page_size, self._overview_exec_env),
                                       "api-list", "go:overview.nodes", then=rows, api_raises=False)
        if answered:
            return nodes
        # The Python list is also compatible with older Go helper binaries.
        return [map_node(node, include_raw=False) for node in self._iter_list(self._core.list_node)]

    def _cluster_overview_namespaces(self):
        answered, names = self._ask_go(lambda go: go.namespaces(
            self.kubeconfig, self._overview_context, self.page_size, self._overview_exec_env),
            "api-list", "go:overview.namespaces", api_raises=False)
        if answered:
            return names
        # The Python list is also compatible with older Go helper binaries.
        return [ns.metadata.name for ns in self._iter_list(self._core.list_namespace)]

    def _cluster_overview_events(self, namespace=None):
        def rows(result):
            mapper = SPEC_BY_KEY["events"].mapper
            list_type = "CoreV1EventList" if hasattr(client, "CoreV1EventList") else "V1EventList"
            recent = [mapper(event) for event in self._deserialize_overview(result["recent"], list_type)]
            warnings = [mapper(event, lazy=True) for event in self._deserialize_overview(result["warnings"], list_type)]
            return recent, result["count"], warnings

        answered, events = self._ask_go(lambda go: go.events(
            self.kubeconfig, self._overview_context, self.page_size, self._overview_exec_env, self.big, namespace=namespace),
            "api-list", "go:overview.events", then=rows, api_raises=False)
        return events if answered else self._overview_events(namespace)

    def _cluster_overview_node_usage(self):
        try:
            answered, usage = self._ask_go(lambda go: go.node_metrics(
                self.kubeconfig, self._overview_context, self.page_size, self._overview_exec_env),
                "api-list", "go:overview.metrics", then=lambda page: self._node_usage_from_metrics(page.get("items") or []),
                api_raises=(403, 404))
        except ApiException:  # no metrics API, or no right to read it
            return {}
        return usage if answered else self.node_usage()

    def overview_cluster(self):
        # The five reads are independent and each is mostly waiting for the API server, so they run side by side: on a large
        # cluster (about 100 nodes, 2,700 pods) the one-after-another version took three times as long as `kubectl get pods -A`.
        with ThreadPoolExecutor(max_workers=5, thread_name_prefix="overview") as pool:
            def phase(label, fn):
                def run():
                    with timings.timed("phase", label):
                        return fn()
                return pool.submit(run)

            nodes_f = phase("overview.nodes", self._cluster_overview_nodes)
            pods_f = phase("overview.pods", self._cluster_overview_pods)
            events_f = phase("overview.events", self._cluster_overview_events)
            spaces_f = phase("overview.namespaces", self._cluster_overview_namespaces)
            usage_f = phase("overview.metrics", self._cluster_overview_node_usage)
            nodes = nodes_f.result()
            counts, lists, namespace_counts = pods_f.result()
            events, warnings, warning_rows = events_f.result()
            namespaces = spaces_f.result()
            used = usage_f.result()
        lists["warnings"] = warning_rows
        cpu = sum(n.cpu for n in nodes)
        mem = sum(n.memory for n in nodes)
        counts.update({
            "nodes": len(nodes), "nodes_ready": sum(1 for n in nodes if n.is_ready),
            "namespaces": len(namespaces),
            "cpu": f"{cpu:.1f} cores", "memory": f"{mem:.2f} GiB",
            "warnings": warnings,
        })
        namespace_distribution = None
        if namespace_counts is not None:
            by_namespace = namespace_counts.get("namespaces", {})
            namespace_distribution = {name: by_namespace.get(name, 0) for name in namespaces}
            by_node = namespace_counts.get("nodes", {})
            for node in nodes:
                node.pods = by_node.get(node.name, 0)
        if used:  # metrics-server present: the overview draws usage bars against allocatable
            counts["usage"] = {"cpu": (sum(u[0] for u in used.values()), cpu),
                               "memory": (sum(u[1] for u in used.values()), mem)}
            for node in nodes:
                if node.name in used:
                    node.cpu_used, node.mem_used = used[node.name]
        if namespace_counts is not None and nodes and all(node.pod_capacity > 0 for node in nodes):
            pod_slots = sum(node.pod_capacity for node in nodes)
            if pod_slots:
                counts.setdefault("usage", {})["pods"] = (sum(node.pods for node in nodes if node.pods >= 0), pod_slots)
        return {"counts": counts, "events": events, "lists": lists, "nodes": nodes,
                "namespace_distribution": namespace_distribution}

    def overview_workloads(self, namespace=None):
        if self._go_backend() is not None:
            try:
                counts, lists, _ = self._cluster_overview_pods(namespace)
            except (ApiException, *_GO_FAILURES) as error:
                if self._go_failed("go:overview.pods", error):
                    raise
                counts, lists = self._overview_pods(namespace)
        else:
            counts, lists = self._overview_pods(namespace)
        events, warnings, warning_rows = self._cluster_overview_events(namespace)
        lists["warnings"] = warning_rows
        counts.update(self._overview_workload_counts(namespace))
        counts["warnings"] = warnings
        return {"counts": counts, "events": events, "lists": lists}

    def _overview_workload_counts(self, namespace):
        answered, found = self._ask_go(lambda go: go.workloads(
            self.kubeconfig, self._overview_context, namespace, self.page_size, self._overview_exec_env),
            "api-list", "go:overview.workloads", api_raises=False)
        if answered:
            return found
        counts = {}
        apps = self._apps
        for key, all_fn, ns_fn in (
            ("deployments", apps.list_deployment_for_all_namespaces, apps.list_namespaced_deployment),
            ("replicasets", apps.list_replica_set_for_all_namespaces, apps.list_namespaced_replica_set),
            ("statefulsets", apps.list_stateful_set_for_all_namespaces, apps.list_namespaced_stateful_set),
        ):
            items = self._iter_list(ns_fn, namespace) if namespace else self._iter_list(all_fn)
            counts[key] = sum(1 for _ in items)
        for key in ("daemonsets", "jobs", "cronjobs"):
            counts[key] = sum(1 for _ in self._resource_items(key, namespace))
        return counts

    def scale_status(self, kind, name, namespace):
        """Snapshot used by the scale monitor: replica counts, per-pod state with failure reasons, warnings."""
        apps = self._apps
        read = {"Deployment": apps.read_namespaced_deployment, "ReplicaSet": apps.read_namespaced_replica_set,
                "StatefulSet": apps.read_namespaced_stateful_set}[kind]
        obj = self._read_typed_object("apps", kind.lower() + "s", kind, name, namespace, read)
        st = obj.status
        # matchLabels and matchExpressions both select the pods (#654): an expression-only selector used to select none
        sel = obj.spec.selector
        selector = selector_text({
            "matchLabels": dict(sel.match_labels or {}) if sel else {},
            "matchExpressions": [{"key": e.key, "operator": e.operator, "values": list(e.values or [])}
                                 for e in (sel.match_expressions or [])] if sel else [],
        })
        items = []
        if selector:
            options = {"label_selector": selector}
            items = self._go_typed_list("", "v1", "pods", "V1PodList", namespace, options)
            if items is None:
                items = self._core.list_namespaced_pod(namespace, _request_timeout=15, **options).items
        pods = []
        for p in items:
            row = map_pod(p)
            issue = row.status if row.status in FAILING_STATES else ""
            for c in p.status.conditions or []:
                if c.type == "PodScheduled" and c.status == "False":
                    issue = f"Unschedulable: {(c.message or c.reason or '')[:120]}"
            for cs in p.status.container_statuses or []:
                t = cs.last_state.terminated if cs.last_state else None
                if t and t.reason in ("OOMKilled", "Error") and cs.restart_count and not issue:
                    issue = f"{t.reason} (restarted {cs.restart_count}x)"
            pods.append({"name": row.name, "status": row.status, "ready": row.ready, "restarts": row.restarts,
                         "issue": issue, "deleting": bool(p.metadata.deletion_timestamp)})
        names = {p["name"] for p in pods} | {name}
        warnings = []
        try:  # events are best effort; a failure here must not break the monitor
            options = {"field_selector": "type=Warning"}
            model = "CoreV1EventList" if hasattr(client, "CoreV1EventList") else "V1EventList"
            evs = self._go_typed_list("", "v1", "events", model, namespace, options)
            if evs is None:
                evs = self._core.list_namespaced_event(namespace, _request_timeout=15, **options).items
            evs = [e for e in evs if e.involved_object and e.involved_object.name in names]
            evs.sort(key=lambda e: e.last_timestamp or e.event_time or e.metadata.creation_timestamp, reverse=True)
            warnings = [f"{e.involved_object.name}: {e.reason}: {(e.message or '')[:160]}" for e in evs[:5]]
        except Exception:
            pass
        deadline = any(c.type == "Progressing" and c.reason == "ProgressDeadlineExceeded" for c in st.conditions or [])
        return {"desired": obj.spec.replicas or 0, "ready": st.ready_replicas or 0,
                "available": getattr(st, "available_replicas", None) or 0, "pods": pods, "warnings": warnings,
                "observed": (st.observed_generation or 0) >= (obj.metadata.generation or 0), "deadline_exceeded": deadline}
