package workflowtest

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

const (
	maxHistoryBytes = 64 << 20
	startupTimeout  = 90 * time.Second
	stopTimeout     = 6 * time.Second
	startupPrefix   = "Durable Workflow development Server listening on http://"
)

// DevServer is a test-owned, loopback Durable Workflow runtime.
type DevServer struct {
	endpoint string
	token    string
	client   *http.Client
	// process is the running dw command, or nil for a server this package
	// didn't start.
	process *devProcess
}

// devProcess is one dw server:start-dev command and its data directory.
type devProcess struct {
	binary  string
	dataDir string
	cmd     *exec.Cmd
	done    chan struct{}
}

// Endpoint returns the loopback URL to use in SDK configuration.
func (s *DevServer) Endpoint() string { return s.endpoint }

// Token returns the credential for this test's dev server.
func (s *DevServer) Token() string { return s.token }

// StartDevServer starts the pinned dw release on a free loopback port and
// waits for readiness. It downloads the verified binary on first use and
// registers process and data-directory cleanup with t.
func StartDevServer(t testing.TB) *DevServer {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), startupTimeout)
	defer cancel()
	binary, err := cachedCLI(ctx)
	if err != nil {
		t.Fatalf("prepare Durable Workflow dev server: %v", err)
	}
	client := &http.Client{
		Transport: &http.Transport{},
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	server := &DevServer{token: rand.Text(), client: client,
		process: &devProcess{binary: binary, dataDir: filepath.Join(t.TempDir(), "native")}}
	t.Cleanup(func() {
		defer client.CloseIdleConnections()
		server.process.stop()
	})
	if err := server.launch(ctx, "0"); err != nil {
		t.Fatal(err)
	}
	return server
}

// Restart stops the dev server and starts it again on the same address,
// with the same data directory and token, as an operator restarts a
// Server. Durable state survives: clients and workers configured with
// Endpoint reconnect to the same runs, task queues and histories.
func (s *DevServer) Restart(t testing.TB) {
	t.Helper()
	if s == nil || s.process == nil {
		t.Fatal("restart requires a dev server that StartDevServer started")
	}
	address, err := url.Parse(s.endpoint)
	if err != nil {
		t.Fatalf("restart dev server: %v", err)
	}
	s.process.stop()
	s.client.CloseIdleConnections()
	ctx, cancel := context.WithTimeout(t.Context(), startupTimeout)
	defer cancel()
	// The stopped process may hold the port briefly.
	for {
		err = s.launch(ctx, address.Port())
		if err == nil {
			return
		}
		select {
		case <-ctx.Done():
			t.Fatalf("restart dev server on %s: %v", s.endpoint, err)
		case <-time.After(250 * time.Millisecond):
		}
	}
}

// launch starts dw on port, or on a free port for "0", and waits until it
// is ready at the announced endpoint.
func (s *DevServer) launch(ctx context.Context, port string) error {
	process := s.process
	cmd := devServerCommand(process.binary, process.dataDir, s.token, port)
	stderr := &startupStderr{credentials: []string{s.token, os.Getenv("DW_AUTH_TOKEN"), os.Getenv("DURABLE_WORKFLOW_AUTH_TOKEN")}}
	cmd.Stderr = stderr
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return fmt.Errorf("capture dw startup address: %w", err)
	}
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("start dw %s: %w", cliVersion, err)
	}
	announced := make(chan string, 1)
	done := make(chan struct{})
	process.cmd, process.done = cmd, done
	var waitErr error
	go func() {
		scanner := bufio.NewScanner(stdout)
		for scanner.Scan() {
			if endpoint := startupEndpoint(scanner.Text()); endpoint != "" {
				announced <- endpoint
				break
			}
		}
		_, _ = io.Copy(io.Discard, stdout)
		waitErr = cmd.Wait()
		close(done)
	}()

	select {
	case endpoint := <-announced:
		if s.endpoint != "" && endpoint != s.endpoint {
			process.stop()
			return fmt.Errorf("dw announced %s, not %s", endpoint, s.endpoint)
		}
		s.endpoint = endpoint
		if err := s.waitUntilReady(ctx, done); err != nil {
			return fmt.Errorf("Durable Workflow dev server at %s: %w%s", endpoint, err, stderr.suffix())
		}
		return nil
	case <-done:
		return fmt.Errorf("dw %s exited before announcing a loopback endpoint (%v)%s", cliVersion, waitErr, stderr.suffix())
	case <-ctx.Done():
		return fmt.Errorf("wait for dw %s loopback endpoint: %w%s", cliVersion, ctx.Err(), stderr.suffix())
	}
}

