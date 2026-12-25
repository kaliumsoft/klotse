package main

import (
	"bufio"
	"container/heap"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/url"
	"os"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	core "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	coreclient "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
	clientapi "k8s.io/client-go/tools/clientcmd/api"
)

const (
	protocol          = 1
	maxProblems       = 500
	maxResponse       = 32 << 20
	maxPrometheusBody = 64 << 20
	maxConcurrent     = 8 // requests run at once for all clusters; overview_backend.TOTAL must match
	maxWatches        = 16
	maxRequest        = 8 << 20 // one request line; overview_backend.MAX_REQUEST must match
)

// Bytes. Variables only so tests can lower them.
var (
	maxPage         = 16 << 20            // one list page body; a larger one is read again with half the limit
	maxUnsplitPage  = maxResponse - 1<<20 // a page of a server that ignores `limit`; the rest is room for the envelope
	listPart        = 8 << 20             // a list answer stops growing here and carries `continue`
	maxProblemBytes = 12 << 20            // the Pods one problem bucket of the summary keeps
)

type request struct {
	SinglePage                      bool
	MaxItems                        int
	MetadataOnly                    bool
	Continue                        string
	Container                       string
	TailLines, LimitBytes           int64
	StreamTailLines                 *int64
	SinceSeconds                    *int64
	Timestamps, Follow              bool
	Previous                        bool
	ResourceVersion                 string
	TimeoutSeconds                  int64
	Unschedulable                   bool
	Replicas                        int64
	Suspend                         bool
	UID                             string
	Force                           bool
	Namespaced                      bool
	DryRun                          bool
	Patch                           json.RawMessage
	Manifest                        json.RawMessage
	PropagationPolicy               string
	Timestamp                       string
	PrometheusMode                  string
	PrometheusPath                  string
	PrometheusOrigin                string
	PrometheusScheme                string
	PrometheusAuthorization         string
	PrometheusProxy                 string
	PrometheusPort                  int64
	PrometheusProxySet              bool
	PrometheusUseProxy              bool
	PrometheusInsecure              bool
	Version                         int
	ID                              int
	Kubeconfig                      string
	Context                         string
	Namespace                       string
	PageSize                        int64
	ExecEnv                         map[string]string
	Resource                        string
	Kind                            string
	AuthorizationMode               string
	AuthorizationVerb               string
	AuthorizationGroup              string
	AuthorizationResource           string
	AuthorizationSubresource        string
	AuthorizationName               string
	WarningsOnly                    bool
	Group, APIVersion, Plural, Name string
	FieldManager                    string
	LabelSelector, FieldSelector    string
	Proxy                           string // the app's proxy or "direct"; "" = the kubeconfig's proxy-url, else the environment
}

type summary struct {
	Counts     map[string]int               `json:"counts"`
	Problems   map[string][]json.RawMessage `json:"problems"`
	Namespaces map[string]int               `json:"namespaces"`
	Nodes      map[string]int               `json:"nodes"`
	Pages      int                          `json:"pages"`
}

type response struct {
	Continue        string             `json:"continue,omitempty"`
	PageSize        int64              `json:"pageSize,omitempty"` // the reduced page size, for the request that continues
	Text            *string            `json:"text,omitempty"`
	Log             *[]byte            `json:"log,omitempty"`
	Version         int                `json:"version"`
	ID              int                `json:"id"`
	Summary         *summary           `json:"summary,omitempty"`
	Namespaces      *[]string          `json:"namespaces,omitempty"`
	Nodes           *[]json.RawMessage `json:"nodes,omitempty"`
	Events          *eventSummary      `json:"events,omitempty"`
	Metrics         json.RawMessage    `json:"metrics,omitempty"`
	Workloads       map[string]int     `json:"workloads,omitempty"`
	Items           *[]json.RawMessage `json:"items,omitempty"`
	Object          json.RawMessage    `json:"object,omitempty"`
	Error           string             `json:"error,omitempty"`
	Message         string             `json:"message,omitempty"` // the server's sentence from a Kubernetes Status
	Status          int32              `json:"status,omitempty"`
	WatchType       string             `json:"watchType,omitempty"`
	ResourceVersion string             `json:"resourceVersion,omitempty"`
	call            *attempt
}

type deleteRoute struct {
	group, version, plural string
	namespaced             bool
}

var deletableResources = map[string]deleteRoute{
	"DaemonSet": {"apps", "v1", "daemonsets", true}, "Deployment": {"apps", "v1", "deployments", true},
	"ReplicaSet": {"apps", "v1", "replicasets", true}, "StatefulSet": {"apps", "v1", "statefulsets", true},
	"Job": {"batch", "v1", "jobs", true}, "CronJob": {"batch", "v1", "cronjobs", true},
	"ConfigMap": {"", "v1", "configmaps", true},
	"Secret":    {"", "v1", "secrets", true}, "Service": {"", "v1", "services", true},
	"PersistentVolumeClaim": {"", "v1", "persistentvolumeclaims", true},
	"PersistentVolume":      {"", "v1", "persistentvolumes", false}, "Event": {"", "v1", "events", true},
	"ServiceAccount": {"", "v1", "serviceaccounts", true}, "ResourceQuota": {"", "v1", "resourcequotas", true},
	"LimitRange": {"", "v1", "limitranges", true}, "Ingress": {"networking.k8s.io", "v1", "ingresses", true},
	"NetworkPolicy":                  {"networking.k8s.io", "v1", "networkpolicies", true},
	"StorageClass":                   {"storage.k8s.io", "v1", "storageclasses", false},
	"CustomResourceDefinition":       {"apiextensions.k8s.io", "v1", "customresourcedefinitions", false},
	"Role":                           {"rbac.authorization.k8s.io", "v1", "roles", true},
	"RoleBinding":                    {"rbac.authorization.k8s.io", "v1", "rolebindings", true},
	"ClusterRole":                    {"rbac.authorization.k8s.io", "v1", "clusterroles", false},
	"ClusterRoleBinding":             {"rbac.authorization.k8s.io", "v1", "clusterrolebindings", false},
	"HorizontalPodAutoscaler":        {"autoscaling", "v2", "horizontalpodautoscalers", true},
	"PodDisruptionBudget":            {"policy", "v1", "poddisruptionbudgets", true},
	"PriorityClass":                  {"scheduling.k8s.io", "v1", "priorityclasses", false},
	"ValidatingWebhookConfiguration": {"admissionregistration.k8s.io", "v1", "validatingwebhookconfigurations", false},
	"MutatingWebhookConfiguration":   {"admissionregistration.k8s.io", "v1", "mutatingwebhookconfigurations", false},
	"Endpoints":                      {"", "v1", "endpoints", true}, "EndpointSlice": {"discovery.k8s.io", "v1", "endpointslices", true},
	"Lease": {"coordination.k8s.io", "v1", "leases", true},
}

var nonEditableResources = map[string]struct{}{
	"Event": {}, "Endpoints": {}, "EndpointSlice": {}, "Lease": {},
}

func replacementRoute(kind string) (deleteRoute, bool) {
	switch kind {
	case "Namespace":
		return deleteRoute{"", "v1", "namespaces", false}, true
	case "Node":
		return deleteRoute{"", "v1", "nodes", false}, true
	case "Pod":
		return deleteRoute{"", "v1", "pods", true}, true
	}
	route, ok := deletableResources[kind]
	if _, excluded := nonEditableResources[kind]; excluded {
		return deleteRoute{}, false
	}
	return route, ok
}

func createResourceRoute(kind string) (deleteRoute, bool) {
	switch kind {
	case "Namespace":
		return deleteRoute{"", "v1", "namespaces", false}, true
	case "Pod":
		return deleteRoute{"", "v1", "pods", true}, true
	case "Deployment", "StatefulSet", "DaemonSet", "Service", "Ingress", "NetworkPolicy",
		"Job", "CronJob", "ConfigMap", "Secret":
		return deletableResources[kind], true
	default:
		return deleteRoute{}, false
	}
}

