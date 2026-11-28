package workbench

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/sylvinus/agent-vm/internal/agentcatalog"
	"github.com/sylvinus/agent-vm/internal/cage"
	"github.com/sylvinus/agent-vm/internal/modellimits"
)

// An API key account's models. The guest asks the vendor for its list when
// the user asks (list-models: the key never leaves the guest), this side
// fills in what the list leaves out (internal/modellimits, magpie's rules),
// and the models the user picks go back to the guest, which writes them into
// the CLI's own config in the account's directory (apply-models). Nothing of
// this runs unless the accounts page asks.

const (
	// agentModelsTimeout covers the guest's 18 s for every URL it tries,
	// name lookups included (agent-runtime MODEL_LIST_DEADLINE), and the hop
	// to it.
	agentModelsTimeout = 25 * time.Second
	agentModelPicksMax = 256
	agentModelFactMax  = 10_000_000
	agentMutationLimit = 256 << 10
)

var agentModelProtocols = []string{"openai", "anthropic", "gemini"}

type agentModelRequest struct {
	AccountID string `json:"account_id"`
	APIKey    string `json:"api_key"`
	BaseURL   string `json:"base_url"`
	EnvVar    string `json:"env_var"`
	// Protocol is the list format: "" or auto infers it from the address;
	// left out, a saved account's own choice stands.
	Protocol *string `json:"protocol"`
	Refresh  bool    `json:"refresh"`
}

// agentListedModel is one row of list-models: what the vendor's list said,
// 0 and null where it said nothing.
type agentListedModel struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Context   int    `json:"context"`
	Output    int    `json:"output"`
	Reasoning *bool  `json:"reasoning"`
	Images    *bool  `json:"images"`
}

// agentModelSource says where each of a model's facts came from: upstream
// (the vendor's list), catalog (models.dev) or name (a window in its id).
type agentModelSource struct {
	ContextWindow string `json:"context_window,omitempty"`
	MaxTokens     string `json:"max_tokens,omitempty"`
	Reasoning     string `json:"reasoning,omitempty"`
	Images        string `json:"images,omitempty"`
}

// agentModel is a model as the accounts page shows it and the guest keeps it.
type agentModel struct {
	ID            string            `json:"id"`
	Name          string            `json:"name"`
	ContextWindow int               `json:"context_window"`
	MaxTokens     int               `json:"max_tokens"`
	Reasoning     bool              `json:"reasoning"`
	Images        bool              `json:"images"`
	Source        *agentModelSource `json:"source,omitempty"`
	Unlisted      bool              `json:"unlisted,omitempty"` // picked earlier, not in the list now
}

// agentModelPick is a model the user picked. Facts left out (0, null) are
// filled in as for a listed model; ones sent are kept, except a window under
// 2048 tokens, which modellimits.Resolve takes for none and fills in.
type agentModelPick struct {
	ID            string `json:"id"`
	Name          string `json:"name"`
	ContextWindow int    `json:"context_window"`
	MaxTokens     int    `json:"max_tokens"`
	Reasoning     *bool  `json:"reasoning"`
	Images        *bool  `json:"images"`
}

type agentModelList struct {
	Models       []agentModel `json:"models"`
	Selected     []string     `json:"selected"`
	DefaultModel string       `json:"default_model"`
	Protocol     string       `json:"protocol"`
	ListURL      string       `json:"list_url"`
	FetchedAt    int64        `json:"fetched_at"`
	Cached       bool         `json:"cached"`
	FetchMS      int64        `json:"fetch_ms"`
	Bytes        int64        `json:"bytes"`
	// Error is why a saved account's list could not be had; its picks are
	// still in Models (unlisted), so a gateway with no list keeps them.
	Error string `json:"error,omitempty"`
	// BaseURL is the base a CLI is given when it differs from the one typed:
	// a base with no version whose list answered only under its /v1.
	BaseURL string `json:"base_url,omitempty"`
}

