"""Exercise the actual Python/Go Overview seam against a synthetic Kubernetes API."""

import base64
import gzip
import io
import json
from unittest.mock import Mock
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from kubernetes import client

from klotse.k8s import overview_backend
from klotse.k8s.client import KubeService
from klotse.k8s.overview_backend import GoLogStream, OverviewBackend
from klotse.ui.load_errors import describe


@pytest.mark.skipif(not os.environ.get("KLOTSE_TEST_GO_BACKEND"), reason="build the optional Go backend first")
def test_go_overview_matches_python_across_pages(tmp_path, monkeypatch):
    def helm_release_data(revision, status):
        release = {"name": "web", "namespace": "demo", "version": revision, "info": {"status": status},
                   "chart": {"metadata": {"name": "web", "version": "1.0.0"}, "values": {"replicas": 1}},
                   "config": {"replicas": revision}, "manifest": "kind: Secret"}
        return base64.b64encode(base64.b64encode(gzip.compress(json.dumps(release).encode()))).decode()

    def pod(name, phase, waiting=None):
        status = {"phase": phase}
        if waiting:
            status["containerStatuses"] = [{
                "name": "app", "image": "test", "imageID": "", "ready": False, "restartCount": 1,
                "state": {"waiting": {"reason": waiting}},
            }]
        return {
            "metadata": {"name": name, "namespace": "demo", "uid": name},
            "spec": {"nodeName": "node-a", "containers": [{"name": "app", "image": "test"}]},
            "status": status,
        }

    class API(BaseHTTPRequestHandler):
        metrics_available = True
        owner_children = False
        phase_counts = False
        watch_versions = []

        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            options = parse_qs(path.query)
            status = 200
            if path.path == "/metrics":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"# server metrics\n")
                return
            if path.path == "/api/v1/namespaces/monitoring/services/prometheus-server:80/proxy/api/v1/query":
                assert options["query"] == ["up"]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "success", "data": {"resultType": "vector", "result": []}}).encode())
                return
            if path.path == "/api/v1/namespaces/demo/pods/wait/log":
                assert options["container"] == ["app"] and options["tailLines"] == ["2"]
                if "limitBytes" in options:
                    assert options["previous"] == ["true"] and options["limitBytes"] == ["4"]
                else:
                    assert options["timestamps"] == ["true"] and options["sinceSeconds"] == ["5"]
                    assert options["follow"] == ["true"]
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"abc\xfflater")
                return
            if path.path == "/api/v1/namespaces/denied/pods":
                status = 403
                payload = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "Forbidden", "code": status}
            elif path.path in ("/openapi/v3/api/v1", "/openapi/v3/apis/apps/v1"):
                assert self.headers["Accept"] == "application/json"
                payload = {"openapi": "3.0.0", "components": {"schemas": {}}}
            elif path.path == "/version":
                payload = {"gitVersion": "v1.35.0"}
            elif path.path == "/apis":
                payload = {"groups": [{
                    "name": "example.test", "versions": [{"groupVersion": "example.test/v1", "version": "v1"}],
                    "preferredVersion": {"groupVersion": "example.test/v1", "version": "v1"},
                }]}
            elif path.path == "/apis/metrics.k8s.io/v1beta1":
                payload = {"groupVersion": "metrics.k8s.io/v1beta1", "resources": [
                        {"name": "pods", "singularName": "pod", "kind": "PodMetrics", "namespaced": True, "verbs": ["get", "list"]},
                        {"name": "nodes", "singularName": "node", "kind": "NodeMetrics", "namespaced": False, "verbs": ["get", "list"]},
                ]}
            elif path.path == "/apis/aquasecurity.github.io/v1alpha1/vulnerabilityreports":
                assert "as=Table" in self.headers["Accept"] and options["includeObject"] == ["Metadata"]
                payload = {"kind": "Table", "metadata": {}, "columnDefinitions": [
                    {"name": name} for name in ("Name", "Repository", "Tag", "Scanner", "Critical", "High", "Medium", "Low", "Unknown")
                ], "rows": [{"cells": ["r1", "repo", "tag", "scanner", 1, 2, 3, 4, 5], "object": {"metadata": {
                    "name": "r1", "namespace": "demo", "labels": {
                        "trivy-operator.resource.kind": "Deployment", "trivy-operator.resource.name": "web",
                        "trivy-operator.container.name": "app",
                    },
                }}}]}
            elif path.path == "/apis/aquasecurity.github.io/v1alpha1/namespaces/demo/vulnerabilityreports/r1":
                payload = {"report": {"vulnerabilities": [{"vulnerabilityID": "CVE-1", "severity": "HIGH"}]}}
            elif path.path in ("/api/v1", "/apis/example.test/v1"):
                payload = {"groupVersion": path.path.rsplit("/", 1)[-1],
                           "resources": [{"name": "widgets/status", "singularName": "", "kind": "Widget", "namespaced": True,
                                          "verbs": ["get"]}]}
            elif path.path == "/api/v1/namespaces/demo/pods/wait":
                payload = pod("wait", "Pending")
            elif path.path == "/api/v1/namespaces/demo/pods" and options.get("labelSelector") == ["app=test"]:
                assert options["limit"] == ["1"] and options["fieldSelector"] == ["spec.nodeName=node-a"]
                second = options.get("continue") == ["two"]
                payload = {"metadata": {} if second else {"continue": "two", "remainingItemCount": 1},
                           "items": [pod("wait" if second else "ok", "Running")]}
            elif path.path == "/api/v1/pods" and options.get("fieldSelector", [""])[0].startswith("status.phase="):
                phase = options["fieldSelector"][0].split("=")[1]
                payload = {"metadata": {}, "items": [pod(phase.lower(), phase)]}
            elif path.path == "/api/v1/pods" and self.phase_counts and options.get("limit") == ["1"]:
                payload = {"metadata": {"continue": "two", "remainingItemCount": 5999},
                           "items": [pod("ok", "Running")]}
            elif path.path == "/api/v1/pods" and options.get("fieldSelector") == [
                "spec.nodeName=node-a,status.phase!=Succeeded,status.phase!=Failed",
            ]:
                second = options.get("continue") == ["two"]
                payload = {"metadata": {} if second else {"continue": "two"},
                           "items": [pod("wait" if second else "ok", "Running")]}
            elif path.path in ("/api/v1/pods", "/api/v1/namespaces/demo/pods"):
                second = options.get("continue") == ["two"]
                payload = {
                    "kind": "PodList", "apiVersion": "v1", "metadata": {} if second else {"continue": "two"},
                    "items": ([pod("bad", "Running", "CrashLoopBackOff"), pod("done", "Succeeded")]
                              if second else [pod("ok", "Running"), pod("wait", "Pending")]),
                }
                if path.path.endswith("/demo/pods"):
                    payload["items"] = [item for item in payload["items"] if item["metadata"]["name"] != "ok"]
            elif path.path == "/apis/metrics.k8s.io/v1beta1/namespaces/demo/pods/wait" and self.metrics_available:
                payload = {"metadata": {"name": "wait", "namespace": "demo"}, "timestamp": "2026-01-01T00:00:00Z",
                           "containers": [{"name": "app", "usage": {"cpu": "250m", "memory": "32Mi"}}]}
            elif path.path == "/apis/metrics.k8s.io/v1beta1/namespaces/demo/pods" and self.metrics_available:
                assert options["labelSelector"] == ["app=web"]
                payload = {"items": [{"metadata": {"name": "web-1", "namespace": "demo"},
                                      "timestamp": "2026-01-01T00:00:00Z",
                                      "containers": [{"name": "app", "usage": {"cpu": "100m", "memory": "64Mi"}}]}]}
            elif path.path == "/apis/metrics.k8s.io/v1beta1/nodes/node-a" and self.metrics_available:
                payload = {"metadata": {"name": "node-a"}, "timestamp": "2026-01-01T00:00:00Z",
                           "usage": {"cpu": "500m", "memory": "2Gi"}}
            elif path.path == "/apis/metrics.k8s.io/v1beta1/nodes" and self.metrics_available:
                payload = {"items": [
                    {"metadata": {"name": "node-a"}, "usage": {"cpu": "250m", "memory": "512Mi"}},
                    {"metadata": {"name": "node-b"}, "usage": {"cpu": "100000000n"}},
                    {"metadata": {"name": "invalid"}, "usage": {"memory": "bad"}},
                ]}
            elif path.path in ("/api/v1/events", "/api/v1/namespaces/demo/events"):
                second = options.get("continue") == ["two"]
                items = [{
                    "metadata": {"name": f"warning-{i}", "namespace": "demo"},
                    "involvedObject": {"kind": "Pod", "name": "wait"},
                    "type": "Warning",
                    "reason": "Failed",
                    "eventTime": "2026-01-01T00:00:00.000000Z",
                } for i in (range(260, 510) if second else range(260))]
                if second and path.path == "/api/v1/events" and options.get("fieldSelector") != ["type=Warning"]:
                    items.append({
                        "metadata": {"name": "normal", "namespace": "demo"},
                        "involvedObject": {"kind": "Pod", "name": "ok"},
                        "type": "Normal",
                        "lastTimestamp": "2026-01-02T00:00:00Z",
                    })
                payload = {"kind": "EventList", "apiVersion": "v1",
                           "metadata": {} if second else {"continue": "two"}, "items": items}
            elif path.path == "/apis/apps/v1/namespaces/demo/replicasets" and self.owner_children:
                second = options.get("continue") == ["two"]
                payload = {"metadata": {} if second else {"continue": "two"}, "items": [{
                    "metadata": {"name": "new" if second else "old", "namespace": "demo", "ownerReferences": [{
                        "apiVersion": "apps/v1", "kind": "Deployment", "name": "web",
                        "uid": "replacement" if second else "original", "controller": True,
                    }]},
                    "spec": {"selector": {}, "replicas": 1}, "status": {"replicas": 1},
                }]}
            elif path.path == "/apis/apps/v1/namespaces/demo/deployments/web":
                payload = {"metadata": {"name": "web", "namespace": "demo"},
                           "spec": {"replicas": 2, "selector": {"matchLabels": {"app": "web"}},
                                    "template": {"spec": {"containers": [{"name": "app"}]}}},
                           "status": {"replicas": 2, "readyReplicas": 1}}
            elif path.path.startswith(("/apis/apps/v1/namespaces/demo/", "/apis/batch/v1/namespaces/demo/")):
                second = options.get("continue") == ["two"]
                payload = {"metadata": {} if second else {"continue": "two"}, "items": [{}] if second else [{}, {}]}
            elif path.path == "/apis/apiextensions.k8s.io/v1/customresourcedefinitions":
                assert "PartialObjectMetadataList" in self.headers["Accept"]
                second = options.get("continue") == ["two"]
                name = "gadgets.example.test" if second else "widgets.example.test"
                payload = {"metadata": {} if second else {"continue": "two"},
                           "items": [{"metadata": {"name": name}}]}
            elif path.path == "/apis/cert-manager.io/v1/certificates":
                second = options.get("continue") == ["two"]
                payload = {"metadata": {} if second else {"continue": "two"},
                           "items": [{"metadata": {"name": "second" if second else "first", "namespace": "demo"}}]}
            elif path.path == "/apis/example.test/v1/namespaces/demo/widgets":
                assert options["labelSelector"] == ["team=one"]
                assert options["fieldSelector"] == ["metadata.namespace=demo"]
                second = options.get("continue") == ["two"]
                payload = {"metadata": {} if second else {"continue": "two"},
                           "items": [{"metadata": {"name": "second" if second else "first", "namespace": "demo"}}]}
            elif path.path == "/api/v1/serviceaccounts":
                assert "PartialObjectMetadataList" in self.headers["Accept"]
                payload = {"metadata": {}, "items": [{"metadata": {"name": "robot", "namespace": "demo"}}]}
            elif path.path == "/api/v1/namespaces/demo/secrets" and options.get("labelSelector") == ["owner=helm"]:
                assert "PartialObjectMetadataList" in self.headers["Accept"]
                payload = {"metadata": {}, "items": [{"metadata": {
                    "name": "sh.helm.release.v1.web.v2", "namespace": "demo",
                    "labels": {"owner": "helm", "name": "web", "version": "2", "status": "deployed"},
                }}]}
            elif path.path == "/api/v1/namespaces/demo/secrets" and options.get("labelSelector") == ["owner=helm,name=web"]:
                assert "PartialObjectMetadataList" in self.headers["Accept"]
                payload = {"metadata": {}, "items": [{"metadata": {
                    "name": f"sh.helm.release.v1.web.v{revision}", "namespace": "demo",
                    "labels": {"owner": "helm", "name": "web", "version": str(revision), "status": status},
                }} for revision, status in ((1, "superseded"), (2, "deployed"))] + [{"metadata": {
                    "name": "sh.helm.release.v1.web.v3/../../sample", "namespace": "demo",
                    "labels": {"owner": "helm", "name": "web", "version": "3", "status": "deployed"},
                }}]}
            elif path.path == "/api/v1/namespaces/demo/secrets" and "as=Table" in self.headers["Accept"]:
                assert options["includeObject"] == ["Metadata"]
                payload = {"kind": "Table", "columnDefinitions": [{"name": "Type"}, {"name": "Data"}],
                           "rows": [{"cells": ["Opaque", 1], "object": {"metadata": {"name": "sample"},
                                                                        "data": {"example": "synthetic"}}}]}
            elif path.path == "/api/v1/namespaces/demo/secrets" and options.get("watch") == ["true"]:
                assert self.headers["Accept"] == "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
                assert options["resourceVersion"] == ["64"]
                payload = {"type": "ADDED", "object": {"metadata": {"resourceVersion": "65"}}}
            elif path.path == "/api/v1/namespaces/demo/secrets":
                assert self.headers["Accept"] == "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
                payload = {"metadata": {"resourceVersion": "64"}, "items": [{"metadata": {"name": "sample", "namespace": "demo"},
                                                       "data": {"example": "c3ludGhldGlj"}}]}
            elif path.path == "/api/v1/namespaces/demo/services":
                payload = {"metadata": {}, "items": [{"metadata": {"name": "web", "namespace": "demo"}}]}
            elif path.path == "/api/v1/namespaces/demo/configmaps/first":
                payload = {"metadata": {"name": "first", "namespace": "demo"}, "data": {"key": "value"}}
            elif path.path == "/api/v1/namespaces/demo/secrets/sample":
                payload = {"metadata": {"name": "sample", "namespace": "demo"},
                           "type": "Opaque", "data": {"example": "c3ludGhldGlj"}}
            elif path.path in ("/api/v1/namespaces/demo/secrets/sh.helm.release.v1.web.v1",
                               "/api/v1/namespaces/demo/secrets/sh.helm.release.v1.web.v2"):
                revision = int(path.path.rsplit(".v", 1)[1])
                payload = {"metadata": {"name": path.path.rsplit("/", 1)[1], "namespace": "demo"},
                           "type": "helm.sh/release.v1",
                           "data": {"release": helm_release_data(revision, "deployed" if revision == 2 else "superseded")}}
            elif path.path == "/api/v1/namespaces/demo/configmaps":
                metadata_only = "PartialObjectMetadataList" in self.headers["Accept"]
                if not metadata_only:
                    assert options["labelSelector"] == ["team=one"]
                second = options.get("continue") == ["two"]
                payload = {"metadata": {} if second else {"continue": "two"},
                           "items": [{"metadata": {"name": "second" if second else "first", "namespace": "demo"},
                                      "data": {"example": "synthetic"}}]}
            elif path.path == "/api/v1/nodes/node-a":
                payload = {"metadata": {"name": "node-a"},
                           "status": {"addresses": [{"type": "InternalIP", "address": "192.0.2.1"}]}}
            elif path.path == "/api/v1/nodes" and options.get("watch") == ["true"]:
                version = options["resourceVersion"][0]
                API.watch_versions.append(version)
                assert options["timeoutSeconds"] == ["1"]
                if version == "42":
                    payload = {"type": "BOOKMARK", "object": {"metadata": {"resourceVersion": "43"}}}
                else:
                    payload = {"type": "MODIFIED", "object": {"metadata": {"resourceVersion": "44"}}}
            elif path.path == "/api/v1/nodes":
                second = options.get("continue") == ["two"]
                payload = {
                    "kind": "NodeList", "apiVersion": "v1",
                    "metadata": {"resourceVersion": "42", **({} if second else {"continue": "two"})},
                    "items": [{
                        "metadata": {"name": "node-b" if second else "node-a", "labels": {"topology.kubernetes.io/zone": "zone-a"}},
                        "spec": {"unschedulable": second},
                        "status": {
                            "allocatable": {"cpu": "1500m", "memory": "2Gi", "pods": "110"},
                            "conditions": [{"type": "Ready", "status": "False" if second else "True"}],
                            "addresses": [{"type": "InternalIP", "address": "192.0.2.1"}],
                        },
                    }],
                }
            elif path.path == "/api/v1/namespaces":
                second = options.get("continue") == ["two"]
                payload = {
                    "kind": "NamespaceList", "apiVersion": "v1", "metadata": {} if second else {"continue": "two"},
                    "items": [{"metadata": {"name": "empty" if second else "demo"}, "status": {"phase": "Active"}}],
                }
            else:
                status, payload = 404, {}
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            path = urlsplit(self.path).path
            request_body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if path == "/apis/authorization.k8s.io/v1/selfsubjectrulesreviews":
                assert request_body["kind"] == "SelfSubjectRulesReview"
                assert request_body["spec"]["namespace"] == "demo"
                payload = {"status": {
                    "resourceRules": [{"verbs": ["get"], "apiGroups": [""], "resources": ["pods"], "resourceNames": []}],
                    "nonResourceRules": [{"verbs": ["get"], "nonResourceURLs": ["/healthz"]}],
                    "incomplete": True, "evaluationError": "partial",
                }}
            elif path == "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews":
                assert request_body["kind"] == "SelfSubjectAccessReview"
                attributes = request_body["spec"]["resourceAttributes"]
                if attributes == {"verb": "list", "resource": "namespaces"}:
                    payload = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
                               "spec": request_body["spec"], "status": {"allowed": True}}
                else:
                    assert attributes == {
                        "namespace": "demo", "verb": "get", "group": "apps", "resource": "deployments", "name": "web",
                    }
                    payload = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
                               "spec": request_body["spec"],
                               "status": {"allowed": True, "reason": "granted", "evaluationError": ""}}
            else:
                status, payload = 404, {}
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps(payload).encode()
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), API) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        backend = OverviewBackend(os.environ["KLOTSE_TEST_GO_BACKEND"])
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            kubeconfig = tmp_path / "synthetic.yml"
            kubeconfig.write_text(yaml.safe_dump({
                "apiVersion": "v1", "kind": "Config", "current-context": "fake",
                "contexts": [{"name": "fake", "context": {"cluster": "fake"}}],
                "clusters": [{"name": "fake", "cluster": {"server": url}}],
            }))
            probe = KubeService(str(kubeconfig), overview_backend=backend)
            with monkeypatch.context() as no_python_discovery:
                no_python_discovery.setattr(client.CoreV1Api, "get_api_resources",
                                            lambda *_args, **_kwargs: pytest.fail("Connection discovery should use Go"))
                probe.connect("fake")
            assert probe.is_connected()
            probe._api_client.close()
            cfg = client.Configuration()
            cfg.host = url
            service = KubeService(str(kubeconfig))
            service._api_client = client.ApiClient(cfg)
            service._core = client.CoreV1Api(service._api_client)
            service._apis = {"core": service._core}
            service._apps = Mock()
            service._apps.configure_mock(**{name + ".return_value": Mock(items=[], metadata=Mock(_continue=None))
                                           for name in ("list_namespaced_deployment", "list_namespaced_replica_set",
                                                        "list_namespaced_stateful_set")})
            service._custom = client.CustomObjectsApi(service._api_client)
            expected = service._overview_pods(include_namespace_counts=True)
            namespaces = service._cluster_overview_namespaces()
            nodes = service._cluster_overview_nodes()
            usage = service.node_usage()
            recent, warning_count, warnings = service._overview_events()
            service.overview_backend = backend
            service._overview_context = "fake"
            service._overview_exec_env = {}
            prometheus_path = "/api/v1/namespaces/monitoring/services/prometheus-server:80/proxy/api/v1/query?query=up"
            assert json.loads(backend.prometheus_get(str(kubeconfig), "fake", {}, "api", prometheus_path, 5))["status"] == "success"
            with monkeypatch.context() as no_fallback:
                no_fallback.setattr(service._api_client.rest_client, "request",
                                    lambda *_args, **_kwargs: pytest.fail("Go should read the metrics source"))
                assert json.loads(service._prometheus_get({}, prometheus_path, 5))["status"] == "success"
            with monkeypatch.context() as patch:
                def unexpected_pod_page(*_args, **_kwargs):
                    pytest.fail("The Go helper should serve both Pod pages")

                patch.setattr(service._core, "list_namespaced_pod", unexpected_pod_page)
                assert [item["metadata"]["name"] for item in service._raw_pods("demo", full=True)] == [
                    "wait", "bad", "done",
                ]
                counts, problems = service._overview_pods("demo")
                assert counts == {"pods": 3, "running": 0, "pending": 1, "failed": 1}
                assert [row.name for row in problems["failed"]] == ["bad"]
                patch.setattr(service, "pod_usage", lambda *_: {})
                from klotse.k8s.client import PodPager
                pager = PodPager(service, "demo", limit=1, label_selector="app=test", field_selector="spec.nodeName=node-a")
                assert [row.name for row in pager.next()] == ["ok"]
                assert pager.total == 2 and not pager.done
                assert [row.name for row in pager.next()] == ["wait"]
                assert pager.done and pager.next() == []
                patch.setattr(service._core, "list_pod_for_all_namespaces", unexpected_pod_page)
                assert service.node_pod_counts(["node-a"]) == {"node-a": 2}
                service.big = True
                API.phase_counts = True
                counts, lists, distribution = service._cluster_overview_pods()
                assert counts == {"pods": 6000, "running": 5997, "pending": 1, "failed": 1, "by_phase": True}
                assert lists["pending"][0].name == "pending" and distribution is None
                service.big = False
                API.phase_counts = False
                service.page_size = 1
                assert [row.name for row in service.list_pods("demo", "app=test", "spec.nodeName=node-a")] == ["ok", "wait"]
            with monkeypatch.context() as patch:
                def unexpected_discovery(*_args, **_kwargs):
                    pytest.fail("The Go helper should serve API discovery")

                patch.setattr(client.ApisApi, "get_api_versions", unexpected_discovery)
                patch.setattr(client.VersionApi, "get_code", unexpected_discovery)
                assert service._server_version() == "v1.35.0"
                patch.setattr(service._custom, "get_api_resources", unexpected_discovery)
                patch.setattr(service._core, "get_api_resources", unexpected_discovery)
                assert service.discovery_groups() == [("", "v1"), ("example.test", "v1")]
                assert service.discovery_resources("example.test", "v1")[0].name == "widgets/status"
                assert service.discovery_resources("", "v1")[0].namespaced
                assert ("example.test", "v1") in service.served_api_versions()

                fn, args = service.watch_targets("nodes")[0]
                stop = Event()
                changes = service.watch_changes_for_view(fn, args, stop, timeout=1)
                try:
                    assert next(changes) == "MODIFIED"
                    assert API.watch_versions == ["42", "43"]
                finally:
                    stop.set()
                    changes.close()

                fn, args = service.watch_targets("secrets", "demo")[0]
                stop = Event()
                changes = service.watch_changes_for_view(fn, args, stop, timeout=1)
                try:
                    assert next(changes) == "ADDED"
                finally:
                    stop.set()
                    changes.close()
                patch.setattr(service, "_get_text", unexpected_discovery)
                assert service._server_metrics() == "# server metrics\n"
                assert service.openapi_document("/openapi/v3/api/v1")["openapi"] == "3.0.0"
                assert service.openapi_document("/openapi/v3/apis/apps/v1")["openapi"] == "3.0.0"
            with monkeypatch.context() as patch:
                def unexpected_pod_read(*_args, **_kwargs):
                    pytest.fail("The Go helper should serve the Pod detail")

                patch.setattr(service._core, "read_namespaced_pod", unexpected_pod_read)
                patch.setattr(service._custom, "get_namespaced_custom_object", unexpected_pod_read)
                patch.setattr(service._custom, "list_cluster_custom_object", unexpected_pod_read)
                row = service.read_pod("wait", "demo")
                assert (row.name, row.cpu_used, row.mem_used) == ("wait", 0.25, 32)
                assert service.node_usage() == usage
                API.metrics_available = False
                row = service.read_pod("wait", "demo")
                assert (row.cpu_used, row.mem_used) == (-1.0, -1.0)
                assert service.node_usage() == {}
                API.metrics_available = True
                patch.setattr(service._core, "read_namespaced_pod_log", unexpected_pod_read)
                assert service.read_pod_log("demo", "wait", "app", 2, True, limit_bytes=4) == (
                    "abc\ufffd\n[later bytes cut: the server exceeded the log limit]\n"
                )
                log_stream = service.open_log_stream("demo", "wait", "app", 2, timestamps=True, since_seconds=5)
                try:
                    assert b"".join(log_stream.stream(1024)) == b"abc\xfflater"
                finally:
                    log_stream.close()
                patch.setattr(service._core, "read_namespaced_secret", unexpected_pod_read)
                secret = service.read_secret("demo", "sample")
                assert secret.secret_data == {"example": "c3ludGhldGlj"}
                assert secret.raw["data"] == {"example": "<hidden>"}
                patch.setattr(service._core, "read_node", unexpected_pod_read)
                node = service._read_typed_object("", "nodes", "Node", "node-a", None, service._core.read_node)
                assert node.status.addresses[0].address == "192.0.2.1"
            with monkeypatch.context() as patch:
                def unexpected_custom_list(*_args, **_kwargs):
                    pytest.fail("The Go helper should serve the custom resource list")

                patch.setattr(service._custom, "list_namespaced_custom_object", unexpected_custom_list)
                patch.setattr(service._custom, "list_cluster_custom_object", unexpected_custom_list)
                certificates, _ = service.preflight_data()
                assert [item["metadata"]["name"] for item in certificates["certificates"]] == ["first", "second"]
                rows = service.list_custom_objects("example.test", "v1", "widgets", True, "demo",
                                                   label_selector="team=one", field_selector="metadata.namespace=demo")
                assert [row.name for row in rows] == ["first", "second"]
                patch.setattr(service._apps, "read_namespaced_deployment", unexpected_custom_list)
                patch.setattr(service._core, "list_namespaced_pod", unexpected_custom_list)
                patch.setattr(service._core, "list_namespaced_event", unexpected_custom_list)
                snapshot = service.scale_status("Deployment", "web", "demo")
                assert {item["name"] for item in snapshot["pods"]} == {"wait", "bad", "done"}
                from klotse.k8s.workload_navigation import Identity
                patch.setitem(service._apis, "apps", service._apps)
                patch.setattr(service._apps, "list_namespaced_replica_set", unexpected_custom_list)
                API.owner_children = True
                owner = Identity("Deployment", "demo", "web", "original")
                assert [row.name for row in service.list_workload_children(owner)] == ["old"]
                API.owner_children = False
                patch.setattr(service._core, "list_namespaced_config_map", unexpected_custom_list)
                patch.setattr(service._core, "list_namespaced_service", unexpected_custom_list)
                assert service.list_service_names("demo") == ["web"]
                patch.setattr(service._core, "list_namespaced_secret", unexpected_custom_list)
                patch.setattr(service._core, "list_service_account_for_all_namespaces", unexpected_custom_list)
                assert service.list_service_account_names() == [("demo", "robot")]
                assert service._secret_metadata("demo") == [{"metadata": {"name": "sample", "namespace": "demo"}}]
                assert service.list_secret_names("demo") == ["sample"]
                with monkeypatch.context() as table:
                    table.setattr(service._api_client.rest_client, "request", unexpected_custom_list)
                    assert service._secret_table("demo") == [
                        {"metadata": {"name": "sample"}, "type": "Opaque", "keys": 1},
                    ]
                assert service.list_configmap_names("demo") == ["first", "second"]
                patch.setitem(service._apis, "ext", Mock(list_custom_resource_definition=unexpected_custom_list))
                assert service.crd_group_names() == {"example.test": 2}
                with monkeypatch.context() as audit:
                    for method in ("list_pods_for_analysis", "list_deployments", "list_statefulsets", "list_resource"):
                        audit.setattr(service, method, lambda *_args, **_kwargs: [])
                    data, problems, missing = service.unused_data("demo")
                assert problems == missing == []
                assert data["configmaps"] == [{"metadata": {"name": name, "namespace": "demo"}}
                                              for name in ("first", "second")]
                assert data["secrets"] == [{"metadata": {"name": "sample", "namespace": "demo"}}]
                rows = service.list_resource("configmaps", "demo", label_selector="team=one")
                assert [row.name for row in rows] == ["first", "second"]
                items = service._resource_items("configmaps", "demo", label_selector="team=one", max_items=1)
                assert [item.metadata.name for item in items] == ["first"]
                hits, notes = service.search_objects("second kind:configmap", namespace="demo")
                assert [hit.name for hit in hits] == ["second"] and notes == []
                patch.setattr(service._core, "read_namespaced_config_map", unexpected_custom_list)
                links = service.related_objects("Pod", {
                    "metadata": {"name": "wait", "namespace": "demo"},
                    "spec": {"volumes": [{"name": "config", "configMap": {"name": "first"}}]},
                })
                assert any(link.kind == "ConfigMap" and link.name == "first" for link in links)
            with monkeypatch.context() as patch:
                resource_items = service._resource_items
                patch.setattr(service, "_resource_items", lambda key, *args, **kwargs:
                              resource_items(key, *args, **kwargs) if key == "events" else iter(()))
                with monkeypatch.context() as no_fallback:
                    def unexpected_fallback(*_args, **_kwargs):
                        pytest.fail("The Go helper should serve the namespace Overview")

                    no_fallback.setattr(service, "_overview_pods", unexpected_fallback)
                    no_fallback.setattr(service, "_overview_events", unexpected_fallback)
                    result = service.overview_workloads("demo")
                assert result["counts"]["pods"] == 3 and result["counts"]["warnings"] == 510
                assert {result["counts"][key] for key in ("deployments", "replicasets", "statefulsets",
                                                         "daemonsets", "jobs", "cronjobs")} == {3}
                assert [row.name for row in result["lists"]["pending"]] == ["wait"]
                assert result["events"][0].name == "warning-24"
                with pytest.raises(client.ApiException) as denied_overview:
                    service.overview_workloads("denied")
                assert denied_overview.value.status == 403
            with monkeypatch.context() as patch:
                def unexpected_python_list(*_args, **_kwargs):
                    pytest.fail("The Go helper should serve this list")

                patch.setattr(service._core, "list_namespace", unexpected_python_list)
                assert service._cluster_overview_namespaces() == namespaces == ["demo", "empty"]
                patch.setattr(service._core, "list_node", unexpected_python_list)
                assert service._cluster_overview_nodes() == nodes
                assert [node.name for node in nodes] == ["node-a", "node-b"]
                assert [row.name for row in service.list_namespaces()] == ["demo", "empty"]
                assert [row.name for row in service.list_nodes()] == ["node-a", "node-b"]
                patch.setattr(service, "node_usage", unexpected_python_list)
                assert service._cluster_overview_node_usage() == usage == {"node-a": (0.25, 0.5), "node-b": (0.1, 0.0)}
                API.metrics_available = False
                assert service._cluster_overview_node_usage() == {}
                API.metrics_available = True
                patch.setattr(service._core, "list_event_for_all_namespaces", unexpected_python_list)
                go_recent, go_count, go_warnings = service._cluster_overview_events()
                assert go_count == warning_count == 510
                assert [row.name for row in go_recent] == [row.name for row in recent]
                assert len(go_recent) == 25 and go_recent[0].name == "normal"
                assert [row.name for row in go_warnings] == [row.name for row in warnings]
                assert len(go_warnings) == 500 and go_warnings[0].name == "warning-499"
                assert go_warnings[0].raw["involvedObject"]["name"] == "wait"
                patch.setattr(service._core, "list_namespaced_secret", unexpected_python_list)
                releases = service.list_helm_releases("demo")
                assert [(row.name, row.revision, row.status) for row in releases] == [("web", 2, "deployed")]
                patch.setattr(service._core, "read_namespaced_secret", unexpected_python_list)
                detail = service.helm_release("demo", "web")
                assert detail["summary"]["revision"] == 2
                assert [revision["revision"] for revision in detail["history"]] == [2, 1]
                assert detail["skipped"] == 1
                for method in ("get_api_resources", "get_cluster_custom_object", "get_namespaced_custom_object",
                               "list_namespaced_custom_object"):
                    patch.setattr(service._custom, method, unexpected_python_list)
                assert service.metrics_available()
                patch.setattr(client.AuthorizationV1Api, "create_self_subject_rules_review", unexpected_python_list)
                patch.setattr(client.AuthorizationV1Api, "create_self_subject_access_review", unexpected_python_list)
                assert service.my_permissions("demo") == {
                    "resources": [{"verbs": ["get"], "groups": [""], "resources": ["pods"], "names": []}],
                    "urls": [{"verbs": ["get"], "urls": ["/healthz"]}], "incomplete": True, "error": "partial",
                }
                assert service.can_i("get", "apps", "deployments", "demo", "web") == (True, "granted")
                with pytest.raises(RuntimeError, match="Invalid authorization review attributes"):
                    backend.authorization_review(str(kubeconfig), "fake", "demo", {}, "check",
                                                 authorizationVerb="get\r\n", authorizationResource="pods")
                patch.setattr(service._api_client.rest_client, "request", unexpected_python_list)
                reports = service.trivy_reports("vulnerabilities")
                assert [(row["report"], row["critical"], row["high"], row["workload"]) for row in reports] == [
                    ("r1", 1, 2, "web")]
                pod_sample = service.metrics_sample("Pod", "demo", "wait")
                node_sample = service.metrics_sample("Node", name="node-a")
                workload_sample = service.metrics_sample("Deployment", "demo", "web", "app=web")
                assert pod_sample["app"][1:] == (0.25, 32.0)
                assert node_sample["node"][1:] == (0.5, 2048.0)
                assert workload_sample["web-1"][1:] == (0.1, 64.0)
                assert service.metrics_sample("Pod", "demo", "gone") == {}
                assert service.trivy_report("vulnerabilities", "demo", "r1") == {
                    "report": {"vulnerabilities": [{"vulnerabilityID": "CVE-1", "severity": "HIGH"}]}}
                service.big = True
                assert service._cluster_overview_events()[0][0].name == "warning-24"
                service.big = False
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: service._cluster_overview_pods(), range(2)))
            for counts, problems, distribution in results:
                assert counts == expected[0] == {"pods": 4, "running": 1, "pending": 1, "failed": 1}
                assert distribution == expected[2] == {"namespaces": {"demo": 4}, "nodes": {"node-a": 3}}
                for bucket, name in (("pending", "wait"), ("failed", "bad")):
                    assert problems[bucket][0].name == expected[1][bucket][0].name == name
                    assert problems[bucket][0].raw["metadata"]["uid"] == name
            with pytest.raises(client.ApiException) as denied:
                backend.summary(str(kubeconfig), "fake", "denied", 500, {})
            assert denied.value.status == 403
            backend.close()
            assert service._server_metrics() == "# server metrics\n"
            node = service._read_typed_object("", "nodes", "Node", "node-a", None, service._core.read_node)
            assert node.status.addresses[0].address == "192.0.2.1"
            assert service.openapi_document("/openapi/v3/apis/apps/v1")["openapi"] == "3.0.0"
            assert service.read_pod("wait", "demo").name == "wait"
            rows = service.list_resource("configmaps", "demo", label_selector="team=one")
            assert [row.name for row in rows] == ["first", "second"]
            assert service._cluster_overview_namespaces() == namespaces
            assert service._cluster_overview_nodes() == nodes
            assert service._cluster_overview_node_usage() == usage
            assert service._cluster_overview_events()[1] == warning_count
            with pytest.raises(RuntimeError, match="unavailable"):
                service._cluster_overview_pods()
        finally:
            backend.close()
            server.shutdown()
            thread.join()


