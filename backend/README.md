# Local Go Overview prototype

Klotse's source launcher can use a Go child process for the Overview's two big scans, on the cluster Overview and the namespace Workloads overview. The child uses the context's kubeconfig. Its Pod scan returns counts by status, namespace and node, plus up to 500 pending Pods and 500 failed Pods for the existing drill-downs. Its Event scan returns the warning count, the 25 newest events and the 500 newest warnings, kept and ordered as the Python scan does (big-cluster mode still asks for Warning events only). The app owns the process and communicates over its private stdin and stdout pipes; the child logs failures (request ID, context, error, never credentials) on stderr. It keeps one client per kubeconfig, context and exec environment and drops it after a failed read, so a renewed sign-in takes effect on the next scan. Python handles the rest of the Overview.

## Build and compare on macOS or Linux

From a repository checkout with Go 1.25 or newer and the Python requirements installed:

```sh
(cd backend && go build -o /tmp/klotse-overview-backend .)
KLOTSE_TIMINGS=1 KLOTSE_OVERVIEW_BACKEND=python ./run.sh
KLOTSE_TIMINGS=1 KLOTSE_OVERVIEW_BACKEND=/tmp/klotse-overview-backend ./run.sh
```

Run the commands separately. Reopen the same contexts and select the same cluster each time. Close the app between runs and copy each run's `timings.log` and any `timings.log.1` before the next run. Both modes allow two simultaneous Overview Pod scans. With the variable unset, Klotse uses the standard Python path and its existing scheduling.

Look for `go:overview.pods` and `go:overview.events` entries to confirm which scans used Go. Klotse's application-level proxy and the existing big-cluster phase shortcut use Python in both modes. Keep these settings consistent when comparing runs. The binary is built separately and is opt-in. The app's other views, authentication checks, mutations and plugins continue using their existing paths.

Compare the displayed counts, maximum `gui_lag`, and time to the first usable Overview. The timing log's `rss_bytes` samples the Python process. To measure combined resident memory, sample both processes at the same time and add their RSS values. On macOS or Linux, `ps -axo pid,ppid,rss,command` shows RSS in KiB. Match the backend's parent PID to Klotse.

## Offline checks

```sh
(cd backend && go test -race ./...)
KLOTSE_TEST_GO_BACKEND=/tmp/klotse-overview-backend \
  PYTHONPATH=src QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_overview_backend.py
```

The test uses a loopback fake Kubernetes API and a temporary kubeconfig.
