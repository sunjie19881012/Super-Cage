package workbench

import (
	"archive/tar"
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/sylvinus/agent-vm/internal/agentcatalog"
	"github.com/sylvinus/agent-vm/internal/cage"
)

const piGoogleFixtures = "../cage/testdata/pi-google"

// piGuest is a guest stand-in on this machine: the real agent runtime,
// installed at its hash-pinned path under a private HOME, run for every
// runtime call, job and package stream, with the shared fake npm and
// nothing else of the host's CLIs on PATH.
type piGuest struct {
	home, bin string
	env       []string
	extraEnv  []string
}

func newPiGuest(t *testing.T, s *Server) *piGuest {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("the guest runtime runs on Linux and macOS guests")
	}
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 unavailable")
	}
	g := &piGuest{home: t.TempDir()}
	g.bin = filepath.Join(g.home, ".local", "bin")
	tools := filepath.Join(g.home, "tools")
	for _, dir := range []string{g.bin, tools, filepath.Join(g.home, agentRuntimeSpec.relDir)} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	for _, f := range agentRuntimeSpec.files {
		if err := os.WriteFile(filepath.Join(g.home, agentRuntimeSpec.relPath(f.suffix)), f.content, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	// The guest provisions client_runtime.py (the login launch guard) with
	// its system files; here it sits beside the runtime, its first lookup.
	guard, err := os.ReadFile("../cage/client_runtime.py")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(g.home, agentRuntimeSpec.relDir, "client_runtime.py"), guard, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(python, filepath.Join(tools, "python3")); err != nil {
		t.Fatal(err)
	}
	npm, err := os.ReadFile(filepath.Join(piGoogleFixtures, "fake-npm.py"))
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(g.bin, "npm"), npm, 0o755); err != nil {
		t.Fatal(err)
	}
	g.env = []string{"HOME=" + g.home, "PATH=" + g.bin + ":" + tools + ":/usr/bin:/bin", "LANG=C.UTF-8", "NO_PROXY=*", "no_proxy=*"}

	marker := filepath.Join(s.profile, "state", "lima", cage.InstanceName(s.profile, s.environmentDir()), "cage-running.json")
	if err := writePrivate(marker, map[string]int{"pid": os.Getpid()}); err != nil {
		t.Fatal(err)
	}
	s.ready = true
	pi, _, _ := s.lookupAgentSpec("pi")
	s.agentCLIs.runtimeHook = func(ctx context.Context, subcmd string, input, output any) error {
		out, err := g.runtime(ctx, subcmd, input)
		if err == nil && output != nil && len(bytes.TrimSpace(out)) > 0 {
			err = json.Unmarshal(out, output)
		}
		return err
	}
	s.agentCLIs.jobHook = func(ctx context.Context, subcmd string, input any) error {
		_, err := g.runtime(ctx, subcmd, input)
		return err
	}
	// Only pi is probed: the host's own CLIs stay out of the test.
	s.agentCLIs.probeHook = func(ctx context.Context, _ []agentcatalog.AgentSpec, force bool) (snap agentProbeSnapshot, err error) {
		out, err := g.runtime(ctx, "probe-all", map[string]any{"specs": []agentcatalog.AgentSpec{pi}, "force": force})
		if err == nil {
			err = json.Unmarshal(out, &snap)
		}
		return snap, err
	}
	// The package stream runs the very command SSH would run in the guest.
	s.agentCLIs.stageHook = func(ctx context.Context, command string, stdin io.Reader, stderr io.Writer) ([]byte, error) {
		cmd := exec.CommandContext(ctx, "/bin/sh", "-c", command)
		cmd.Env, cmd.Stdin, cmd.Stderr = g.environ(), stdin, stderr
		return cmd.Output()
	}
	return g
}

func (g *piGuest) environ() []string { return append(append([]string{}, g.env...), g.extraEnv...) }

func (g *piGuest) runtime(ctx context.Context, subcmd string, input any) ([]byte, error) {
	data, err := json.Marshal(input)
	if err != nil {
		return nil, err
	}
	cmd := exec.CommandContext(ctx, filepath.Join(g.home, "tools", "python3"), "-I", filepath.Join(g.home, agentRuntimeSpec.entryRelPath()), subcmd)
	cmd.Env, cmd.Stdin = g.environ(), bytes.NewReader(data)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	if err != nil {
		return nil, errors.New(strings.TrimSpace(stderr.String()))
	}
	return out, nil
}