func resolvedAgentModel(id, name string, up modellimits.Upstream) agentModel {
	r := modellimits.Resolve(id, up)
	if name == "" {
		name = id
	}
	return agentModel{
		ID: id, Name: name, ContextWindow: r.Window, MaxTokens: r.Output, Reasoning: r.Reasoning, Images: r.Images,
		Source: &agentModelSource{ContextWindow: r.WindowSource, MaxTokens: r.OutputSource, Reasoning: r.ReasoningSource, Images: r.ImagesSource},
	}
}

func agentModelProtocol(raw string) (string, error) {
	p := strings.TrimSpace(raw)
	if p == "" || p == "auto" {
		return "", nil
	}
	if !slices.Contains(agentModelProtocols, p) {
		return "", errors.New("接口类型须为 auto、openai、anthropic 或 gemini")
	}
	return p, nil
}

// validAgentModelText is the rule for a model id or name, the same in the
// guest (agent-runtime _model_text_ok) and on the page (typedModel): at
// most 128 bytes of UTF-8 and no control character, C0, DEL and C1 alike.
func validAgentModelText(s string) bool {
	return len(s) <= 128 && utf8.ValidString(s) && strings.IndexFunc(s, unicode.IsControl) < 0
}

// agentModelLabel names a model in an error line: quoted, escaped, clipped.
func agentModelLabel(id string) string {
	if len(id) > 60 {
		cut := 60
		for cut > 0 && !utf8.RuneStart(id[cut]) {
			cut--
		}
		id = id[:cut] + "…"
	}
	return strconv.Quote(id)
}

// cleanAgentModelName is a listed name as a pick may carry it: one line, no
// control characters, at most 128 bytes cut at a character.
func cleanAgentModelName(name string) string {
	name = strings.Join(strings.Fields(strings.Map(func(r rune) rune {
		if unicode.IsControl(r) || r == utf8.RuneError {
			return ' '
		}
		return r
	}, name)), " ")
	for len(name) > 128 {
		_, size := utf8.DecodeLastRuneInString(name)
		name = name[:len(name)-size]
	}
	return strings.TrimSpace(name)
}

// agentModelsLoopback reports whether a base URL is the guest itself, which
// a closed egress gate does not stop.
func agentModelsLoopback(base string) bool {
	u, err := url.Parse(strings.TrimSpace(base))
	if err != nil {
		return false
	}
	switch strings.ToLower(u.Hostname()) {
	case "127.0.0.1", "localhost", "::1":
		return true
	}
	return false
}

// agentModelsOffline reports that the guest's way out is known to be shut:
// the network is paused, or the egress gate last said closed.
func (s *Server) agentModelsOffline() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.networkPaused || s.safety.Gate != nil && s.safety.Gate.Mode == cage.GateClosed
}

// agentModelSelection checks the user's picks and default model, and fills
// in each pick's facts. The default is one of the picks (the first when none
// is named); with no picks, a default typed by hand is kept as it was.
func agentModelSelection(raw []agentModelPick, model string) ([]agentModel, string, error) {
	if len(raw) > agentModelPicksMax {
		return nil, "", fmt.Errorf("最多选择 %d 个模型", agentModelPicksMax)
	}
	picks := make([]agentModel, 0, len(raw))
	seen := map[string]bool{}
	for _, p := range raw {
		id, name := strings.TrimSpace(p.ID), strings.Join(strings.Fields(p.Name), " ")
		if id == "" {
			return nil, "", errors.New("模型 ID 不能为空")
		}
		if !validAgentModelText(id) || !validAgentModelText(name) {
			return nil, "", fmt.Errorf("模型 %s 的 ID 或名称无效：最多 128 字节，不能含控制字符", agentModelLabel(id))
		}
		if p.ContextWindow < 0 || p.ContextWindow > agentModelFactMax || p.MaxTokens < 0 || p.MaxTokens > agentModelFactMax {
			return nil, "", errors.New("上下文窗口和最大输出须在 0 到 10000000 之间")
		}
		if seen[id] {
			continue
		}
		seen[id] = true
		m := resolvedAgentModel(id, name, modellimits.Upstream{Context: p.ContextWindow, Output: p.MaxTokens, Reasoning: p.Reasoning, Images: p.Images})
		m.Source = nil
		picks = append(picks, m)
	}
	model = strings.TrimSpace(model)
	if !validAgentModelText(model) {
		return nil, "", fmt.Errorf("默认模型 %s 无效：最多 128 字节，不能含控制字符", agentModelLabel(model))
	}
	if len(picks) > 0 {
		if model == "" {
			model = picks[0].ID
		}
		if !seen[model] {
			return nil, "", errors.New("默认模型必须是已选的模型之一")
		}
	}
	return picks, model, nil
}

