package workbench

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestBridgeDiscussionClaudeSettings(t *testing.T) {
	for _, item := range []struct {
		model  string
		effort string
		ok     bool
	}{
		{"", "", true},
		{"sonnet", "high", true},
		{"provider/model:fixture", "xhigh", true},
		{"--dangerously-skip-permissions", "high", false},
		{"model\n--settings", "high", false},
		{"sonnet", "invented", false},
	} {
		if got := validDiscussionClaudeSettings(item.model, item.effort); got != item.ok {
			t.Errorf("model %q effort %q: got %v, want %v", item.model, item.effort, got, item.ok)
		}
	}
}

func TestBridgeLaunchReopenAndRecover(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux workload and local SSH fixture")
	}
	if _, err := exec.LookPath("python3"); err != nil {
		t.Skip("python3 unavailable")
	}
	for _, action := range []string{"create", "reopen", "recover", "discussion-new", "discussion-reopen", "dispatch-new", "dispatch-resume",
		"project-new", "project-reopen", "project-manual", "project-recover", "project-personal"} {
		t.Run(action, func(t *testing.T) {
			s := testServer(t)
			s.ready = true
			dispatch := strings.HasPrefix(action, "dispatch-")
			discussion := strings.HasPrefix(action, "discussion-")
			projectDefault := strings.HasPrefix(action, "project-")
			personal := action == "project-personal"
			fresh := action == "create" || action == "discussion-new" || action == "dispatch-new" || action == "project-new"
			recovery := action == "recover" || action == "project-recover"
			project, home := t.TempDir(), t.TempDir()
			s.preferences.Workspace = project
			if err := writePrivate(filepath.Join(s.profile, "environment.json"), map[string]string{"directory": project}); err != nil {
				t.Fatal(err)
			}
			mobileTestSSHRewrite(t, s, home, []string{"HOME=" + home, "PATH=/usr/bin:/bin", "BRIDGE_TEST_CASE=" + action}, func(command string) string {
				return strings.ReplaceAll(command, "bash -lic ", "bash -ic ")
			})
			t.Cleanup(s.terminals.closeAll)
			helper := filepath.Join(home, ".local/share/cage/cli-channel-code", cliChannelVersion+".py")
			if err := os.MkdirAll(filepath.Dir(helper), 0700); err != nil {
				t.Fatal(err)
			}
			const guest = `import json, os, sys, time
from pathlib import Path
mode, arg = sys.argv[1:3]
if mode == "launch-file":
    ticket = Path(__file__).parent / "launch" / (arg + ".json")
    assert ticket.stat().st_mode & 0o777 == 0o600
    data = json.loads(ticket.read_text())
    assert data["id"] == arg
    ticket.unlink()
    mode = "launch"
else:
    data = json.loads(arg) if arg != "-" else json.load(sys.stdin)
record = Path.home() / "launch.json"
started = record.is_file()
case = os.environ["BRIDGE_TEST_CASE"]
exited = Path.home() / "first-exit"
if mode == "launch":
    expected = None if case == "project-personal" else (
        "auto" if case.startswith(("dispatch-", "discussion-")) or case in ("project-new", "project-reopen", "project-recover") else "manual")
    assert data.get("permission_mode") == expected
    assert not data.get("bridge_allow_auto", False)
    if case == "create":
        assert data.get("discussion_model") == "sonnet"
        assert data.get("discussion_effort") == "high"
    if case.startswith(("dispatch-", "project-", "discussion-")):
        assert data.get("bridge_read", False) == (case != "project-personal")
        assert set(data["bridge_mcp"]) == {"native-bridge", "aseprite", "ragflow", "memos", "context7"}
    record.write_text(json.dumps(data))
    print("fixture bridge terminal ready", flush=True)
    if case == "project-reopen" and not exited.exists():
        sys.stdin.readline()
        exited.write_text(data["id"])
    else:
        sys.stdin.read()
elif mode == "view":
    running = started and (not exited.exists() or exited.read_text() != data["connection"])
    print(json.dumps({"cli_id":data["cli_id"],"config":str(Path.home()/".claude"),"workspace":data["project"],
                      "connection":data["connection"],"running":running,"can_send":running,"bridge_ready":running,
                      "has_history":os.environ["BRIDGE_TEST_CASE"]!="create","native_history":os.environ["BRIDGE_TEST_CASE"]!="create",
                      "updated_at": time.time()}))
elif mode == "active" or mode == "handoff":
    print('{"running":false}')
elif mode == "rpc":
    assert started and data["bridge"] is True and data["action"] == "send"
    print('{"ok":true}')
`
			if err := os.WriteFile(helper, []byte(guest), 0600); err != nil {
				t.Fatal(err)
			}

			id := uuid.NewString()
			grant := bridgeGrant{ID: uuid.NewString(), Project: project}
			secret := randomToken()
			if err := writePrivate(filepath.Join(s.profile, "bridge-credentials.json"),
				map[string]bridgeGrant{grant.ID: {Project: project, Digest: bridgeDigest(secret)}}); err != nil {
				t.Fatal(err)
			}
			entry := "/api/mobile/cli/sessions"
			bridgeRequest := func(method, path string, body any) *httptest.ResponseRecorder {
				t.Helper()
				raw, _ := json.Marshal(body)
				req := httptest.NewRequest(method, path, strings.NewReader(string(raw)))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+grant.ID+"."+secret)
				w := httptest.NewRecorder()
				s.bridgeHandler().ServeHTTP(w, req)
				return w
			}
			if !fresh {
				var initialGrant *bridgeGrant
				if !dispatch && !projectDefault {
					initialGrant = &grant
				}
				if _, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", func(record *mobileRecord) {
					record.Terminal, record.Resume = true, true
					record.Discussion = discussion
					record.TerminalClosed = !recovery
					record.TerminalRunning = recovery
					if action == "project-manual" {
						record.PermissionMode = "manual"
					}
					if recovery {
						record.TerminalID = "1234567890abcdef"
					}
					record.Connection = uuid.NewString()
					record.GuestWorkspace = project
				}, initialGrant); err != nil {
					t.Fatal(err)
				}
			}
			var originalCLIID string
			if !fresh && (dispatch || projectDefault) {
				record, err := s.mobileCLI.record(s.profile, id)
				if err != nil {
					t.Fatal(err)
				}
				originalCLIID = record.CLIID
			}
			if dispatch || projectDefault || discussion {
				s.bridge.socket = "fixture-bridge.sock"
				if err := os.WriteFile(filepath.Join(s.profile, bridgeNativeWorkspace), []byte(project+"\n"), 0600); err != nil {
					t.Fatal(err)
				}
				servers := map[string]map[string]string{
					"aseprite": {"command": "/usr/bin/fixture"},
					"ragflow":  {"type": "sse", "url": "http://127.0.0.1/ragflow"},
					"memos":    {"type": "http", "url": "http://127.0.0.1/memos"},
					"context7": {"type": "http", "url": "http://127.0.0.1/context7"},
				}
				if err := writePrivate(filepath.Join(project, ".mcp.json"), map[string]any{
					"mcpServers": servers,
				}); err != nil {
					t.Fatal(err)
				}
			}
			switch action {
			case "create", "discussion-new":
				input := map[string]any{"id": id, "workspace": project, "provider": "claude", "model": "sonnet", "effort": "high", "discussion": discussion}
				if discussion {
					input["discussion_title"] = "评审"
				}
				w := bridgeRequest("POST", entry, input)
				if w.Code != 200 || !strings.Contains(w.Body.String(), `"launch_effort":"high"`) ||
					strings.Contains(w.Body.String(), `"discussion_title":"评审"`) != discussion {
					t.Fatalf("create: %d %s", w.Code, w.Body.String())
				}
			case "reopen", "discussion-reopen":
				if w := bridgeRequest("POST", entry+"/"+id+"/open", map[string]bool{}); w.Code != 200 {
					t.Fatalf("reopen: %d %s", w.Code, w.Body.String())
				}
			case "recover", "project-recover":
				epoch, _ := s.account.access()
				if err := s.restoreWorkbenchTerminal(context.WithValue(context.Background(), accountEpochKey{}, epoch), id); err != nil {
					t.Fatal("recover", err)
				}
			case "dispatch-new", "dispatch-resume":
				field := "request_id"
				if action == "dispatch-resume" {
					field = "session_id"
				}
				body, _ := json.Marshal(map[string]string{"workspace": project, field: id})
				window := func(browser, agent bool) *httptest.ResponseRecorder {
					req := httptest.NewRequest("POST", s.origin+bridgeDispatchPath, strings.NewReader(string(body)))
					req.Header.Set("Origin", s.origin)
					req.Header.Set("Content-Type", "application/json")
					req.AddCookie(&http.Cookie{Name: s.cookieName(), Value: s.session})
					if browser {
						req.Header.Set("Sec-Fetch-Site", "same-origin")
					}
					if agent {
						req.Header.Set(agentRequestHeader, "1")
					}
					w := httptest.NewRecorder()
					s.handler().ServeHTTP(w, req)
					return w
				}
				if w := window(true, true); w.Code != http.StatusForbidden {
					t.Fatalf("agent enabled returns: %d", w.Code)
				}
				if w := window(false, false); w.Code != http.StatusForbidden {
					t.Fatalf("non-window enabled returns: %d", w.Code)
				}
				if w := window(true, false); w.Code != http.StatusOK {
					t.Fatalf("%s: %d %s", action, w.Code, w.Body.String())
				}
				record, err := s.mobileCLI.record(s.profile, id)
				if err != nil || !record.BridgeAuto || record.BridgeManaged || originalCLIID != "" && record.CLIID != originalCLIID {
					t.Fatalf("window authorization did not preserve original conversation: %v", err)
				}
			case "project-new", "project-reopen", "project-manual", "project-personal":
				endpoint := "/api/cli/sessions/" + id + "/open"
				body := "{}"
				if fresh {
					endpoint = "/api/terminals"
					raw, _ := json.Marshal(map[string]string{"workspace": project, "kind": "claude"})
					body = string(raw)
				}
				req := httptest.NewRequest("POST", s.origin+endpoint, strings.NewReader(body))
				req.Header.Set("Origin", s.origin)
				req.Header.Set("Content-Type", "application/json")
				if !personal {
					req.Header.Set("Sec-Fetch-Site", "same-origin")
				}
				req.AddCookie(&http.Cookie{Name: s.cookieName(), Value: s.session})
				w := httptest.NewRecorder()
				s.handler().ServeHTTP(w, req)
				if w.Code != http.StatusOK {
					t.Fatalf("%s: %d %s", action, w.Code, w.Body.String())
				}
				if fresh {
					var terminal struct {
						SessionID string `json:"cli_session_id"`
					}
					if json.Unmarshal(w.Body.Bytes(), &terminal) != nil || !mobileID(terminal.SessionID) {
						t.Fatalf("new terminal did not expose its conversation id: %s", w.Body.String())
					}
					id = terminal.SessionID
				}
				record, err := s.mobileCLI.record(s.profile, id)
				if err != nil || bridgeOwns(record, grant) == personal || record.BridgeManaged ||
					record.BridgeAuto != (!personal && action != "project-manual") || originalCLIID != "" && record.CLIID != originalCLIID {
					t.Fatalf("project authorization did not preserve original conversation and mode: %v", err)
				}
			}
			var launch map[string]any
			for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(25 * time.Millisecond) {
				raw, err := os.ReadFile(filepath.Join(home, "launch.json"))
				if err == nil && json.Unmarshal(raw, &launch) == nil {
					break
				}
			}
			var mode any = "manual"
			if personal {
				mode = nil
			} else if dispatch || discussion || projectDefault && action != "project-manual" {
				mode = "auto"
			}
			if launch["permission_mode"] != mode || (!fresh && launch["resume"] == nil) {
				t.Fatalf("%s lost its approval mode or resume binding: %#v", action, launch)
			}
			if dispatch || projectDefault || discussion {
				var payload struct {
					BridgeMCP map[string]struct{ Env map[string]string } `json:"bridge_mcp"`
				}
				data, _ := json.Marshal(launch)
				_ = json.Unmarshal(data, &payload)
				if len(payload.BridgeMCP) != 5 {
					t.Fatalf("%s got %d MCP servers instead of five", action, len(payload.BridgeMCP))
				}
				proof := payload.BridgeMCP["native-bridge"].Env["CAGE_BRIDGE_ORIGIN"]
				if personal {
					if proof != "-" {
						t.Fatal("a personal launch received a bridge-origin credential")
					}
					return
				}
				if w := bridgeRequest("POST", bridgeOriginPath, map[string]string{"proof": proof}); w.Code != 200 || !strings.Contains(w.Body.String(), id) {
					t.Fatalf("dispatch did not enroll this source: %d %s", w.Code, w.Body.String())
				}
			}
			rid := uuid.NewString()
			w := bridgeRequest("POST", entry+"/"+id+"/messages", map[string]string{"request_id": rid, "text": "fixture"})
			var reply mobileSession
			if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &reply) != nil || reply.AcknowledgedRequestID != rid {
				t.Fatalf("%s did not forward a controlled send: %d %s", action, w.Code, w.Body.String())
			}
			if action == "project-reopen" {
				first, err := s.mobileCLI.record(s.profile, id)
				if err != nil {
					t.Fatal(err)
				}
				terminal := s.boundTerminal(first)
				if terminal == nil {
					t.Fatal("reopened conversation has no terminal")
				}
				if err := terminal.enqueueInput(context.Background(), terminalInputLine("exit")); err != nil {
					t.Fatal(err)
				}
				for deadline := time.Now().Add(5 * time.Second); !terminal.finished() && time.Now().Before(deadline); {
					time.Sleep(25 * time.Millisecond)
				}
				if !terminal.finished() {
					t.Fatal("exiting Claude left a shell which can bypass the managed reopen path")
				}
				oldProof := bridgeOrigin(bridgeGrant{ID: grant.ID, Digest: bridgeDigest(secret)}, id, first.Connection)
				if w := bridgeRequest("POST", entry+"/"+id+"/open", map[string]bool{}); w.Code != http.StatusOK {
					t.Fatalf("managed reopen after exit: %d %s", w.Code, w.Body.String())
				}
				second, err := s.mobileCLI.record(s.profile, id)
				if err != nil || second.CLIID != first.CLIID || second.Connection == first.Connection || !second.BridgeAuto {
					t.Fatalf("managed reopen did not preserve history and mode with a new connection: %v", err)
				}
				newProof := s.bridgeLaunchOrigin(second)
				if w := bridgeRequest("POST", bridgeOriginPath, map[string]string{"proof": newProof}); w.Code != http.StatusOK {
					t.Fatalf("replacement credential rejected: %d", w.Code)
				}
				if w := bridgeRequest("POST", bridgeOriginPath, map[string]string{"proof": oldProof}); w.Code != http.StatusForbidden {
					t.Fatalf("old credential still accepted: %d", w.Code)
				}
			}
		})
	}
}