func (g *piGuest) npmCalls(t *testing.T) [][]string {
	t.Helper()
	data, _ := os.ReadFile(filepath.Join(g.home, "npm.log"))
	var calls [][]string
	for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		var call []string
		if line != "" && json.Unmarshal([]byte(line), &call) == nil {
			calls = append(calls, call)
		}
	}
	return calls
}

// piPack is an npm pack file of pi whose CLI is the fake pi: a build that
// knows the Google AI Ultra plan sign-in, as the gray build of PR 12614 does.
func piPack(t *testing.T, name string) []byte {
	t.Helper()
	cli, err := os.ReadFile(filepath.Join(piGoogleFixtures, "fake-pi.py"))
	if err != nil {
		t.Fatal(err)
	}
	manifest, _ := json.Marshal(map[string]any{"name": name, "version": "1.7.0", "bin": map[string]string{"pi": "dist/cli.js"}})
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gz)
	for _, f := range []struct {
		name string
		data []byte
		mode int64
	}{{"package/package.json", manifest, 0o644}, {"package/dist/cli.js", cli, 0o755}} {
		if err := tw.WriteHeader(&tar.Header{Name: f.name, Mode: f.mode, Size: int64(len(f.data)), Typeflag: tar.TypeReg}); err != nil {
			t.Fatal(err)
		}
		_, _ = tw.Write(f.data)
	}
	_ = tw.Close()
	_ = gz.Close()
	return buf.Bytes()
}

func uploadAgentPackage(s *Server, agent, name string, data []byte) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", s.origin+"/api/agent-clis/"+agent+"/package?name="+name, bytes.NewReader(data))
	r.Header.Set("Origin", s.origin)
	r.Header.Set("Content-Type", "application/octet-stream")
	r.AddCookie(&http.Cookie{Name: s.cookieName(), Value: s.session})
	w := httptest.NewRecorder()
	s.handler().ServeHTTP(w, r)
	return w
}

type piCatalogEntry struct {
	Runtime agentRuntimeState `json:"runtime"`
	Config  agentConfig       `json:"config"`
}

func piCatalog(t *testing.T, s *Server) piCatalogEntry {
	t.Helper()
	w := request(s, "GET", "/api/agent-clis?force=1", "", "", true)
	var reply struct {
		Agents []struct {
			Spec agentcatalog.AgentSpec `json:"spec"`
			piCatalogEntry
		} `json:"agents"`
	}
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &reply) != nil {
		t.Fatalf("catalog: %d %s", w.Code, w.Body.String())
	}
	for _, a := range reply.Agents {
		if a.Spec.ID == "pi" {
			return a.piCatalogEntry
		}
	}
	t.Fatal("pi missing from the catalog")
	return piCatalogEntry{}
}

type piAccountsReply struct {
	Logins   []agentProviderLoginView `json:"logins"`
	Accounts []agentAccount           `json:"accounts"`
}

func piAccounts(t *testing.T, s *Server) (piAccountsReply, string) {
	t.Helper()
	w := request(s, "GET", "/api/agent-clis/pi/accounts", "", "", true)
	var reply piAccountsReply
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &reply) != nil {
		t.Fatalf("accounts: %d %s", w.Code, w.Body.String())
	}
	return reply, w.Body.String()
}

func installPiPackage(t *testing.T, s *Server, data []byte) string {
	t.Helper()
	start := time.Now()
	w := uploadAgentPackage(s, "pi", "pi-gray.tgz", data)
	if w.Code != 200 {
		t.Fatalf("package: %d %s", w.Code, w.Body.String())
	}
	if job := waitAgentJob(t, s); job.Error != "" || job.Kind != "agent-install" {
		t.Fatalf("package job: %+v", job)
	}
	sum := sha256.Sum256(data)
	t.Logf("local package: %d bytes streamed, staged, installed and probed in %d ms", len(data), time.Since(start).Milliseconds())
	return hex.EncodeToString(sum[:])
}

