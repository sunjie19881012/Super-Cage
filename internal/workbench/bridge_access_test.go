package workbench

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestBridgeCredentialsAndOwnership(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("private WSL/Linux bridge socket")
	}
	s := agentTestController(t)
	ctx := context.Background()
	project := t.TempDir()
	s.preferences.Workspace = project
	stop, err := s.startBridgeListener()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(stop)
	const issue = "/api/agent/bridge/credentials"
	body, _ := json.Marshal(map[string]string{"project": project})
	full := func(method, path, text, output string) (AgentResponse, error) {
		return AgentRequest(ctx, s.configPath, AgentTarget{}, method, path, strings.NewReader(text), "application/json", output)
	}
	if _, err := full("POST", issue, string(body), ""); err == nil {
		t.Fatal("issuing a credential without a private output file was accepted")
	}
	keyfile := filepath.Join(t.TempDir(), "bridge.json")
	if result, err := full("POST", issue, string(body), keyfile); err != nil || result.Path != keyfile || len(result.Data) != 0 {
		t.Fatal("credential was not issued only to the requested file", result.HTTPStatus, err)
	}
	raw, err := os.ReadFile(keyfile)
	var key bridgeCredential
	if err != nil || json.Unmarshal(raw, &key) != nil || key.Secret == "" {
		t.Fatal("invalid scoped credential", err)
	}
	saved, err := os.ReadFile(filepath.Join(s.profile, "bridge-credentials.json"))
	if err != nil || strings.Contains(string(saved), key.Secret) {
		t.Fatal("the registry must contain a verifier, not the credential")
	}
	request := func(method, path, text string, status int) AgentResponse {
		t.Helper()
		result, err := BridgeAgentRequest(ctx, keyfile, method, path, strings.NewReader(text), "application/json")
		if result.HTTPStatus != status || (err != nil) != (status >= 400) {
			t.Fatalf("%s %s: got %d (%v), want %d", method, path, result.HTTPStatus, err, status)
		}
		return result
	}
	const sessions = "/api/mobile/cli/sessions"
	personal := uuid.NewString()
	if _, err := s.mobileCLI.create(s.profile, project, personal); err != nil {
		t.Fatal(err)
	}
	request("GET", sessions+"/"+personal, "", 403)
	request("POST", sessions+"/"+personal+"/messages", `{"text":"test"}`, 403)
	request("POST", sessions+"/"+personal+"/stop", "{}", 403)
	request("POST", sessions+"/"+personal+"/open", "{}", 403)
	request("POST", sessions, `{"id":"`+personal+`","workspace":"`+project+`"}`, 403)
	for _, path := range []string{sessions + "/" + personal + "/approval", "/api/account/unlock", "/api/claude-accounts",
		"/api/proxy/apply", "/api/safety/check", "/api/start", "/api/terminals", issue} {
		request("POST", path, "{}", 403)
	}
	if response := request("GET", sessions, "", 200); strings.Contains(string(response.Data), personal) {
		t.Fatal("bridge list exposed an unbound personal session")
	}

	s.mobileCLI.mu.Lock()
	record, err := s.mobileCLI.record(s.profile, personal)
	if err == nil {
		record.Terminal = true
		record.TerminalRunning = true
		err = writePrivate(mobileRecordPath(s.profile, personal), record)
	}
	s.mobileCLI.mu.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	bind := func() error {
		_, err := full("POST", issue+"/"+key.ID+"/bind", `{"session_id":"`+personal+`"}`, "")
		return err
	}
	if err := bind(); err == nil {
		t.Fatal("owner unexpectedly bound a live personal terminal")
	}
	s.mobileCLI.mu.Lock()
	record.TerminalClosed, record.TerminalRunning = true, false
	err = writePrivate(mobileRecordPath(s.profile, personal), record)
	s.mobileCLI.mu.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	if err := bind(); err != nil {
		t.Fatal("owner could not explicitly bind the closed terminal", err)
	}
	if response := request("GET", sessions, "", 200); !strings.Contains(string(response.Data), personal) {
		t.Fatal("explicitly bound session was not listed")
	}
	s.mobileCLI.mu.Lock()
	record, err = s.mobileCLI.record(s.profile, personal)
	if err != nil {
		s.mobileCLI.mu.Unlock()
		t.Fatal(err)
	}
	record.TerminalClosed, record.TerminalRunning = false, true
	record.Connection = uuid.NewString()
	err = writePrivate(mobileRecordPath(s.profile, personal), record)
	s.mobileCLI.mu.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	proof := s.bridgeLaunchOrigin(record)
	if proof == "" {
		t.Fatal("the reopened bound terminal did not get an origin receipt")
	}
	verify := func(proof string, status int) AgentResponse {
		payload, _ := json.Marshal(map[string]string{"proof": proof})
		return request("POST", bridgeOriginPath, string(payload), status)
	}
	if response := verify(proof, 200); !strings.Contains(string(response.Data), personal) {
		t.Fatal("origin did not resolve to the existing terminal")
	}
	verify(strings.Replace(proof, personal, uuid.NewString(), 1), 403)
	s.mobileCLI.mu.Lock()
	record.Connection = uuid.NewString()
	err = writePrivate(mobileRecordPath(s.profile, personal), record)
	s.mobileCLI.mu.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	verify(proof, 403)
	proof = s.bridgeLaunchOrigin(record)
	verify(proof, 200)
	request("POST", sessions, `{"id":"`+personal+`","workspace":"`+project+`"}`, 403)
	if _, err := full("DELETE", issue+"/"+key.ID, "", ""); err != nil {
		t.Fatal("owner could not revoke the credential", err)
	}
	request("GET", sessions, "", 401)
	verify(proof, 401)
}

