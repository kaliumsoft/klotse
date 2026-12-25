"""Exercise the actual Python/Go Overview seam against a synthetic Kubernetes API."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from kubernetes import client

from klotse.k8s.client import KubeService
from klotse.k8s.overview_backend import OverviewBackend


@pytest.mark.skipif(not os.environ.get("KLOTSE_TEST_GO_BACKEND"), reason="build the optional Go backend first")
def test_go_overview_matches_python_across_pages(tmp_path):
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

    def event(name, kind, at):
        return {"metadata": {"name": name, "namespace": "demo", "uid": name}, "type": kind, "reason": "Test",
                "involvedObject": {"kind": "Pod", "name": name}, "message": name, "count": 1,
                "lastTimestamp": f"2026-01-01T00:00:{at:02d}Z"}

    # 30 events across two pages with repeated times: the Go heap must keep the same 25 and order ties like Python
    events = [event(f"e{i}", "Warning" if i % 3 else "Normal", i % 7) for i in range(30)]

    class API(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            options = parse_qs(path.query)
            status = 200
            if path.path == "/api/v1/namespaces/denied/pods":
                status = 403
                payload = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "Forbidden", "code": status}
            elif path.path in ("/api/v1/events", "/api/v1/namespaces/demo/events"):
                second = options.get("continue") == ["two"]
                items = events[15:] if second else events[:15]
                if options.get("fieldSelector") == ["type=Warning"]:
                    items = [e for e in items if e["type"] == "Warning"]
                payload = {"kind": "EventList", "apiVersion": "v1", "metadata": {} if second else {"continue": "two"},
                           "items": items}
            elif path.path in ("/api/v1/pods", "/api/v1/namespaces/demo/pods"):
                second = options.get("continue") == ["two"]
                payload = {
                    "kind": "PodList", "apiVersion": "v1", "metadata": {} if second else {"continue": "two"},
                    "items": ([pod("bad", "Running", "CrashLoopBackOff"), pod("done", "Succeeded")]
                              if second else [pod("ok", "Running"), pod("wait", "Pending")]),
                }
            else:
                status, payload = 404, {}
            body = json.dumps(payload).encode()
            self.send_response(status)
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
            cfg = client.Configuration()
            cfg.host = url
            service = KubeService(str(kubeconfig))
            service._api_client = client.ApiClient(cfg)
            service._core = client.CoreV1Api(service._api_client)
            service._apis = {"core": service._core}
            expected = service._overview_pods(include_namespace_counts=True)
            expected_events = {big: (setattr(service, "big", big), service._overview_events())[1] for big in (False, True)}
            expected_scoped = service._overview_pods("demo")
            service.big = False
            service.overview_backend = backend
            service._overview_context = "fake"
            service._overview_exec_env = {}
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: service._cluster_overview_pods(), range(2)))
            for counts, problems, distribution in results:
                assert counts == expected[0] == {"pods": 4, "running": 1, "pending": 1, "failed": 1}
                assert distribution == expected[2] == {"namespaces": {"demo": 4}, "nodes": {"node-a": 3}}
                for bucket, name in (("pending", "wait"), ("failed", "bad")):
                    assert problems[bucket][0].name == expected[1][bucket][0].name == name
                    assert problems[bucket][0].raw["metadata"]["uid"] == name
            def names(result):
                recent, count, warnings = result
                return [r.name for r in recent], count, [r.name for r in warnings], [r.ts for r in recent]

            for big in (False, True):  # big-cluster mode asks the server for Warning events only
                service.big = big
                assert names(service._overview_events()) == names(expected_events[big])
                assert names(service._overview_events("demo")) == names(expected_events[big])
            service.big = False
            recent, _, warnings = service._overview_events()
            assert recent[0].message and warnings[0].raw["metadata"]["uid"] == warnings[0].name
            counts, problems = service._overview_pods("demo")
            assert counts == expected_scoped[0]
            assert [p.name for p in problems["failed"]] == [p.name for p in expected_scoped[1]["failed"]]
            with pytest.raises(client.ApiException) as denied:
                backend.read("pods", str(kubeconfig), "fake", "denied", 500, {})
            assert denied.value.status == 403
            backend.close()
            with pytest.raises(RuntimeError, match="unavailable"):
                service._cluster_overview_pods()
        finally:
            backend.close()
            server.shutdown()
            thread.join()