// A local npm pack file goes to the guest through the package route, is
// installed and pinned; npm latest is refused until 恢复官方源, the CLI's
// upgrade reinstalls the same file, and the capability probe decides the
// provider sign-in (a registry build without it hides the button again).
func TestAgentLocalPackagePinsUntilRestore(t *testing.T) {
	s := testServer(t)
	g := newPiGuest(t, s)
	for _, bad := range []struct {
		name string
		data []byte
		code int
		want string
	}{
		{"left-pad.tgz", piPack(t, "left-pad"), 400, "不是 @earendil-works/pi-coding-agent"},
		{"pi.zip", piPack(t, "@earendil-works/pi-coding-agent"), 400, ".tgz"},
		{"../pi.tgz", piPack(t, "@earendil-works/pi-coding-agent"), 400, ".tgz"},
	} {
		if w := uploadAgentPackage(s, "pi", bad.name, bad.data); w.Code != bad.code || !strings.Contains(w.Body.String(), bad.want) {
			t.Fatalf("%s: %d %s", bad.name, w.Code, w.Body.String())
		}
	}
	if w := uploadAgentPackage(s, "claude", "claude.tgz", piPack(t, "@anthropic-ai/claude-code")); w.Code != 400 {
		t.Fatalf("claude package: %d %s", w.Code, w.Body.String())
	}

	data := piPack(t, "@earendil-works/pi-coding-agent")
	sum := installPiPackage(t, s, data)
	entry := piCatalog(t, s)
	if entry.Runtime.PinnedSHA256 != sum || entry.Runtime.PinnedVersion != "1.7.0" || entry.Runtime.Version != "1.7.0" || !entry.Runtime.hasLogin("google-ai-plan") {
		t.Fatalf("pinned runtime: %+v", entry.Runtime)
	}
	if entry.Config.PreferredChannel == agentcatalog.LocalPackageChannel {
		t.Fatal("the pin leaked into the preferred channel")
	}
	staged := filepath.Join(g.home, ".local/share/cage/agent-packages/pi", sum+".tgz")
	if got, err := os.ReadFile(staged); err != nil || !bytes.Equal(got, data) {
		t.Fatalf("staged file: %v", err)
	}
	if reply, _ := piAccounts(t, s); len(reply.Logins) != 1 || reply.Logins[0] != (agentProviderLoginView{ID: "google-ai-plan", Label: "Google 官方登录"}) {
		t.Fatalf("logins: %+v", reply.Logins)
	}

	if w := request(s, "POST", "/api/agent-clis/install", s.origin, `{"agent_id":"pi","channel":"npm-official"}`, true); w.Code != 409 || !strings.Contains(w.Body.String(), "已钉住本地安装包 "+sum[:8]) {
		t.Fatalf("npm over a pin: %d %s", w.Code, w.Body.String())
	}
	for _, body := range []string{`{"agent_id":"pi","channel":"official-script","restore":true}`} {
		if w := request(s, "POST", "/api/agent-clis/install", s.origin, body, true); w.Code != 400 || !strings.Contains(w.Body.String(), "npm 官方源") {
			t.Fatalf("restore through another channel: %d %s", w.Code, w.Body.String())
		}
	}
	// cage agent upgrade sends channel local-package: the same file again.
	before := len(g.npmCalls(t))
	if w := request(s, "POST", "/api/agent-clis/install", s.origin, `{"agent_id":"pi","channel":"local-package"}`, true); w.Code != 200 {
		t.Fatalf("reinstall: %d %s", w.Code, w.Body.String())
	}
	if job := waitAgentJob(t, s); job.Error != "" {
		t.Fatalf("reinstall job: %+v", job)
	}
	for _, call := range g.npmCalls(t)[before:] {
		if last := call[len(call)-1]; strings.HasSuffix(last, "@latest") || call[0] == "install" && last != staged {
			t.Fatalf("reinstall left the pinned file: %v", call)
		}
	}

	// 恢复官方源 with the same version number in the registry and an npm
	// that keeps equal versions: the content decides.
	g.extraEnv = []string{"FAKE_REGISTRY_VERSION=1.7.0", "FAKE_NPM_KEEP_SAME=1"}
	if w := request(s, "POST", "/api/agent-clis/install", s.origin, `{"agent_id":"pi","channel":"npm-official","restore":true}`, true); w.Code != 200 {
		t.Fatalf("restore: %d %s", w.Code, w.Body.String())
	}
	if job := waitAgentJob(t, s); job.Error != "" {
		t.Fatalf("restore job: %+v", job)
	}
	entry = piCatalog(t, s)
	if !entry.Runtime.Installed || entry.Runtime.PinnedSHA256 != "" || entry.Runtime.Logins != "" || entry.Config.PreferredChannel != "npm-official" {
		t.Fatalf("restored: %+v %+v", entry.Runtime, entry.Config)
	}
	if out, err := exec.Command(filepath.Join(g.bin, "pi")).Output(); err != nil || strings.TrimSpace(string(out)) != "registry-pi 1.7.0" {
		t.Fatalf("restored pi: %q %v", out, err)
	}
	if _, err := os.Stat(staged); !os.IsNotExist(err) {
		t.Fatalf("the pinned file stayed after restore: %v", err)
	}
	if reply, _ := piAccounts(t, s); len(reply.Logins) != 0 {
		t.Fatalf("a build without the sign-in still offers it: %+v", reply.Logins)
	}
	pi, _, _ := s.lookupAgentSpec("pi")
	if err := s.agentLoginModeAllowed(pi, "google-ai-plan"); err == nil {
		t.Fatal("login mode allowed without the capability")
	}
	if w := request(s, "POST", "/api/agent-clis/install", s.origin, `{"agent_id":"pi","channel":"local-package"}`, true); w.Code != 409 {
		t.Fatalf("local-package without a pin: %d %s", w.Code, w.Body.String())
	}
}