func TestBridgeNativeMCPRequiresPrivateWorkspaceOptIn(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("WSL stdio relay uses the Linux guest")
	}
	s, _, workspace := metadataFixture(t)
	key := filepath.Join(s.profile, bridgeNativeWorkspace)
	proof := "fixture-origin"
	if s.bridgeNativeMCP(workspace, proof) != nil {
		t.Fatal("unconfigured workspace got a bridge MCP")
	}
	if err := os.WriteFile(key, []byte(workspace+"\n"), 0644); err != nil {
		t.Fatal(err)
	}
	if s.bridgeNativeMCP(workspace, proof) != nil {
		t.Fatal("public config enabled the relay")
	}
	if err := os.Chmod(key, 0600); err != nil {
		t.Fatal(err)
	}
	if s.bridgeNativeMCP(workspace, "") != nil || s.bridgeNativeMCP(filepath.Join(workspace, "other"), proof) != nil {
		t.Fatal("relay enabled without a matching workspace and signed launch")
	}
	config := s.bridgeNativeMCP(workspace, proof)
	if config == nil || config["command"] != "/usr/bin/python3" || config["env"].(map[string]string)["CAGE_BRIDGE_ORIGIN"] != proof {
		t.Fatalf("missing configured relay: %v", config)
	}
}

func TestBridgeAutoIsAnOwnerOptInForOneExistingSession(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Auto approval requires the Linux guest policy")
	}
	s, id, _ := metadataFixture(t)
	path := filepath.Join(s.profile, bridgeAutoSession)
	record := mobileRecord{BridgeOwner: uuid.NewString(), PermissionMode: "manual"}
	record.ID = id
	if s.bridgeAutoEnabled(&record) {
		t.Fatal("default launch enabled Auto")
	}
	if err := os.WriteFile(path, []byte(id+"\n"), 0644); err != nil {
		t.Fatal(err)
	}
	if s.bridgeAutoEnabled(&record) {
		t.Fatal("public file enabled Auto")
	}
	if err := os.Chmod(path, 0600); err != nil {
		t.Fatal(err)
	}
	if !s.bridgeAutoEnabled(&record) {
		t.Fatal("owner opt-in was ignored")
	}
	other, managed, unbound := record, record, record
	other.ID = uuid.NewString()
	managed.BridgeManaged = true
	unbound.BridgeOwner = ""
	for _, disallowed := range []mobileRecord{other, managed, unbound} {
		if s.bridgeAutoEnabled(&disallowed) {
			t.Fatal("Auto escaped the explicitly bound owner session")
		}
	}
}