func restartResourceRoute(kind string) (deleteRoute, bool) {
	switch kind {
	case "Deployment":
		return deleteRoute{"apps", "v1", "deployments", true}, true
	case "StatefulSet":
		return deleteRoute{"apps", "v1", "statefulsets", true}, true
	case "DaemonSet":
		return deleteRoute{"apps", "v1", "daemonsets", true}, true
	default:
		return deleteRoute{}, false
	}
}

func podBucket(pod *core.Pod) string {
	status := string(pod.Status.Phase)
	for _, container := range pod.Status.ContainerStatuses {
		if waiting := container.State.Waiting; waiting != nil && waiting.Reason != "" {
			status = waiting.Reason
			break
		}
	}
	if pod.DeletionTimestamp != nil {
		status = "Terminating"
	}
	switch status {
	case "Running":
		return "running"
	case "Pending", "ContainerCreating", "PodInitializing", "Terminating":
		return "pending"
	case "Succeeded", "Completed":
		return "done"
	}
	if strings.HasPrefix(status, "Init:") {
		return "pending"
	}
	return "failed"
}

func summarize(ctx context.Context, pods coreclient.PodInterface, pageSize int64) (*summary, error) {
	out := &summary{
		Counts:     map[string]int{"pods": 0, "running": 0, "pending": 0, "failed": 0},
		Problems:   map[string][]json.RawMessage{"pending": {}, "failed": {}},
		Namespaces: make(map[string]int),
		Nodes:      make(map[string]int),
	}
	options := meta.ListOptions{Limit: pageSize}
	keptBytes := make(map[string]int)
	for {
		page, err := pods.List(ctx, options)
		if err != nil {
			return nil, err
		}
		out.Pages++
		for _, pod := range page.Items {
			out.Counts["pods"]++
			out.Namespaces[pod.Namespace]++
			if pod.Spec.NodeName != "" && pod.Status.Phase != core.PodSucceeded && pod.Status.Phase != core.PodFailed {
				out.Nodes[pod.Spec.NodeName]++
			}
			bucket := podBucket(&pod)
			if bucket != "done" {
				out.Counts[bucket]++
			}
			// The counts stay exact; huge Pods only mean that fewer of them are listed.
			if kept, ok := out.Problems[bucket]; ok && len(kept) < maxProblems {
				data, err := json.Marshal(&pod)
				if err != nil {
					return nil, err
				}
				if keptBytes[bucket]+len(data) <= maxProblemBytes {
					keptBytes[bucket] += len(data)
					out.Problems[bucket] = append(kept, data)
				}
			}
		}
		if page.Continue == "" {
			return out, nil
		}
		options.Continue = page.Continue
	}
}

type eventSummary struct {
	Recent   []core.Event `json:"recent"`
	Warnings []core.Event `json:"warnings"`
	Count    int          `json:"count"`
}

type rankedEvent struct {
	event     core.Event
	timestamp time.Time
	sequence  int
}

type eventHeap []rankedEvent

func (h eventHeap) Len() int      { return len(h) }
func (h eventHeap) Swap(i, j int) { h[i], h[j] = h[j], h[i] }
func (h eventHeap) Less(i, j int) bool {
	if h[i].timestamp.Equal(h[j].timestamp) {
		return h[i].sequence < h[j].sequence
	}
	return h[i].timestamp.Before(h[j].timestamp)
}
func (h *eventHeap) Push(value any) { *h = append(*h, value.(rankedEvent)) }
func (h *eventHeap) Pop() any {
	last := len(*h) - 1
	value := (*h)[last]
	(*h)[last] = rankedEvent{}
	*h = (*h)[:last]
	return value
}

func (h *eventHeap) keep(entry rankedEvent, limit int) {
	if h.Len() < limit {
		heap.Push(h, entry)
	} else if entry.timestamp.After((*h)[0].timestamp) {
		(*h)[0] = entry
		heap.Fix(h, 0)
	}
}

func (h eventHeap) newest() []core.Event {
	sort.Sort(sort.Reverse(h))
	events := make([]core.Event, len(h))
	for i, entry := range h {
		events[i] = entry.event
	}
	return events
}

func summarizeEvents(ctx context.Context, events coreclient.EventInterface, req request) (*eventSummary, error) {
	options := meta.ListOptions{Limit: req.PageSize}
	if req.WarningsOnly {
		options.FieldSelector = "type=Warning"
	}
	var recent, warnings eventHeap
	count, sequence := 0, 0
	for {
		page, err := events.List(ctx, options)
		if err != nil {
			return nil, err
		}
		for _, event := range page.Items {
			timestamp := event.LastTimestamp.Time
			if timestamp.IsZero() {
				timestamp = event.EventTime.Time
			}
			if timestamp.IsZero() {
				timestamp = event.CreationTimestamp.Time
			}
			entry := rankedEvent{event, timestamp, sequence}
			sequence++
			recent.keep(entry, 25)
			if event.Type == "Warning" {
				count++
				warnings.keep(entry, maxProblems)
			}
		}
		if page.Continue == "" {
			break
		}
		options.Continue = page.Continue
	}
	return &eventSummary{Recent: recent.newest(), Warnings: warnings.newest(), Count: count}, nil
}

func workloadCounts(ctx context.Context, client *coreclient.CoreV1Client, req request) (map[string]int, error) {
	counts := make(map[string]int, 6)
	for _, spec := range [][2]string{
		{"apps", "deployments"}, {"apps", "replicasets"}, {"apps", "statefulsets"}, {"apps", "daemonsets"},
		{"batch", "jobs"}, {"batch", "cronjobs"},
	} {
		path := "/apis/" + spec[0] + "/v1"
		if req.Namespace != "" {
			path += "/namespaces/" + req.Namespace
		}
		path += "/" + spec[1]
		count := 0
		next := ""
		for {
			query := client.RESTClient().Get().AbsPath(path).Param("limit", strconv.FormatInt(req.PageSize, 10))
			if next != "" {
				query.Param("continue", next)
			}
			data, err := rawBody(ctx, query)
			if err != nil {
				return nil, err
			}
			var page struct {
				Metadata meta.ListMeta     `json:"metadata"`
				Items    []json.RawMessage `json:"items"`
			}
			if err := json.Unmarshal(data, &page); err != nil {
				return nil, err
			}
			count += len(page.Items)
			next = page.Metadata.Continue
			if next == "" {
				break
			}
		}
		counts[spec[1]] = count
	}
	return counts, nil
}

func resourcePath(req request) string {
	path := "/api/" + req.APIVersion
	if req.Group != "" {
		path = "/apis/" + req.Group + "/" + req.APIVersion
	}
	if req.Namespace != "" {
		path += "/namespaces/" + req.Namespace
	}
	return path + "/" + req.Plural
}

// listPage reads one page of a list, at most maxPage bytes. A larger one is asked for again with the same token and half
// the items, and `limit` stays reduced for the caller's next page; `out` reports it for the request that continues. A server that ignores `limit` (some aggregated APIs) is
// not asked a third time: its answer is passed on if it still fits into a response.
func listPage(ctx context.Context, client *coreclient.CoreV1Client, req request, next string, limit *int64,
	prepare func(*rest.Request), out *response) ([]byte, error) {
	tooLarge := errors.New("resource list exceeds the Go response limit")
	for {
		query := client.RESTClient().Get().AbsPath(resourcePath(req)).Param("limit", strconv.FormatInt(*limit, 10))
		if prepare != nil {
			prepare(query)
		}
		for key, value := range map[string]string{
			"continue": next, "labelSelector": req.LabelSelector, "fieldSelector": req.FieldSelector,
		} {
			if value != "" {
				query.Param(key, value)
			}
		}
		data, err := rawBody(ctx, query)
		if err != nil || len(data) <= maxPage {
			return data, err
		}
		var page struct{ Items, Rows []json.RawMessage } // a list or a Table
		if err := json.Unmarshal(data, &page); err != nil {
			return nil, err
		}
		count := int64(len(page.Items) + len(page.Rows))
		if count > *limit { // more than asked for: the server ignores `limit`
			if len(data) <= maxUnsplitPage {
				return data, nil
			}
			return nil, tooLarge
		}
		if count <= 1 {
			return nil, tooLarge
		}
		*limit = count / 2 // from the count: a page shorter than the limit would not shrink otherwise
		out.PageSize = *limit
	}
}