// agentAPIKeyGuestID is the guest profile of an API key account of agentID.
func (s *Server) agentAPIKeyGuestID(agentID, id string) (string, error) {
	if !validClaudeID(id) {
		return "", errors.New("账号 ID 无效")
	}
	s.agentCLIs.mu.Lock()
	defer s.agentCLIs.mu.Unlock()
	pools, err := s.loadAgentPoolsLocked()
	if err != nil {
		return "", err
	}
	var a *agentAccount
	if pool := pools[agentID]; pool != nil {
		a = pool.find(id)
	}
	if a == nil {
		return "", errors.New("未找到该账号")
	}
	if a.Source != "api_key" || a.guestID() == "default" {
		return "", errors.New("只有 API Key 账号可以选择模型")
	}
	return a.guestID(), nil
}

func (s *Server) listAgentModelsHTTP(w http.ResponseWriter, r *http.Request) {
	spec, _, ok := s.lookupAgentSpec(strings.TrimSpace(r.PathValue("id")))
	if !ok {
		http.Error(w, "未找到指定的 Agent CLI", http.StatusNotFound)
		return
	}
	var in agentModelRequest
	if !readJSON(w, r, &in) {
		return
	}
	list, err := s.listAgentModels(r.Context(), spec, in)
	if err != nil {
		http.Error(w, err.Error(), http.StatusConflict)
		return
	}
	jsonReply(w, list)
}