def test_slot_limits_each_cluster_and_reports_the_wait():
    backend = OverviewBackend()
    waits = []

    def wait_for_slot(context):
        with backend.slot(context) as waited:
            waits.append((context, waited))

    with backend.slot("a") as first, backend.slot("a"):
        assert first < 0.1
        with backend.slot("b") as other:  # another cluster is not held up by a's two requests
            assert other < 0.1
        waiter = Thread(target=wait_for_slot, args=("a",))
        waiter.start()
        waiter.join(0.2)  # a's two slots are held, so it is still waiting
        assert waits == []
    waiter.join(5)
    assert waits and waits[0][0] == "a" and waits[0][1] >= 0.2


def test_go_log_stream_shutdown_terminates_its_helper():
    class Process:
        terminated = False
        stdout = io.BytesIO()

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def wait(self, **_kwargs):
            return 0

    process = Process()
    GoLogStream(process).connection.sock.shutdown(2)
    assert process.terminated


def test_go_log_stream_falls_back_when_helper_rejects_the_request():
    class Process:
        stdout = io.BytesIO(b'{"version":1,"id":0,"error":"unsupported"}\n')

        def poll(self):
            return 1

        def wait(self, **_kwargs):
            return 1

    class Fallback:
        def stream(self, _amount):
            yield b"python"

    stream = GoLogStream(Process(), fallback=lambda _error: Fallback())
    assert b"".join(stream.stream(1024)) == b"python"