// The terminal refuses login modes the catalog does not list or the
// installed CLI did not report.
func TestAgentLoginModeFollowsTheProbe(t *testing.T) {
	s := testServer(t)
	pi, _, _ := s.lookupAgentSpec("pi")
	s.agentCLIs.mu.Lock()
	s.agentCLIs.probeAt = time.Now()
	s.agentCLIs.probeCache = agentProbeSnapshot{Agents: map[string]agentRuntimeState{"pi": {Installed: true, Logins: "google-ai-plan"}}}
	s.agentCLIs.mu.Unlock()
	for mode, ok := range map[string]bool{"": true, "oauth": true, "device": true, "google-ai-plan": true, "anthropic": false, "--help": false} {
		if err := s.agentLoginModeAllowed(pi, mode); (err == nil) != ok {
			t.Fatalf("%q: %v", mode, err)
		}
	}
	codex, _, _ := s.lookupAgentSpec("codex")
	if err := s.agentLoginModeAllowed(codex, "google-ai-plan"); err == nil {
		t.Fatal("codex accepted pi's provider sign-in")
	}
	s.agentCLIs.mu.Lock()
	s.agentCLIs.probeCache.Agents["pi"] = agentRuntimeState{Installed: true}
	s.agentCLIs.mu.Unlock()
	if err := s.agentLoginModeAllowed(pi, "google-ai-plan"); err == nil || !strings.Contains(err.Error(), "Google 官方登录") {
		t.Fatalf("without the capability: %v", err)
	}
	if got := s.agentProviderLogins(pi); len(got) != 0 {
		t.Fatalf("offered without the capability: %+v", got)
	}
}

