package main

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const fakeHelper = "KLOTSE_TEST_HELPER" // set: the test binary is a sign-in helper (no shell scripts: Windows runs these too)

const token = `{"apiVersion":"client.authentication.k8s.io/v1","kind":"ExecCredential","status":{"token":"from-helper"}}`

func TestMain(m *testing.M) {
	switch os.Getenv(fakeHelper) {
	case "":
		os.Exit(m.Run())
	case "fail":
		fmt.Fprint(os.Stderr, os.Getenv("KLOTSE_TEST_SAID"))
		os.Exit(3)
	case "rubbish":
		fmt.Print(`secret-token`)
	case "slow":
		time.Sleep(1500 * time.Millisecond)
		fmt.Print(token)
	case "stdin": // fails with what it could read
		data, _ := io.ReadAll(os.Stdin)
		fmt.Fprintf(os.Stderr, "stdin=%q", data)
		os.Exit(4)
	}
	os.Exit(0)
}

type object = map[string]any

func writeKubeconfig(t *testing.T, path string, cluster, user object) string {
	t.Helper()
	if path == "" {
		path = filepath.Join(t.TempDir(), "kubeconfig")
	}
	config, _ := json.Marshal(object{
		"apiVersion": "v1", "kind": "Config", "current-context": "fake",
		"clusters": []any{object{"name": "fake", "cluster": cluster}},
		"contexts": []any{object{"name": "fake", "context": object{"cluster": "fake", "user": "fake"}}},
		"users":    []any{object{"name": "fake", "user": user}},
	})
	if err := os.WriteFile(path, config, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func execUser(command, mode string, env ...string) object {
	entries := []any{object{"name": fakeHelper, "value": mode}}
	for _, said := range env {
		entries = append(entries, object{"name": "KLOTSE_TEST_SAID", "value": said})
	}
	return object{"exec": object{"apiVersion": "client.authentication.k8s.io/v1", "command": command,
		"interactiveMode": "IfAvailable", "env": entries}}
}

func self(t *testing.T) string {
	t.Helper()
	path, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	return path
}

var version = request{Resource: "server-version"}

const versionAnswer = `{"gitVersion":"v1.0.0"}`

// countingServer records the requests (a proxy gets them with an absolute URL) and the connections opened and closed.
func countingServer(t *testing.T) (address string, seen func() []string, opened, closed *atomic.Int32) {
	t.Helper()
	var lock sync.Mutex
	var urls []string
	opened, closed = new(atomic.Int32), new(atomic.Int32)
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		lock.Lock()
		urls = append(urls, r.URL.String())
		lock.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, versionAnswer)
	}))
	server.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		switch state {
		case http.StateNew:
			opened.Add(1)
		case http.StateClosed:
			closed.Add(1)
		}
	}
	server.Start()
	t.Cleanup(server.Close)
	return server.URL, func() []string {
		lock.Lock()
		defer lock.Unlock()
		return append([]string(nil), urls...)
	}, opened, closed
}

func ask(t *testing.T, kubeconfig, proxy string) response {
	t.Helper()
	req := version
	req.Proxy = proxy
	return run(kubeconfig, req)
}

