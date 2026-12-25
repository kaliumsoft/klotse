package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
)

// listAPI serves `count` objects with real limit/continue paging (the token is the next index), and records each page asked
// for as "limit@token". With `ignoreLimit` it always answers with everything, like some aggregated APIs.
func listAPI(t *testing.T, count int, ignoreLimit bool, item func(int) string) (string, func() []string) {
	t.Helper()
	var lock sync.Mutex
	var calls []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		token := r.URL.Query().Get("continue")
		limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
		lock.Lock()
		calls = append(calls, fmt.Sprintf("%d@%s", limit, token))
		lock.Unlock()
		start, _ := strconv.Atoi(token)
		end, next := count, ""
		if !ignoreLimit && start+limit < count {
			end, next = start+limit, strconv.Itoa(start+limit)
		}
		kind, key := "List", "items"
		if strings.HasSuffix(r.URL.Path, "/pods") {
			kind = "PodList" // the typed client decodes only its own kind
		}
		if strings.Contains(r.Header.Get("Accept"), "as=Table") {
			kind, key = "Table", "rows"
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"apiVersion":"v1","kind":%q,"metadata":{"continue":%q},%q:[`, kind, next, key)
		for i := start; i < end; i++ {
			if i > start {
				_, _ = io.WriteString(w, ",")
			}
			_, _ = io.WriteString(w, item(i))
		}
		_, _ = io.WriteString(w, "]}")
	}))
	t.Cleanup(server.Close)
	kubeconfig := writeKubeconfig(t, "", object{"server": server.URL}, object{})
	return kubeconfig, func() []string {
		lock.Lock()
		defer lock.Unlock()
		return slices.Clone(calls)
	}
}

// lowerBounds divides the byte bounds by 16: the race detector is slow with the real sizes.
func lowerBounds(t *testing.T) {
	saved := []int{maxPage, maxUnsplitPage, listPart, maxProblemBytes}
	t.Cleanup(func() { maxPage, maxUnsplitPage, listPart, maxProblemBytes = saved[0], saved[1], saved[2], saved[3] })
	maxPage, maxUnsplitPage, listPart, maxProblemBytes = saved[0]/16, saved[1]/16, saved[2]/16, saved[3]/16
}

// padded makes objects whose `size(i)` bytes of padding dominate them.
func padded(size func(int) int) func(int) string {
	return func(i int) string {
		return fmt.Sprintf(`{"metadata":{"name":"o%05d","managedFields":[{"manager":"m"}],"annotations":{"p":%q}}}`,
			i, strings.Repeat("a", size(i)))
	}
}

func each(bytes int) func(int) int { return func(int) int { return bytes } }

// line runs one request and returns the answer as the helper writes it, which must fit into one response line.
func line(t *testing.T, kubeconfig string, req request) response {
	t.Helper()
	req.Version, req.Context, req.Kubeconfig = protocol, "fake", kubeconfig
	var buffer bytes.Buffer
	if !writeResponse(&buffer, &sync.Mutex{}, handle(context.Background(), req), 0) || buffer.Len() > maxResponse+1 {
		t.Fatalf("response line of %d bytes", buffer.Len())
	}
	var out response
	if err := json.Unmarshal(buffer.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	return out
}

// parts follows `continue` as overview_backend does, and returns the object names of `key` and the number of parts.
func parts(t *testing.T, kubeconfig string, req request, key func(response) *[]json.RawMessage) (names []string, count int) {
	t.Helper()
	for {
		out := line(t, kubeconfig, req)
		if out.Error != "" {
			t.Fatal(out.Error)
		}
		count++
		for _, raw := range *key(out) {
			var item struct {
				Metadata struct {
					Name          string `json:"name"`
					ManagedFields []any  `json:"managedFields"`
				} `json:"metadata"`
			}
			if err := json.Unmarshal(raw, &item); err != nil {
				t.Fatal(err)
			}
			if key(out) == out.Nodes && item.Metadata.ManagedFields != nil {
				t.Fatal("a node kept its managedFields")
			}
			names = append(names, item.Metadata.Name)
		}
		if out.Continue == "" {
			return names, count
		}
		req.Continue = out.Continue
		if out.PageSize > 0 {
			req.PageSize = out.PageSize
		}
	}
}

func allNames(count int) []string {
	names := make([]string, count)
	for i := range names {
		names[i] = fmt.Sprintf("o%05d", i)
	}
	return names
}

var configMaps = request{Resource: "resource-list", APIVersion: "v1", Plural: "configmaps", PageSize: 500}

func items(out response) *[]json.RawMessage { return out.Items }

func TestAListOverTheLineLimitArrivesInParts(t *testing.T) {
	const count = 2200
	kubeconfig, _ := listAPI(t, count, false, padded(each(16<<10))) // 35 MiB
	names, asked := parts(t, kubeconfig, configMaps, items)
	if !slices.Equal(names, allNames(count)) || asked < 3 {
		t.Fatalf("%d names in %d parts", len(names), asked)
	}
}

func TestNodesArriveInParts(t *testing.T) {
	lowerBounds(t)
	const count = 700
	kubeconfig, _ := listAPI(t, count, false, padded(each(50<<10/16))) // 2 MiB against a 512 KiB part
	names, asked := parts(t, kubeconfig, request{Resource: "nodes", PageSize: 500},
		func(out response) *[]json.RawMessage { return out.Nodes })
	if !slices.Equal(names, allNames(count)) || asked < 2 {
		t.Fatalf("%d names in %d parts", len(names), asked)
	}
}

func TestATooLargePageIsHalvedWithTheSameToken(t *testing.T) {
	lowerBounds(t)
	// Items 4 to 7 are large: the reduced limit stays for the next page, and is reduced again there.
	kubeconfig, calls := listAPI(t, 8, false, padded(func(i int) int {
		if i < 4 {
			return 1
		}
		return 9 << 15 // 288 KiB against a 1 MiB page
	}))
	req := configMaps
	req.PageSize = 8
	out := line(t, kubeconfig, req)
	if out.Error != "" || len(*out.Items) != 6 || out.Continue != "6" || out.PageSize != 2 {
		t.Fatalf("error %q, continue %q, page size %d", out.Error, out.Continue, out.PageSize)
	}
	if got := calls(); !slices.Equal(got, []string{"8@", "4@", "4@4", "2@4"}) {
		t.Fatalf("asked %v", got)
	}
}

func TestPodPagesAndTablesAreHalvedToo(t *testing.T) {
	lowerBounds(t)
	for _, req := range []request{
		{Resource: "pod-page", PageSize: 500},
		{Resource: "resource-table", APIVersion: "v1", Plural: "pods", PageSize: 500},
	} {
		// A Table row keeps only the metadata of its object, so the padding sits there.
		kubeconfig, calls := listAPI(t, 40, false, func(i int) string {
			one := padded(each(1 << 16))(i)
			if req.Resource == "resource-table" {
				return `{"cells":[],"object":` + one + `}`
			}
			return one
		})
		out := line(t, kubeconfig, req)
		if out.Error != "" || !bytes.Contains(out.Object, []byte("o00009")) || bytes.Contains(out.Object, []byte("o00010")) {
			t.Fatalf("%s: error %q", req.Resource, out.Error)
		}
		if out.PageSize != 10 { // the request that continues asks for this many
			t.Fatalf("%s: page size %d", req.Resource, out.PageSize)
		}
		if got := calls(); !slices.Equal(got, []string{"500@", "20@", "10@"}) {
			t.Fatalf("%s asked %v", req.Resource, got)
		}
	}
}

func TestAServerThatIgnoresTheLimitIsAskedAtMostTwice(t *testing.T) {
	lowerBounds(t)
	for _, test := range []struct {
		count, pageSize, calls int
		fits                   bool
	}{{20, 500, 2, true}, {20, 5, 1, true}, {40, 500, 2, false}} {
		kubeconfig, calls := listAPI(t, test.count, true, padded(each(1<<16)))
		req := configMaps
		req.PageSize = int64(test.pageSize)
		out := line(t, kubeconfig, req)
		if (out.Error == "") != test.fits || (test.fits && len(*out.Items) != test.count) || len(calls()) != test.calls {
			t.Fatalf("%+v: error %q, asked %v", test, out.Error, calls())
		}
	}
}

func TestOneObjectAboveThePageBoundIsAnError(t *testing.T) {
	lowerBounds(t)
	for count, asked := range map[int]int{1: 1, 3: 2} {
		kubeconfig, calls := listAPI(t, count, false, padded(func(i int) int {
			if i == 0 {
				return maxPage + 1
			}
			return 1
		}))
		if out := line(t, kubeconfig, configMaps); out.Error == "" || out.Items != nil || len(calls()) != asked {
			t.Fatalf("%d objects: error %q, asked %v", count, out.Error, calls())
		}
	}
}

func TestSummaryCountsStayExactWithHugePods(t *testing.T) {
	lowerBounds(t)
	const count = 1200
	kubeconfig, _ := listAPI(t, count, false, func(i int) string {
		phase := []string{"Pending", "Failed"}[i%2]
		return fmt.Sprintf(`{"metadata":{"name":"p%05d","namespace":"demo","annotations":{"p":%q}},"status":{"phase":%q}}`,
			i, strings.Repeat("a", 40<<10/16), phase)
	})
	out := line(t, kubeconfig, request{PageSize: 200})
	if out.Error != "" {
		t.Fatal(out.Error)
	}
	if got := out.Summary.Counts; got["pods"] != count || got["pending"] != count/2 || got["failed"] != count/2 {
		t.Fatalf("counts %v", got)
	}
	for bucket, pods := range out.Summary.Problems {
		if len(pods) == 0 || len(pods) >= maxProblems {
			t.Fatalf("%d %s Pods kept", len(pods), bucket)
		}
	}
}