// The login terminal checks the mode before anything reaches the guest: a
// mode the catalog does not list is refused, and 重新登录 of a Google
// account takes the account's own sign-in, which the installed pi must
// still report.
func TestAgentLoginTerminalChecksTheLoginMode(t *testing.T) {
	s := testServer(t)
	marker := filepath.Join(s.profile, "state", "lima", cage.InstanceName(s.profile, s.environmentDir()), "cage-running.json")
	if err := writePrivate(marker, map[string]int{"pid": os.Getpid()}); err != nil {
		t.Fatal(err)
	}
	s.ready = true
	var mu sync.Mutex
	var guest []string
	s.agentCLIs.runtimeHook = func(_ context.Context, subcmd string, _, _ any) error {
		mu.Lock()
		defer mu.Unlock()
		guest = append(guest, subcmd)
		return nil
	}
	id := strings.Repeat("c", 24)
	s.agentCLIs.mu.Lock()
	s.agentCLIs.probeAt = time.Now()
	s.agentCLIs.probeCache = agentProbeSnapshot{Agents: map[string]agentRuntimeState{"pi": {Installed: true}}}
	err := s.saveAgentPoolsLocked(map[string]*agentAccountPool{"pi": {Accounts: []agentAccount{
		{ID: id, Label: "Google 账号", Source: "managed", AuthMode: "oauth", Enabled: true, Status: "signed_out", ProviderLogin: "google-ai-plan"},
	}}})
	s.agentCLIs.mu.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.createTerminal(terminalRequest{Kind: "agent-login", AgentID: "pi", LoginMode: "anthropic"}); err == nil || !strings.Contains(err.Error(), "不支持这种登录方式") {
		t.Fatalf("unknown mode: %v", err)
	}
	if _, err := s.createTerminal(terminalRequest{Kind: "agent-login", AgentID: "pi", LoginMode: "google-ai-plan"}); err == nil || !strings.Contains(err.Error(), "Google 官方登录") {
		t.Fatalf("a mode the installed pi did not report: %v", err)
	}
	if _, err := s.createTerminal(terminalRequest{Kind: "agent-login", AgentID: "pi", AccountID: id}); err == nil || !strings.Contains(err.Error(), "Google 官方登录") {
		t.Fatalf("重新登录 did not take the account's sign-in: %v", err)
	}
	// Only seat reads (and the pool save's shim sync) reach the guest:
	// nothing is prepared or started for the refused logins.
	mu.Lock()
	defer mu.Unlock()
	for _, subcmd := range guest {
		if subcmd != "plain-launches" && subcmd != "sync-auto-shims" {
			t.Fatalf("a refused login ran %q in the guest (all: %v)", subcmd, guest)
		}
	}
}