func TestAnHTTPProxyIsUsedAndItsConnectionKept(t *testing.T) {
	proxy, seen, opened, closed := countingServer(t)
	path := writeKubeconfig(t, "", object{"server": "http://api.invalid"}, object{})
	for range 2 {
		if out := ask(t, path, proxy); out.Error != "" {
			t.Fatal(out.Error)
		}
	}
	if got := seen(); len(got) != 2 || !strings.HasPrefix(got[0], "http://api.invalid/version") {
		t.Fatalf("the proxy saw %q", got)
	}
	if opened.Load() != 1 {
		t.Fatalf("%d connections for two requests", opened.Load())
	}
	writeKubeconfig(t, path, object{"server": "http://other.invalid"}, object{})
	if out := ask(t, path, proxy); out.Error != "" {
		t.Fatal(out.Error)
	}
	if got := seen(); !strings.HasPrefix(got[2], "http://other.invalid/version") || opened.Load() != 2 {
		t.Fatalf("a changed kubeconfig kept the client: %q, %d connections", got, opened.Load())
	}
	for range 100 {
		if closed.Load() == 1 {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("the replaced client's connection stayed open")
}

func TestAKubeconfigProxyKeepsItsConnectionToo(t *testing.T) {
	proxy, _, opened, _ := countingServer(t)
	path := writeKubeconfig(t, "", object{"server": "http://api.invalid", "proxy-url": proxy}, object{})
	for range 2 {
		if out := ask(t, path, ""); out.Error != "" {
			t.Fatal(out.Error)
		}
	}
	if opened.Load() != 1 {
		t.Fatalf("%d connections for two requests", opened.Load())
	}
}

// socks5 answers one SOCKS5 CONNECT per connection by joining it to target, and records the host name it was asked for.
func socks5(t *testing.T, target string) (string, func() []string) {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { listener.Close() })
	var lock sync.Mutex
	var hosts []string
	serve := func(client net.Conn) {
		defer client.Close()
		read := func(n int) []byte {
			data := make([]byte, n)
			_, _ = io.ReadFull(client, data)
			return data
		}
		greeting := read(2)
		read(int(greeting[1]))
		_, _ = client.Write([]byte{5, 0})
		if head := read(4); head[3] != 3 { // 3 = a host name: the proxy resolves it
			return
		}
		host := string(read(int(read(1)[0])))
		read(2)
		lock.Lock()
		hosts = append(hosts, host)
		lock.Unlock()
		server, err := net.Dial("tcp", target)
		if err != nil {
			return
		}
		defer server.Close()
		_, _ = client.Write([]byte{5, 0, 0, 1, 0, 0, 0, 0, 0, 0})
		go func() { _, _ = io.Copy(server, client) }()
		_, _ = io.Copy(client, server)
	}
	go func() {
		for {
			client, err := listener.Accept()
			if err != nil {
				return
			}
			go serve(client)
		}
	}()
	return listener.Addr().String(), func() []string {
		lock.Lock()
		defer lock.Unlock()
		return append([]string(nil), hosts...)
	}
}

func TestASOCKSProxyResolvesTheName(t *testing.T) {
	api, seen, _, _ := countingServer(t)
	address, hosts := socks5(t, strings.TrimPrefix(api, "http://"))
	for _, scheme := range []string{"socks5", "socks5h"} {
		path := writeKubeconfig(t, "", object{"server": "http://api.invalid"}, object{})
		if out := ask(t, path, scheme+"://"+address); out.Error != "" {
			t.Fatal(scheme, out.Error)
		}
	}
	if got := hosts(); len(got) != 2 || got[0] != "api.invalid" || len(seen()) != 2 {
		t.Fatalf("SOCKS was asked for %q, the API saw %q", got, seen())
	}
}

// The environment's proxy is read once per process, so this runs in a child process of its own.
func TestDirectIgnoresTheEnvironmentProxy(t *testing.T) {
	if path := os.Getenv("KLOTSE_TEST_DIRECT"); path != "" {
		if out := ask(t, path, ""); out.Error != "" {
			t.Fatal("the environment proxy was not used: " + out.Error)
		}
		if out := ask(t, path, "direct"); !strings.HasPrefix(out.Error, "Cannot reach the API server at http://api.invalid: ") {
			t.Fatalf("direct gave %q", out.Error)
		}
		return
	}
	proxy, seen, _, _ := countingServer(t)
	child := exec.Command(self(t), "-test.run=^TestDirectIgnoresTheEnvironmentProxy$")
	child.Env = append(os.Environ(), "KLOTSE_TEST_DIRECT="+writeKubeconfig(t, "", object{"server": "http://api.invalid"}, object{}),
		"HTTP_PROXY="+proxy, "http_proxy="+proxy, "HTTPS_PROXY="+proxy, "NO_PROXY=", "no_proxy=")
	if output, err := child.CombinedOutput(); err != nil {
		t.Fatalf("%v\n%s", err, output)
	}
	if got := seen(); len(got) != 1 {
		t.Fatalf("the environment proxy saw %q", got)
	}
}

func TestAnInvalidProxyIsRefused(t *testing.T) {
	path := writeKubeconfig(t, "", object{"server": "http://api.invalid"}, object{})
	for _, proxy := range []string{"ftp://proxy:21", "proxy:3128", "http://", "http://user:pass@proxy:3128", "DIRECT"} {
		if out := ask(t, path, proxy); out.Error != "Go overview proxy address is invalid" {
			t.Errorf("%q gave %q", proxy, out.Error)
		}
	}
}

func TestAFailingSignInHelperSaysWhyForItsOwnClusterOnly(t *testing.T) {
	cluster := object{"server": "https://127.0.0.1:1"}
	paths := map[string]string{}
	for _, name := range []string{"first", "second"} {
		paths[name] = writeKubeconfig(t, "", cluster, execUser(self(t), "fail", name+" session expired"))
	}
	var group sync.WaitGroup
	for name, path := range paths {
		group.Add(1)
		go func() {
			defer group.Done()
			for range 5 {
				if out := run(path, version); out.Error != "exec: process returned 3. "+name+" session expired" {
					t.Errorf("%s: %q", name, out.Error)
				}
			}
		}()
	}
	group.Wait()
}

func TestASignInHelperGetsNoInput(t *testing.T) {
	path := writeKubeconfig(t, "", object{"server": "https://127.0.0.1:1"}, execUser(self(t), "stdin"))
	if out := run(path, version); out.Error != `exec: process returned 4. stdin=""` {
		t.Fatalf("%q", out.Error)
	}
}

func TestALongSignInMessageKeepsItsEnd(t *testing.T) {
	said := strings.Repeat("x", maxSignInText+100) + " the end"
	path := writeKubeconfig(t, "", object{"server": "https://127.0.0.1:1"}, execUser(self(t), "fail", said))
	out := run(path, version)
	if !strings.HasSuffix(out.Error, "x the end") || len(out.Error) > maxShownText+40 {
		t.Fatalf("%d bytes: %q", len(out.Error), out.Error)
	}
}

func TestAPodLogStreamSaysWhyTheSignInFailed(t *testing.T) {
	path := writeKubeconfig(t, "", object{"server": "https://127.0.0.1:1"}, execUser(self(t), "fail", "stream says no"))
	line, _ := json.Marshal(request{Version: protocol, Context: "fake", Kubeconfig: path, Namespace: "demo", Name: "pod",
		Resource: "pod-log-stream"})
	var written bytes.Buffer
	streamPodLog(bytes.NewReader(line), bufio.NewWriter(&written))
	var out response
	if err := json.Unmarshal(written.Bytes(), &out); err != nil || out.Error != "exec: process returned 3. stream says no" {
		t.Fatalf("%s (%v)", written.Bytes(), err)
	}
}

func TestAMissingSignInHelperIsNamed(t *testing.T) {
	for _, command := range []string{"klotse-no-such-helper", filepath.Join(t.TempDir(), "no-such-helper")} {
		path := writeKubeconfig(t, "", object{"server": "https://127.0.0.1:1"}, execUser(command, "fail"))
		out := run(path, version)
		if !strings.HasPrefix(out.Error, "No such file or directory: the sign-in helper ") || !strings.Contains(out.Error, "no-such-helper") {
			t.Errorf("%q gave %q", command, out.Error)
		}
	}
}

func TestASignInHelperThatPrintsRubbishIsNotQuoted(t *testing.T) {
	path := writeKubeconfig(t, "", object{"server": "https://127.0.0.1:1"}, execUser(self(t), "rubbish"))
	if out := run(path, version); out.Error != "exec: the sign-in helper's answer could not be read" {
		t.Fatalf("%q", out.Error)
	}
}

func TestAnUnreachableServerIsNamed(t *testing.T) {
	path := writeKubeconfig(t, "", object{"server": "https://127.0.0.1:1"}, object{})
	out := run(path, request{Resource: "resource-get", APIVersion: "v1", Plural: "secrets", Name: "hidden", Namespace: "demo"})
	if !strings.HasPrefix(out.Error, "Cannot reach the API server at https://127.0.0.1:1: ") || strings.Contains(out.Error, "hidden") {
		t.Fatalf("%q", out.Error)
	}
}

func TestTheConnectCheckTimesTheServerNotTheSignInHelper(t *testing.T) {
	silent, err := net.Listen("tcp", "127.0.0.1:0") // the handshake never gets an answer
	if err != nil {
		t.Fatal(err)
	}
	defer silent.Close()
	discovery := request{Resource: "api-resources", APIVersion: "v1", TimeoutSeconds: 1}
	path := writeKubeconfig(t, "", object{"server": "https://" + silent.Addr().String()}, object{})
	began := time.Now()
	out := run(path, discovery)
	if !strings.HasPrefix(out.Error, "Cannot reach the API server at ") || time.Since(began) > 5*time.Second {
		t.Fatalf("%q after %v", out.Error, time.Since(began))
	}
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{}`)
	}))
	defer server.Close()
	path = writeKubeconfig(t, "", object{"server": server.URL, "insecure-skip-tls-verify": true}, execUser(self(t), "slow"))
	if out := run(path, discovery); out.Error != "" { // the helper alone takes longer than the limit
		t.Fatal(out.Error)
	}
}

func TestOIDCAndRemovedAuthProviders(t *testing.T) {
	var authorization atomic.Value
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authorization.Store(r.Header.Get("Authorization"))
		_, _ = io.WriteString(w, versionAnswer)
	}))
	defer server.Close()
	cluster := object{"server": server.URL, "insecure-skip-tls-verify": true}
	claims := base64.RawURLEncoding.EncodeToString(fmt.Appendf(nil, `{"exp":%d}`, time.Now().Add(time.Hour).Unix()))
	idToken := "e30." + claims + ".c2ln"
	path := writeKubeconfig(t, "", cluster, object{"auth-provider": object{"name": "oidc", "config": object{
		"idp-issuer-url": "https://issuer.invalid", "client-id": "klotse", "id-token": idToken}}})
	if out := run(path, version); out.Error != "" || authorization.Load() != "Bearer "+idToken {
		t.Fatalf("error %q, Authorization %v", out.Error, authorization.Load())
	}
	// Another user of the same server and client, and a new sign-in in the same file, are not sent the first token.
	other := "e30." + claims + ".b3RoZXI"
	user := object{"auth-provider": object{"name": "oidc", "config": object{
		"idp-issuer-url": "https://issuer.invalid", "client-id": "klotse", "id-token": other}}}
	for _, again := range []string{"", path} {
		if out := run(writeKubeconfig(t, again, cluster, user), version); out.Error != "" || authorization.Load() != "Bearer "+other {
			t.Fatalf("error %q, Authorization %v", out.Error, authorization.Load())
		}
	}
	for _, name := range []string{"gcp", "azure"} {
		path := writeKubeconfig(t, "", cluster, object{"auth-provider": object{"name": name}})
		if out := run(path, version); !strings.Contains(out.Error, "does not support") || !strings.Contains(out.Error, `"`+name+`"`) {
			t.Errorf("%s: %q", name, out.Error)
		}
	}
}