func (process *devProcess) stop() {
	if process != nil && process.cmd != nil {
		stopServer(process.cmd, process.done)
	}
}

func devServerCommand(binary, dataDir, token, port string) *exec.Cmd {
	cmd := exec.Command(binary, "server:start-dev", "--host=127.0.0.1",
		"--port="+port, "--db=sqlite", "--data-dir="+dataDir, "--token-file=-")
	cmd.Stdin = strings.NewReader(token + "\n")
	cmd.WaitDelay = stopTimeout
	cmd.Env = slices.DeleteFunc(os.Environ(), func(entry string) bool {
		name, _, _ := strings.Cut(entry, "=")
		return strings.EqualFold(name, "DW_AUTH_TOKEN") || strings.EqualFold(name, "DURABLE_WORKFLOW_AUTH_TOKEN")
	})
	cmd.Env = append(cmd.Env, "NO_COLOR=1")
	return cmd
}

func startupEndpoint(line string) string {
	address, ok := strings.CutPrefix(line, startupPrefix)
	if !ok {
		return ""
	}
	host, err := netip.ParseAddrPort(address)
	if err != nil || !host.Addr().IsLoopback() || host.Port() == 0 {
		return ""
	}
	// The CLI dev server uses plain HTTP on a validated loopback address.
	endpoint := url.URL{Scheme: "http", Host: host.String()}
	return endpoint.String()
}

func stopServer(cmd *exec.Cmd, done <-chan struct{}) {
	select {
	case <-done:
		return
	default:
	}
	if err := cmd.Process.Signal(os.Interrupt); err != nil {
		_ = cmd.Process.Kill()
	}
	timer := time.NewTimer(stopTimeout)
	defer timer.Stop()
	select {
	case <-done:
	case <-timer.C:
		_ = cmd.Process.Kill()
		<-done
	}
}

func (s *DevServer) waitUntilReady(ctx context.Context, done <-chan struct{}) error {
	ticker := time.NewTicker(25 * time.Millisecond)
	defer ticker.Stop()
	for {
		if s.ready(ctx) {
			return nil
		}
		select {
		case <-done:
			return errors.New("dw exited before readiness")
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

func (s *DevServer) ready(ctx context.Context) bool {
	ctx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, s.endpoint+"/api/ready", nil)
	if err != nil {
		return false
	}
	response, err := s.client.Do(request)
	if err != nil {
		return false
	}
	defer response.Body.Close()
	// From CLI 2.22.1 the dev server identifies as its embedded Native
	// release (durable-workflow/cli#202), so readiness is the ready status,
	// not a development build flag.
	var state struct {
		Status string `json:"status"`
	}
	return response.StatusCode == http.StatusOK &&
		json.NewDecoder(io.LimitReader(response.Body, 4096)).Decode(&state) == nil &&
		state.Status == "ready"
}

// ExportHistory returns the version-2 history bundle for a selected run.
func (s *DevServer) ExportHistory(ctx context.Context, workflowID, runID string) ([]byte, error) {
	if s == nil || s.client == nil {
		return nil, errors.New("export history requires a running dev server")
	}
	if workflowID == "" || runID == "" {
		return nil, errors.New("export history requires a workflow ID and run ID")
	}
	path := "/api/workflows/" + url.PathEscape(workflowID) + "/runs/" + url.PathEscape(runID) + "/history/export"
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, s.endpoint+path, nil)
	if err != nil {
		return nil, err
	}
	request.Header.Set("Authorization", "Bearer "+s.token)
	request.Header.Set("X-Namespace", "default")
	request.Header.Set("X-Durable-Workflow-Control-Plane-Version", "2")
	response, err := s.client.Do(request)
	if err != nil {
		return nil, fmt.Errorf("export workflow history: %w", err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("export workflow history: HTTP %d", response.StatusCode)
	}
	bundle, err := io.ReadAll(io.LimitReader(response.Body, maxHistoryBytes+1))
	if err != nil {
		return nil, fmt.Errorf("read workflow history export: %w", err)
	}
	if len(bundle) > maxHistoryBytes {
		return nil, errors.New("workflow history export exceeds 64 MiB")
	}
	return bundle, nil
}