// listResources answers in parts: past listPart it returns what it has, with the token the caller continues from.
func listResources(ctx context.Context, client *coreclient.CoreV1Client, req request, out *response) (*[]json.RawMessage, error) {
	items := make([]json.RawMessage, 0)
	size := 0
	next, limit := req.Continue, req.PageSize
	var prepare func(*rest.Request)
	if req.MetadataOnly {
		prepare = func(query *rest.Request) {
			query.SetHeader("Accept", "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1")
		}
	}
	for {
		data, err := listPage(ctx, client, req, next, &limit, prepare, out)
		if err != nil {
			return nil, err
		}
		var page struct {
			Metadata meta.ListMeta     `json:"metadata"`
			Items    []json.RawMessage `json:"items"`
		}
		if err := json.Unmarshal(data, &page); err != nil {
			return nil, err
		}
		for _, item := range page.Items {
			if req.MetadataOnly {
				var metadata struct {
					Metadata json.RawMessage `json:"metadata"`
				}
				if err := json.Unmarshal(item, &metadata); err != nil {
					return nil, err
				}
				if item, err = json.Marshal(metadata); err != nil {
					return nil, err
				}
			} else if req.Resource == "nodes" {
				var node core.Node
				if err := json.Unmarshal(item, &node); err != nil {
					return nil, err
				}
				node.ManagedFields = nil // Overview node rows use typed fields only.
				if item, err = json.Marshal(&node); err != nil {
					return nil, err
				}
			}
			items = append(items, item)
			size += len(item)
		}
		if req.MaxItems > 0 && len(items) >= req.MaxItems {
			items = items[:req.MaxItems]
			return &items, nil
		}
		next = page.Metadata.Continue
		if req.SinglePage || next == "" || size > listPart {
			out.Continue = next
			return &items, nil
		}
	}
}

func watchResource(ctx context.Context, client *coreclient.CoreV1Client, req request, out *response) {
	path := resourcePath(req)
	acceptList, acceptWatch := "application/json", "application/json"
	if req.Group == "" && req.Plural == "secrets" {
		acceptList = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
		acceptWatch = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
	}
	resourceVersion := req.ResourceVersion
	if resourceVersion == "" {
		data, err := rawBody(ctx, client.RESTClient().Get().AbsPath(path).Param("limit", "1").
			SetHeader("Accept", acceptList))
		if err != nil {
			setAPIError(out, err, "Go overview could not read the initial watch version")
			return
		}
		var listed struct {
			Metadata struct {
				ResourceVersion string `json:"resourceVersion"`
			} `json:"metadata"`
		}
		if err := json.Unmarshal(data, &listed); err != nil {
			out.Error = "Go overview received an invalid initial watch list"
			return
		}
		resourceVersion = listed.Metadata.ResourceVersion
	}
	watchCtx, cancel := context.WithTimeout(ctx, time.Duration(req.TimeoutSeconds+5)*time.Second)
	defer cancel()
	stream, err := client.RESTClient().Get().AbsPath(path).Param("watch", "true").
		Param("resourceVersion", resourceVersion).Param("timeoutSeconds", strconv.FormatInt(req.TimeoutSeconds, 10)).
		Param("allowWatchBookmarks", "true").SetHeader("Accept", acceptWatch).Stream(watchCtx)
	if err != nil {
		setAPIError(out, err, "Go overview could not start a resource watch")
		return
	}
	defer stream.Close()
	var event struct {
		Type   string `json:"type"`
		Object struct {
			Metadata struct {
				ResourceVersion string `json:"resourceVersion"`
			} `json:"metadata"`
		} `json:"object"`
	}
	if err := json.NewDecoder(stream).Decode(&event); err != nil {
		if errors.Is(err, io.EOF) {
			out.ResourceVersion = resourceVersion
			return
		}
		setAPIError(out, err, "Go overview could not read a resource watch event")
		return
	}
	out.WatchType = event.Type
	out.ResourceVersion = event.Object.Metadata.ResourceVersion
}

func setAPIError(out *response, err error, message string) {
	out.Error = message
	var status *apierrors.StatusError
	if errors.As(err, &status) {
		out.Status = status.ErrStatus.Code
		out.Message = status.ErrStatus.Message
	} else if text := connectionError(err, out.call); text != "" {
		out.Error = text
	}
}

// rawBody is DoRaw that keeps the server's Status sentence, which DoRaw and Raw drop.
func rawBody(ctx context.Context, request *rest.Request) ([]byte, error) {
	result := request.Do(ctx)
	if err := result.Error(); err != nil {
		return nil, err
	}
	return result.Raw()
}

