// How the helper reaches a cluster: the app's proxy, the sign-in helper's messages and the wording of failures.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"k8s.io/apimachinery/pkg/util/dump"
	utilnet "k8s.io/apimachinery/pkg/util/net"
	_ "k8s.io/client-go/plugin/pkg/client/auth/oidc" // kubeconfigs with "auth-provider: oidc"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
	clientapi "k8s.io/client-go/tools/clientcmd/api"
)

const (
	maxProxied    = 64   // cached proxied connections
	maxSignInText = 2048 // kept of a sign-in helper's stderr
	maxShownText  = 500  // of it, and of a connection error, shown to the user
)

// attempt is what one request learns about its connection, to word its failure.
type attempt struct {
	limit   time.Duration // for one answer, counted from when the credentials are ready; 0 = only the client's timeout
	failed  error         // set when the network, TLS or a proxy failed a request
	signIn  *signIn
	mark    int64 // how much the sign-in helper had written when the request started
	command string
}

type attemptKey struct{}

// tracked is the innermost transport: an error from it is never a sign-in error.
type tracked struct{ base http.RoundTripper }

func (t tracked) WrappedRoundTripper() http.RoundTripper { return t.base }

func (t tracked) RoundTrip(request *http.Request) (*http.Response, error) {
	call, _ := request.Context().Value(attemptKey{}).(*attempt)
	if call == nil {
		return t.base.RoundTrip(request)
	}
	cancel := context.CancelFunc(func() {})
	if call.limit > 0 {
		var ctx context.Context
		ctx, cancel = context.WithTimeout(request.Context(), call.limit)
		request = request.WithContext(ctx)
	}
	answer, err := t.base.RoundTrip(request)
	if err != nil {
		cancel()
		call.failed = err
		return nil, err
	}
	answer.Body = cancelingBody{answer.Body, cancel}
	return answer, nil
}

type cancelingBody struct {
	io.ReadCloser
	cancel context.CancelFunc
}

func (b cancelingBody) Close() error {
	defer b.cancel()
	return b.ReadCloser.Close()
}

// proxyFunc is the app's proxy as Python decided it: an address, or "direct" for a host that bypasses it.
func proxyFunc(value string) (func(*http.Request) (*url.URL, error), error) {
	if value == "direct" {
		return func(*http.Request) (*url.URL, error) { return nil, nil }, nil
	}
	proxy, err := url.Parse(value)
	if err != nil || proxy.Hostname() == "" || proxy.User != nil ||
		!slices.Contains([]string{"http", "https", "socks5", "socks5h"}, proxy.Scheme) {
		return nil, errors.New("Go overview proxy address is invalid")
	}
	return http.ProxyURL(proxy), nil
}

// signIn keeps the end of what one sign-in configuration's helper writes to stderr. In memory only.
type signIn struct {
	stderr  *os.File // the write end the helper gets
	mu      sync.Mutex
	written int64
	tail    []byte
}

var signIns = struct {
	sync.Mutex
	byKey map[string]*signIn
}{byKey: map[string]*signIn{}}

func (s *signIn) copy(source io.Reader, real io.Writer) {
	buffer := make([]byte, 4096)
	for {
		n, err := source.Read(buffer)
		if n > 0 {
			s.mu.Lock()
			s.written += int64(n)
			s.tail = append(s.tail, buffer[:n]...)
			if len(s.tail) > maxSignInText {
				s.tail = append(s.tail[:0], s.tail[len(s.tail)-maxSignInText:]...)
			}
			s.mu.Unlock()
			_, _ = real.Write(buffer[:n]) // the pipe is drained even when Klotse has no usable stderr
		}
		if err != nil {
			return
		}
	}
}

func (s *signIn) total() int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.written
}