class FakeHelper:
    """Stands in for the helper process. `answer(request)` gives the fields of the reply, raw bytes, or b"" to die."""

    def __init__(self, answer):
        self.stdin = self.stdout = self
        self.answer, self.requests, self.lines = answer, [], Queue()

    def write(self, data):
        request = json.loads(data)
        self.requests.append(request)
        reply = self.answer(request)
        if isinstance(reply, dict):
            reply = json.dumps({"version": 1, "id": request["id"], **reply}).encode() + b"\n"
        self.lines.put(reply)

    def readline(self, _limit):
        return self.lines.get()

    def kill(self):
        self.lines.put(b"")

    def flush(self):
        pass

    def wait(self):
        return 0

    def close(self):
        pass


def fake_backend(monkeypatch, *answers):
    started, waiting = [], list(answers)

    def popen(*_args, **_kwargs):
        started.append(FakeHelper(waiting.pop(0)))
        return started[-1]

    monkeypatch.setattr(overview_backend.subprocess, "Popen", popen)
    return OverviewBackend("helper"), started


def version_answer(_request):
    return {"object": {"gitVersion": "v1"}}


@pytest.mark.parametrize("last_words", [b"", b"not JSON\n", b'{"version":2}\n'])
def test_a_failed_helper_is_replaced_by_the_next_request(monkeypatch, last_words):
    backend, started = fake_backend(monkeypatch, lambda _: last_words, version_answer)
    with pytest.raises(RuntimeError, match="process stopped"):
        backend.server_version("", "fake", {})
    assert backend.server_version("", "fake", {}) == "v1"
    backend.close()
    with pytest.raises(RuntimeError, match="unavailable"):
        backend.server_version("", "fake", {})
    assert len(started) == 2