// Pi's Google sign-in end to end without Google: the login terminal's own
// script runs the guest runtime, which starts the fake pi in the account's
// isolated folder; pi opens the address with xdg-open, which is the guest's
// cage-open (guest-open.sh); its /login-open request reaches the real
// LoginBrowser driving a real Chromium; the mock consent page (HTTPS, as
// accounts.google.com) redirects to pi's loopback callback; pi exchanges the
// code at the mock token endpoint and writes auth.json; confirming the login
// puts the account in the pool, where it is scheduled, signed in again with
// the same sign-in and removed.
//
// Needs CAGE_PI_GOOGLE_E2E=1 and CAGE_TEST_BROWSER_PATH (a Chromium), node
// and openssl.
func TestPiGoogleLoginMockEndToEnd(t *testing.T) {
	chrome := os.Getenv("CAGE_TEST_BROWSER_PATH")
	if os.Getenv("CAGE_PI_GOOGLE_E2E") != "1" || chrome == "" {
		t.Skip("set CAGE_PI_GOOGLE_E2E=1 and CAGE_TEST_BROWSER_PATH")
	}
	node, err := exec.LookPath("node")
	if err != nil {
		t.Skip("node unavailable")
	}
	openssl, err := exec.LookPath("openssl")
	if err != nil {
		t.Skip("openssl unavailable")
	}
	s := testServer(t)
	g := newPiGuest(t, s)
	certs := t.TempDir()
	cert, key := filepath.Join(certs, "cert.pem"), filepath.Join(certs, "key.pem")
	if out, err := exec.Command(openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=accounts.google.com",
		"-addext", "subjectAltName=DNS:accounts.google.com", "-keyout", key, "-out", cert).CombinedOutput(); err != nil {
		t.Fatalf("openssl: %v %s", err, out)
	}
	events := filepath.Join(g.home, "google-events.jsonl")
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	startLine := func(name string, args ...string) (*exec.Cmd, map[string]any) {
		t.Helper()
		cmd := exec.CommandContext(ctx, name, args...)
		cmd.Cancel = func() error { return cmd.Process.Signal(os.Interrupt) }
		cmd.WaitDelay = 5 * time.Second
		stdout, _ := cmd.StdoutPipe()
		cmd.Stderr = os.Stderr
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { cancel(); _ = cmd.Wait() })
		line, err := bufio.NewReader(stdout).ReadString('\n')
		var first map[string]any
		if err != nil || json.Unmarshal([]byte(line), &first) != nil {
			t.Fatalf("%s did not start: %q %v", name, line, err)
		}
		return cmd, first
	}
	_, mock := startLine("python3", "-I", filepath.Join(piGoogleFixtures, "mock-google.py"), "--cert", cert, "--key", key, "--events", events)
	mockHTTP, mockHTTPS := int(mock["http"].(float64)), int(mock["https"].(float64))
	const token = "login-browser-test-token"
	_, harness := startLine(node, filepath.Join(piGoogleFixtures, "login-browser.mjs"), chrome, strconv.Itoa(mockHTTPS), token)
	browserURL := "http://127.0.0.1:" + strconv.Itoa(int(harness["port"].(float64)))

	// The guest's xdg-open is cage-open; sudo and id stand in for the two
	// guest identities, as in TestDesktopCallbackFocusAfterHandoff.
	opener, err := os.ReadFile("../cage/guest-open.sh")
	if err != nil {
		t.Fatal(err)
	}
	control := filepath.Join(g.home, "browser-control.json")
	_ = os.WriteFile(control, []byte(`{"token":"`+token+`"}`), 0o600)
	script := strings.ReplaceAll(string(opener), "/etc/claude-cage/browser-control.json", control)
	script = strings.ReplaceAll(script, "http://127.0.0.1:18500", browserURL)
	script = strings.ReplaceAll(script, "/usr/bin/node", `"$TEST_NODE"`)
	for name, body := range map[string]string{
		"xdg-open": script,
		"sudo":     "#!/bin/sh\nshift\nuser=$1\nshift\nshift\nexec \"$TEST_NODE\" \"$@\"\n",
		"id":       "#!/bin/sh\nprintf 'cage\\n'\n",
	} {
		if err := os.WriteFile(filepath.Join(g.bin, name), []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	g.extraEnv = []string{"TEST_NODE=" + node, "FAKE_PI_LOG=" + filepath.Join(g.home, "pi.log"),
		"FAKE_GOOGLE_TOKEN_URL=http://127.0.0.1:" + strconv.Itoa(mockHTTP) + "/token", "FAKE_PI_TIMEOUT=45"}

	installPiPackage(t, s, piPack(t, "@earendil-works/pi-coding-agent"))
	reply, _ := piAccounts(t, s)
	if len(reply.Logins) != 1 || reply.Logins[0].ID != "google-ai-plan" || len(reply.Accounts) != 0 {
		t.Fatalf("before login: %+v", reply)
	}

	pi, _, _ := s.lookupAgentSpec("pi")
	if err := s.agentLoginModeAllowed(pi, "google-ai-plan"); err != nil {
		t.Fatal(err)
	}
	sel, _, err := s.selectAgentAccount(pi, "", true, "")
	if err != nil || sel.ID == "" {
		t.Fatalf("login selection: %+v %v", sel, err)
	}
	start := time.Now()
	login := exec.CommandContext(ctx, "/bin/bash", "-c", managedAgentTerminalScript("", pi, "", sel.ID, "google-ai-plan", true, false))
	login.Env = g.environ()
	out, err := login.CombinedOutput()
	if err != nil || !strings.Contains(string(out), "Logged in to Google AI Ultra plan") {
		t.Fatalf("login terminal: %v\n%s", err, out)
	}
	loginMS := time.Since(start).Milliseconds()

	var visited []map[string]any
	if resp, err := http.Get(browserURL + "/visited"); err == nil {
		_ = json.NewDecoder(resp.Body).Decode(&visited)
		resp.Body.Close()
	}
	sawConsent, sawCallback := false, false
	for _, v := range visited {
		u, _ := v["url"].(string)
		sawConsent = sawConsent || u == "https://accounts.google.com/o/oauth2/v2/auth"
		sawCallback = sawCallback || strings.HasPrefix(u, "http://127.0.0.1:") && strings.HasSuffix(u, "/oauth2callback") && v["status"] == float64(200)
	}
	if !sawConsent || !sawCallback {
		t.Fatalf("browser path: %+v", visited)
	}
	var google []map[string]any
	data, _ := os.ReadFile(events)
	for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		var e map[string]any
		_ = json.Unmarshal([]byte(line), &e)
		google = append(google, e)
	}
	if len(google) != 2 || google[0]["event"] != "authorize" || google[0]["ok"] != true || google[0]["tls"] != true || google[0]["host"] != "accounts.google.com" || google[1]["event"] != "token" || google[1]["ok"] != true {
		t.Fatalf("mock Google saw: %+v", google)
	}
	profile := filepath.Join(g.home, ".local/share/cage/agent-accounts/pi", sel.ID, "config")
	auth := filepath.Join(profile, "auth.json")
	if st, err := os.Stat(auth); err != nil || st.Mode().Perm() != 0o600 {
		t.Fatalf("auth.json: %v %v", st, err)
	}
	if _, err := os.Stat(filepath.Join(g.home, ".pi/agent/auth.json")); !os.IsNotExist(err) {
		t.Fatalf("the default profile was written: %v", err)
	}

	if err := s.confirmAgentLogin(context.Background(), "pi", sel.ID); err != nil {
		t.Fatal(err)
	}
	reply, body := piAccounts(t, s)
	if len(reply.Accounts) != 1 {
		t.Fatalf("pool: %s", body)
	}
	acc := reply.Accounts[0]
	if acc.ID != sel.ID || acc.Label != "Google 账号" || acc.Plan != "Google AI Ultra" || acc.ProviderLogin != "google-ai-plan" || acc.Status != "ready" || !acc.Enabled || acc.AuthMode != "oauth" {
		t.Fatalf("account: %+v", acc)
	}
	for _, secret := range []string{"ya29.", "1//fake", "fake-d"} {
		if strings.Contains(body, secret) {
			t.Fatalf("the accounts reply holds %q", secret)
		}
	}
	if picked, _, err := s.selectAgentAccount(pi, "auto", false, ""); err != nil || picked.ID != sel.ID {
		t.Fatalf("scheduling: %+v %v", picked, err)
	}
	if again, _, err := s.selectAgentAccount(pi, sel.ID, true, ""); err != nil || again.LoginMode != "google-ai-plan" {
		t.Fatalf("重新登录: %+v %v", again, err)
	}
	if err := s.removeAgentAccount(context.Background(), pi, sel.ID); err != nil {
		t.Fatal(err)
	}
	if reply, _ := piAccounts(t, s); len(reply.Accounts) != 0 {
		t.Fatalf("after remove: %+v", reply.Accounts)
	}
	// As for every OAuth account, removal takes it out of the pool and keeps
	// the guest folder (only API key accounts clear their guest credentials).
	t.Logf("login terminal to auth.json: %d ms; browser: %v; Google mock: %v; pool: %s (%s)", loginMS, visited, google, acc.Label, acc.ProviderLogin)
}