func TestBridgeDispatchAutoPersistsPerSession(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("WSL/Linux bridge")
	}
	s, personal, workspace := metadataFixture(t)
	grant := bridgeGrant{ID: uuid.NewString(), Project: workspace, Digest: bridgeDigest(randomToken())}
	grants := map[string]bridgeGrant{grant.ID: grant}
	if err := writePrivate(filepath.Join(s.profile, "bridge-credentials.json"), grants); err != nil {
		t.Fatal(err)
	}
	if got, err := bridgeDispatchGrant(grants, workspace); err != nil || got.ID != grant.ID {
		t.Fatal("failed to select the workspace's existing credential", err)
	}
	other := uuid.NewString()
	grants[other] = bridgeGrant{Project: workspace, Digest: bridgeDigest(randomToken())}
	if _, err := bridgeDispatchGrant(grants, workspace); err == nil {
		t.Fatal("selected a credential despite an ambiguous workspace")
	}
	epoch, _ := s.account.access()
	req := httptest.NewRequest("POST", s.origin+bridgeDispatchPath, nil)
	req = req.WithContext(context.WithValue(req.Context(), accountEpochKey{}, epoch))
	prior, err := s.mobileCLI.record(s.profile, personal)
	if err != nil {
		t.Fatal(err)
	}
	terminal := s.boundTerminal(prior)
	terminal.mu.Lock()
	terminal.closed = false
	terminal.mu.Unlock()
	if err := s.registerBridgeDispatch(req, workspace, personal, ""); err == nil {
		t.Fatal("upgraded an active personal terminal in place")
	}
	if err := s.registerBridgeDispatch(req, workspace, "", personal); err == nil {
		t.Fatal("an existing personal session was accepted as a new dispatch session")
	}
	terminal.mu.Lock()
	terminal.conversationEnded = true // Claude exited; the shell is still open.
	terminal.mu.Unlock()
	if err := s.registerBridgeDispatch(req, workspace, personal, ""); err != nil {
		t.Fatal("unable to enable returns after Claude exited", err)
	}
	resumed, err := s.mobileCLI.record(s.profile, personal)
	if err != nil || resumed.CLIID != prior.CLIID || !s.bridgeAutoEnabled(resumed) {
		t.Fatal("authorization replaced the original native conversation", err)
	}
	ids := []string{uuid.NewString(), uuid.NewString()}
	for _, id := range ids {
		if err := s.registerBridgeDispatch(req, workspace, "", id); err != nil {
			t.Fatal(err)
		}
		if err := s.registerBridgeDispatch(req, workspace, "", id); err != nil {
			t.Fatal("retry failed", err)
		}
	}
	for _, id := range ids {
		record, err := s.mobileCLI.record(s.profile, id)
		if err != nil || !bridgeOwns(record, grant) || !s.bridgeAutoEnabled(record) || record.BridgeManaged {
			t.Fatalf("session %s did not keep its own Auto authorization: %v", id, err)
		}
	}
}

func TestBridgeLaunchMCPLoadsEachRegisteredProjectManifest(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("WSL MCP settings are supported on Linux")
	}
	s, _, workspace := metadataFixture(t)
	proof := "fixture-origin"
	second := t.TempDir()
	unregistered := t.TempDir()
	if err := os.WriteFile(filepath.Join(s.profile, bridgeNativeWorkspace),
		[]byte(workspace+"\r\n"+second+"\n"+workspace+"\nrelative\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if projects := s.bridgeNativeMCPWorkspaces(); len(projects) != 2 {
		t.Fatalf("registered projects were not normalized: %v", projects)
	}
	path := filepath.Join(s.profile, bridgeWorkspaceMCPFile)
	servers := map[string]any{
		"ragflow":       map[string]string{"type": "http", "url": "http://127.0.0.1/mcp"},
		"memos":         map[string]string{"type": "sse", "url": "http://127.0.0.1/events"},
		"context7":      map[string]string{"command": "node"},
		"aseprite":      map[string]string{"type": "stdio", "command": "ssh"},
		"native-bridge": map[string]string{"type": "stdio", "command": "unexpected"},
		"NATIVE_BRIDGE": map[string]string{"type": "stdio", "command": "unexpected"},
		uuid.NewString(): map[string]string{
			"type": "stdio", "command": "unexpected",
		},
		"invalid-http": map[string]string{"type": "http", "url": "file:///tmp/test"},
		"empty-stdio":  map[string]string{"type": "stdio"},
	}
	writeManifest := func(project string, mode os.FileMode) {
		t.Helper()
		data, err := json.Marshal(map[string]any{"workspace": project, "mcpServers": servers})
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, data, mode); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(path, mode); err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		project string
		mode    os.FileMode
	}{
		{workspace, 0644},
		{filepath.Join(workspace, "other"), 0600},
	} {
		writeManifest(tc.project, tc.mode)
		if got := s.bridgeLaunchMCP(workspace, proof); len(got) != 1 || got["native-bridge"] == nil {
			t.Fatalf("unapproved servers loaded: %v", got)
		}
	}
	writeManifest(workspace, 0600)
	got := s.bridgeLaunchMCP(workspace, proof)
	if len(got) != 5 || got["ragflow"] == nil || got["aseprite"] == nil || got["memos"] == nil || got["context7"] == nil ||
		got["native-bridge"].(map[string]any)["command"] != "/usr/bin/python3" {
		t.Fatalf("unexpected legacy MCP selection: %v", got)
	}
	for _, project := range []string{workspace, second, unregistered} {
		if err := writePrivate(filepath.Join(project, ".mcp.json"), map[string]any{
			"mcpServers": map[string]any{"project-tool": map[string]string{"command": "node"}},
		}); err != nil {
			t.Fatal(err)
		}
	}
	for _, project := range []string{workspace, second} {
		if got := s.bridgeLaunchMCP(project, proof); len(got) != 2 || got["project-tool"] == nil {
			t.Fatalf("project configuration did not take precedence: %v", got)
		}
	}
	if got := s.bridgeLaunchMCP(unregistered, proof); got != nil {
		t.Fatal("an unregistered workspace received project MCP servers")
	}
	if s.bridgeLaunchMCP(workspace, "") != nil {
		t.Fatal("unsigned session received approved MCP servers")
	}
}

