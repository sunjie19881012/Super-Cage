package workbench

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/google/uuid"
	"github.com/sylvinus/agent-vm/internal/host"
)

const bridgeSocketName = "bridge.sock"
const bridgeOriginPath = "/api/bridge/origin"
const bridgeNativeWorkspace = "bridge-native-mcp-workspace"
const bridgeAutoSession = "bridge-auto-session"
const bridgeWorkspaceMCPFile = "bridge-workspace-mcp.json"
const bridgeWorkspaceMCPLimit = 32 << 10

var bridgeMCPName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`)

//go:embed bridge_mcp_relay.py
var bridgeNativeMCPRelay string

type bridgeCredential struct {
	ID     string `json:"id"`
	Secret string `json:"secret"`
	Socket string `json:"socket"`
}

type bridgeGrant struct {
	ID      string `json:"-"`
	Project string `json:"project"`
	Digest  string `json:"digest"`
}

type bridgeAccessState struct {
	mu     sync.Mutex
	socket string
	leases map[string]context.Context
	cancel map[string]context.CancelFunc
}

type bridgeContextKey struct{}

func bridgeScope(ctx context.Context) (bridgeGrant, bool) {
	if ctx == nil {
		return bridgeGrant{}, false
	}
	grant, ok := ctx.Value(bridgeContextKey{}).(bridgeGrant)
	return grant, ok
}

func bridgeOwns(record *mobileRecord, grant bridgeGrant) bool {
	return record != nil && record.Workspace == grant.Project && record.BridgeOwner == grant.ID &&
		record.PermissionMode == "manual" && !record.codex() && !record.Deleted && !record.Archived && !record.Deleting
}

func bridgeDigest(secret string) string {
	digest := sha256.Sum256([]byte(secret))
	return hex.EncodeToString(digest[:])
}

// A receipt proves which authorized terminal launched the MCP. The bridge
// credential by itself may act on several sessions in the same project.
func bridgeOrigin(grant bridgeGrant, session, connection string) string {
	mac := hmac.New(sha256.New, []byte(grant.Digest))
	_, _ = mac.Write([]byte("cage-bridge-origin/v1\x00" + grant.ID + "\x00" + session + "\x00" + connection))
	return session + "." + connection + "." + hex.EncodeToString(mac.Sum(nil))
}

func (s *Server) bridgeLaunchOrigin(record *mobileRecord) string {
	if record.BridgeOwner == "" || !s.bridgeSupported() {
		return ""
	}
	grants, err := s.bridgeRegistry()
	grant, ok := grants[record.BridgeOwner]
	grant.ID = record.BridgeOwner
	if err != nil || !ok || !bridgeOwns(record, grant) {
		return ""
	}
	return bridgeOrigin(grant, record.ID, record.Connection)
}

// The owner can opt an existing, explicitly bound session into Auto.
// Bridge-created sessions keep the permission mode assigned at creation.
func (s *Server) bridgeAutoEnabled(record *mobileRecord) bool {
	if runtime.GOOS != "linux" || record.BridgeManaged || record.BridgeOwner == "" || !mobileID(record.ID) {
		return false
	}
	if record.BridgeAuto {
		return true
	}
	// Keep the original opt-in working for profiles that already use it.
	path := filepath.Join(s.profile, bridgeAutoSession)
	if host.CheckPrivateFile(path) != nil {
		return false
	}
	file, err := os.Open(path)
	if err != nil {
		return false
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, 38))
	return err == nil && strings.TrimSuffix(string(data), "\n") == record.ID
}

// The controller owner registers each project that can use the WSL stdio relay.
func (s *Server) bridgeNativeMCP(workspace, origin string) map[string]any {
	if origin == "" || !slices.Contains(s.bridgeNativeMCPWorkspaces(), workspace) {
		return nil
	}
	return map[string]any{
		"command": "/usr/bin/python3",
		"args": []string{"-I", "-u", "-c", bridgeNativeMCPRelay, "/usr/bin/ssh", "-T",
			"-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
			"-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
			"wsl", `exec "$HOME/.local/bin/agent-native-bridge-mcp-origin"`},
		"env": map[string]string{"CAGE_BRIDGE_ORIGIN": origin},
	}
}

func (s *Server) bridgeNativeMCPWorkspaces() []string {
	if !s.bridgeSupported() {
		return nil
	}
	file := filepath.Join(s.profile, bridgeNativeWorkspace)
	if host.CheckPrivateFile(file) != nil {
		return nil
	}
	allowed, err := os.ReadFile(file)
	if err != nil {
		return nil
	}
	var workspaces []string
	for _, workspace := range strings.Split(string(allowed), "\n") {
		workspace = strings.TrimSuffix(workspace, "\r")
		if filepath.IsAbs(workspace) {
			workspaces = append(workspaces, filepath.Clean(workspace))
		}
	}
	slices.Sort(workspaces)
	return slices.Compact(workspaces)
}

func (s *Server) bridgeLaunchMCP(workspace, origin string) map[string]any {
	native := s.bridgeNativeMCP(workspace, origin)
	if native == nil {
		return nil
	}
	servers := map[string]any{"native-bridge": native}
	file, err := os.Open(filepath.Join(workspace, ".mcp.json"))
	legacy := errors.Is(err, os.ErrNotExist)
	if legacy {
		path := filepath.Join(s.profile, bridgeWorkspaceMCPFile)
		if host.CheckPrivateFile(path) != nil {
			return servers
		}
		file, err = os.Open(path)
	}
	if err != nil {
		return servers
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, bridgeWorkspaceMCPLimit+1))
	if err != nil || len(data) > bridgeWorkspaceMCPLimit {
		return servers
	}
	var manifest struct {
		Workspace string                     `json:"workspace"`
		Servers   map[string]json.RawMessage `json:"mcpServers"`
	}
	if json.Unmarshal(data, &manifest) != nil || (legacy && manifest.Workspace != workspace) {
		return servers
	}
	for name, config := range manifest.Servers {
		if !bridgeMCPName.MatchString(name) || validCLIUUID(name) ||
			strings.EqualFold(strings.ReplaceAll(name, "_", "-"), "native-bridge") {
			continue
		}
		var entry struct {
			Type    string `json:"type"`
			URL     string `json:"url"`
			Command string `json:"command"`
		}
		if json.Unmarshal(config, &entry) != nil {
			continue
		}
		switch entry.Type {
		case "http", "sse":
			endpoint, err := url.Parse(entry.URL)
			if err != nil || (endpoint.Scheme != "https" && endpoint.Scheme != "http") || endpoint.Hostname() == "" {
				continue
			}
		case "", "stdio":
			if strings.TrimSpace(entry.Command) == "" {
				continue
			}
		default:
			continue
		}
		servers[name] = config
	}
	return servers
}

func (s *Server) verifyBridgeOrigin(w http.ResponseWriter, r *http.Request) {
	var input struct {
		Proof string `json:"proof"`
	}
	if !readJSON(w, r, &input, 1024) {
		return
	}
	grant, _ := bridgeScope(r.Context())
	parts := strings.Split(input.Proof, ".")
	if len(parts) != 3 || !mobileID(parts[0]) || !mobileID(parts[1]) || !proofSecret.MatchString(parts[2]) ||
		!hmac.Equal([]byte(input.Proof), []byte(bridgeOrigin(grant, parts[0], parts[1]))) {
		http.Error(w, "Cage 发起会话凭证无效", http.StatusForbidden)
		return
	}
	s.mobileCLI.mu.Lock()
	record, err := s.mobileCLI.record(s.profile, parts[0])
	valid := err == nil && bridgeOwns(record, grant) && record.Connection == parts[1] && record.TerminalRunning && !record.TerminalClosed
	s.mobileCLI.mu.Unlock()
	if !valid || r.Context().Err() != nil {
		http.Error(w, "Cage 发起会话当前无桥接授权", http.StatusForbidden)
		return
	}
	jsonReply(w, map[string]string{"session_id": parts[0], "workspace": grant.Project})
}

func (s *Server) bridgeRegistry() (map[string]bridgeGrant, error) {
	grants := map[string]bridgeGrant{}
	path := filepath.Join(s.profile, "bridge-credentials.json")
	if err := host.CheckPrivateFile(path); err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return grants, nil
		}
		return nil, err
	}
	body, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(body, &grants); err != nil || grants == nil {
		return nil, errors.New("桥接凭据文件无效")
	}
	return grants, nil
}

func (s *Server) startBridgeListener() (func(), error) {
	path := filepath.Join(s.profile, bridgeSocketName)
	if info, err := os.Lstat(path); err == nil {
		if info.Mode()&os.ModeSocket == 0 || info.Mode().Perm()&0077 != 0 {
			return nil, errors.New("桥接 socket 路径已占用")
		}
		conn, err := net.DialTimeout("unix", path, time.Second)
		if err == nil {
			conn.Close()
			return nil, errors.New("桥接 socket 正在使用")
		}
		if !errors.Is(err, syscall.ECONNREFUSED) {
			return nil, err
		}
		if err := os.Remove(path); err != nil {
			return nil, err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	l, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(path, 0600); err != nil {
		l.Close()
		return nil, err
	}
	s.bridge.socket = path
	server := &http.Server{Handler: s.bridgeHandler(), ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 8 << 10}
	go func() { _ = server.Serve(l) }()
	return func() { _ = server.Close() }, nil
}

func (s *Server) bridgeAdmin(w http.ResponseWriter, r *http.Request) {
	if s.bridge.socket == "" || !s.hasTrustedView(r) {
		http.Error(w, "需要已解锁的本机 Cage 控制器", http.StatusForbidden)
		return
	}
	var input struct {
		Project string `json:"project"`
		Session string `json:"session_id"`
	}
	if r.Method == http.MethodPost && !readJSON(w, r, &input, 8<<10) {
		return
	}
	s.bridge.mu.Lock()
	defer s.bridge.mu.Unlock()
	if r.Context().Err() != nil {
		return
	}
	grants, err := s.bridgeRegistry()
	if err != nil {
		requestError(w, err)
		return
	}
	id := r.PathValue("id")
	registry := filepath.Join(s.profile, "bridge-credentials.json")
	if id == "" {
		project, err := s.projectWorkspace(input.Project)
		if err != nil || len(grants) >= 64 {
			http.Error(w, "项目未授权或桥接凭据已达上限", http.StatusBadRequest)
			return
		}
		secret := randomToken()
		id = uuid.NewString()
		grants[id] = bridgeGrant{Project: project, Digest: bridgeDigest(secret)}
		if err := writePrivate(registry, grants); err != nil {
			requestError(w, err)
			return
		}
		jsonReply(w, bridgeCredential{ID: id, Secret: secret, Socket: s.bridge.socket})
		return
	}
	grant, ok := grants[id]
	if !ok {
		http.NotFound(w, r)
		return
	}
	if r.Method == http.MethodDelete {
		delete(grants, id)
		if err := writePrivate(registry, grants); err != nil {
			requestError(w, err)
			return
		}
		if cancel := s.bridge.cancel[id]; cancel != nil {
			cancel()
		}
		delete(s.bridge.leases, id)
		delete(s.bridge.cancel, id)
		jsonReply(w, map[string]bool{"revoked": true})
		return
	}
	grant.ID = id
	if err := s.bindBridgeSession(r.Context(), grant, input.Session, grants, false); err != nil {
		requestError(w, err)
		return
	}
	jsonReply(w, map[string]bool{"bound": true})
}

// Explicit binding must be done by the owner before opening a replacement
// terminal. A live personal terminal is never switched over in place.
func (s *Server) bindBridgeSession(ctx context.Context, grant bridgeGrant, id string, grants map[string]bridgeGrant, auto bool) error {
	if !s.op.TryLock() {
		return errTerminalBusy
	}
	defer s.op.Unlock()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if auto {
		s.account.mu.Lock()
		defer s.account.mu.Unlock()
		if !s.mobileAuthorized(ctx) {
			return errMobileLocked
		}
	}
	m := &s.mobileCLI
	m.mu.Lock()
	defer m.mu.Unlock()
	record, err := m.record(s.profile, id)
	if err != nil {
		return err
	}
	if bridgeOwns(record, grant) && (!auto || record.BridgeAuto && !record.BridgeManaged) {
		return nil
	}
	_, previousGrantActive := grants[record.BridgeOwner]
	closed := record.TerminalClosed
	if auto && !closed {
		terminal := s.boundTerminal(record)
		closed = terminal != nil && !terminal.ownsConversation()
	}
	if record.Workspace != grant.Project || previousGrantActive && record.BridgeOwner != grant.ID || !record.Terminal || record.codex() || record.BridgeManaged ||
		record.Deleted || record.Archived || record.Deleting || !closed || record.TerminalRunning ||
		(record.TerminalApplication != "" && record.TerminalApplication != "cage") || record.Switch != nil ||
		(record.Launcher != "" && record.Launcher != "claude") {
		return errors.New("请先退出这条 Cage Claude 会话中的 Claude Code，再接续原会话并启用回推")
	}
	record.BridgeOwner, record.PermissionMode = grant.ID, "manual"
	record.BridgeAuto = record.BridgeAuto || auto
	record.BridgeReady = nil
	record.changed()
	if err := writePrivate(mobileRecordPath(s.profile, id), record); err != nil {
		return err
	}
	if m.catalog != nil {
		m.catalog[id] = record.summary()
	}
	return nil
}

func (s *Server) authenticateBridge(value string) (bridgeGrant, context.Context, bool) {
	id, secret, valid := strings.Cut(strings.TrimPrefix(value, "Bearer "), ".")
	if !strings.HasPrefix(value, "Bearer ") || !valid || !mobileID(id) || !proofSecret.MatchString(secret) {
		return bridgeGrant{}, nil, false
	}
	s.bridge.mu.Lock()
	defer s.bridge.mu.Unlock()
	grants, err := s.bridgeRegistry()
	grant, ok := grants[id]
	if err != nil || !ok || !hmac.Equal([]byte(grant.Digest), []byte(bridgeDigest(secret))) {
		return bridgeGrant{}, nil, false
	}
	grant.ID = id
	if s.bridge.leases == nil {
		s.bridge.leases = map[string]context.Context{}
		s.bridge.cancel = map[string]context.CancelFunc{}
	}
	if s.bridge.leases[id] == nil {
		s.bridge.leases[id], s.bridge.cancel[id] = context.WithCancel(context.Background())
	}
	return grant, s.bridge.leases[id], true
}

func (s *Server) bridgeHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/mobile/cli/sessions", s.bridgeSessions)
	mux.HandleFunc("GET /api/mobile/cli/sessions/{id}", s.bridgeSession)
	mux.HandleFunc("GET /api/bridge/models", s.bridgeModels)
	mux.HandleFunc("GET /api/bridge/quota", s.bridgeQuota)
	mux.HandleFunc("POST "+bridgeOriginPath, s.verifyBridgeOrigin)
	mux.HandleFunc("POST /api/mobile/cli/sessions", s.mobileNewSession)
	mux.HandleFunc("POST /api/mobile/cli/sessions/{id}/messages", s.mobileMessage)
	mux.HandleFunc("POST /api/mobile/cli/sessions/{id}/stop", s.mobileStop)
	mux.HandleFunc("POST /api/mobile/cli/sessions/{id}/open", s.mobileOpenTerminal)
	mux.HandleFunc("POST /api/mobile/cli/sessions/{id}/show-discussion", s.showDiscussion)
	mux.HandleFunc("POST /api/mobile/cli/sessions/{id}/archive-discussion", s.archiveDiscussion)
	mux.HandleFunc("POST /api/cli/sessions/{id}/open", s.mobileOpenTerminal)

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		_, pattern := mux.Handler(r)
		if pattern == "" || r.URL.RawPath != "" || !agentPlainPath(r.URL.Path) || r.Header.Get("Upgrade") != "" {
			http.Error(w, "桥接凭据无权调用此接口", http.StatusForbidden)
			return
		}
		grant, lease, ok := s.authenticateBridge(r.Header.Get("Authorization"))
		if !ok {
			http.Error(w, "桥接凭据无效或已撤销", http.StatusUnauthorized)
			return
		}
		epoch, unlocked := s.account.access()
		if !unlocked {
			http.Error(w, errMobileLocked.Error(), http.StatusLocked)
			return
		}
		if project, err := s.projectWorkspace(grant.Project); err != nil || project != grant.Project {
			http.Error(w, "桥接项目已不可用", http.StatusForbidden)
			return
		}
		ctx, finish, err := s.beginActivity(r.Context())
		if err != nil {
			http.Error(w, "Cage 正在停止", http.StatusServiceUnavailable)
			return
		}
		defer finish()
		ctx, cancel := context.WithCancel(ctx)
		defer cancel()
		stopAccount, stopLease := context.AfterFunc(epoch, cancel), context.AfterFunc(lease, cancel)
		defer stopAccount()
		defer stopLease()
		if epoch.Err() != nil || lease.Err() != nil || ctx.Err() != nil {
			http.Error(w, "桥接授权已结束", http.StatusForbidden)
			return
		}
		if err := s.requireStorageReady(); err != nil {
			http.Error(w, err.Error(), http.StatusConflict)
			return
		}
		ctx = context.WithValue(ctx, accountEpochKey{}, epoch)
		ctx = context.WithValue(ctx, bridgeContextKey{}, grant)
		mux.ServeHTTP(w, r.WithContext(ctx))
	})
}

func (s *Server) showDiscussion(w http.ResponseWriter, r *http.Request) {
	s.updateDiscussionVisibility(w, r, "")
}

// 收起讨论时释放专用终端，保留历史和转到日常会话的入口。
func (s *Server) archiveDiscussion(w http.ResponseWriter, r *http.Request) {
	var input struct {
		TurnID string `json:"turn_id"`
	}
	if !readJSON(w, r, &input, 1024) {
		return
	}
	if input.TurnID == "" {
		http.Error(w, "缺少最后一轮编号", http.StatusBadRequest)
		return
	}
	s.op.Lock()
	defer s.op.Unlock()
	s.conversationMu.Lock()
	defer s.conversationMu.Unlock()
	s.updateDiscussionVisibility(w, r, input.TurnID)
}

func (s *Server) updateDiscussionVisibility(w http.ResponseWriter, r *http.Request, turnID string) {
	grant, ok := bridgeScope(r.Context())
	m := &s.mobileCLI
	var release string
	m.mu.Lock()
	defer func() {
		m.mu.Unlock()
		// 等待终端退出时，最后一次状态同步仍可能需要会话锁。
		if release != "" {
			s.terminals.remove(release)
		}
	}()
	record, err := m.record(s.profile, r.PathValue("id"))
	if !ok || err != nil || !bridgeOwns(record, grant) || !record.BridgeManaged || !record.Discussion || r.Context().Err() != nil {
		http.Error(w, "仅可调整本项目已授权的讨论专用会话", http.StatusForbidden)
		return
	}
	if turnID != "" {
		n := len(record.Turns)
		if record.DiscussionVisible || record.Pinned || record.CustomTitle != "" || record.Active ||
			m.active[record.ID] != nil || record.runningTasks() != 0 ||
			(record.Switch != nil && record.Switch.Phase != "completed") ||
			(record.TerminalApplication != "" && record.TerminalApplication != "cage") ||
			record.Deleted || record.Deleting || record.Archived || n == 0 || record.Turns[n-1].ID != turnID ||
			record.Turns[n-1].Status != "completed" || record.Turns[n-1].Approval != nil {
			http.Error(w, "会话已变更或仍在使用，保留原位置", http.StatusConflict)
			return
		}
		if terminal := s.terminals.get(record.TerminalID); terminal != nil {
			terminal.mu.Lock()
			owned := terminal.sharedID == record.ID
			terminal.mu.Unlock()
			if !owned {
				http.Error(w, "终端已切换会话，保留原位置", http.StatusConflict)
				return
			}
		}
	}
	if !record.DiscussionVisible && (turnID == "" || record.DiscussionTitle != "" || !record.TerminalClosed || record.TerminalRunning) {
		next := *record
		next.DiscussionVisible = turnID == ""
		next.DiscussionTitle = ""
		if turnID != "" {
			next.TerminalClosed = true
			next.TerminalRunning = false
		}
		next.changed()
		if err := writePrivate(mobileRecordPath(s.profile, next.ID), &next); err != nil {
			requestError(w, err)
			return
		}
		*record = next
		if m.catalog != nil {
			m.catalog[next.ID] = record.summary()
		}
	}
	if turnID != "" {
		release = record.TerminalID
	}
	jsonReply(w, record.summary())
}

func (s *Server) bridgeSessions(w http.ResponseWriter, r *http.Request) {
	grant, _ := bridgeScope(r.Context())
	sessions, err := s.bridgeSessionSummaries(grant)
	if err != nil {
		requestError(w, err)
		return
	}
	jsonReply(w, map[string]any{"sessions": sessions})
}

func (s *Server) bridgeSessionSummaries(grant bridgeGrant) ([]mobileSummary, error) {
	list, err := s.mobileCLI.summaries(s.profile, map[string]bool{grant.Project: true}, false)
	if err != nil {
		return nil, err
	}
	sessions := make([]mobileSummary, 0, len(list))
	for _, item := range list {
		if grant.ID != "" && item.bridgeOwner == grant.ID {
			sessions = append(sessions, item)
		}
	}
	return sessions, nil
}

func (s *Server) bridgeSession(w http.ResponseWriter, r *http.Request) {
	if view, ok := s.authorizedMobileSession(w, r); ok {
		mobileSessionReply(w, r, view)
	}
}

// A catalog is only a list of choices. Do not reserve an account or change scheduling.
func (s *Server) bridgeModels(w http.ResponseWriter, r *http.Request) {
	grant, _ := bridgeScope(r.Context())
	sessions, err := s.bridgeSessionSummaries(grant)
	if err != nil {
		requestError(w, err)
		return
	}
	s.claudeAccounts.mu.Lock()
	list, err := s.loadClaudeAccounts()
	s.claudeAccounts.mu.Unlock()
	if err != nil {
		requestError(w, err)
		return
	}
	for _, session := range sessions {
		account := list.find(session.AccountID)
		if account == nil || !account.Enabled || account.Status != "ready" || !validClaudeGuestID(account.guestID()) || s.windowsGuest != nil {
			continue
		}
		ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
		defer cancel()
		hash := claudeIdentityHash(account.Email, account.Organization)
		data, err := s.guest(ctx, "exec /usr/local/bin/cage-claude-account models "+account.guestID()+" "+hash)
		var catalog struct {
			Models []struct {
				ID      string   `json:"id"`
				Label   string   `json:"label"`
				Efforts []string `json:"efforts"`
			} `json:"models"`
		}
		if err == nil && len(data) <= 64<<10 && json.Unmarshal(data, &catalog) == nil {
			jsonReply(w, catalog)
			return
		}
		break
	}
	jsonReply(w, map[string]any{"models": []string{}})
}

func (s *Server) bridgeQuota(w http.ResponseWriter, r *http.Request) {
	grant, _ := bridgeScope(r.Context())
	sessions, err := s.bridgeSessionSummaries(grant)
	if err != nil {
		requestError(w, err)
		return
	}
	accounts := make(map[string]bool, len(sessions))
	for _, session := range sessions {
		accounts[session.AccountID] = true
	}
	s.claudeAccounts.mu.Lock()
	list, err := s.loadClaudeAccounts()
	s.claudeAccounts.mu.Unlock()
	if err != nil {
		requestError(w, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 4*time.Second)
	defer cancel()
	jsonReply(w, map[string]any{"accounts": bridgeClaudeQuotas(ctx, list, accounts, time.Now(), s.readClaudeGuestQuotas)})
}

type bridgeClaudeQuotaView struct {
	ID    string       `json:"account_id"`
	Quota *claudeQuota `json:"quota"`
}

func bridgeClaudeQuotas(ctx context.Context, list claudeAccountList, accounts map[string]bool, now time.Time,
	read func(context.Context, []string) (map[string]claudeGuestQuota, error),
) []bridgeClaudeQuotaView {
	var ids []string
	for _, account := range list.Accounts {
		if accounts[account.ID] && account.Enabled && account.Status == "ready" {
			ids = append(ids, account.guestID())
		}
	}
	readings, _ := read(ctx, ids)
	result := []bridgeClaudeQuotaView{}
	for _, account := range list.Accounts {
		if !accounts[account.ID] || !account.Enabled || account.Status != "ready" {
			continue
		}
		// Status-line readings stay in the guest until another feature refreshes the account list.
		// Merge only the matching account's cached reading into this response.
		if reading, ok := readings[account.guestID()]; ok && reading.Identity == claudeIdentityHash(account.Email, account.Organization) {
			account.mergeQuota(&reading.claudeQuota, now)
		}
		if account.Quota != nil {
			result = append(result, bridgeClaudeQuotaView{account.ID, account.Quota})
		}
	}
	return result
}

func mobileSessionReply(w http.ResponseWriter, r *http.Request, view mobileSession) {
	if _, ok := bridgeScope(r.Context()); ok {
		view.Turns = append([]mobileTurn{}, view.Turns...)
		for i := range view.Turns {
			if approval := view.Turns[i].Approval; approval != nil {
				view.Turns[i].Approval = &mobileApproval{Tool: approval.Tool, Preview: approval.Preview}
			}
		}
		view.CanSend = view.BridgeReady
	}
	jsonReply(w, view)
}

func (s *Server) bridgeSupported() bool {
	return runtime.GOOS == "linux" && !s.desktopEntry && !s.clientOnly && s.macosGuest == nil && s.windowsGuest == nil
}