// since returns what arrived after mark. The helper has ended, so its text is in the pipe: wait until the reader is quiet.
func (s *signIn) since(mark int64) string {
	for i, last := 0, int64(-1); i < 20; i++ {
		total := s.total()
		if total == last && (total > mark || i >= 4) {
			break
		}
		last = total
		time.Sleep(25 * time.Millisecond)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	n := min(s.written-mark, int64(len(s.tail)), maxShownText)
	return strings.TrimSpace(strings.ToValidUTF8(string(s.tail[int64(len(s.tail))-n:]), ""))
}

// transportFor is rest.TransportFor, with the sign-in helper's stderr going to a pipe of its own. client-go copies os.Stderr into
// the exec authenticator when it first creates it, and keeps that per exec configuration and cluster information.
func transportFor(cfg *rest.Config) (http.RoundTripper, *signIn, error) {
	if cfg.ExecProvider == nil {
		transport, err := rest.TransportFor(cfg)
		return transport, nil, err
	}
	signIns.Lock()
	defer signIns.Unlock()
	key := dump.Pretty(cfg.ExecProvider)
	if cfg.ExecProvider.ProvideClusterInfo {
		cluster, err := rest.ConfigToExecCluster(cfg)
		if err != nil {
			return nil, nil, err
		}
		key += dump.Pretty(cluster)
	}
	real := os.Stderr
	log := signIns.byKey[key]
	if log == nil {
		read, write, err := os.Pipe()
		if err != nil {
			return nil, nil, err
		}
		log = &signIn{stderr: write}
		signIns.byKey[key] = log
		go log.copy(read, real)
	}
	os.Stderr = log.stderr
	defer func() { os.Stderr = real }()
	transport, err := rest.TransportFor(cfg)
	return transport, log, err
}

// client-go keeps one auth provider per server, issuer and client ID for the life of the process, with the tokens it was first
// given: another user of that server would be sent them, and a new sign-in would be ignored. The server is only the provider's
// cache key here (requests use cfg), so the user's settings are added to it.
func authProviderConfig(req request, cfg *rest.Config) (*rest.Config, error) {
	if cfg.AuthProvider == nil {
		return cfg, nil
	}
	settings, err := json.Marshal([]any{req.Kubeconfig, req.Context, cfg.AuthProvider})
	if err != nil {
		return nil, err
	}
	keyed := rest.CopyConfig(cfg)
	keyed.Host = fmt.Sprintf("%s#%x", cfg.Host, sha256.Sum256(settings))
	return keyed, nil
}

// client-go does not cache a transport that has a proxy function, and a new one per request would leak its connections.
type proxiedEntry struct {
	hash      [sha256.Size]byte
	transport http.RoundTripper
	signIn    *signIn
}

var proxied = struct {
	sync.Mutex
	entries map[string]proxiedEntry
}{entries: map[string]proxiedEntry{}}

func proxiedTransport(req request, loader clientcmd.ClientConfig, cfg *rest.Config) (http.RoundTripper, *signIn, error) {
	raw, err := loader.RawConfig()
	if err != nil {
		return nil, nil, err
	}
	raw.CurrentContext = req.Context
	if err := clientapi.MinifyConfig(&raw); err != nil {
		return nil, nil, err
	}
	// Everything that shapes the connection, including files the kubeconfig names. Hashed, never logged.
	input, err := json.Marshal([]any{raw, req.Proxy, req.ExecEnv})
	if err != nil {
		return nil, nil, err
	}
	for _, path := range []string{cfg.CAFile, cfg.CertFile, cfg.KeyFile} {
		if path != "" {
			data, err := os.ReadFile(path)
			if err != nil {
				return nil, nil, err
			}
			input = append(input, data...)
		}
	}
	hash, slot := sha256.Sum256(input), req.Kubeconfig+"\x00"+req.Context
	proxied.Lock()
	defer proxied.Unlock()
	old, found := proxied.entries[slot]
	if found && old.hash == hash {
		return old.transport, old.signIn, nil
	}
	transport, log, err := transportFor(cfg)
	if err != nil {
		return nil, nil, err
	}
	if found {
		utilnet.CloseIdleConnectionsFor(old.transport)
	} else if len(proxied.entries) >= maxProxied {
		for key, entry := range proxied.entries { // any one: it is only made again
			utilnet.CloseIdleConnectionsFor(entry.transport)
			delete(proxied.entries, key)
			break
		}
	}
	proxied.entries[slot] = proxiedEntry{hash, transport, log}
	return transport, log, nil
}

var (
	exitCode = regexp.MustCompile(`^exec: executable .* failed with exit code (-?\d+)`)
	userInfo = regexp.MustCompile(`//[^/@\s"]*@`)
)

// connectionError words a sign-in or connection failure so that connect_help.explain recognizes it; "" keeps the caller's sentence.
func connectionError(err error, call *attempt) string {
	if call == nil {
		return ""
	}
	if _, reason, found := strings.Cut(err.Error(), "getting credentials: "); found {
		return signInError(reason, call)
	}
	var sent *url.Error
	if call.failed == nil || !errors.As(err, &sent) {
		return ""
	}
	server := "the configured address"
	if target, parseErr := url.Parse(sent.URL); parseErr == nil && target.Host != "" {
		server = target.Scheme + "://" + target.Host // never the path, query or user
	}
	cause := userInfo.ReplaceAllString(sent.Err.Error(), "//")
	if len(cause) > maxShownText {
		cause = strings.ToValidUTF8(cause[:maxShownText], "")
	}
	return "Cannot reach the API server at " + server + ": " + cause
}

func signInError(reason string, call *attempt) string {
	if found := exitCode.FindStringSubmatch(reason); found != nil {
		text := "exec: process returned " + found[1]
		if call.signIn != nil {
			if said := call.signIn.since(call.mark); said != "" {
				text += ". " + said
			}
		}
		return text
	}
	lower := strings.ToLower(reason)
	if strings.HasPrefix(reason, "exec: executable ") && strings.Contains(reason, " not found") ||
		strings.HasPrefix(reason, "exec: fork/exec ") &&
			(strings.Contains(lower, "no such file or directory") || strings.Contains(lower, "cannot find")) {
		return fmt.Sprintf("No such file or directory: the sign-in helper %s was not found", call.command)
	}
	if strings.HasPrefix(reason, "decoding stdout") { // the decoder quotes the answer, which may hold a token
		return "exec: the sign-in helper's answer could not be read"
	}
	return "exec: " + strings.TrimPrefix(reason, "exec: ")
}
