package workbench

import (
	"errors"
	"net/http"
	"slices"
)

const bridgeDispatchPath = "/api/cli/dispatch-session"

// The desktop can select an already configured project grant. The account and
// same-origin session are authenticated by the workbench before this handler.
// Across SSH the browser does not own the workload's trusted launcher cookie.
func (s *Server) bridgeDispatchWindow(r *http.Request) bool {
	if s.bridge.socket == "" || r.Header.Get(agentRequestHeader) != "" {
		return false
	}
	if _, room := s.pairedDevice(r); room != nil {
		return false
	}
	return s.hasTrustedView(r) || r.Header.Get("Sec-Fetch-Site") == "same-origin"
}

func bridgeDispatchGrant(grants map[string]bridgeGrant, workspace string) (bridgeGrant, error) {
	var grant bridgeGrant
	for id, candidate := range grants {
		if candidate.Project != workspace || !mobileID(id) || !proofSecret.MatchString(candidate.Digest) {
			continue
		}
		if grant.ID != "" {
			return bridgeGrant{}, errors.New("此项目有多个桥接凭据，无法确定指挥中心使用哪一个")
		}
		grant = candidate
		grant.ID = id
	}
	if grant.ID == "" {
		return bridgeGrant{}, errors.New("此项目尚未配置指挥中心桥接凭据")
	}
	return grant, nil
}

func (s *Server) bridgeDispatchSession(w http.ResponseWriter, r *http.Request) {
	if !s.bridgeDispatchWindow(r) {
		http.Error(w, "请在已解锁的 Cage 工作台操作", http.StatusForbidden)
		return
	}
	var input struct {
		Workspace string `json:"workspace"`
		SessionID string `json:"session_id"`
		RequestID string `json:"request_id"`
	}
	if !readJSON(w, r, &input, 8<<10) {
		return
	}
	if (input.SessionID == "") == (input.RequestID == "") ||
		input.SessionID != "" && !mobileID(input.SessionID) || input.RequestID != "" && !mobileID(input.RequestID) {
		http.Error(w, "需要有效的会话编号或创建请求编号", http.StatusBadRequest)
		return
	}
	workspace, err := s.projectWorkspace(input.Workspace)
	if err != nil || !slices.Contains(s.bridgeNativeMCPWorkspaces(), workspace) {
		http.Error(w, "此项目未启用指挥中心回推", http.StatusForbidden)
		return
	}
	if input.SessionID != "" {
		r.SetPathValue("id", input.SessionID)
		view, terminal, ok := s.authorizedMobileSessionRecord(w, r)
		if !ok {
			return
		}
		if !terminal || view.Workspace != workspace || view.Provider == codexProvider || view.Archived {
			http.Error(w, "请选择此项目中未归档的 Cage Claude 会话", http.StatusConflict)
			return
		}
		// Observe the bound Claude before granting a terminated conversation.
		if _, err := s.terminalConversationView(r.Context(), view.ID); err != nil {
			requestError(w, err)
			return
		}
	}
	err = s.registerBridgeDispatch(r, workspace, input.SessionID, input.RequestID)
	if err != nil {
		terminalFailure(w, err)
		return
	}
	if input.SessionID != "" {
		// Use the same open path as history, including the checks for a still
		// running native process, a missing transcript, or an account switch.
		s.openMobileTerminal(w, r, mobileOpenRequest{})
		return
	}
	terminal, err := s.createTerminal(terminalRequest{Workspace: workspace, Kind: "claude", sharedID: input.RequestID, requestContext: r.Context()})
	if err != nil {
		terminalFailure(w, err)
		return
	}
	jsonReply(w, terminal.summary())
}

func (s *Server) registerBridgeDispatch(r *http.Request, workspace, sessionID, requestID string) error {
	s.bridge.mu.Lock()
	defer s.bridge.mu.Unlock()
	grants, err := s.bridgeRegistry()
	if err != nil {
		return err
	}
	grant, err := bridgeDispatchGrant(grants, workspace)
	if err != nil {
		return err
	}
	if sessionID != "" {
		return s.bindBridgeSession(r.Context(), grant, sessionID, grants, true)
	}
	s.mu.Lock()
	launcher := claudeTerminalCommand(s.preferences)
	s.mu.Unlock()
	if launcher != "claude" {
		return errors.New("指挥中心回推需要原生 Claude Code 启动命令 claude")
	}
	s.account.mu.Lock()
	defer s.account.mu.Unlock()
	if !s.mobileAuthorized(r.Context()) {
		return errMobileLocked
	}
	_, err = s.mobileCLI.createRecord(s.profile, workspace, requestID, "", nil, &grant, true)
	return err
}
