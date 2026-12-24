package main

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"

	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/scheme"
	clientapi "k8s.io/client-go/tools/clientcmd/api"
)

type call struct {
	method, path, query, contentType, body string
}

// fakeAPI answers every request with one status and body, and records what arrived.
func fakeAPI(t *testing.T, code int, answer string) (string, func() []call) {
	t.Helper()
	var lock sync.Mutex
	var calls []call
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		lock.Lock()
		calls = append(calls, call{r.Method, r.URL.Path, r.URL.RawQuery, r.Header.Get("Content-Type"), string(body)})
		lock.Unlock()
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		_, _ = io.WriteString(w, answer)
	}))
	t.Cleanup(server.Close)
	config, _ := json.Marshal(map[string]any{
		"apiVersion": "v1", "kind": "Config", "current-context": "fake",
		"clusters": []any{map[string]any{"name": "fake", "cluster": map[string]any{"server": server.URL}}},
		"contexts": []any{map[string]any{"name": "fake", "context": map[string]any{"cluster": "fake", "user": "fake"}}},
		"users":    []any{map[string]any{"name": "fake", "user": map[string]any{}}},
	})
	path := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(path, config, 0o600); err != nil {
		t.Fatal(err)
	}
	return path, func() []call {
		lock.Lock()
		defer lock.Unlock()
		return append([]call(nil), calls...)
	}
}

const (
	created  = `{"metadata":{"name":"x","namespace":"demo"}}`
	replaced = `{"metadata":{"name":"x","namespace":"demo","resourceVersion":"7"}}`
	applied  = `{"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":"x","namespace":"demo"}}`
	rollback = `[{"op":"replace","path":"/spec/template","value":{"spec":{}}}]`
	uidOnly  = `{"preconditions":{"uid":"u1"}}`
	merge    = "application/merge-patch+json"
)

var writes = []struct {
	req                                    request
	method, path, contentType, body, query string
}{
	{request{Resource: "resource-create", Kind: "ConfigMap", Namespace: "demo", Manifest: json.RawMessage(created)},
		"POST", "/api/v1/namespaces/demo/configmaps", "", created, ""},
	{request{Resource: "custom-create", Group: "example.test", APIVersion: "v1", Plural: "widgets", Namespaced: true,
		Namespace: "demo", Manifest: json.RawMessage(created)},
		"POST", "/apis/example.test/v1/namespaces/demo/widgets", "", created, ""},
	{request{Resource: "resource-replace", Kind: "ConfigMap", Namespace: "demo", Name: "x", Manifest: json.RawMessage(replaced)},
		"PUT", "/api/v1/namespaces/demo/configmaps/x", "", replaced, ""},
	{request{Resource: "custom-replace", Group: "example.test", APIVersion: "v1", Plural: "widgets", Namespaced: true,
		Namespace: "demo", Name: "x", Manifest: json.RawMessage(replaced)},
		"PUT", "/apis/example.test/v1/namespaces/demo/widgets/x", "", replaced, ""},
	{request{Resource: "resource-apply", APIVersion: "v1", Plural: "configmaps", Namespaced: true, Namespace: "demo",
		Name: "x", FieldManager: "klotse", DryRun: true, Manifest: json.RawMessage(applied)},
		"PATCH", "/api/v1/namespaces/demo/configmaps/x", "application/apply-patch+yaml", applied, "dryRun=All&fieldManager=klotse"},
	{request{Resource: "deployment-rollback", Group: "apps", APIVersion: "v1", Plural: "deployments", Namespaced: true,
		Namespace: "demo", Name: "x", Patch: json.RawMessage(rollback)},
		"PATCH", "/apis/apps/v1/namespaces/demo/deployments/x", "application/json-patch+json", rollback, ""},
	{request{Resource: "resource-restart", Kind: "Deployment", Namespace: "demo", Name: "x", Timestamp: "2026-01-01T00:00:00Z"},
		"PATCH", "/apis/apps/v1/namespaces/demo/deployments/x", merge,
		`{"spec":{"template":{"metadata":{"annotations":{"kubectl.kubernetes.io/restartedAt":"2026-01-01T00:00:00Z"}}}}}`, ""},
	{request{Resource: "resource-scale", Group: "apps", APIVersion: "v1", Plural: "deployments", Namespace: "demo", Name: "x", Replicas: 3},
		"PATCH", "/apis/apps/v1/namespaces/demo/deployments/x/scale", merge, `{"spec":{"replicas":3}}`, ""},
	{request{Resource: "cronjob-suspend", Namespace: "demo", Name: "x", Suspend: true},
		"PATCH", "/apis/batch/v1/namespaces/demo/cronjobs/x", merge, `{"spec":{"suspend":true}}`, ""},
	{request{Resource: "secret-patch", Namespace: "demo", Name: "x", Patch: json.RawMessage(`{"data":{"a":"Yg=="}}`)},
		"PATCH", "/api/v1/namespaces/demo/secrets/x", merge, `{"data":{"a":"Yg=="}}`, ""},
	{request{Resource: "node-cordon", Name: "x", Unschedulable: true},
		"PATCH", "/api/v1/nodes/x", merge, `{"spec":{"unschedulable":true}}`, ""},
	{request{Resource: "node-delete", Name: "x", UID: "u1"}, "DELETE", "/api/v1/nodes/x", "", uidOnly, ""},
	{request{Resource: "pod-delete", Namespace: "demo", Name: "x", UID: "u1"},
		"DELETE", "/api/v1/namespaces/demo/pods/x", "", uidOnly, ""},
	{request{Resource: "custom-delete", Group: "example.test", APIVersion: "v1", Plural: "widgets", Namespaced: true,
		Namespace: "demo", Name: "x", UID: "u1"},
		"DELETE", "/apis/example.test/v1/namespaces/demo/widgets/x", "", uidOnly, ""},
	{request{Resource: "resource-delete", Kind: "Deployment", Namespace: "demo", Name: "x", UID: "u1", PropagationPolicy: "Foreground"},
		"DELETE", "/apis/apps/v1/namespaces/demo/deployments/x", "",
		`{"preconditions":{"uid":"u1"},"propagationPolicy":"Foreground"}`, ""},
}