func validRequestPath(path string) bool {
	parsed, err := url.ParseRequestURI(path)
	if err != nil || parsed.IsAbs() || parsed.Host != "" || parsed.Fragment != "" || !strings.HasPrefix(parsed.Path, "/") || strings.Contains(parsed.Path, `\`) {
		return false
	}
	for _, segment := range strings.Split(parsed.Path, "/") {
		if segment == ".." {
			return false
		}
	}
	return true
}

func readPrometheus(ctx context.Context, kube *coreclient.CoreV1Client, req request, timeout time.Duration) (string, error) {
	var body io.ReadCloser
	if req.PrometheusMode == "api" {
		parsed, err := url.ParseRequestURI(req.PrometheusPath)
		if err != nil {
			return "", err
		}
		request := kube.RESTClient().Get().AbsPath(parsed.Path)
		for key, values := range parsed.Query() {
			for _, value := range values {
				request.Param(key, value)
			}
		}
		stream, err := request.SetHeader("Accept", "application/json").Timeout(timeout).Stream(ctx)
		if err != nil {
			return "", err
		}
		body = stream
	} else {
		origin := req.PrometheusOrigin
		if req.PrometheusMode == "local" {
			origin = fmt.Sprintf("%s://127.0.0.1:%d", req.PrometheusScheme, req.PrometheusPort)
		}
		target := origin + req.PrometheusPath
		outgoing, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
		if err != nil {
			return "", err
		}
		outgoing.Header.Set("Accept", "application/json")
		if req.PrometheusAuthorization != "" {
			outgoing.Header.Set("Authorization", req.PrometheusAuthorization)
		}
		transport := http.DefaultTransport.(*http.Transport).Clone()
		if req.PrometheusMode == "local" {
			transport.Proxy = nil
		} else if req.PrometheusProxySet {
			transport.Proxy = nil
			if req.PrometheusUseProxy {
				proxy, _ := url.Parse(req.PrometheusProxy)
				transport.Proxy = http.ProxyURL(proxy)
			}
		}
		if req.PrometheusInsecure {
			transport.TLSClientConfig = &tls.Config{InsecureSkipVerify: true} // #nosec G402 -- the user explicitly enabled insecure TLS for this source
		}
		authenticated := req.PrometheusAuthorization != ""
		client := &http.Client{Transport: transport, Timeout: timeout, CheckRedirect: func(next *http.Request, via []*http.Request) error {
			if len(via) >= 10 {
				return errors.New("metrics source redirect limit reached")
			}
			previous := via[len(via)-1].URL
			if next.URL.Scheme != "http" && next.URL.Scheme != "https" || previous.Scheme == "https" && next.URL.Scheme != "https" {
				return errors.New("metrics source redirect was refused")
			}
			if authenticated && !strings.EqualFold(previous.Host, next.URL.Host) {
				return errors.New("authenticated metrics source redirected to another host")
			}
			return nil
		}}
		response, err := client.Do(outgoing)
		if err != nil {
			return "", err
		}
		if response.StatusCode != http.StatusOK {
			response.Body.Close()
			return "", fmt.Errorf("metrics source returned HTTP %d", response.StatusCode)
		}
		body = response.Body
	}
	defer body.Close()
	data, err := io.ReadAll(io.LimitReader(body, maxPrometheusBody+1))
	if err != nil {
		return "", err
	}
	if len(data) > maxPrometheusBody {
		return "", errors.New("metrics answer exceeds its size limit")
	}
	return string(data), nil
}

func validReviewValue(value string, max int, required bool) bool {
	return len(value) <= max && (!required || value != "") && !strings.ContainsAny(value, "\x00\r\n")
}

func readAuthorizationReview(ctx context.Context, kube *coreclient.CoreV1Client, req request, timeout time.Duration) (json.RawMessage, error) {
	path := "/apis/authorization.k8s.io/v1/selfsubjectrulesreviews"
	kind := "SelfSubjectRulesReview"
	spec := map[string]any{"namespace": req.Namespace}
	if req.AuthorizationMode == "check" {
		path = "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews"
		kind = "SelfSubjectAccessReview"
		attributes := map[string]string{
			"verb": req.AuthorizationVerb, "resource": req.AuthorizationResource,
		}
		for key, value := range map[string]string{
			"namespace": req.Namespace, "group": req.AuthorizationGroup,
			"subresource": req.AuthorizationSubresource, "name": req.AuthorizationName,
		} {
			if value != "" {
				attributes[key] = value
			}
		}
		spec = map[string]any{"resourceAttributes": attributes}
	}
	body, err := json.Marshal(map[string]any{
		"apiVersion": "authorization.k8s.io/v1", "kind": kind, "spec": spec,
	})
	if err != nil {
		return nil, err
	}
	data, err := rawBody(ctx, kube.RESTClient().Post().AbsPath(path).
		SetHeader("Accept", "application/json").SetHeader("Content-Type", "application/json").
		Timeout(timeout).Body(body))
	if err == nil && !json.Valid(data) {
		return nil, errors.New("invalid authorization review JSON")
	}
	return data, err
}

const maxPodLogBytes = 8 << 20

func podLog(ctx context.Context, client *coreclient.CoreV1Client, req request) (*[]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	options := &core.PodLogOptions{Container: req.Container, TailLines: &req.TailLines, Previous: req.Previous}
	limit := int64(maxPodLogBytes)
	if req.LimitBytes > 0 {
		options.LimitBytes = &req.LimitBytes
		limit = req.LimitBytes
	}
	stream, err := client.Pods(req.Namespace).GetLogs(req.Name, options).Stream(ctx)
	if err != nil {
		return nil, err
	}
	defer stream.Close()
	data, err := io.ReadAll(io.LimitReader(stream, limit+1))
	if err == nil && req.LimitBytes == 0 && int64(len(data)) > limit {
		return nil, errors.New("pod log exceeds the Go response limit")
	}
	return &data, err
}

func streamPodLog(input io.Reader, output *bufio.Writer) int {
	var req request
	if err := json.NewDecoder(io.LimitReader(input, 1<<20)).Decode(&req); err != nil {
		return writeStreamHeader(output, response{Version: protocol, Error: "Invalid Go Pod log stream request"})
	}
	if req.Version != protocol || req.Resource != "pod-log-stream" || req.Context == "" ||
		len(validation.IsDNS1123Label(req.Namespace)) != 0 || len(validation.IsDNS1123Subdomain(req.Name)) != 0 ||
		(req.Container != "" && len(validation.IsDNS1123Label(req.Container)) != 0) ||
		(req.StreamTailLines != nil && *req.StreamTailLines < 0) ||
		(req.SinceSeconds != nil && *req.SinceSeconds < 0) {
		return writeStreamHeader(output, response{Version: protocol, ID: req.ID, Error: "Invalid Go Pod log stream request"})
	}
	call := &attempt{}
	client, err := newCoreClient(req, 0, call)
	if err != nil {
		return writeStreamHeader(output, response{Version: protocol, ID: req.ID, Error: err.Error()})
	}
	options := &core.PodLogOptions{Container: req.Container, Previous: req.Previous,
		Timestamps: req.Timestamps, Follow: req.Follow && !req.Previous, SinceSeconds: req.SinceSeconds,
		TailLines: req.StreamTailLines}
	stream, err := client.Pods(req.Namespace).GetLogs(req.Name, options).Stream(
		context.WithValue(context.Background(), attemptKey{}, call))
	if err != nil {
		out := response{Version: protocol, ID: req.ID, call: call}
		setAPIError(&out, err, "Go overview could not open Pod log stream")
		return writeStreamHeader(output, out)
	}
	defer stream.Close()
	if code := writeStreamHeader(output, response{Version: protocol, ID: req.ID}); code != 0 {
		return code
	}
	buffer := make([]byte, 32<<10)
	for {
		n, readErr := stream.Read(buffer)
		if n > 0 {
			if _, err := output.Write(buffer[:n]); err != nil || output.Flush() != nil {
				return 1
			}
		}
		if readErr == io.EOF {
			return 0
		}
		if readErr != nil {
			return 1
		}
	}
}

func writeStreamHeader(output *bufio.Writer, out response) int {
	if err := json.NewEncoder(output).Encode(out); err != nil {
		return 1
	}
	if err := output.Flush(); err != nil {
		return 1
	}
	if out.Error != "" {
		return 1
	}
	return 0
}

// client-go's exec login cache key depends on the order, so a random one would sign in again.
func appendSorted(env []clientapi.ExecEnvVar, added map[string]string) []clientapi.ExecEnvVar {
	for _, name := range slices.Sorted(maps.Keys(added)) {
		env = append(env, clientapi.ExecEnvVar{Name: name, Value: added[name]})
	}
	return env
}

func newCoreClient(req request, timeout time.Duration, call *attempt) (*coreclient.CoreV1Client, error) {
	rules := clientcmd.NewDefaultClientConfigLoadingRules()
	rules.ExplicitPath = req.Kubeconfig
	loader := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(rules, &clientcmd.ConfigOverrides{CurrentContext: req.Context})
	cfg, err := loader.ClientConfig()
	if err != nil {
		return nil, errors.New("Go overview could not load kubeconfig for the selected context")
	}
	if cfg.ExecProvider != nil && len(req.ExecEnv) != 0 {
		env := cfg.ExecProvider.Env[:0]
		for _, entry := range cfg.ExecProvider.Env {
			if _, overridden := req.ExecEnv[entry.Name]; !overridden {
				env = append(env, entry)
			}
		}
		cfg.ExecProvider.Env = appendSorted(env, req.ExecEnv)
	}
	if req.Proxy != "" {
		if cfg.Proxy, err = proxyFunc(req.Proxy); err != nil {
			return nil, err
		}
	}
	cfg.UserAgent = rest.DefaultKubernetesUserAgent()
	cfg.Wrap(func(base http.RoundTripper) http.RoundTripper { return tracked{base} })
	keyed, err := authProviderConfig(req, cfg)
	if err != nil {
		return nil, errors.New("Go overview could not initialize the Kubernetes client")
	}
	var transport http.RoundTripper
	if cfg.Proxy == nil {
		transport, call.signIn, err = transportFor(keyed)
	} else {
		transport, call.signIn, err = proxiedTransport(req, loader, keyed)
	}
	var client *coreclient.CoreV1Client
	if err == nil { // the timeout belongs to this request, the transport may be shared
		client, err = coreclient.NewForConfigAndClient(cfg, &http.Client{Transport: transport, Timeout: timeout})
	}
	if err != nil {
		if strings.Contains(err.Error(), "no Auth Provider found") {
			return nil, fmt.Errorf("Go overview does not support this kubeconfig sign-in: %w", err)
		}
		if reason, found := strings.CutPrefix(err.Error(), "exec plugin: "); found {
			return nil, errors.New("exec: " + reason)
		}
		return nil, errors.New("Go overview could not initialize the Kubernetes client")
	}
	if call.signIn != nil {
		call.mark = call.signIn.total()
	}
	if cfg.ExecProvider != nil {
		call.command = cfg.ExecProvider.Command
	}
	return client, nil
}

func serverMetrics(ctx context.Context, client *coreclient.CoreV1Client) (*string, error) {
	const maxBytes = 8 << 20
	ctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	stream, err := client.RESTClient().Get().AbsPath("/metrics").SetHeader("Accept", "*/*").Stream(ctx)
	if err != nil {
		return nil, err
	}
	defer stream.Close()
	data, err := io.ReadAll(io.LimitReader(stream, maxBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) > maxBytes {
		return nil, errors.New("API server metrics exceed the Go response limit")
	}
	body := string(data)
	return &body, nil
}

func handle(ctx context.Context, req request) response {
	out := response{Version: protocol, ID: req.ID}
	if req.Version != protocol || req.Context == "" || req.PageSize <= 0 {
		out.Error = "Invalid Go overview request"
		return out
	}
	if req.Namespace != "" && len(validation.IsDNS1123Label(req.Namespace)) != 0 {
		out.Error = "Invalid namespace for Go Overview"
		return out
	}
	switch req.Resource {
	case "", "namespaces", "nodes", "events", "node-metrics", "workloads":
	case "node-cordon":
		if len(validation.IsDNS1123Subdomain(req.Name)) != 0 {
			out.Error = "Invalid node name for Go patch"
			return out
		}
	case "resource-scale":
		if req.Group != "apps" || req.APIVersion != "v1" ||
			len(validation.IsDNS1123Label(req.Namespace)) != 0 ||
			len(validation.IsDNS1123Subdomain(req.Name)) != 0 || req.Replicas < 0 {
			out.Error = "Invalid Go scale request"
			return out
		}
		switch req.Plural {
		case "deployments", "replicasets", "statefulsets":
		default:
			out.Error = "Unsupported Go scale resource"
			return out
		}
	case "cronjob-suspend":
		if req.Namespace == "" || len(validation.IsDNS1123Subdomain(req.Name)) != 0 {
			out.Error = "Invalid CronJob suspend request"
			return out
		}
	case "node-delete":
		if len(validation.IsDNS1123Subdomain(req.Name)) != 0 || req.UID == "" {
			out.Error = "Invalid node delete request"
			return out
		}
	case "pod-delete":
		if req.Namespace == "" || len(validation.IsDNS1123Subdomain(req.Name)) != 0 {
			out.Error = "Invalid Pod delete request"
			return out
		}
	case "custom-delete":
		if len(validation.IsDNS1123Subdomain(req.Group)) != 0 ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 ||
			len(validation.IsDNS1123Label(req.Plural)) != 0 ||
			len(validation.IsDNS1123Subdomain(req.Name)) != 0 || req.UID == "" ||
			(req.Namespaced && req.Namespace == "") || (!req.Namespaced && req.Namespace != "") {
			out.Error = "Invalid custom resource delete request"
			return out
		}
	case "custom-create":
		var manifest struct {
			Metadata struct {
				Name         string `json:"name"`
				GenerateName string `json:"generateName"`
			} `json:"metadata"`
		}
		if len(validation.IsDNS1123Subdomain(req.Group)) != 0 ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 ||
			len(validation.IsDNS1123Label(req.Plural)) != 0 ||
			len(req.Manifest) == 0 || json.Unmarshal(req.Manifest, &manifest) != nil ||
			len(validation.IsDNS1123Subdomain(manifest.Metadata.Name)) != 0 || manifest.Metadata.GenerateName != "" ||
			(req.Namespaced && len(validation.IsDNS1123Label(req.Namespace)) != 0) ||
			(!req.Namespaced && req.Namespace != "") {
			out.Error = "Invalid custom resource create request"
			return out
		}
	case "secret-patch":
		var patch map[string]json.RawMessage
		if req.Namespace == "" || len(validation.IsDNS1123Subdomain(req.Name)) != 0 ||
			len(req.Patch) == 0 || json.Unmarshal(req.Patch, &patch) != nil || patch == nil {
			out.Error = "Invalid Secret patch request"
			return out
		}
	case "custom-replace":
		var manifest struct {
			Metadata struct {
				ResourceVersion string `json:"resourceVersion"`
			} `json:"metadata"`
		}
		if len(validation.IsDNS1123Subdomain(req.Group)) != 0 ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 ||
			len(validation.IsDNS1123Label(req.Plural)) != 0 ||
			len(validation.IsDNS1123Subdomain(req.Name)) != 0 ||
			(req.Namespaced && req.Namespace == "") || (!req.Namespaced && req.Namespace != "") ||
			len(req.Manifest) == 0 || json.Unmarshal(req.Manifest, &manifest) != nil || manifest.Metadata.ResourceVersion == "" {
			out.Error = "Invalid custom resource replace request"
			return out
		}
	case "resource-delete":
		route, ok := deletableResources[req.Kind]
		if !ok || len(validation.IsDNS1123Subdomain(req.Name)) != 0 || req.UID == "" ||
			(route.namespaced && req.Namespace == "") ||
			(!route.namespaced && req.Namespace != "") ||
			(req.PropagationPolicy != "" && req.PropagationPolicy != "Background" &&
				req.PropagationPolicy != "Foreground" && req.PropagationPolicy != "Orphan") {
			out.Error = "Invalid resource delete request"
			return out
		}
	case "resource-replace":
		route, ok := replacementRoute(req.Kind)
		var manifest struct {
			Metadata struct {
				Name            string `json:"name"`
				Namespace       string `json:"namespace"`
				ResourceVersion string `json:"resourceVersion"`
			} `json:"metadata"`
		}
		if !ok || len(validation.IsDNS1123Subdomain(req.Name)) != 0 ||
			(route.namespaced && len(validation.IsDNS1123Label(req.Namespace)) != 0) ||
			(!route.namespaced && req.Namespace != "") || len(req.Manifest) == 0 ||
			json.Unmarshal(req.Manifest, &manifest) != nil || manifest.Metadata.Name != req.Name ||
			manifest.Metadata.Namespace != req.Namespace || manifest.Metadata.ResourceVersion == "" {
			out.Error = "Invalid resource replace request"
			return out
		}
	case "resource-apply":
		var manifest struct {
			Metadata struct {
				Name      string `json:"name"`
				Namespace string `json:"namespace"`
			} `json:"metadata"`
		}
		if (req.Group != "" && len(validation.IsDNS1123Subdomain(req.Group)) != 0) ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 ||
			len(validation.IsDNS1123Label(req.Plural)) != 0 ||
			len(validation.IsDNS1123Subdomain(req.Name)) != 0 ||
			len(req.Manifest) == 0 || json.Unmarshal(req.Manifest, &manifest) != nil ||
			manifest.Metadata.Name != req.Name ||
			(manifest.Metadata.Namespace != "" && manifest.Metadata.Namespace != req.Namespace) ||
			len(validation.IsDNS1123Subdomain(req.FieldManager)) != 0 ||
			(req.Namespaced && len(validation.IsDNS1123Label(req.Namespace)) != 0) ||
			(!req.Namespaced && req.Namespace != "") {
			out.Error = "Invalid server-side apply request"
			return out
		}
	case "deployment-rollback":
		var operations []struct {
			Op    string          `json:"op"`
			Path  string          `json:"path"`
			Value json.RawMessage `json:"value"`
		}
		var template map[string]json.RawMessage
		if req.Group != "apps" || req.APIVersion != "v1" || req.Plural != "deployments" ||
			!req.Namespaced || len(validation.IsDNS1123Label(req.Namespace)) != 0 ||
			len(validation.IsDNS1123Subdomain(req.Name)) != 0 || len(req.Patch) == 0 ||
			json.Unmarshal(req.Patch, &operations) != nil || len(operations) != 1 ||
			operations[0].Op != "replace" || operations[0].Path != "/spec/template" ||
			json.Unmarshal(operations[0].Value, &template) != nil || template == nil {
			out.Error = "Invalid Deployment rollback request"
			return out
		}
	case "resource-create":
		route, ok := createResourceRoute(req.Kind)
		var manifest struct {
			Metadata struct {
				Name         string `json:"name"`
				GenerateName string `json:"generateName"`
			} `json:"metadata"`
		}
		if !ok || (route.namespaced && len(validation.IsDNS1123Label(req.Namespace)) != 0) ||
			(!route.namespaced && req.Namespace != "") ||
			len(req.Manifest) == 0 || json.Unmarshal(req.Manifest, &manifest) != nil ||
			len(validation.IsDNS1123Subdomain(manifest.Metadata.Name)) != 0 || manifest.Metadata.GenerateName != "" {
			out.Error = "Invalid resource create request"
			return out
		}
	case "resource-restart":
		_, ok := restartResourceRoute(req.Kind)
		if !ok || len(validation.IsDNS1123Label(req.Namespace)) != 0 ||
			len(validation.IsDNS1123Subdomain(req.Name)) != 0 {
			out.Error = "Invalid workload restart request"
			return out
		}
		if _, err := time.Parse(time.RFC3339, req.Timestamp); err != nil {
			out.Error = "Invalid workload restart timestamp"
			return out
		}
	case "api-groups", "server-version", "server-metrics":
	case "pod-log":
		if req.Namespace == "" || len(validation.IsDNS1123Subdomain(req.Name)) != 0 ||
			req.TailLines < 0 || req.LimitBytes < 0 || req.LimitBytes > maxPodLogBytes {
			out.Error = "Invalid Go Pod log request"
			return out
		}
	case "pod-page":
	case "api-resources", "openapi":
		if (req.Group != "" && len(validation.IsDNS1123Subdomain(req.Group)) != 0) ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 {
			out.Error = "Invalid API group or version"
			return out
		}
	case "authorization-review":
		if req.TimeoutSeconds < 1 || req.TimeoutSeconds > 60 {
			out.Error = "Invalid authorization review timeout"
			return out
		}
		switch req.AuthorizationMode {
		case "rules":
		case "check":
			if !validReviewValue(req.AuthorizationVerb, 64, true) ||
				!validReviewValue(req.AuthorizationGroup, 253, false) ||
				!validReviewValue(req.AuthorizationResource, 253, true) ||
				!validReviewValue(req.AuthorizationSubresource, 253, false) ||
				!validReviewValue(req.AuthorizationName, 253, false) {
				out.Error = "Invalid authorization review attributes"
				return out
			}
		default:
			out.Error = "Invalid authorization review mode"
			return out
		}
	case "resource-table":
		if (req.Group != "" && len(validation.IsDNS1123Subdomain(req.Group)) != 0) ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 || len(validation.IsDNS1123Label(req.Plural)) != 0 {
			out.Error = "Invalid resource table"
			return out
		}
	case "resource-list", "resource-get":
		if (req.Group != "" && len(validation.IsDNS1123Subdomain(req.Group)) != 0) ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 || len(validation.IsDNS1123Label(req.Plural)) != 0 ||
			(req.Resource == "resource-list" && req.Group == "" && req.Plural == "secrets" && !req.MetadataOnly) {
			out.Error = "Invalid resource for Go list"
			return out
		}
		if req.Resource == "resource-get" && len(validation.IsDNS1123Subdomain(req.Name)) != 0 {
			out.Error = "Invalid resource name for Go read"
			return out
		}
	case "resource-watch":
		if (req.Group != "" && len(validation.IsDNS1123Subdomain(req.Group)) != 0) ||
			len(validation.IsDNS1123Label(req.APIVersion)) != 0 || len(validation.IsDNS1123Label(req.Plural)) != 0 ||
			req.TimeoutSeconds < 1 || req.TimeoutSeconds > 60 {
			out.Error = "Invalid Go resource watch request"
			return out
		}
	case "prometheus-get":
		if req.TimeoutSeconds < 1 || req.TimeoutSeconds > 120 || !validRequestPath(req.PrometheusPath) ||
			strings.ContainsAny(req.PrometheusAuthorization, "\r\n") {
			out.Error = "Invalid Go metrics source request"
			return out
		}
		switch req.PrometheusMode {
		case "api":
			path, _ := url.ParseRequestURI(req.PrometheusPath)
			if !strings.HasPrefix(path.Path, "/api/v1/namespaces/") || !strings.Contains(path.Path, "/services/") || !strings.Contains(path.Path, "/proxy/") {
				out.Error = "Invalid Go metrics API proxy path"
				return out
			}
		case "local":
			if req.PrometheusPort < 1 || req.PrometheusPort > 65535 ||
				(req.PrometheusScheme != "http" && req.PrometheusScheme != "https") {
				out.Error = "Invalid Go local metrics source"
				return out
			}
		case "url":
			origin, err := url.Parse(req.PrometheusOrigin)
			if err != nil || (origin.Scheme != "http" && origin.Scheme != "https") || origin.Host == "" ||
				origin.User != nil || (origin.Path != "" && origin.Path != "/") || origin.RawQuery != "" || origin.Fragment != "" {
				out.Error = "Invalid Go metrics source URL"
				return out
			}
			if req.PrometheusProxySet && req.PrometheusUseProxy {
				proxy, err := url.Parse(req.PrometheusProxy)
				if err != nil || (proxy.Scheme != "http" && proxy.Scheme != "https") || proxy.Host == "" {
					out.Error = "Invalid Go metrics proxy URL"
					return out
				}
			}
		default:
			out.Error = "Invalid Go metrics source mode"
			return out
		}
	default:
		out.Error = "Unknown Go overview resource"
		return out
	}
	clientTimeout := 30 * time.Second
	switch req.Resource {
	case "openapi", "resource-table", "pod-log", "server-metrics":
		clientTimeout = 60 * time.Second
	case "prometheus-get":
		clientTimeout = time.Duration(req.TimeoutSeconds) * time.Second
	}
	call := &attempt{}
	out.call = call
	// The connect check gives the server this long to answer, not counting the sign-in helper.
	if (req.Resource == "api-resources" || req.Resource == "authorization-review") && req.TimeoutSeconds > 0 {
		call.limit = time.Duration(min(req.TimeoutSeconds, 60)) * time.Second
		if req.Resource == "api-resources" {
			clientTimeout = 2 * time.Minute
		}
	}
	client, err := newCoreClient(req, clientTimeout, call)
	if err != nil {
		out.Error = err.Error()
		return out
	}
	ctx = context.WithValue(ctx, attemptKey{}, call)
	ctx, cancel := context.WithTimeout(ctx, 120*time.Second)
	defer cancel()
	if req.Resource == "authorization-review" {
		out.Object, err = readAuthorizationReview(ctx, client, req, clientTimeout)
		if err != nil {
			setAPIError(&out, err, "Go authorization review failed")
		}
		return out
	}
	if req.Resource == "node-cordon" {
		patch, marshalErr := json.Marshal(map[string]any{"spec": map[string]bool{"unschedulable": req.Unschedulable}})
		if marshalErr != nil {
			out.Error = "Could not encode node patch"
			return out
		}
		_, err = client.Nodes().Patch(ctx, req.Name, types.MergePatchType, patch, meta.PatchOptions{})
		if err != nil {
			setAPIError(&out, err, "Go could not patch the node")
		}
		return out
	}
	if req.Resource == "resource-scale" {
		patch, marshalErr := json.Marshal(map[string]any{"spec": map[string]int64{"replicas": req.Replicas}})
		if marshalErr != nil {
			out.Error = "Could not encode scale patch"
			return out
		}
		path := resourcePath(req) + "/" + req.Name + "/scale"
		err = client.RESTClient().Patch(types.MergePatchType).AbsPath(path).Body(patch).Do(ctx).Error()
		if err != nil {
			setAPIError(&out, err, "Go could not scale the workload")
		}
		return out
	}
	if req.Resource == "resource-apply" {
		path := resourcePath(req) + "/" + req.Name
		patch := client.RESTClient().Patch(types.ApplyPatchType).AbsPath(path).
			Param("fieldManager", req.FieldManager).Body([]byte(req.Manifest))
		if req.DryRun {
			patch = patch.Param("dryRun", "All")
		}
		if err = patch.Do(ctx).Error(); err != nil {
			setAPIError(&out, err, "Go could not apply the manifest")
		}
		return out
	}
	if req.Resource == "deployment-rollback" {
		path := resourcePath(req) + "/" + req.Name
		if err = client.RESTClient().Patch(types.JSONPatchType).AbsPath(path).Body([]byte(req.Patch)).Do(ctx).Error(); err != nil {
			setAPIError(&out, err, "Go could not roll back the Deployment")
		}
		return out
	}
	if req.Resource == "cronjob-suspend" {
		patch, marshalErr := json.Marshal(map[string]any{"spec": map[string]bool{"suspend": req.Suspend}})
		if marshalErr != nil {
			out.Error = "Could not encode CronJob patch"
			return out
		}
		path := "/apis/batch/v1/namespaces/" + req.Namespace + "/cronjobs/" + req.Name
		err = client.RESTClient().Patch(types.MergePatchType).AbsPath(path).Body(patch).Do(ctx).Error()
		if err != nil {
			setAPIError(&out, err, "Go could not update CronJob suspend state")
		}
		return out
	}
	if req.Resource == "node-delete" {
		uid := types.UID(req.UID)
		options := &meta.DeleteOptions{Preconditions: &meta.Preconditions{UID: &uid}}
		if req.Force {
			grace, propagation := int64(0), meta.DeletePropagationBackground
			options.GracePeriodSeconds, options.PropagationPolicy = &grace, &propagation
		}
		if err = client.Nodes().Delete(ctx, req.Name, *options); err != nil {
			setAPIError(&out, err, "Go could not delete the node")
		}
		return out
	}
	if req.Resource == "pod-delete" {
		options := &meta.DeleteOptions{}
		if req.UID != "" {
			uid := types.UID(req.UID)
			options.Preconditions = &meta.Preconditions{UID: &uid}
		}
		if req.Force {
			grace, propagation := int64(0), meta.DeletePropagationBackground
			options.GracePeriodSeconds, options.PropagationPolicy = &grace, &propagation
		}
		if err = client.Pods(req.Namespace).Delete(ctx, req.Name, *options); err != nil {
			setAPIError(&out, err, "Go could not delete the Pod")
		}
		return out
	}
	if req.Resource == "custom-delete" {
		uid := types.UID(req.UID)
		options := &meta.DeleteOptions{Preconditions: &meta.Preconditions{UID: &uid}}
		path := "/apis/" + req.Group + "/" + req.APIVersion
		if req.Namespaced {
			path += "/namespaces/" + req.Namespace
		}
		path += "/" + req.Plural + "/" + req.Name
		var result []byte
		if result, err = rawBody(ctx, client.RESTClient().Delete().AbsPath(path).Body(options).Timeout(15*time.Second)); err != nil {
			setAPIError(&out, err, "Go could not delete the custom resource")
		} else {
			out.Object = result
		}
		return out
	}
	if req.Resource == "custom-create" {
		path := "/apis/" + req.Group + "/" + req.APIVersion
		if req.Namespaced {
			path += "/namespaces/" + req.Namespace
		}
		path += "/" + req.Plural
		result, createErr := rawBody(ctx, client.RESTClient().Post().AbsPath(path).Body([]byte(req.Manifest)).
			Timeout(30*time.Second))
		if createErr != nil {
			setAPIError(&out, createErr, "Go could not create the custom resource")
		} else {
			out.Object = result
		}
		return out
	}
	if req.Resource == "secret-patch" {
		result, patchErr := client.Secrets(req.Namespace).Patch(ctx, req.Name, types.MergePatchType,
			req.Patch, meta.PatchOptions{})
		if patchErr != nil {
			setAPIError(&out, patchErr, "Go could not patch the Secret")
		} else if out.Object, err = json.Marshal(result); err != nil {
			out.Error = "Go could not encode the patched Secret"
		}
		return out
	}
	if req.Resource == "custom-replace" {
		path := "/apis/" + req.Group + "/" + req.APIVersion
		if req.Namespaced {
			path += "/namespaces/" + req.Namespace
		}
		path += "/" + req.Plural + "/" + req.Name
		result, replaceErr := rawBody(ctx, client.RESTClient().Put().AbsPath(path).Body([]byte(req.Manifest)).
			Timeout(15*time.Second))
		if replaceErr != nil {
			setAPIError(&out, replaceErr, "Go could not replace the custom resource")
		} else {
			out.Object = result
		}
		return out
	}
	if req.Resource == "resource-delete" {
		route := deletableResources[req.Kind]
		path := "/apis/" + route.group + "/" + route.version
		if route.group == "" {
			path = "/api/" + route.version
		}
		if route.namespaced {
			path += "/namespaces/" + req.Namespace
		}
		path += "/" + route.plural + "/" + req.Name
		uid := types.UID(req.UID)
		options := &meta.DeleteOptions{Preconditions: &meta.Preconditions{UID: &uid}}
		if req.PropagationPolicy != "" {
			policy := meta.DeletionPropagation(req.PropagationPolicy)
			options.PropagationPolicy = &policy
		}
		if err = client.RESTClient().Delete().AbsPath(path).Body(options).Timeout(15 * time.Second).Do(ctx).Error(); err != nil {
			setAPIError(&out, err, "Go could not delete the resource")
		}
		return out
	}
	if req.Resource == "resource-replace" {
		route, _ := replacementRoute(req.Kind)
		path := "/apis/" + route.group + "/" + route.version
		if route.group == "" {
			path = "/api/" + route.version
		}
		if route.namespaced {
			path += "/namespaces/" + req.Namespace
		}
		path += "/" + route.plural + "/" + req.Name
		result, replaceErr := rawBody(ctx, client.RESTClient().Put().AbsPath(path).Body([]byte(req.Manifest)).
			Timeout(30*time.Second))
		if replaceErr != nil {
			setAPIError(&out, replaceErr, "Go could not replace the resource")
		} else {
			out.Object = result
		}
		return out
	}
	if req.Resource == "resource-create" {
		route, _ := createResourceRoute(req.Kind)
		path := "/apis/" + route.group + "/" + route.version
		if route.group == "" {
			path = "/api/" + route.version
		}
		if route.namespaced {
			path += "/namespaces/" + req.Namespace
		}
		path += "/" + route.plural
		result, createErr := rawBody(ctx, client.RESTClient().Post().AbsPath(path).Body([]byte(req.Manifest)).
			Timeout(30*time.Second))
		if createErr != nil {
			setAPIError(&out, createErr, "Go could not create the resource")
		} else {
			out.Object = result
		}
		return out
	}
	if req.Resource == "resource-restart" {
		route, _ := restartResourceRoute(req.Kind)
		patch, _ := json.Marshal(map[string]any{"spec": map[string]any{"template": map[string]any{
			"metadata": map[string]any{"annotations": map[string]string{
				"kubectl.kubernetes.io/restartedAt": req.Timestamp,
			}},
		}}})
		path := "/apis/" + route.group + "/" + route.version + "/namespaces/" + req.Namespace + "/" + route.plural + "/" + req.Name
		if err = client.RESTClient().Patch(types.MergePatchType).AbsPath(path).Body(patch).
			Timeout(30 * time.Second).Do(ctx).Error(); err != nil {
			setAPIError(&out, err, "Go could not restart the workload")
		}
		return out
	}
	if req.Resource == "resource-watch" {
		watchResource(ctx, client, req, &out)
		return out
	}
	if req.Resource == "prometheus-get" {
		text, err := readPrometheus(ctx, client, req, clientTimeout)
		if err != nil {
			setAPIError(&out, err, "Go metrics source request failed")
			return out
		}
		out.Text = &text
		return out
	}
	resource := "Pods"
	if req.Resource == "namespaces" {
		resource = "Namespaces"
		names := make([]string, 0)
		options := meta.ListOptions{Limit: req.PageSize}
		for {
			page, listErr := client.Namespaces().List(ctx, options)
			if listErr != nil {
				err = listErr
				break
			}
			for _, namespace := range page.Items {
				names = append(names, namespace.Name)
			}
			if page.Continue == "" {
				out.Namespaces = &names
				break
			}
			options.Continue = page.Continue
		}
	} else if req.Resource == "nodes" {
		resource = "Nodes"
		req.Namespace, req.APIVersion, req.Plural = "", "v1", "nodes"
		out.Nodes, err = listResources(ctx, client, req, &out)
	} else if req.Resource == "events" {
		resource = "Events"
		out.Events, err = summarizeEvents(ctx, client.Events(req.Namespace), req)
	} else if req.Resource == "node-metrics" {
		resource = "Node metrics"
		out.Metrics, err = rawBody(ctx, client.RESTClient().Get().AbsPath("/apis/metrics.k8s.io/v1beta1/nodes").
			Timeout(10*time.Second))
	} else if req.Resource == "server-metrics" {
		resource = "API server metrics"
		out.Text, err = serverMetrics(ctx, client)
	} else if req.Resource == "server-version" {
		resource = "Server version"
		out.Object, err = rawBody(ctx, client.RESTClient().Get().AbsPath("/version").
			SetHeader("Accept", "application/json").Timeout(15*time.Second))
		if err == nil && !json.Valid(out.Object) {
			out.Object = nil
			err = errors.New("invalid server version JSON")
		}
	} else if req.Resource == "api-groups" || req.Resource == "api-resources" || req.Resource == "openapi" {
		resource = "API discovery"
		path := "/apis"
		if req.Resource != "api-groups" {
			path = "/api/" + req.APIVersion
			if req.Group != "" {
				path = "/apis/" + req.Group + "/" + req.APIVersion
			}
		}
		timeout := 30 * time.Second
		if req.Resource == "openapi" {
			path = "/openapi/v3" + path
			timeout = 60 * time.Second
		}
		if call.limit > 0 {
			timeout = clientTimeout
		}
		out.Object, err = rawBody(ctx, client.RESTClient().Get().AbsPath(path).SetHeader("Accept", "application/json").Timeout(timeout))
		if err == nil && !json.Valid(out.Object) {
			out.Object = nil
			err = errors.New("invalid JSON document")
		}
	} else if req.Resource == "pod-page" {
		resource = "Pod page"
		req.APIVersion, req.Plural = "v1", "pods"
		limit := req.PageSize
		out.Object, err = listPage(ctx, client, req, req.Continue, &limit, nil, &out)
		if err == nil && !json.Valid(out.Object) {
			out.Object = nil
			err = errors.New("invalid Pod page JSON")
		}
	} else if req.Resource == "pod-log" {
		resource = "Pod log"
		out.Log, err = podLog(ctx, client, req)
	} else if req.Resource == "resource-table" {
		resource = "Resource table"
		limit := req.PageSize
		var data []byte
		data, err = listPage(ctx, client, req, req.Continue, &limit, func(query *rest.Request) {
			query.SetHeader("Accept", "application/json;as=Table;g=meta.k8s.io;v=v1").
				Param("includeObject", "Metadata").Timeout(60 * time.Second)
		}, &out)
		if err == nil {
			var table struct {
				Kind     string          `json:"kind"`
				Metadata meta.ListMeta   `json:"metadata"`
				Columns  json.RawMessage `json:"columnDefinitions"`
				Rows     []struct {
					Cells  json.RawMessage `json:"cells"`
					Object struct {
						Metadata json.RawMessage `json:"metadata"`
					} `json:"object"`
				} `json:"rows"`
			}
			err = json.Unmarshal(data, &table)
			if err == nil && table.Kind != "Table" {
				err = errors.New("the server did not answer with a Table")
			}
			if err == nil {
				out.Object, err = json.Marshal(table)
			}
		}
	} else if req.Resource == "resource-get" {
		resource = "Resource"
		timeout := 15 * time.Second
		if req.Group == "metrics.k8s.io" {
			timeout = 10 * time.Second
		}
		out.Object, err = rawBody(ctx, client.RESTClient().Get().AbsPath(resourcePath(req)+"/"+req.Name).
			Timeout(timeout))
	} else if req.Resource == "resource-list" {
		resource = "Resources"
		out.Items, err = listResources(ctx, client, req, &out)
	} else if req.Resource == "workloads" {
		resource = "Workloads"
		out.Workloads, err = workloadCounts(ctx, client, req)
	} else {
		out.Summary, err = summarize(ctx, client.Pods(req.Namespace), req.PageSize)
	}
	if err != nil {
		setAPIError(&out, err, "Go overview could not list "+resource)
	}
	return out
}

func serve(input io.Reader, output io.Writer) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	scanner := bufio.NewScanner(input)
	scanner.Buffer(make([]byte, 4096), maxRequest)
	var write sync.Mutex
	slots := make(chan struct{}, maxConcurrent)
	watches := make(chan struct{}, maxWatches)
	for scanner.Scan() {
		var req request
		if json.Unmarshal(scanner.Bytes(), &req) != nil {
			return
		}
		if req.Resource == "resource-watch" {
			select {
			case watches <- struct{}{}:
				go func() {
					defer func() { <-watches }()
					if !writeResponse(output, &write, handle(ctx, req), req.ID) {
						cancel()
					}
				}()
			default:
				if !writeResponse(output, &write, response{Version: protocol, ID: req.ID,
					Error: "Go overview watch limit reached"}, req.ID) {
					cancel()
				}
			}
			continue
		}
		slots <- struct{}{}
		go func() {
			defer func() { <-slots }()
			if !writeResponse(output, &write, handle(ctx, req), req.ID) {
				cancel()
			}
		}()
	}
}

func writeResponse(output io.Writer, write *sync.Mutex, result response, id int) bool {
	line, err := json.Marshal(result)
	if err != nil || len(line) > maxResponse {
		line, _ = json.Marshal(response{Version: protocol, ID: id, Error: "Go overview response exceeded its limit"})
	}
	write.Lock()
	defer write.Unlock()
	_, err = output.Write(append(line, '\n'))
	return err == nil
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--pod-log-stream" {
		os.Exit(streamPodLog(os.Stdin, bufio.NewWriter(os.Stdout)))
	}
	serve(os.Stdin, os.Stdout)
}
