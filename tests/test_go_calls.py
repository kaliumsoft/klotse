"""How KubeService asks the Go helper: what may be sent a second time through Python, and how the helper's answers become rows."""

import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from klotse.k8s import client as k8s_client
from klotse.k8s.client import KubeService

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
