"""How KubeService asks the Go helper: what may be sent a second time through Python, and how the helper's answers become rows."""

import contextlib
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from klotse.k8s import client as k8s_client
from klotse.k8s import prometheus
from klotse.k8s.client import KubeService
from klotse.k8s.overview_backend import GoLogStream, OverviewBackend
from klotse.k8s.timing import timings

CREATED = "2026-01-02T03:04:05Z"


def meta(name, namespace="demo", **extra):
    managed = [{"manager": "klotse", "operation": "Update", "apiVersion": "v1", "time": CREATED, "fieldsType": "FieldsV1",
                "fieldsV1": {"f:metadata": {}}}]
    return {"name": name, "namespace": namespace, "uid": f"uid-{name}", "creationTimestamp": CREATED, "managedFields": managed, **extra}


TEMPLATE = {"metadata": {"labels": {"app": "web"}}, "spec": {"containers": [{"name": "app", "image": "test"}]}}
DEPLOYMENT = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta("web"),
              "spec": {"replicas": 2, "selector": {"matchLabels": {"app": "web"}}, "template": TEMPLATE}, "status": {}}
REPLICA_SET = {"apiVersion": "apps/v1", "kind": "ReplicaSet",
               "metadata": meta("web-1", ownerReferences=[{"apiVersion": "apps/v1", "kind": "Deployment", "name": "web",
                                                           "uid": "uid-web", "controller": True}]),
               "spec": {"selector": {"matchLabels": {"app": "web"}}, "template": TEMPLATE}}
CRONJOB = {"apiVersion": "batch/v1", "kind": "CronJob", "metadata": meta("nightly"),
           "spec": {"schedule": "0 0 * * *", "jobTemplate": {"spec": {"template": TEMPLATE}}}}
SECRET = {"apiVersion": "v1", "kind": "Secret", "metadata": meta("token"), "type": "Opaque", "data": {"key": "dmFsdWU="}}
NAMESPACE = {"apiVersion": "v1", "kind": "Namespace", "metadata": meta("team", None), "status": {"phase": "Active"}}
READS = {"deployments": DEPLOYMENT, "replicasets": REPLICA_SET, "cronjobs": CRONJOB}  # named reads made before a write


class Helper:
    """A stand-in for OverviewBackend: named reads answer from READS; every other request fails with `error` or returns `answer`."""
    executable = "helper"

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    @contextlib.contextmanager
    def slot(self, _context):
        yield 0.0

    def set_proxy(self, _kubeconfig, _context, value):
        self.proxy = value

    def __getattr__(self, name):
        def call(*args, **_kwargs):
            if name == "resource":
                return READS[args[6]]
            self.calls.append(name)
            if self.error:
                raise self.error
            return self.answer
        return call


def service(helper):
    svc = KubeService(overview_backend=helper)
    svc._api_client = client.ApiClient()  # makes no connection
    svc._overview_context, svc._overview_exec_env = "fake", {}
    svc._core, svc._apps, svc._custom = MagicMock(), MagicMock(), MagicMock()
    svc._apis = {"batch": MagicMock()}
    return svc


def python_calls(svc):
    return svc._core.mock_calls + svc._apps.mock_calls + svc._custom.mock_calls + svc._apis["batch"].mock_calls


NAMED = {"metadata": {"name": "new", "namespace": "demo"}}


@pytest.mark.parametrize("write", [
    lambda s: s.create_namespace(NAMED),
    lambda s: s.create("ConfigMap", NAMED),
    lambda s: s.create_custom("example.org", "v1", "things", True, NAMED),
    lambda s: s.restart("Deployment", "web", "demo"),
    lambda s: s.trigger_cronjob("nightly", "demo"),
    lambda s: s.rollback_deployment("demo", "web", "web-1"),
], ids=["create_namespace", "create", "create_custom", "restart", "trigger_cronjob", "rollback_deployment"])
@pytest.mark.parametrize("error", [RuntimeError("lost"), ApiException(status=500)], ids=["helper", "api"])
def test_a_write_that_must_not_be_repeated_never_falls_back(write, error):
    helper = Helper(error=error)
    svc = service(helper)
    with pytest.raises(type(error)):
        write(svc)
    assert len(helper.calls) == 1 and python_calls(svc) == []


