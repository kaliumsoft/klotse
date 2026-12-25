# Session hand-off (updated 2026-11-12)

- Released: `v0.1.0`, `v0.2.0`. Everything merged since is unreleased; release only on the owner's explicit go-ahead. The file map above covers the merged features.
- Open issues (each needs `enhancement` and an `effort:` label): #61 (done, owner to close), #63, #64, #99, #115, #131. Skip #99, #63, #115. `ROADMAP.md` lists everything.
- Asked for, not done: an external URL in the usage chart's **Source…** and a "show all" view.
- Untracked `windows.zip` and the owner's `timing*.log` files are not Claude's: never stage them; add files by name.
- CodeQL flags `startswith`/prefix tests on strings as URL sanitisation: compare exactly instead.
- A background permission classifier may refuse actions without explanation: do not work around it; finish what you can and report what was blocked.
- Real-API checks use the owner's `docker-desktop` cluster through scripts in the session scratchpad; clean up what you create. Installs of metrics-server, Gateway API CRDs and Traefik there were allowed.

## Go port: removing the Python Kubernetes client (updated 2026-12-24, `go-port` only)

Goal: the Go helper does all direct Kubernetes API access and the `kubernetes` package goes away. The owner approved this plan: one PR per step, against `go-port`, squash-merged when every check is green.

1. Done (#895): fallbacks to Python are logged as `go-fallback`; `KLOTSE_GO_STRICT=1` turns them into errors.
2. Done (#898): app proxy, OIDC and sign-in helper errors in Go (`backend/connection.go`).
3. Done (the PR that adds this section): lists of any total size, in parts; a page over 16 MiB is read again with a smaller limit.
4. **Next:** the remaining writes. One general patch operation (Disable/Enable in `k8s/disable.py`, HPA bounds), dry run on create and replace (`dry_run_save`), generated names, Pod delete without a UID, and kind lookup for Apply YAML (`apply_documents` still uses the Python dynamic client for it). A write that could run twice is sent once.
5. Rows from dicts: `resources.py`, `models.py` and `client.py` still read typed client objects; add our own quantity parser and API error class. 13 test files build typed objects.
6. Ship the helper in PyPI wheels (Linux x64 and arm64, Windows x64, macOS arm64 and x64; static with `CGO_ENABLED=0`, about 25 MB each) and run the full test suite with the helper in CI. Today only `tests/test_overview_backend.py` uses a real helper there.
7. Remove the fallbacks, `KLOTSE_OVERVIEW_BACKEND=python` and the dependency. Only after the owner's strict-mode run on real clusters is clean; that run has not been reported yet.

Owner's decisions: `kubectl` stays for terminals, drain, port-forward and file copy; analysis modules that work on dicts stay in Python; plugin API 16 may replace `api_client()` with a simple object read.

Settle before step 7, because only Python handles them: a `socks5h://` or `socks4` `proxy-url` in a kubeconfig, the old `gcp` and `azure` auth providers, user credentials on a plain `http://` API server, and lists that Go cannot watch (`go:watch.target`).

Known test failures that predate this work: three `test_direct_auth_and_same_origin_redirect_work[True-*]` cases in `tests/test_security_network.py` on the development machine, and `test_view_buttons_keep_their_labels_in_a_narrow_inspector`, which depends on test order. Nothing in steps 1 to 3 was tried on a real cluster, proxy or identity provider.