def test_the_server_sentence_reaches_the_user(monkeypatch):
    sentence = 'ConfigMap "x" is invalid: data: zu lang (höchstens 1)'
    refused = {"status": 422, "error": "Go could not create the resource"}
    backend, _ = fake_backend(monkeypatch, lambda request: (
        {**refused, "message": sentence} if request["name"] == "x" else refused))
    with pytest.raises(client.ApiException) as error:
        backend.resource("", "fake", "demo", {}, "", "v1", "configmaps", "x")
    assert error.value.status == 422
    assert f"Server: {sentence}" in describe(str(error.value))[1]
    with pytest.raises(client.ApiException) as silent:
        backend.resource("", "fake", "demo", {}, "", "v1", "configmaps", "y")
    assert not silent.value.body
    backend.close()

    class Process:
        stdout = io.BytesIO(json.dumps({"version": 1, "id": 0, "status": 403, "message": sentence}).encode() + b"\n")

        def poll(self):
            return 1

        def wait(self, **_kwargs):
            return 1

    with pytest.raises(client.ApiException) as log_error:
        next(GoLogStream(Process()).stream(1024))
    assert f"Server: {sentence}" in describe(str(log_error.value))[1]


def test_a_request_over_one_mib_is_sent(monkeypatch):
    backend, started = fake_backend(monkeypatch, lambda _: {"object": {}})
    manifest = {"data": {"a": "a" * (2 << 20)}}
    backend.create_resource("", "fake", {}, "ConfigMap", "demo", manifest)
    assert started[0].requests[0]["manifest"] == manifest
    with pytest.raises(ValueError, match="size limit"):
        backend.create_resource("", "fake", {}, "ConfigMap", "demo", {"a": "a" * overview_backend.MAX_REQUEST})
    backend.close()