// The package route says what went wrong: a body without a length that runs
// past 64 MB is 413 whatever the guest made of the cut stream, a file the
// guest refused is 400, a stream that never got there is 502.
func TestAgentPackageUploadErrorsSayWhy(t *testing.T) {
	s := testServer(t)
	newPiGuest(t, s)
	r := httptest.NewRequest("POST", s.origin+"/api/agent-clis/pi/package?name=big.tgz", io.LimitReader(zeroReader{}, agentPackageLimit+1<<20))
	r.ContentLength = -1
	r.Header.Set("Origin", s.origin)
	r.Header.Set("Content-Type", "application/octet-stream")
	r.AddCookie(&http.Cookie{Name: s.cookieName(), Value: s.session})
	w := httptest.NewRecorder()
	s.handler().ServeHTTP(w, r)
	if w.Code != http.StatusRequestEntityTooLarge || !strings.Contains(w.Body.String(), "64 MB") {
		t.Fatalf("a chunked body over the limit: %d %s", w.Code, w.Body.String())
	}
	if w := uploadAgentPackage(s, "pi", "pi.tgz", piPack(t, "left-pad")); w.Code != http.StatusBadRequest {
		t.Fatalf("a refused file: %d %s", w.Code, w.Body.String())
	}
	s.agentCLIs.stageHook = func(ctx context.Context, command string, stdin io.Reader, stderr io.Writer) ([]byte, error) {
		cmd := exec.CommandContext(ctx, "/bin/sh", "-c", "echo 'ssh: connect to host 127.0.0.1 port 22: Connection refused' >&2; exit 255")
		cmd.Stderr = stderr
		return cmd.Output()
	}
	if w := uploadAgentPackage(s, "pi", "pi.tgz", piPack(t, "@earendil-works/pi-coding-agent")); w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), "Connection refused") {
		t.Fatalf("a stream that never got there: %d %s", w.Code, w.Body.String())
	}
}