func TestArchiveDiscussionReleasesOnlyOwnedIdleTerminal(t *testing.T) {
	s, _, project := metadataFixture(t)
	grant := bridgeGrant{ID: uuid.NewString(), Project: project}
	id := uuid.NewString()
	const terminalID = "abcdef1234567890"
	terminal := &terminalSession{id: terminalID, sharedID: id}
	s.terminals.sessions[terminalID] = terminal
	_, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", func(record *mobileRecord) {
		record.Discussion = true
		record.DiscussionTitle = "评审"
		record.Terminal, record.TerminalRunning, record.TerminalID = true, true, terminalID
		record.Turns = []mobileTurn{{ID: "turn", Status: "completed", Text: "结论"}}
	}, &grant)
	if err != nil {
		t.Fatal(err)
	}
	archive := func(actor bridgeGrant, turn string) int {
		r := httptest.NewRequest("POST", "/", strings.NewReader(`{"turn_id":"`+turn+`"}`))
		r.Header.Set("Content-Type", "application/json")
		r.SetPathValue("id", id)
		w := httptest.NewRecorder()
		s.archiveDiscussion(w, r.WithContext(context.WithValue(r.Context(), bridgeContextKey{}, actor)))
		return w.Code
	}
	if archive(bridgeGrant{ID: uuid.NewString(), Project: project}, "turn") != 403 || archive(grant, "other") != 409 {
		t.Fatal("lost ownership or turn protection")
	}
	record, err := s.mobileCLI.record(s.profile, id)
	if err != nil {
		t.Fatal(err)
	}
	for _, flag := range []*bool{&record.Pinned, &record.Active, &record.DiscussionVisible} {
		*flag = true
		if err := writePrivate(mobileRecordPath(s.profile, id), record); err != nil {
			t.Fatal(err)
		}
		if archive(grant, "turn") != 409 {
			t.Fatal("hid protected discussion")
		}
		*flag = false
	}
	record.RunningTasks = 1
	if err := writePrivate(mobileRecordPath(s.profile, id), record); err != nil {
		t.Fatal(err)
	}
	if archive(grant, "turn") != 409 {
		t.Fatal("released discussion with background tasks")
	}
	record.RunningTasks = 0
	if err := writePrivate(mobileRecordPath(s.profile, id), record); err != nil {
		t.Fatal(err)
	}
	terminal.sharedID = "other"
	if archive(grant, "turn") != 409 || terminal.closed || s.terminals.get(terminalID) != terminal {
		t.Fatal("released a protected or rebound terminal")
	}
	terminal.sharedID = id
	if archive(grant, "turn") != 200 || archive(grant, "turn") != 200 {
		t.Fatal("could not hide completed session")
	}
	record, err = s.mobileCLI.record(s.profile, id)
	if err != nil || record.DiscussionTitle != "" || !record.Discussion || record.DiscussionVisible || record.Archived || record.Turns[0].Text != "结论" {
		t.Fatal("discussion history must remain available", err)
	}
	if !terminal.closed || s.terminals.get(terminalID) != nil || !record.TerminalClosed || record.TerminalRunning || record.canRecoverTerminal(terminalID) {
		t.Fatal("discussion terminal still occupies a slot or can auto-recover")
	}
}