@contextmanager
def refusing_api(tmp_path):
    """A fake API server that records each POST and refuses a ConfigMap named "bad"."""
    posts = []

    class API(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append((self.path.split("?")[0], body))
            status, answer = 201, body
            if body["metadata"]["name"] == "bad":
                status = 422
                answer = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": 422,
                          "reason": "Invalid", "message": 'ConfigMap "bad" is invalid'}
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), API) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            kubeconfig = tmp_path / "config"
            kubeconfig.write_text(yaml.safe_dump({
                "apiVersion": "v1", "kind": "Config", "current-context": "fake",
                "clusters": [{"name": "fake", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
                "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
                "users": [{"name": "fake", "user": {}}],
            }), encoding="utf-8")
            yield str(kubeconfig), posts
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(not os.environ.get("KLOTSE_TEST_GO_BACKEND"), reason="build the optional Go backend first")
def test_go_create_reaches_the_api_server(tmp_path):
    manifest = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "big", "namespace": "demo"},
                "data": {"a": "a" * (2 << 20)}}
    backend = OverviewBackend(os.environ["KLOTSE_TEST_GO_BACKEND"])
    with refusing_api(tmp_path) as (kubeconfig, posts):
        try:
            assert backend.create_resource(kubeconfig, "fake", {}, "ConfigMap", "demo", manifest) == manifest
            assert posts == [("/api/v1/namespaces/demo/configmaps", manifest)]
            with pytest.raises(client.ApiException) as refused:
                backend.create_resource(kubeconfig, "fake", {}, "ConfigMap", "demo",
                                        {**manifest, "metadata": {"name": "bad", "namespace": "demo"}})
            assert refused.value.status == 422
            assert 'Server: ConfigMap "bad" is invalid' in describe(str(refused.value))[1]
        finally:
            backend.close()