def test_apply_documents_never_falls_back():
    helper = Helper(error=RuntimeError("lost"))
    svc, dyn = service(helper), MagicMock()
    dyn.resources.get.return_value.namespaced = True
    svc._dynamic_client = lambda: dyn
    [(_, _, _, ok, message)] = svc.apply_documents([{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c"}}], "demo")
    assert not ok and "lost" in message
    assert helper.calls == ["apply_resource"] and dyn.server_side_apply.mock_calls == []


def replace_namespace(svc):
    svc._core.replace_namespace.return_value = svc._deserialize_go_object(NAMESPACE, "V1Namespace")
    return svc.replace("Namespace", NAMED)


def patch_secret(svc):
    svc._core.patch_namespaced_secret.return_value = svc._deserialize_go_object(SECRET, "V1Secret")
    return svc.patch_secret("demo", "token", {})


REPEATABLE = {"replace": replace_namespace, "patch_secret": patch_secret,
              "scale": lambda s: s.scale("Deployment", "web", "demo", 3), "delete_pod": lambda s: s.delete_pod("p", "demo", uid="u")}


@pytest.mark.parametrize("write", REPEATABLE.values(), ids=REPEATABLE)
def test_a_repeatable_write_falls_back_once_when_the_helper_fails(write):
    svc = service(Helper(error=RuntimeError("lost")))
    write(svc)
    assert len(python_calls(svc)) == 1


@pytest.mark.parametrize("write", REPEATABLE.values(), ids=REPEATABLE)
def test_an_api_refusal_of_a_write_reaches_the_caller(write):
    svc = service(Helper(error=ApiException(status=409)))
    with pytest.raises(ApiException):
        write(svc)
    assert python_calls(svc) == []


def broken(*_args):
    raise AttributeError("unexpected answer")


@pytest.mark.parametrize("write, answer", [
    (lambda s: s.replace("Namespace", NAMED), NAMESPACE),
    (lambda s: s.patch_secret("demo", "token", {}), SECRET),
], ids=["replace", "patch_secret"])
def test_a_mapping_error_after_a_write_does_not_send_it_again(monkeypatch, write, answer):
    monkeypatch.setattr(k8s_client, "map_namespace", broken)
    monkeypatch.setitem(k8s_client.SPEC_BY_KIND, "Secret", SimpleNamespace(mapper=broken))
    helper = Helper(answer=answer)
    svc = service(helper)
    with pytest.raises(AttributeError):
        write(svc)
    assert len(helper.calls) == 1 and python_calls(svc) == []


def test_a_dry_run_never_reaches_the_helper(monkeypatch):
    helper = Helper()
    svc = service(helper)
    monkeypatch.setattr(k8s_client._dry, "on", True, raising=False)
    replace_namespace(svc)
    svc.create_custom("example.org", "v1", "things", True, NAMED)
    svc.scale("Deployment", "web", "demo", 3)
    svc.cordon_node("node-a", True)
    svc._core.list_namespace.return_value = client.V1NamespaceList(items=[])
    svc._core.list_namespace.__name__ = "list_namespace"
    assert svc.list_namespaces() == []
    assert helper.calls == [] and len(python_calls(svc)) == 5


def test_rows_of_objects_created_by_the_helper():
    """Without `from_dict`, which the models of older Kubernetes clients do not have."""
    rows = {}
    for kind, answer in (("Deployment", DEPLOYMENT), ("Secret", SECRET), ("Namespace", NAMESPACE)):
        svc = service(Helper(answer=answer))
        body = {"metadata": {"name": answer["metadata"]["name"], "namespace": "demo"}}
        rows[kind] = svc.create_namespace(body) if kind == "Namespace" else svc.create(kind, body)
        assert python_calls(svc) == []
    deployment, secret, namespace = rows["Deployment"], rows["Secret"], rows["Namespace"]
    assert (deployment.name, deployment.namespace, deployment.ready) == ("web", "demo", "0/2")
    assert deployment.raw["spec"]["template"]["spec"]["containers"][0]["image"] == "test"
    assert (secret.name, secret.namespace, secret.type) == ("token", "demo", "Opaque")
    assert (namespace.name, namespace.status) == ("team", "Active")
    assert all(row.age.endswith("d") for row in rows.values())
    assert deployment.raw["metadata"]["managedFields"][0]["manager"] == "klotse"


def test_delete_custom_answers_a_status_or_the_object_that_finalizers_still_hold():
    delete = ("example.org", "v1", "things", True, "demo", "x", "uid-x")
    held = {"apiVersion": "example.org/v1", "kind": "Thing", "metadata": meta("x"), "status": {"conditions": []}}
    for answer in (held, {"apiVersion": "v1", "kind": "Status", "status": "Success"}, None):
        helper = Helper(answer=answer)
        svc = service(helper)
        result = svc.delete_custom(*delete)
        assert len(helper.calls) == 1 and python_calls(svc) == []
        assert result is None if answer is None else result == held if answer is held else result.status == "Success"


# ---- fallbacks to Python: recorded in the timing log, and refused in strict mode -----------------------------------------

SECRET_TEXT = "secrets \"prod-db-password\" is forbidden"


@pytest.fixture(autouse=True)
def not_strict(monkeypatch):
    monkeypatch.delenv("KLOTSE_GO_STRICT", raising=False)


@pytest.fixture
def fallbacks(tmp_path, monkeypatch):
    """Switch the timing log on; calling the fixture's value gives the go-fallback entries, without their time stamps."""
    path = tmp_path / "timings.log"
    monkeypatch.setattr(timings, "enabled", True)
    monkeypatch.setattr(timings, "path", str(path))

    def entries():
        if not path.exists():
            return []
        text = path.read_text()
        assert "prod-db-password" not in text
        found = [json.loads(line) for line in text.splitlines()]
        return [{k: v for k, v in e.items() if k not in ("time", "kind", "seconds")} for e in found if e["kind"] == "go-fallback"]

    return entries


def strict(monkeypatch):
    monkeypatch.setenv("KLOTSE_GO_STRICT", "1")


def test_a_fallback_read_is_recorded_without_the_error_text(fallbacks):
    svc = service(Helper(error=ApiException(status=403, reason=SECRET_TEXT)))
    svc._core.read_namespaced_pod_log.return_value = "python"
    assert svc.read_pod_log("demo", "p", "c") == "python"
    assert fallbacks() == [{"label": "go:pod-log", "cluster": "fake", "error": "ApiException", "status": 403}]


@pytest.mark.parametrize("value", [None, "", "0"])
def test_strict_mode_is_off_unless_the_variable_asks_for_it(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("KLOTSE_GO_STRICT", value)
    svc = service(Helper(error=RuntimeError("lost")))
    svc.scale("Deployment", "web", "demo", 3)
    assert len(python_calls(svc)) == 1


def test_a_read_in_strict_mode_reaches_the_caller(monkeypatch, fallbacks):
    strict(monkeypatch)
    svc = service(Helper(error=RuntimeError(SECRET_TEXT)))
    with pytest.raises(RuntimeError):
        svc.read_pod_log("demo", "p", "c")
    assert python_calls(svc) == []
    assert fallbacks() == [{"label": "go:pod-log", "cluster": "fake", "error": "RuntimeError", "strict": True}]


@pytest.mark.parametrize("write", REPEATABLE.values(), ids=REPEATABLE)
def test_a_repeatable_write_is_not_repeated_in_strict_mode(monkeypatch, write):
    strict(monkeypatch)
    svc = service(Helper(error=RuntimeError("lost")))
    with pytest.raises(RuntimeError):
        write(svc)
    assert python_calls(svc) == []


@pytest.mark.parametrize("write, error", [
    (lambda s: s.restart("Deployment", "web", "demo"), RuntimeError("lost")),  # fallback=False
    (lambda s: s.scale("Deployment", "web", "demo", 3), ApiException(status=409)),  # api_raises
], ids=["no_fallback", "api_raises"])
def test_a_failure_that_never_falls_back_is_not_recorded(fallbacks, write, error):
    svc = service(Helper(error=error))
    with pytest.raises(type(error)):
        write(svc)
    assert fallbacks() == []


class RejectedLog:
    """A Pod log process of the helper that answers its first line with an error."""

    def __init__(self):
        self.stdout = io.BytesIO(b'{"version":1,"id":0,"error":"unsupported"}\n')

    def poll(self):
        return 1

    def wait(self, **_kwargs):
        return 1


class LogHelper(Helper):
    def pod_log_stream(self, *_args, fallback=None):
        return GoLogStream(RejectedLog(), fallback)


@pytest.mark.parametrize("helper", [LogHelper(), Helper(error=RuntimeError("lost"))], ids=["late", "at_once"])
@pytest.mark.parametrize("is_strict", [False, True])
def test_a_log_stream_fallback(monkeypatch, fallbacks, helper, is_strict):
    if is_strict:
        strict(monkeypatch)
    svc = service(helper)
    svc._core.read_namespaced_pod_log.return_value.stream.return_value = iter([b"python"])
    read = lambda: b"".join(svc.open_log_stream("demo", "p").stream(1024))
    if is_strict:
        with pytest.raises(RuntimeError):
            read()
        assert python_calls(svc) == []
    else:
        assert read() == b"python"
    [entry] = fallbacks()
    assert (entry["label"], entry["error"]) == ("go:pod-log-stream", "RuntimeError")


class Stop:
    """A watch's stop flag that never sleeps."""

    def __init__(self):
        self.done, self.waits = False, []

    def is_set(self):
        return self.done

    def wait(self, seconds):
        self.waits.append(seconds)
        return self.done


@pytest.mark.parametrize("is_strict", [False, True])
def test_a_watch_fallback(monkeypatch, fallbacks, is_strict):
    if is_strict:
        strict(monkeypatch)
    stop, versions = Stop(), []

    class WatchHelper(Helper):
        def watch(self, *args):
            versions.append(args[-2])
            if len(versions) == 1:
                return {"type": "ADDED", "resourceVersion": "7"}
            if len(versions) == 2:
                raise RuntimeError(SECRET_TEXT)
            return {"type": "MODIFIED", "resourceVersion": "9"}

    class PythonWatch:
        def stream(self, *_args, **_kwargs):
            yield {"type": "DELETED", "object": SimpleNamespace(metadata=SimpleNamespace(resource_version="8"))}

        def stop(self):
            pass

    monkeypatch.setattr(k8s_client.watch, "Watch", PythonWatch)
    svc = service(WatchHelper())
    fn = svc._core.list_node
    fn.__name__, fn.__self__ = "list_node", svc._core
    svc._apis["core"] = svc._core
    fn.return_value.metadata.resource_version = "1"
    changes = svc.watch_changes_for_view(fn, (), stop)
    assert [next(changes), next(changes)] == ["ADDED", "MODIFIED" if is_strict else "DELETED"]
    if is_strict:
        assert versions == [None, "7", None] and stop.waits == [5] and fn.mock_calls == []
    else:
        assert versions == [None, "7"] and len(fn.mock_calls) == 1
    stop.done = True
    changes.close()
    assert [(e["label"], e["error"]) for e in fallbacks()] == [("go:watch", "RuntimeError")]


@pytest.mark.parametrize("is_strict", [False, True])
def test_a_list_that_go_cannot_watch_uses_python(monkeypatch, fallbacks, is_strict):
    if is_strict:
        strict(monkeypatch)
    svc, python = service(Helper()), []
    monkeypatch.setattr(svc, "watch_changes", lambda *args, **kwargs: python.append(kwargs) or iter(()))
    svc.watch_changes_for_view(svc._core.something_else, (), Stop())
    assert python == [{}]
    assert [e["label"] for e in fallbacks()] == ["go:watch.target"]


@pytest.mark.parametrize("error, raised", [(RuntimeError("lost"), prometheus.PrometheusError), (ApiException(status=503), ApiException)],
                         ids=["helper", "api"])
def test_a_metrics_source_failure_in_strict_mode(monkeypatch, fallbacks, error, raised):
    strict(monkeypatch)
    svc = service(Helper(error=error))
    monkeypatch.setattr(svc, "_get_text", MagicMock())
    with pytest.raises(raised):
        svc._prometheus_get({}, "/api/v1/query", 5)
    assert svc._get_text.mock_calls == []
    assert [e["label"] for e in fallbacks()] == ["go:prometheus"]


def test_the_overview_pods_fallback(monkeypatch, fallbacks):
    svc = service(Helper())
    monkeypatch.setattr(svc, "_cluster_overview_pods", MagicMock(side_effect=RuntimeError("lost")))
    monkeypatch.setattr(svc, "_overview_pods", MagicMock(return_value=({}, {})))
    monkeypatch.setattr(svc, "_cluster_overview_events", lambda _namespace: ([], 0, []))
    monkeypatch.setattr(svc, "_overview_workload_counts", lambda _namespace: {})
    svc.overview_workloads()
    assert svc._overview_pods.call_count == 1
    strict(monkeypatch)
    with pytest.raises(RuntimeError):
        svc.overview_workloads()
    assert svc._overview_pods.call_count == 1
    assert [e["label"] for e in fallbacks()] == ["go:overview.pods"] * 2


@pytest.mark.parametrize("app_proxy, kubeconfig_proxy, bypass, expected", [
    (None, "", [], ""),
    ("http://app.example:3128", "http://own.example:8080", [], ""),
    ("http://app.example:3128", "", ["cluster.example"], "direct"),
    ("socks5://app.example:1080", "", ["10.0.0.0/8"], "socks5://app.example:1080"),
], ids=["none", "kubeconfig", "bypassed", "app"])
def test_the_proxy_the_go_helper_gets(tmp_path, monkeypatch, fallbacks, app_proxy, kubeconfig_proxy, bypass, expected):
    strict(monkeypatch)
    for name in ("CoreV1Api", "AuthorizationV1Api"):
        monkeypatch.setattr(k8s_client.client, name, MagicMock())
    cluster = {"server": "https://cluster.example:6443", **({"proxy-url": kubeconfig_proxy} if kubeconfig_proxy else {})}
    path = tmp_path / "kubeconfig"
    path.write_text(json.dumps({"contexts": [{"name": "fake", "context": {"cluster": "c"}}],
                                "clusters": [{"name": "c", "cluster": cluster}]}))

    class Connecting(Helper):
        def discovery(self, *_args, **_kwargs):
            assert self.proxy == expected  # set before the first request
            return {}

    helper = Connecting(answer={})
    svc = KubeService(str(path), overview_backend=helper)
    svc.proxy, svc.no_proxy = app_proxy, bypass
    monkeypatch.setattr(svc, "_load_kube_config", lambda *_args: None)
    monkeypatch.setattr(svc, "apply_proxy", lambda *_args: None)
    svc._connect("fake")
    assert helper.proxy == expected and helper.calls == ["authorization_review"] and fallbacks() == []
    assert svc._go_backend() is helper  # an app proxy does not turn Go off


def test_the_helper_sends_each_clusters_proxy(monkeypatch):
    helper, sent = OverviewBackend("helper"), []

    class Process:
        stdin = io.BytesIO()

    def answer():
        line = Process.stdin.getvalue().splitlines()[-1]
        sent.append(json.loads(line)["proxy"])
        helper._pending.pop(json.loads(line)["id"]).set_result({"version": 1})

    monkeypatch.setattr(Process.stdin, "flush", answer)
    helper._process = Process()
    helper.set_proxy(None, "a", "direct")
    for context in ("a", "b"):
        helper._request(None, context, None, 1, {}, resource="server-version")
    helper.set_proxy(None, "a", "")
    helper._request(None, "a", None, 1, {}, resource="server-version")
    assert sent == ["direct", "", ""]


@pytest.mark.parametrize("is_strict", [False, True])
def test_connect_fallbacks(monkeypatch, fallbacks, is_strict):
    if is_strict:
        strict(monkeypatch)
    core, authorization = MagicMock(), MagicMock()
    monkeypatch.setattr(k8s_client.client, "CoreV1Api", core)
    monkeypatch.setattr(k8s_client.client, "AuthorizationV1Api", authorization)
    helper = Helper(error=RuntimeError("lost"))
    svc = KubeService(overview_backend=helper)
    monkeypatch.setattr(svc, "_load_kube_config", lambda *_args: None)
    if is_strict:
        with pytest.raises(RuntimeError):
            svc._connect("fake")
        assert helper.calls == ["discovery"] and core.return_value.mock_calls == authorization.mock_calls == []
        assert [e["label"] for e in fallbacks()] == ["go:api-discovery"]
    else:
        svc._connect("fake")
        assert helper.calls == ["discovery"]  # a helper that just failed is not asked for the review too
        assert core.return_value.get_api_resources.call_count == 1 and len(authorization.return_value.mock_calls) == 1
        assert [(e["label"], e["cluster"]) for e in fallbacks()] == [("go:api-discovery", "fake")]


def test_a_credentials_review_failure_in_strict_mode(monkeypatch, fallbacks):
    strict(monkeypatch)
    authorization = MagicMock()
    monkeypatch.setattr(k8s_client.client, "CoreV1Api", MagicMock())
    monkeypatch.setattr(k8s_client.client, "AuthorizationV1Api", authorization)

    class Review(Helper):
        def discovery(self, *_args, **_kwargs):
            return {}

    svc = KubeService(overview_backend=Review(error=RuntimeError("lost")))
    monkeypatch.setattr(svc, "_load_kube_config", lambda *_args: None)
    with pytest.raises(RuntimeError):
        svc._connect("fake")
    assert authorization.mock_calls == [] and not svc.is_connected()
    assert [e["label"] for e in fallbacks()] == ["go:credentials-review"]


def test_a_401_from_go_discovery_in_strict_mode_shows_the_sign_in_advice(monkeypatch, fallbacks):
    strict(monkeypatch)
    svc = KubeService(overview_backend=Helper(error=ApiException(status=401)))
    with pytest.raises(ConnectionError, match="did not accept the credentials"):
        svc._connect("fake")


def test_a_helper_answer_without_the_written_object_is_a_failure(monkeypatch, fallbacks):
    helper = OverviewBackend("helper")
    monkeypatch.setattr(helper, "_request", lambda *_args, **_kwargs: {})
    svc = service(helper)
    with pytest.raises(KeyError):
        svc.create("ConfigMap", NAMED)
    assert python_calls(svc) == [] and fallbacks() == []
    replace_namespace(svc)
    assert len(python_calls(svc)) == 1
    assert [(e["label"], e["error"]) for e in fallbacks()] == [("go:resource.replace", "KeyError")]


def test_a_log_stream_closed_before_its_first_line_is_not_a_fallback(fallbacks):
    svc = service(LogHelper())
    stream = svc.open_log_stream("demo", "p")
    stream.close()
    assert list(stream.stream(1024)) == []
    assert python_calls(svc) == [] and fallbacks() == []