func TestShowDiscussionRequiresMarkedOwnedSession(t *testing.T) {
	s, _, project := metadataFixture(t)
	grant := bridgeGrant{ID: uuid.NewString(), Project: project}
	show := func(id string, actor bridgeGrant) int {
		r := httptest.NewRequest("POST", "/", nil)
		r.SetPathValue("id", id)
		w := httptest.NewRecorder()
		s.showDiscussion(w, r.WithContext(context.WithValue(r.Context(), bridgeContextKey{}, actor)))
		return w.Code
	}
	for _, marked := range []bool{false, true} {
		id := uuid.NewString()
		view, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", func(record *mobileRecord) {
			record.Discussion = marked
		}, &grant)
		if err != nil || view.Discussion != marked || view.DiscussionVisible {
			t.Fatal("incorrect default visibility", err)
		}
		if show(id, bridgeGrant{ID: uuid.NewString(), Project: project}) != 403 {
			t.Fatal("different owner changed visibility")
		}
		if !marked {
			if show(id, grant) != 403 {
				t.Fatal("unmarked session accepted")
			}
			continue
		}
		if show(id, grant) != 200 || show(id, grant) != 200 {
			t.Fatal("show failed")
		}
		record, err := s.mobileCLI.record(s.profile, id)
		if err != nil || !record.summary().DiscussionVisible || !record.Discussion {
			t.Fatal("lost session identity or visibility", err)
		}
	}
}

func TestBridgeDiscussionFullSkipsNewRecordButAllowsReplay(t *testing.T) {
	s, _, project := metadataFixture(t)
	t.Setenv("CAGE_TERMINAL_LIMIT", "1")
	grant := bridgeGrant{ID: uuid.NewString(), Project: project}
	id := uuid.NewString()
	create := func() *httptest.ResponseRecorder {
		body, err := json.Marshal(map[string]any{"id": id, "workspace": project, "discussion": true})
		if err != nil {
			t.Fatal(err)
		}
		r := httptest.NewRequest("POST", "/api/mobile/cli/sessions", strings.NewReader(string(body)))
		r.Header.Set("Content-Type", "application/json")
		ctx := context.WithValue(r.Context(), accountEpochKey{}, s.account.epoch)
		w := httptest.NewRecorder()
		s.mobileNewSession(w, r.WithContext(context.WithValue(ctx, bridgeContextKey{}, grant)))
		return w
	}
	if w := create(); w.Code != 409 || !strings.Contains(w.Body.String(), "1/1") {
		t.Fatalf("want explicit limit, got %d %s", w.Code, w.Body.String())
	}
	if _, err := s.mobileCLI.record(s.profile, id); !os.IsNotExist(err) {
		t.Fatalf("capacity refusal left a record: %v", err)
	}
	_, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", func(record *mobileRecord) {
		record.Discussion = true
		record.Turns = []mobileTurn{{ID: "turn", Status: "completed"}}
	}, &grant)
	if err != nil {
		t.Fatal(err)
	}
	if w := create(); w.Code != 200 || !strings.Contains(w.Body.String(), id) {
		t.Fatalf("lost existing receipt at capacity: %d %s", w.Code, w.Body.String())
	}
}

func TestBridgeCreateReceiptUsesTheSameOwner(t *testing.T) {
	s, _, project := metadataFixture(t)
	id := uuid.NewString()
	grant := bridgeGrant{ID: uuid.NewString(), Project: project}
	created, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", nil, &grant)
	if err != nil || created.ID != id {
		t.Fatal("cannot create bridge session", err)
	}
	retried, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", nil, &grant)
	if err != nil || retried.ID != id {
		t.Fatal("same owner's retry failed", err)
	}
	other := bridgeGrant{ID: uuid.NewString(), Project: project}
	if _, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", nil, &other); err != errBridgeSession {
		t.Fatal("different credential bypassed create ownership", err)
	}
	record, err := s.mobileCLI.record(s.profile, id)
	if err != nil || !record.BridgeManaged || record.BridgeOwner != grant.ID || record.PermissionMode != "manual" {
		t.Fatal("server-owned manual settings missing", err)
	}
}

