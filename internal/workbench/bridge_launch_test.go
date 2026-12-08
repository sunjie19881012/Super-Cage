package workbench

import (
	"context"
	"encoding/json"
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

func TestBridgeLaunchReopenAndRecover(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux workload and local SSH fixture")
	}
	if _, err := exec.LookPath("python3"); err != nil {
		t.Skip("python3 unavailable")
	}
	for _, action := range []string{"create", "reopen", "recover"} {
		t.Run(action, func(t *testing.T) {
			s := testServer(t)
			s.ready = true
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
data = json.loads(arg) if arg != "-" else json.load(sys.stdin)
record = Path.home() / "launch.json"
started = record.is_file()
if mode == "launch":
    assert data["permission_mode"] == "manual"
    record.write_text(json.dumps(data))
    print("fixture bridge terminal ready", flush=True)
    sys.stdin.read()
elif mode == "view":
    print(json.dumps({"cli_id":data["cli_id"],"config":str(Path.home()/".claude"),"workspace":data["project"],
                      "connection":data["connection"],"running":started,"can_send":started,"bridge_ready":started,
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
			if action != "create" {
				if _, err := s.mobileCLI.createWithGrant(s.profile, project, id, "", func(record *mobileRecord) {
					record.Terminal, record.Resume = true, true
					record.TerminalClosed = action == "reopen"
					record.TerminalRunning = action == "recover"
					if action == "recover" {
						record.TerminalID = "1234567890abcdef"
					}
					record.Connection = uuid.NewString()
					record.GuestWorkspace = project
				}, &grant); err != nil {
					t.Fatal(err)
				}
			}
			switch action {
			case "create":
				if w := bridgeRequest("POST", entry, map[string]string{"id": id, "workspace": project, "provider": "claude"}); w.Code != 200 {
					t.Fatalf("create: %d %s", w.Code, w.Body.String())
				}
			case "reopen":
				if w := bridgeRequest("POST", entry+"/"+id+"/open", map[string]bool{}); w.Code != 200 {
					t.Fatalf("reopen: %d %s", w.Code, w.Body.String())
				}
			case "recover":
				epoch, _ := s.account.access()
				if err := s.restoreWorkbenchTerminal(context.WithValue(context.Background(), accountEpochKey{}, epoch), id); err != nil {
					t.Fatal("recover", err)
				}
			}
			var launch map[string]any
			for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(25 * time.Millisecond) {
				raw, err := os.ReadFile(filepath.Join(home, "launch.json"))
				if err == nil && json.Unmarshal(raw, &launch) == nil {
					break
				}
			}
			if launch["permission_mode"] != "manual" || (action != "create" && launch["resume"] == nil) {
				t.Fatalf("%s lost its manual mode or resume binding: %#v", action, launch)
			}
			rid := uuid.NewString()
			w := bridgeRequest("POST", entry+"/"+id+"/messages", map[string]string{"request_id": rid, "text": "fixture"})
			var reply mobileSession
			if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &reply) != nil || reply.AcknowledgedRequestID != rid {
				t.Fatalf("%s did not forward a controlled send: %d %s", action, w.Code, w.Body.String())
			}
		})
	}
}
