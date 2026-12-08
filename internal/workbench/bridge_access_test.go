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
	request("POST", sessions, `{"id":"`+personal+`","workspace":"`+project+`"}`, 403)
	if _, err := full("DELETE", issue+"/"+key.ID, "", ""); err != nil {
		t.Fatal("owner could not revoke the credential", err)
	}
	request("GET", sessions, "", 401)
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