func (s *Server) listAgentModels(parent context.Context, spec agentcatalog.AgentSpec, in agentModelRequest) (agentModelList, error) {
	if spec.ID == "claude" || !spec.SupportsAuth("api_key") {
		return agentModelList{}, fmt.Errorf("%s 不支持 API Key 认证模式", spec.Name)
	}
	payload := map[string]any{"spec": spec, "refresh": in.Refresh}
	if in.Protocol != nil {
		protocol, err := agentModelProtocol(*in.Protocol)
		if err != nil {
			return agentModelList{}, err
		}
		if protocol == "" {
			protocol = "auto" // asked for: the address decides, not the saved choice
		}
		payload["protocol"] = protocol
	}
	offline := s.agentModelsOffline()
	if in.AccountID != "" {
		guestID, err := s.agentAPIKeyGuestID(spec.ID, in.AccountID)
		if err != nil {
			return agentModelList{}, err
		}
		payload["account_id"] = guestID
		// The guest answers from its cache, or with the account's picks and
		// why there is no list, so the picker never loses them.
		payload["network_paused"] = offline
	} else {
		key := strings.TrimSpace(in.APIKey)
		if key == "" {
			return agentModelList{}, errors.New("请输入有效的 API Key")
		}
		base := strings.TrimSpace(in.BaseURL)
		if offline && !agentModelsLoopback(base) {
			return agentModelList{}, errors.New("外网未放行，无法获取模型列表")
		}
		payload["api_key"], payload["base_url"], payload["env_var"] = key, base, strings.TrimSpace(in.EnvVar)
	}
	if !s.vmRunning() && s.agentCLIs.runtimeHook == nil {
		return agentModelList{}, errors.New("请先启动 Cage 环境后再获取模型列表")
	}
	ctx, cancel := context.WithTimeout(parent, agentModelsTimeout)
	defer cancel()
	var out struct {
		Rows      []agentListedModel `json:"rows"`
		Picks     []agentModel       `json:"picks"`
		Model     string             `json:"model"`
		Protocol  string             `json:"protocol"`
		ListURL   string             `json:"list_url"`
		FetchedAt int64              `json:"fetched_at"`
		Cached    bool               `json:"cached"`
		FetchMS   int64              `json:"fetch_ms"`
		Bytes     int64              `json:"bytes"`
		Error     string             `json:"error"`
		BaseURL   string             `json:"base_url"`
	}
	if err := s.runAgentRuntime(ctx, "list-models", payload, &out); err != nil {
		if errors.Is(ctx.Err(), context.DeadlineExceeded) && parent.Err() == nil {
			return agentModelList{}, errors.New("获取模型列表超时，请稍后重试")
		}
		return agentModelList{}, err
	}
	list := agentModelList{
		Models: make([]agentModel, 0, len(out.Rows)+len(out.Picks)), Selected: []string{}, DefaultModel: out.Model,
		Protocol: out.Protocol, ListURL: out.ListURL, FetchedAt: out.FetchedAt, Cached: out.Cached, FetchMS: out.FetchMS, Bytes: out.Bytes,
		Error: out.Error, BaseURL: out.BaseURL,
	}
	listed := map[string]bool{}
	for _, row := range out.Rows {
		// only rows a pick can be saved from (the guest leaves the rest out too)
		if row.ID == "" || listed[row.ID] || !validAgentModelText(row.ID) {
			continue
		}
		listed[row.ID] = true
		list.Models = append(list.Models, resolvedAgentModel(row.ID, cleanAgentModelName(row.Name), modellimits.Upstream{Context: row.Context, Output: row.Output, Reasoning: row.Reasoning, Images: row.Images}))
	}
	for _, p := range out.Picks {
		list.Selected = append(list.Selected, p.ID)
		if !listed[p.ID] {
			p.Source, p.Unlisted = nil, true
			list.Models = append(list.Models, p)
		}
	}
	return list, nil
}

// setAgentAccountModels keeps the picked models of an API key account and
// has the guest write them into the CLI's config.
func (s *Server) setAgentAccountModels(ctx context.Context, spec agentcatalog.AgentSpec, in agentAccountMutation) error {
	picks, model, err := agentModelSelection(in.Models, in.Model)
	if err != nil {
		return err
	}
	protocol, err := agentModelProtocol(in.Protocol)
	if err != nil {
		return err
	}
	// Serialize with updates, removals and terminal creation, as update does.
	s.op.Lock()
	defer s.op.Unlock()
	guestID, err := s.agentAPIKeyGuestID(spec.ID, in.ID)
	if err != nil {
		return err
	}
	if !s.vmRunning() && s.agentCLIs.runtimeHook == nil {
		return errors.New("请先启动 Cage 环境后再选择模型")
	}
	apply := map[string]any{"spec": spec, "account_id": guestID, "models": picks, "model": model, "protocol": protocol}
	if base := strings.TrimSpace(in.BaseURL); base != "" {
		// the base the list answered at (agentModelList.BaseURL); the guest
		// takes only the saved one with /v1 added
		apply["base_url"] = base
	}
	var meta agentGuestSnapshot
	if err := s.runAgentRuntime(ctx, "apply-models", apply, &meta); err != nil {
		return err
	}
	s.agentCLIs.mu.Lock()
	defer s.agentCLIs.mu.Unlock()
	pools, err := s.loadAgentPoolsLocked()
	if err != nil {
		return err
	}
	next, pool := editAgentPool(pools, spec.ID)
	a := pool.find(in.ID)
	if a == nil {
		return errors.New("未找到该账号")
	}
	applySnapshotToAccount(a, meta, time.Now())
	a.Model = meta.Model
	return s.saveAgentPoolsLocked(next)
}