@pytest.mark.skipif(not os.environ.get("KLOTSE_TEST_GO_BACKEND"), reason="build the optional Go backend first")
def test_go_connects_through_the_app_proxy_and_says_why_a_sign_in_failed(tmp_path, monkeypatch):
    seen = []

    class Proxy(BaseHTTPRequestHandler):  # answers as the cluster behind it
        def log_message(self, *_):
            pass

        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.path)
            body = json.dumps({"kind": "NamespaceList", "apiVersion": "v1", "metadata": {},
                               "items": [{"metadata": {"name": "proxied"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

    def kubeconfig(name, server, user):
        path = tmp_path / name
        path.write_text(yaml.safe_dump({
            "apiVersion": "v1", "kind": "Config", "current-context": "fake",
            "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
            "clusters": [{"name": "fake", "cluster": {"server": server}}], "users": [{"name": "fake", "user": user}],
        }))
        return str(path)

    monkeypatch.setenv("KLOTSE_GO_STRICT", "1")
    backend = OverviewBackend(os.environ["KLOTSE_TEST_GO_BACKEND"])
    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            path = kubeconfig("proxied", "http://cluster.invalid", {})
            service = KubeService(path, overview_backend=backend)
            service.proxy = f"http://127.0.0.1:{server.server_port}"
            service.connect("fake")
            assert service._cluster_overview_namespaces() == ["proxied"]
            assert seen and all(url.startswith("http://cluster.invalid/") for url in seen)
            bypassing = KubeService(path, overview_backend=backend)
            bypassing.proxy, bypassing.no_proxy = service.proxy, ["cluster.invalid"]
            count = len(seen)
            with pytest.raises(ConnectionError, match="Cannot reach the API server at http://cluster.invalid"):
                bypassing.connect("fake")
            assert len(seen) == count
            # The helper reads its input, with interactiveMode IfAvailable: it must not get Klotse's request pipe.
            script = "import sys; sys.stderr.write('token expired, stdin=%r' % sys.stdin.read()); sys.exit(3)"
            path = kubeconfig("sign-in", "https://127.0.0.1:1", {"exec": {
                "apiVersion": "client.authentication.k8s.io/v1", "command": sys.executable, "args": ["-c", script],
                "interactiveMode": "IfAvailable"}})
            failing = KubeService(path, overview_backend=backend)
            with pytest.raises(ConnectionError) as failure:
                failing.connect("fake")
            text = str(failure.value)
            assert "failed (exit code 3)" in text and "It said: token expired, stdin=''" in text
            with pytest.raises(RuntimeError, match="process returned 3. token expired"):
                list(backend.pod_log_stream(path, "fake", {}, "demo", "p", None, 10, False, False, None, False).stream(1024))
        finally:
            backend.close()
            server.shutdown()
            thread.join()


def answering(*answers):
    """An OverviewBackend with a fake helper process that gives `answers` in turn, and what each request asked for."""
    backend = OverviewBackend("helper")
    asked = []

    def write(line):
        request = json.loads(line)
        asked.append((request["pageSize"], request.get("continue", ""), request.get("maxItems", 0)))
        backend._pending.pop(request["id"]).set_result(answers[len(asked) - 1])

    backend._process = Mock(stdin=Mock(write=write))
    return backend, asked


def list_configmaps(backend, **options):
    return backend.resources("kubeconfig", "fake", None, 500, {}, "", "v1", "configmaps", None, None, **options)


def test_list_parts_are_joined():
    parts = [{"items": [1, 2], "continue": "b", "pageSize": 2}, {"items": [3], "continue": "c"}, {"items": [4]}]
    backend, asked = answering(*parts)
    assert list_configmaps(backend) == [1, 2, 3, 4]
    assert asked == [(500, "", 0), (2, "b", 0), (2, "c", 0)]  # the reduced page size stays
    backend, asked = answering({"nodes": ["a"], "continue": "b", "pageSize": 100}, {"nodes": ["b"]})
    assert backend.nodes("kubeconfig", "fake", 500, {}) == ["a", "b"]
    assert asked == [(500, "", 0), (100, "b", 0)]


def test_list_parts_stop_at_max_items():
    backend, asked = answering({"items": [1, 2], "continue": "b"}, {"items": [3], "continue": "c"})
    assert list_configmaps(backend, max_items=3) == [1, 2, 3]
    assert [(token, most) for _, token, most in asked] == [("", 3), ("b", 1)]


def test_a_failed_list_part_fails_the_call():
    backend, _ = answering({"items": [1], "continue": "b"}, {"status": 410, "error": "expired"})
    with pytest.raises(client.ApiException):
        list_configmaps(backend)


@pytest.mark.parametrize("read", [
    lambda backend, token: backend.pod_page("kubeconfig", "fake", None, 2000, {}, token, {}),
    lambda backend, token: backend.table_page("kubeconfig", "fake", None, 2000, {}, "pods", {"continue": token} if token else {}),
], ids=["pods", "table"])
def test_a_reduced_page_size_stays_for_the_rest_of_that_list_only(read):
    def page(token, **reduced):
        return {"object": {"metadata": {"continue": token} if token else {}}, **reduced}

    # The helper reports a size only when it had to reduce the one it was asked for.
    backend, asked = answering(page("b", pageSize=500), page("c"), page(None), page(None))
    token = None
    for _ in range(3):
        token = read(backend, token)["metadata"].get("continue")
    read(backend, None)  # a new list
    assert [size for size, _, _ in asked] == [2000, 500, 500, 2000]
    assert not backend._page_sizes


def test_reduced_page_sizes_of_abandoned_lists_do_not_pile_up():
    answers = [{"items": [], "continue": str(i), "pageSize": 1} for i in range(overview_backend.PAGE_SIZES + 1)]
    backend, _ = answering(*answers)
    for _ in answers:
        backend.metadata_page("kubeconfig", "fake", None, 500, {}, "", "configmaps", None, "")
    assert len(backend._page_sizes) == 1


@pytest.mark.skipif(not os.environ.get("KLOTSE_TEST_GO_BACKEND"), reason="build the optional Go backend first")
def test_go_lists_more_than_one_response_line_holds(tmp_path, monkeypatch):
    names = [f"big-{i:04}" for i in range(2200)]
    padding = "a" * (16 << 10)  # 35 MiB together; one response line may hold 32 MiB
    tokens = []

    class API(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            options = parse_qs(urlsplit(self.path).query)
            start, limit = int(options.get("continue", ["0"])[0]), int(options["limit"][0])
            tokens.append(start)
            body = json.dumps({
                "apiVersion": "v1", "kind": "ConfigMapList",
                "metadata": {"continue": str(start + limit)} if start + limit < len(names) else {},
                "items": [{"metadata": {"name": name, "namespace": "demo"}, "data": {"a": padding}}
                          for name in names[start:start + limit]],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setenv("KLOTSE_GO_STRICT", "1")  # no fallback to the Python client
    with ThreadingHTTPServer(("127.0.0.1", 0), API) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        backend = OverviewBackend(os.environ["KLOTSE_TEST_GO_BACKEND"])
        try:
            kubeconfig = tmp_path / "synthetic.yml"
            kubeconfig.write_text(yaml.safe_dump({
                "apiVersion": "v1", "kind": "Config", "current-context": "fake",
                "contexts": [{"name": "fake", "context": {"cluster": "fake"}}],
                "clusters": [{"name": "fake", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
            }))
            service = KubeService(str(kubeconfig), overview_backend=backend)
            service._api_client = client.ApiClient()
            service._overview_context, service._overview_exec_env = "fake", {}
            assert [row.name for row in service.list_resource("configmaps")] == names
            assert tokens == list(range(0, len(names), 500))  # every page read once, by the helper
        finally:
            backend.close()
            server.shutdown()
            thread.join()
