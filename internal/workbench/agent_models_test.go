package workbench

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"testing"
)

// The accounts page's model list end to end, with the guest runtime run for
// real against a local stand-in for a vendor (nothing reaches a real model
// service): a draft key lists, the picks land in pi's models.json with the
// vendor's window or, where it said nothing, the table's, and the roster
// keeps only the count.
func TestAgentAPIKeyModelsEndToEnd(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the guest runtime runs on Linux and macOS guests")
	}
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 unavailable")
	}
	helper, err := filepath.Abs(filepath.Join("..", "cage", "agent-runtime.py"))
	if err != nil {
		t.Fatal(err)
	}
	const key = "sk-mock-provider-key-4321"
	lists := 0
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/models" || r.Header.Get("Authorization") != "Bearer "+key {
			http.Error(w, `{"error":{"message":"no"}}`, http.StatusUnauthorized)
			return
		}
		lists++
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"object":"list","data":[
			{"id":"vendor-pro","display_name":"Vendor Pro","context_length":262144,"max_output_tokens":32768,"modalities":{"input":["text","image"]}},
			{"id":"anthropic/claude-sonnet-4-5"},
			{"id":"my-coder-128k"},
			{"id":"tiny-512","context_length":512},
			{"id":"text-embedding-3-large"}]}`))
	}))
	t.Cleanup(vendor.Close)

	home := t.TempDir()
	s := testServer(t)
	s.agentCLIs.runtimeHook = func(ctx context.Context, subcmd string, input, output any) error {
		data, err := json.Marshal(input)
		if err != nil {
			return err
		}
		cmd := exec.CommandContext(ctx, python, "-I", helper, subcmd)
		cmd.Env = []string{"HOME=" + home, "PATH=" + os.Getenv("PATH"), "NO_PROXY=*", "no_proxy=*"}
		cmd.Stdin = bytes.NewReader(data)
		var stderr bytes.Buffer
		cmd.Stderr = &stderr
		out, err := cmd.Output()
		if err != nil {
			return errors.New(strings.TrimSpace(stderr.String()))
		}
		if output != nil && len(bytes.TrimSpace(out)) > 0 {
			return json.Unmarshal(out, output)
		}
		return nil
	}
	post := func(path, body string) *httptest.ResponseRecorder {
		t.Helper()
		w := request(s, "POST", path, s.origin, body, true)
		if strings.Contains(w.Body.String(), key) {
			t.Fatalf("%s answered with the key: %s", path, w.Body.String())
		}
		return w
	}
	modelsOf := func(w *httptest.ResponseRecorder) (list agentModelList) {
		t.Helper()
		if w.Code != http.StatusOK {
			t.Fatalf("models: %d %s", w.Code, w.Body.String())
		}
		if err := json.Unmarshal(w.Body.Bytes(), &list); err != nil {
			t.Fatal(err)
		}
		return list
	}

	draft := modelsOf(post("/api/agent-clis/pi/models", `{"api_key":"`+key+`","env_var":"OPENAI_API_KEY","base_url":"`+vendor.URL+`/v1"}`))
	got := map[string]agentModel{}
	for _, m := range draft.Models {
		got[m.ID] = m
	}
	if len(draft.Models) != 4 || got["text-embedding-3-large"].ID != "" {
		t.Fatalf("listed: %+v", draft.Models)
	}
	if m := got["vendor-pro"]; m.ContextWindow != 262144 || m.MaxTokens != 32768 || !m.Images || m.Source.ContextWindow != "upstream" {
		t.Fatalf("vendor-pro: %+v %+v", m, m.Source)
	}
	if m := got["anthropic/claude-sonnet-4-5"]; m.ContextWindow != 200000 || m.MaxTokens != 64000 || !m.Reasoning || m.Source.ContextWindow != "catalog" {
		t.Fatalf("claude-sonnet-4-5: %+v %+v", m, m.Source)
	}
	if m := got["my-coder-128k"]; m.ContextWindow != 128000 || m.Source.ContextWindow != "name" || m.MaxTokens != 0 {
		t.Fatalf("my-coder-128k: %+v %+v", m, m.Source)
	}
	if m := got["tiny-512"]; m.ContextWindow != 0 || m.Source.ContextWindow != "" {
		t.Fatalf("tiny-512: %+v %+v", m, m.Source)
	}
	if draft.Cached || draft.Bytes <= 0 || draft.ListURL != vendor.URL+"/v1/models" {
		t.Fatalf("draft list: %+v", draft)
	}
	t.Logf("draft list: %d models, %d bytes, %d ms in the guest runtime", len(draft.Models), draft.Bytes, draft.FetchMS)

	// add the key with two picks, the default the second
	pick := func(m agentModel) agentModelPick {
		return agentModelPick{ID: m.ID, Name: m.Name, ContextWindow: m.ContextWindow, MaxTokens: m.MaxTokens, Reasoning: &m.Reasoning, Images: &m.Images}
	}
	picks, _ := json.Marshal([]agentModelPick{pick(got["vendor-pro"]), pick(got["anthropic/claude-sonnet-4-5"])})
	w := post("/api/agent-clis/pi/accounts", `{"action":"add_api_key","label":"Mock","api_key":"`+key+`","env_var":"OPENAI_API_KEY","base_url":"`+vendor.URL+`/v1","model":"anthropic/claude-sonnet-4-5","models":`+string(picks)+`}`)
	if w.Code != http.StatusOK {
		t.Fatalf("add: %d %s", w.Code, w.Body.String())
	}
	var roster struct {
		Accounts []agentAccount `json:"accounts"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &roster); err != nil || len(roster.Accounts) != 1 {
		t.Fatalf("roster: %v %s", err, w.Body.String())
	}
	acc := roster.Accounts[0]
	if acc.ModelCount != 2 || acc.Model != "anthropic/claude-sonnet-4-5" {
		t.Fatalf("account: %+v", acc)
	}
	config := filepath.Join(home, ".local/share/cage/agent-accounts/pi", acc.ID, "config")
	var doc struct {
		Providers map[string]struct {
			BaseURL string `json:"baseUrl"`
			API     string `json:"api"`
			APIKey  string `json:"apiKey"`
			Models  []struct {
				ID            string   `json:"id"`
				Reasoning     bool     `json:"reasoning"`
				Input         []string `json:"input"`
				ContextWindow int      `json:"contextWindow"`
				MaxTokens     int      `json:"maxTokens"`
			} `json:"models"`
		} `json:"providers"`
	}
	readPi := func() {
		t.Helper()
		data, err := os.ReadFile(filepath.Join(config, "models.json"))
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(data), key) {
			t.Fatal("models.json holds the key itself")
		}
		doc.Providers = nil
		if err := json.Unmarshal(data, &doc); err != nil {
			t.Fatal(err)
		}
	}
	readPi()
	cage := doc.Providers["cage"]
	if cage.BaseURL != vendor.URL+"/v1" || cage.API != "openai-completions" || cage.APIKey != "$OPENAI_API_KEY" || len(cage.Models) != 2 {
		t.Fatalf("pi provider: %+v", cage)
	}
	if m := cage.Models[0]; m.ID != "vendor-pro" || m.ContextWindow != 262144 || m.MaxTokens != 32768 || len(m.Input) != 2 {
		t.Fatalf("pi vendor-pro: %+v", m)
	}
	if m := cage.Models[1]; m.ID != "anthropic/claude-sonnet-4-5" || m.ContextWindow != 200000 || m.MaxTokens != 64000 || !m.Reasoning {
		t.Fatalf("pi claude: %+v", m)
	}
	settings, _ := os.ReadFile(filepath.Join(config, "settings.json"))
	if !strings.Contains(string(settings), `"defaultModel": "anthropic/claude-sonnet-4-5"`) || !strings.Contains(string(settings), `"defaultProvider": "cage"`) {
		t.Fatalf("pi settings: %s", settings)
	}

	// the saved account lists from its own key, once, then from the cache
	before := lists
	saved := modelsOf(post("/api/agent-clis/pi/models", `{"account_id":"`+acc.ID+`"}`))
	again := modelsOf(post("/api/agent-clis/pi/models", `{"account_id":"`+acc.ID+`"}`))
	if saved.Cached || !again.Cached || lists != before+1 || len(again.Selected) != 2 || again.DefaultModel != "anthropic/claude-sonnet-4-5" {
		t.Fatalf("saved list: %+v / %+v (%d lists)", saved, again, lists-before)
	}
	modelsOf(post("/api/agent-clis/pi/models", `{"account_id":"`+acc.ID+`","refresh":true}`))
	if lists != before+2 {
		t.Fatalf("refresh did not ask again: %d", lists-before)
	}

	// fewer picks, and a model typed by hand the table knows
	w = post("/api/agent-clis/pi/accounts", `{"action":"set_models","id":"`+acc.ID+`","model":"gpt-4o","models":[{"id":"vendor-pro","name":"Vendor Pro","context_window":262144,"max_tokens":32768,"images":true},{"id":"gpt-4o"}]}`)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"model_count":2`) {
		t.Fatalf("set_models: %d %s", w.Code, w.Body.String())
	}
	readPi()
	if m := doc.Providers["cage"].Models[1]; m.ID != "gpt-4o" || m.ContextWindow != 128000 || m.MaxTokens != 16384 || len(m.Input) != 2 {
		t.Fatalf("typed model: %+v", m)
	}
	listed := modelsOf(post("/api/agent-clis/pi/models", `{"account_id":"`+acc.ID+`"}`))
	if last := listed.Models[len(listed.Models)-1]; last.ID != "gpt-4o" || !last.Unlisted {
		t.Fatalf("a pick the list lacks is not shown: %+v", listed.Models)
	}
	for body, want := range map[string]string{
		`{"action":"set_models","id":"` + acc.ID + `","model":"nope","models":[{"id":"vendor-pro"}]}`: "默认模型必须是已选的模型之一",
		`{"action":"set_models","id":"` + acc.ID + `","models":[{"id":"x","context_window":-1}]}`:     "上下文窗口",
		`{"action":"set_models","id":"` + acc.ID + `","models":[{"id":"a\nb"}]}`:                      "控制字符",
		`{"action":"set_models","id":"` + strings.Repeat("e", 24) + `","models":[]}`:                  "未找到该账号",
	} {
		if w := post("/api/agent-clis/pi/accounts", body); w.Code != http.StatusConflict || !strings.Contains(w.Body.String(), want) {
			t.Errorf("%s: %d %s", body, w.Code, w.Body.String())
		}
	}
	// a gateway with no list of its own: the models typed by hand stay listed, with why
	w = post("/api/agent-clis/pi/accounts", `{"action":"add_api_key","label":"House","api_key":"`+key+`","env_var":"OPENAI_API_KEY","base_url":"`+vendor.URL+`/nolist/v1","model":"house-coder","models":[{"id":"house-coder"}]}`)
	if w.Code != http.StatusOK {
		t.Fatalf("add a gateway without a list: %d %s", w.Code, w.Body.String())
	}
	if err := json.Unmarshal(w.Body.Bytes(), &roster); err != nil || len(roster.Accounts) != 2 {
		t.Fatalf("roster: %v %s", err, w.Body.String())
	}
	house := modelsOf(post("/api/agent-clis/pi/models", `{"account_id":"`+roster.Accounts[1].ID+`"}`))
	if house.Error == "" || len(house.Models) != 1 || house.Models[0].ID != "house-coder" || !house.Models[0].Unlisted || len(house.Selected) != 1 {
		t.Fatalf("a gateway without a list: %+v", house)
	}
	if w := post("/api/agent-clis/pi/models", `{"api_key":"sk-wrong","env_var":"OPENAI_API_KEY","base_url":"`+vendor.URL+`/v1"}`); w.Code != http.StatusConflict || !strings.Contains(w.Body.String(), "HTTP 401") {
		t.Fatalf("refused key: %d %s", w.Code, w.Body.String())
	}
	if w := post("/api/agent-clis/claude/models", `{"api_key":"x"}`); w.Code != http.StatusConflict {
		t.Fatalf("claude models: %d %s", w.Code, w.Body.String())
	}
	disk, err := os.ReadFile(filepath.Join(s.profile, "agent-accounts.json"))
	if err != nil || strings.Contains(string(disk), key) || !regexp.MustCompile(`"model_count":\s*2`).Match(disk) {
		t.Fatalf("roster on disk: %v %s", err, disk)
	}
}
