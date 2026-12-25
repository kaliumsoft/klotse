# Local Go Overview prototype

The Go helper uses client-go for Kubernetes reads and writes, including resource discovery and lists, Events, metrics-server samples, logs, manifests, and selected resource mutations. Python keeps the UI row mapping and uses its Kubernetes client when the Go helper is disabled or unavailable. Klotse uses the existing CPU and memory quantity conversions.

The Go helper also serves connection and API discovery (including the metrics-server availability check), OpenAPI v3 documents, paginated built-in and custom resource lists, server-side Table pages for custom resources, authorization reviews, foreground resource watches, Pod and PersistentVolume details, named workload owner reads, Secret details and merge patches, Trivy report details, Helm release metadata lists and on-demand revision reads, and bounded or live Pod log reads. Named Namespace, built-in/custom-resource, and manual CronJob Job creates use Go once without retrying an ambiguous response; generated-name creates stay on Python. Server-side apply keeps Klotse's field manager, does not force conflicts, supports dry run, and does not retry an ambiguous response. Deployment rollback uses Go once for its JSON patch after the ReplicaSet ownership check. Deployment, StatefulSet, and DaemonSet restarts use Go once with the same rollout timestamp, avoiding a second rollout after an ambiguous response. Node cordon/uncordon, workload scaling, and CronJob suspend/resume use idempotent merge patches through Go. Node deletion preserves the UID precondition and forced-delete options; Pod, custom-resource, and built-in resource deletion preserve UID preconditions and propagation behavior. Built-in and custom-resource replacement preserve their resourceVersion conflict checks. The Secret editor still masks values in the returned row, and patch payloads are not logged. Prometheus and VictoriaMetrics reads use Go for API-server service proxies, local port forwards, and direct URLs, with the configured auth, proxy, TLS, timeout, redirect and response-size limits. Python maps the results into existing rows and handles fallback. Go requests only metadata for Secret lists and watches, and returns only the metadata fields, even if an API server sends a full object.

The Workloads Overview uses Go for Pods, events, and paginated counts of Deployments, ReplicaSets, StatefulSets, DaemonSets, Jobs, and CronJobs. It uses the selected namespace, or all namespaces when no namespace is selected. These reads fall back to Python when the Go request fails.

Startup lists the reads configured for Go in the status bar and on stderr when a console is available. The list describes the configured backend. Timing entries identify the reads that actually used Go.

On the `go-port` branch, `run.sh` and `run.bat` build and select the Go helper by default. Install Go 1.25 or newer. Set `KLOTSE_OVERVIEW_BACKEND=python` to skip the build and use Python, or set it to an existing helper's absolute path. Direct `python -m klotse` launches use the standard Python path unless the variable is set.

Klotse's source launcher can use a Go child process for the cluster Overview's full Pod scan and namespace list. The child uses the context's kubeconfig and returns counts by status, namespace and node, plus up to 500 pending Pods and 500 failed Pods for the existing drill-downs. It also returns namespace names so the distribution includes empty namespaces. The app owns the process and communicates over its private stdin and stdout pipes. A helper that exits or sends an invalid line fails the requests waiting for it, and the next request starts a new one. One request may be at most 8 MiB. An answer line holds at most 32 MiB, so a list of any total size arrives in parts that Python joins, and a page over 16 MiB is read again with a smaller limit; only a single object, or an unsplit answer of a server that ignores `limit`, can still be too large. Namespace reads use Python when the helper is unavailable or the Go read fails.

## Build and compare on macOS or Linux

From a repository checkout with Go 1.25 or newer and the Python requirements installed:

```sh
(cd backend && go build -o /tmp/klotse-overview-backend .)
KLOTSE_TIMINGS=1 KLOTSE_OVERVIEW_BACKEND=python ./run.sh
KLOTSE_TIMINGS=1 KLOTSE_OVERVIEW_BACKEND=/tmp/klotse-overview-backend ./run.sh
```

Run the commands separately. Reopen the same contexts and select the same cluster each time. Close the app between runs and copy each run's `timings.log` and any `timings.log.1` before the next run. Both comparison modes allow two simultaneous Overview Pod scans.

Look for `go:overview.pods`, `go:overview.namespaces`, `go:overview.nodes`, `go:overview.events`, and `go:overview.metrics` entries to identify Go reads. The event read counts all warnings and returns the newest 25 events and up to 500 warnings. Big-cluster mode asks the server for warnings only and uses the Go pager for phase counts (`go:pods.page`). Go also fetches the optional node metrics used by the Overview. If metrics are absent or forbidden, the Overview shows no usage.

Compare the displayed counts, maximum `gui_lag`, and time to the first usable Overview. The timing log's `rss_bytes` samples the Python process. To measure combined resident memory, sample both processes at the same time and add their RSS values. On macOS or Linux, `ps -axo pid,ppid,rss,command` shows RSS in KiB. Match the backend's parent PID to Klotse.

## Find reads and writes that still fall back to Python

```sh
KLOTSE_TIMINGS=1 KLOTSE_GO_STRICT=1 ./run.sh
grep '"go-fallback"' timings.log
```

`timings.log` is next to the settings file. Each entry names the read or write, the cluster, the error type and the HTTP status, never the error text. The timing log records these entries with strict mode off too.

Strict mode is on when `KLOTSE_GO_STRICT` is set to anything but an empty string or `0`. A Go failure then reaches the caller and is not repeated through Python. A watch stays on Go and tries again every 5 seconds.

Strict mode still uses Python for a watch of a list that Go cannot watch (`go:watch.target`), and for the operations that have no Go path yet: dry run in Review changes, Disable/Enable, HPA bounds, generated names and Pod delete without a UID. A 403 or 404 status in an entry is normally the cluster's own answer, not a helper bug.

## Connecting

Go connects first: API discovery and a credentials review run in the helper before Python reads the kubeconfig, so the sign-in helper runs once in Python and, unless the Go helper still holds a valid token from an earlier connection, once in Go. The server has 10 seconds to answer, not counting the sign-in helper.

The proxy from Preferences > Network is used by Go too. Python decides as it does for its own client (a `proxy-url` in the kubeconfig wins, hosts in the bypass list connect directly) and sends the result with each request. A change of the setting applies from the next connection. With `socks5://` the Go helper lets the proxy resolve host names, as `socks5h://` does.

The helper supports `exec` sign-in helpers and `auth-provider: oidc`. The `gcp` and `azure` auth providers no longer exist in client-go; Python still handles them. A failed sign-in helper is reported with its exit code and the end of its error output, which is kept in memory only. The sign-in helper gets no input.

## Offline integration check

```sh
KLOTSE_TEST_GO_BACKEND=/tmp/klotse-overview-backend \
  PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_overview_backend.py
```

The tests use a loopback fake Kubernetes API and a temporary kubeconfig. Run the helper's own tests with `(cd backend && go test ./...)`.