func TestBridgeModelsRequiresScopedSession(t *testing.T) {
	s, _, project := metadataFixture(t)
	grant := bridgeGrant{ID: uuid.NewString(), Project: project}
	r := httptest.NewRecorder()
	request := httptest.NewRequest(http.MethodGet, "/api/bridge/models", nil)
	s.bridgeModels(r, request.WithContext(context.WithValue(request.Context(), bridgeContextKey{}, grant)))
	if r.Code != 200 || !strings.Contains(r.Body.String(), `"models":[]`) {
		t.Fatal("no guest account may be queried for a grant without sessions", r.Code, r.Body.String())
	}
}

func TestBridgeQuotaIsCacheOnly(t *testing.T) {
	s, _, project := metadataFixture(t)
	id := randomToken()[:24]
	unrelated := randomToken()[:24]
	grant := bridgeGrant{ID: uuid.NewString(), Project: project}
	created, err := s.mobileCLI.createWithGrant(s.profile, project, uuid.NewString(), "", nil, &grant)
	if err != nil {
		t.Fatal(err)
	}
	record, err := s.mobileCLI.record(s.profile, created.ID)
	if err != nil {
		t.Fatal(err)
	}
	record.Account.ID = id
	if err := writePrivate(mobileRecordPath(s.profile, record.ID), record); err != nil {
		t.Fatal(err)
	}
	list := claudeAccountList{Accounts: []claudeAccount{{ID: id, Enabled: true, Status: "ready", Source: "managed",
		Email: "private@example.invalid", Organization: "private organization",
		Quota: &claudeQuota{FiveHour: &claudeWindow{UsedPercentage: 7}}},
		{ID: unrelated, Enabled: true, Status: "ready", Source: "managed", Quota: &claudeQuota{FiveHour: &claudeWindow{UsedPercentage: 42}}}}}
	if err := writePrivate(filepath.Join(s.profile, "claude-accounts.json"), list); err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRecorder()
	request := httptest.NewRequest(http.MethodGet, "/api/bridge/quota", nil)
	s.bridgeQuota(r, request.WithContext(context.WithValue(request.Context(), bridgeContextKey{}, grant)))
	if r.Code != 200 || !strings.Contains(r.Body.String(), `"used_percentage":7`) ||
		strings.Contains(r.Body.String(), "private") || strings.Contains(r.Body.String(), unrelated) {
		t.Fatal("expected cached quota without account identity", r.Code)
	}
}

func TestBridgeClaudeQuotaReadsOnlyScopedGuestCache(t *testing.T) {
	now := time.Now()
	id, unrelated := strings.Repeat("a", 24), strings.Repeat("b", 24)
	old := &claudeQuota{ObservedAt: now.Unix() - 3600, FiveHour: &claudeWindow{UsedPercentage: 7}}
	list := claudeAccountList{Accounts: []claudeAccount{
		{ID: id, Enabled: true, Status: "ready", Source: "managed", Email: "account@example.invalid", Quota: old},
		{ID: unrelated, Enabled: true, Status: "ready", Source: "managed", Quota: old},
	}}
	read := func(identity string) func(context.Context, []string) (map[string]claudeGuestQuota, error) {
		return func(_ context.Context, ids []string) (map[string]claudeGuestQuota, error) {
			if len(ids) != 1 || ids[0] != id {
				t.Fatalf("unscoped guest quota read: %v", ids)
			}
			return map[string]claudeGuestQuota{id: {Identity: identity, claudeQuota: claudeQuota{
				ObservedAt: now.Unix(), FiveHour: &claudeWindow{UsedPercentage: 24, ResetsAt: now.Unix() + 3600},
			}}}, nil
		}
	}
	scope := map[string]bool{id: true}
	got := bridgeClaudeQuotas(t.Context(), list, scope, now, read(claudeIdentityHash(list.Accounts[0].Email, "")))
	if len(got) != 1 || got[0].Quota.FiveHour.UsedPercentage != 24 || list.Accounts[0].Quota != old {
		t.Fatalf("live response did not merge the cache read or mutated the account list: %#v", got)
	}
	got = bridgeClaudeQuotas(t.Context(), list, scope, now, read("other-account"))
	if len(got) != 1 || got[0].Quota != old {
		t.Fatalf("wrong subject displaced the cached quota: %#v", got)
	}
}