type zeroReader struct{}

func (zeroReader) Read(p []byte) (int, error) {
	clear(p)
	return len(p), nil
}

// A pin whose program is gone still shows, with the ways out the guest
// takes; a job that fails leaves the probe to be read again, and the
// program the failed reinstall replaced is back in place.
func TestAgentPinnedPackageWithoutItsProgram(t *testing.T) {
	s := testServer(t)
	g := newPiGuest(t, s)
	sum := installPiPackage(t, s, piPack(t, "@earendil-works/pi-coding-agent"))
	gone := func() {
		t.Helper()
		if err := os.RemoveAll(filepath.Join(g.home, ".local/lib/node_modules/@earendil-works/pi-coding-agent")); err != nil {
			t.Fatal(err)
		}
		if err := os.Remove(filepath.Join(g.bin, "pi")); err != nil {
			t.Fatal(err)
		}
	}
	gone()
	entry := piCatalog(t, s)
	// On a Mac the runtime also looks in Homebrew's folders (enriched_path),
	// where a pi of the host's own may be found instead.
	elsewhere := ""
	if runtime.GOOS == "darwin" {
		for _, dir := range []string{"/usr/local/libexec/cage-cli/bin", "/opt/homebrew/bin", "/usr/local/bin"} {
			if _, err := os.Stat(filepath.Join(dir, "pi")); err == nil {
				elsewhere = filepath.Join(dir, "pi")
			}
		}
	}
	if entry.Runtime.Installed && entry.Runtime.BinaryPath != elsewhere || entry.Runtime.PinnedSHA256 != sum || entry.Runtime.PinnedVersion != "1.7.0" {
		t.Fatalf("a pin without its program: %+v", entry.Runtime)
	}
	if elsewhere != "" {
		t.Logf("this host has %s, so the probe found a pi; the pin is reported all the same", elsewhere)
	}
	if w := request(s, "POST", "/api/agent-clis/install", s.origin, `{"agent_id":"pi","channel":"npm-official"}`, true); w.Code != http.StatusConflict || !strings.Contains(w.Body.String(), "恢复官方源") {
		t.Fatalf("npm over a pin without its program: %d %s", w.Code, w.Body.String())
	}
	if w := request(s, "POST", "/api/agent-clis/install", s.origin, `{"agent_id":"pi","channel":"local-package"}`, true); w.Code != http.StatusOK {
		t.Fatalf("the pinned file again: %d %s", w.Code, w.Body.String())
	}
	if job := waitAgentJob(t, s); job.Error != "" {
		t.Fatalf("reinstall job: %+v", job)
	}
	if entry := piCatalog(t, s); !entry.Runtime.Installed || entry.Runtime.PinnedSHA256 != sum {
		t.Fatalf("reinstalled: %+v", entry.Runtime)
	}

	// 恢复官方源 where npm keeps the equal version and the clean install
	// after it fails: the job fails, the pinned program is back, the probe
	// cache is dropped and the next read says so
	g.extraEnv = []string{"FAKE_REGISTRY_VERSION=1.7.0", "FAKE_NPM_KEEP_SAME=1", "FAKE_NPM_FAIL_OFFLINE=exit"}
	piCatalog(t, s)
	if w := request(s, "POST", "/api/agent-clis/install", s.origin, `{"agent_id":"pi","channel":"npm-official","restore":true}`, true); w.Code != http.StatusOK {
		t.Fatalf("restore: %d %s", w.Code, w.Body.String())
	}
	if job := waitAgentJob(t, s); job.Error == "" {
		t.Fatalf("a failed restore reported success: %+v", job)
	}
	s.agentCLIs.mu.Lock()
	dropped := s.agentCLIs.probeAt.IsZero()
	s.agentCLIs.mu.Unlock()
	if !dropped {
		t.Fatal("a failed install left the probe cache in place")
	}
	if out, err := exec.Command(filepath.Join(g.bin, "pi"), "--version").Output(); err != nil || !strings.Contains(string(out), "1.7.0") {
		t.Fatalf("the pinned program after a failed restore: %q %v", out, err)
	}
	if entry := piCatalog(t, s); !entry.Runtime.Installed || entry.Runtime.PinnedSHA256 != sum {
		t.Fatalf("after a failed restore: %+v", entry.Runtime)
	}
}