func run(kubeconfig string, req request) response {
	req.Version, req.Context, req.Kubeconfig, req.PageSize = protocol, "fake", kubeconfig, 1
	return handle(context.Background(), req)
}

func decoded(t *testing.T, text string) any {
	t.Helper()
	var value any
	if err := json.Unmarshal([]byte(text), &value); err != nil {
		t.Fatalf("not JSON: %q (%v)", text, err)
	}
	return value
}

func TestWritesReachTheServer(t *testing.T) {
	for _, test := range writes {
		t.Run(test.req.Resource, func(t *testing.T) {
			kubeconfig, calls := fakeAPI(t, http.StatusOK, `{"apiVersion":"v1","kind":"Status","status":"Success"}`)
			if out := run(kubeconfig, test.req); out.Error != "" {
				t.Fatalf("error %q, status %d", out.Error, out.Status)
			}
			got := calls()
			if len(got) != 1 {
				t.Fatalf("%d requests arrived: %+v", len(got), got)
			}
			if got[0].method != test.method || got[0].path != test.path {
				t.Fatalf("%s %s, want %s %s", got[0].method, got[0].path, test.method, test.path)
			}
			if test.contentType != "" && got[0].contentType != test.contentType {
				t.Errorf("Content-Type %q, want %q", got[0].contentType, test.contentType)
			}
			sent := got[0].body
			if strings.HasPrefix(sent, "k8s\x00") { // the typed client sends DeleteOptions as protobuf
				options := &meta.DeleteOptions{}
				if _, _, err := scheme.Codecs.UniversalDeserializer().Decode([]byte(sent), nil, options); err != nil {
					t.Fatal(err)
				}
				asJSON, _ := json.Marshal(options)
				sent = string(asJSON)
			}
			body := decoded(t, sent)
			if test.method == "DELETE" { // DeleteOptions may carry its type; only the options matter
				delete(body.(map[string]any), "kind")
				delete(body.(map[string]any), "apiVersion")
			}
			if !reflect.DeepEqual(body, decoded(t, test.body)) {
				t.Errorf("body %s, want %s", got[0].body, test.body)
			}
			for _, part := range strings.Split(test.query, "&") {
				if !strings.Contains(got[0].query, part) {
					t.Errorf("query %q lacks %q", got[0].query, part)
				}
			}
		})
	}
}

func TestServerSentenceIsPassedOn(t *testing.T) {
	const sentence = `ConfigMap "x" is invalid: data: bad`
	answer, _ := json.Marshal(map[string]any{"apiVersion": "v1", "kind": "Status", "status": "Failure",
		"reason": "Invalid", "code": 422, "message": sentence})
	requests := []request{ // the writes, plus reads that go through other client-go paths
		{Resource: "resource-get", APIVersion: "v1", Plural: "configmaps", Namespace: "demo", Name: "x"},
		{Resource: "resource-list", APIVersion: "v1", Plural: "configmaps"},
		{Resource: "namespaces"},
	}
	for _, test := range writes {
		requests = append(requests, test.req)
	}
	for _, req := range requests {
		t.Run(req.Resource, func(t *testing.T) {
			kubeconfig, _ := fakeAPI(t, http.StatusUnprocessableEntity, string(answer))
			out := run(kubeconfig, req)
			if out.Error == "" || out.Status != 422 || out.Message != sentence || out.Object != nil {
				t.Fatalf("error %q, status %d, message %q, object %s", out.Error, out.Status, out.Message, out.Object)
			}
		})
	}
}

func TestExecVariablesAreSorted(t *testing.T) {
	got := appendSorted([]clientapi.ExecEnvVar{{Name: "Z", Value: "kept first"}},
		map[string]string{"C": "3", "A": "1", "D": "4", "B": "2"})
	names := ""
	for _, entry := range got {
		names += entry.Name
	}
	if names != "ZABCD" {
		t.Fatalf("order %q", names)
	}
}

func TestServeAcceptsALineOverOneMiB(t *testing.T) {
	kubeconfig, calls := fakeAPI(t, http.StatusCreated, created)
	manifest := `{"metadata":{"name":"x","namespace":"demo"},"data":{"a":"` + strings.Repeat("a", 2<<20) + `"}}`
	line, _ := json.Marshal(request{Version: protocol, ID: 1, Context: "fake", Kubeconfig: kubeconfig, PageSize: 1,
		Resource: "resource-create", Kind: "ConfigMap", Namespace: "demo", Manifest: json.RawMessage(manifest)})
	input, send := io.Pipe()
	receive, output := io.Pipe()
	go func() {
		serve(input, output)
		input.Close()
		output.Close()
	}()
	defer send.Close() // serve cancels its requests at end of input, so keep it open until the answer
	if _, err := send.Write(append(line, '\n')); err != nil {
		t.Fatal(err)
	}
	answer, err := bufio.NewReader(receive).ReadBytes('\n')
	if err != nil {
		t.Fatal(err)
	}
	var out response
	if err := json.Unmarshal(answer, &out); err != nil || out.ID != 1 || out.Error != "" {
		t.Fatalf("answer %s (%v)", answer, err)
	}
	if got := calls(); len(got) != 1 || len(got[0].body) != len(manifest) {
		t.Fatalf("the manifest did not arrive whole: %d requests", len(got))
	}
}
