package workbench

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/sylvinus/agent-vm/internal/cliconversation"
	"github.com/sylvinus/agent-vm/internal/host"
)

const (
	mobilePromptLimit  = 32 << 10
	mobileReplyLimit   = 128 << 10
	mobileHistoryLimit = 448 << 10
)

type mobileSummary struct {
	Discussion        bool      `json:"discussion,omitempty"`
	DiscussionTitle   string    `json:"discussion_title,omitempty"`
	DiscussionVisible bool      `json:"discussion_visible,omitempty"`
	AccountID         string    `json:"account_id,omitempty"`
	AccountLabel      string    `json:"account_label,omitempty"`
	Generation        string    `json:"generation"`
	ID                string    `json:"id"`
	Provider          string    `json:"provider,omitempty"` // "codex"; empty for Claude Code.
	Workspace         string    `json:"workspace"`
	Title             string    `json:"title"`
	CustomTitle       string    `json:"custom_title,omitempty"`
	Pinned            bool      `json:"pinned"`
	Active            bool      `json:"active"`
	Running           bool      `json:"running"`
	ClaudeDesktop     bool      `json:"claude_desktop,omitempty"`
	MetadataSet       bool      `json:"metadata_set"`
	Deleted           bool      `json:"deleted,omitempty"`
	Archived          bool      `json:"archived,omitempty"`
	Purged            bool      `json:"purged,omitempty"`
	Deleting          bool      `json:"deleting,omitempty"`
	Revision          uint64    `json:"revision"`
	UpdatedAt         time.Time `json:"updated_at"`
	// RunningTasks counts the subagents and background tasks of a terminal
	// conversation whose CLI is live (from discovery); absent when none run.
	RunningTasks int    `json:"running_tasks,omitempty"`
	BridgeIssue  string `json:"bridge_issue,omitempty"`
	// EarlierParts counts what /clear left behind in this entry's terminal
	// (清除前的对话); absent when nothing was cleared.
	EarlierParts int `json:"earlier_parts,omitempty"`
	// Owner is who writes a Codex session's thread now: "" (nobody), "desktop"
	// (a terminal of this server), "phone" (a phone turn) or "external" (any
	// other process). Codex sessions only.
	Owner string `json:"owner,omitempty"`
	// CodexAccountID is the Codex account the session is pinned to; empty is
	// the environment's own ~/.codex login.
	CodexAccountID string `json:"codex_account_id,omitempty"`
	// placeholder marks a Codex session that never reached a thread;
	// menuPlaceholder one that the desktop's menu made (its Codex closed
	// before it made a thread, so there is nothing to show on either device).
	placeholder, menuPlaceholder bool
	bridgeOwner                  string
}
type mobileTurn struct {
	PendingRequest int                            `json:"pending_request,omitempty"`
	Model          string                         `json:"model,omitempty"`
	Effort         string                         `json:"effort,omitempty"`
	Tokens         int64                          `json:"tokens,omitempty"`
	Tools          []cliconversation.ToolActivity `json:"tools,omitempty"`
	ID             string                         `json:"id"`
	Prompt         string                         `json:"prompt"`
	Text           string                         `json:"text"`
	Status         string                         `json:"status"`
	Error          string                         `json:"error,omitempty"`
	DeniedTools    []string                       `json:"denied_tools,omitempty"`
	Truncated      bool                           `json:"truncated,omitempty"`
	Approval       *mobileApproval                `json:"approval,omitempty"`
}
type mobileApproval struct {
	ID      string          `json:"id"`
	Tool    string          `json:"tool"`
	Input   json.RawMessage `json:"input"`
	Preview bool            `json:"preview,omitempty"`
}
type mobileDecision struct {
	ctx   context.Context
	reply chan bool
}
type mobileSession struct {
	LaunchModel     string            `json:"launch_model,omitempty"`
	LaunchEffort    string            `json:"launch_effort,omitempty"`
	SwitchPolicy    string            `json:"switch_policy,omitempty"`
	AccountFailure  string            `json:"account_failure,omitempty"`
	AccountSwitch   *claudeSwitchView `json:"account_switch,omitempty"`
	mediaWorkingDir string
	// missingHistory: a view found no transcript of a conversation the entry
	// resumes (not stored, not sent).
	missingHistory string
	nativeResumeID string
	mobileSummary
	Turns                 []mobileTurn `json:"turns"`
	SingleTurn            bool         `json:"single_turn,omitempty"`
	CanSend               *bool        `json:"can_send,omitempty"`
	BridgeReady           *bool        `json:"bridge_ready,omitempty"`
	ConnectionNotice      string       `json:"connection_notice,omitempty"`
	ConnectionWaiting     bool         `json:"connection_waiting,omitempty"`
	HistoryTruncated      bool         `json:"history_truncated,omitempty"`
	AcknowledgedRequestID string       `json:"acknowledged_request_id,omitempty"`
	TerminalAvailable     bool         `json:"terminal_available,omitempty"`
	DesktopTerminalID     string       `json:"desktop_terminal_id,omitempty"`
	// Tasks holds what still runs in a terminal conversation, also when the
	// turn that started it is no longer in Turns; absent when nothing runs.
	Tasks *mobileTasks `json:"tasks,omitempty"`
}

// mobileTasks is the channel helper's running summary: Count in total and the
// newest at most 16 with their latest call.
type mobileTasks struct {
	Count   int                            `json:"count"`
	Running []cliconversation.ToolActivity `json:"running"`
}
type mobileRecord struct {
	mobileSession
	BridgeOwner      string `json:"bridge_owner,omitempty"`
	BridgeManaged    bool   `json:"bridge_managed,omitempty"`
	BridgeAuto       bool   `json:"bridge_auto,omitempty"` // Explicit Auto opt-in for this owner-launched session.
	PermissionMode   string `json:"permission_mode,omitempty"`
	DiscussionModel  string `json:"discussion_model,omitempty"`
	DiscussionEffort string `json:"discussion_effort,omitempty"`
	// The CLI UUID is generated by the host. A client-supplied creation ID
	// must never be interpreted as permission to resume another CLI transcript.
	CLIID               string               `json:"cli_id"`
	Launcher            string               `json:"launcher,omitempty"`
	Account             claudeSelection      `json:"account"`
	Resume              bool                 `json:"resume"`
	Terminal            bool                 `json:"terminal,omitempty"`
	GuestConfig         string               `json:"guest_config,omitempty"`
	GuestWorkspace      string               `json:"guest_workspace,omitempty"`
	Connection          string               `json:"connection,omitempty"`
	TerminalID          string               `json:"terminal_id,omitempty"`
	TerminalClosed      bool                 `json:"terminal_closed,omitempty"`
	TerminalApplication string               `json:"terminal_application,omitempty"`
	TerminalRunning     bool                 `json:"terminal_running,omitempty"`
	LegacyTurns         []mobileTurn         `json:"legacy_turns,omitempty"`
	Switch              *claudeAccountSwitch `json:"switch,omitempty"`
	Executions          []claudeExecution    `json:"executions,omitempty"`
	ResumeTranscript    string               `json:"resume_transcript,omitempty"`
	// SwitchPolicySet: the person chose this session's own rule; otherwise
	// the session follows 调度设置.
	SwitchPolicySet bool `json:"switch_policy_set,omitempty"`
	// HandoffWait: the person chose to wait for this account's reset (unix
	// seconds); until then the session neither asks nor moves.
	HandoffWait int64 `json:"handoff_wait,omitempty"`
	// WaitingReset: under automatic continuation every account that may take
	// the session was used up; it continues at this first reset.
	WaitingReset int64 `json:"waiting_reset,omitempty"`
	// UngroupedHandoff: consent given in this session (its menu's automatic
	// rule, or 切换并继续 on its question) that accounts without a 接续分组
	// may continue it. It counts only while the session has its own rule.
	UngroupedHandoff bool `json:"ungrouped_handoff,omitempty"`
	// HandoffRefusal: why the last automatic continuation was refused; shown
	// while the session waits, cleared by a handoff or the end of the limit.
	HandoffRefusal string `json:"handoff_refusal,omitempty"`
	// Cleared lists the conversations /clear left behind in this record's
	// terminal, oldest first (清除前的对话).
	Cleared []clearedPart `json:"cleared,omitempty"`
	// CodexAccount is the Codex account whose CODEX_HOME holds the thread;
	// empty means the environment's own ~/.codex.
	CodexAccount string `json:"codex_account,omitempty"`
	// CodexSubject is the identity pinned when Cage opens the first terminal.
	CodexSubject string `json:"codex_subject,omitempty"`
	// CodexLease is the guest lease given to the latest desktop terminal.
	CodexLease string `json:"codex_lease,omitempty"`
	// DesktopMenu marks a Codex session made by the desktop menu's Codex
	// entry (the phone's own new sessions are Terminal records too).
	DesktopMenu bool `json:"desktop_menu,omitempty"`
}

type claudeExecution struct {
	CLIID   string          `json:"cli_id"`
	Account claudeSelection `json:"account"`
	Config  string          `json:"config"`
}

// clearedPart is a conversation a /clear in the same terminal left behind. Its
// id is also in Executions, so discovery, purge and the account handoff treat
// it as an earlier execution of the record.
type clearedPart struct {
	CLIID     string    `json:"cli_id"`
	ClearedAt time.Time `json:"cleared_at"`
	// Empty: the part had no transcript when it was linked (a /clear before
	// the first prompt), so purge does not expect its history.
	Empty bool `json:"empty,omitempty"`
}

// clearedPart returns the record's cleared part with that id, if any.
func (r *mobileRecord) clearedPart(id string) *clearedPart {
	for i := range r.Cleared {
		if r.Cleared[i].CLIID == id {
			return &r.Cleared[i]
		}
	}
	return nil
}

type claudeAccountSwitch struct {
	ID          string          `json:"id"`
	Phase       string          `json:"phase"`
	Source      claudeExecution `json:"source"`
	Target      claudeSelection `json:"target"`
	TargetID    string          `json:"target_cli_id"`
	TargetLabel string          `json:"target_label"`
	Connection  string          `json:"connection"`
	Error       string          `json:"error,omitempty"`
	Continue    bool            `json:"continue"`
	// Force stops a working source: the person confirmed it, or the turn
	// already ended on the account's limit.
	Force       bool   `json:"force,omitempty"`
	SourceLabel string `json:"source_label,omitempty"`
	// Reason is the confirmed window (five_hour, seven_day) of a handoff at a
	// quota limit, "reset" for continuing on the same account after its
	// reset, empty for a manual switch.
	Reason    string `json:"reason,omitempty"`
	ResetsAt  int64  `json:"resets_at,omitempty"`
	Automatic bool   `json:"automatic,omitempty"`
	At        int64  `json:"at,omitempty"`
	// Note lists for the resume prompt what the handoff interrupted.
	Note string `json:"note,omitempty"`
	// Carry holds the messages the source never took, each delivered once to
	// the target under its own request id.
	Carry []claudeCarried `json:"carry,omitempty"`
	// Wait is the reset the target account waits for (an undo back to a
	// used-up account), applied where the preparation commits.
	Wait int64 `json:"wait,omitempty"`
	// Earlier is the completed handoff this one replaced while it still held
	// undelivered messages: they go on with this one when it commits, and
	// it comes back when this one is dropped.
	Earlier *claudeAccountSwitch `json:"earlier,omitempty"`
}

type claudeCarried struct {
	ID        string `json:"id"`
	Text      string `json:"text"`
	Delivered bool   `json:"delivered,omitempty"`
}

type claudeSwitchView struct {
	ID          string `json:"id"`
	Phase       string `json:"phase"`
	TargetLabel string `json:"target_label"`
	Error       string `json:"error,omitempty"`
	SourceLabel string `json:"source_label,omitempty"`
	Reason      string `json:"reason,omitempty"`
	ResetsAt    int64  `json:"resets_at,omitempty"`
	Automatic   bool   `json:"automatic,omitempty"`
	At          int64  `json:"at,omitempty"`
	// carry: a message the source never took still waits for the target.
	carry bool
}
type mobileRun struct {
	record       *mobileRecord
	cancel       context.CancelFunc
	done         chan struct{}
	approvalGate chan struct{}
	pending      *mobileDecision
}
type mobileCLIStore struct {
	mu           sync.Mutex
	active       map[string]*mobileRun
	catalog      map[string]mobileSummary
	running      map[string]bool // Fresh guest process observation, never restored from disk.
	desktop      map[string]bool // Claude Desktop ownership from the same live observation.
	claudeShared map[string]bool // Running workbench channel sessions, including detached ones.
	codexLive    map[string]bool // Codex process observation from the latest Codex discovery.
	// codexOwner is the guest's latest owner of each Codex session's thread;
	// the server's own bound terminals take precedence (codexOwner()).
	codexOwner map[string]string
	codexCLI   *codexCLICaps // the guest CLI's support, from the latest probe
	generation string
	// escSent is the turn each terminal conversation last got a Stop's Esc
	// for, and when (claimTerminalStopLocked).
	escSent map[string]terminalStop
	// archiveStops holds, per session, the guest stop an archive runs after
	// the operation lock; it is closed when that stop ends.
	archiveStops map[string]chan struct{}
}

type terminalStop struct {
	turn string
	at   time.Time
}

// terminalStopRepeat is how long a repeated Stop for one terminal turn sends
// no second Esc: the first one's interrupt takes a moment to reach the
// transcript, during which the turn still reads as running, and a second Esc
// on an idle Codex or Claude Code composer opens "edit previous message".
var terminalStopRepeat = 5 * time.Second

// claimTerminalStopLocked reports whether a Stop of turn in session id may
// send Esc now, and records it when it may.
func (m *mobileCLIStore) claimTerminalStopLocked(id, turn string, now time.Time) bool {
	for key, sent := range m.escSent {
		if now.Sub(sent.at) >= terminalStopRepeat {
			delete(m.escSent, key)
		}
	}
	if sent, ok := m.escSent[id]; ok && sent.turn == turn {
		return false
	}
	if m.escSent == nil {
		m.escSent = map[string]terminalStop{}
	}
	m.escSent[id] = terminalStop{turn: turn, at: now}
	return true
}

// releaseTerminalStopLocked forgets a claim whose Esc was not sent.
func (m *mobileCLIStore) releaseTerminalStopLocked(id, turn string, at time.Time) {
	if sent, ok := m.escSent[id]; ok && sent == (terminalStop{turn: turn, at: at}) {
		delete(m.escSent, id)
	}
}

func (m *mobileCLIStore) epochLocked() string {
	if m.generation == "" {
		m.generation = uuid.NewString()
	}
	return m.generation
}

func mobileID(id string) bool {
	v, err := uuid.Parse(id)
	return err == nil && v.Version() == 4 && v.Variant() == uuid.RFC4122 && v.String() == id
}
func validCLIUUID(id string) bool {
	v, err := uuid.Parse(id)
	return err == nil && v.String() == id
}
func mobileRecordPath(profile, id string) string {
	return filepath.Join(profile, "mobile-cli-sessions", id+".json")
}
func (record *mobileRecord) changed() {
	record.Revision++
	record.UpdatedAt = time.Now().UTC()
}

// earlierParts counts the cleared parts that had a transcript.
func (record *mobileRecord) earlierParts() int {
	count := 0
	for _, part := range record.Cleared {
		if !part.Empty {
			count++
		}
	}
	return count
}

func (record *mobileRecord) summary() mobileSummary {
	view := record.mobileSummary
	view.AccountID = record.Account.ID
	if record.PermissionMode == "manual" && !record.codex() && !record.Deleting {
		view.bridgeOwner = record.BridgeOwner
	}
	view.EarlierParts = record.earlierParts()
	if record.codex() {
		view.CodexAccountID = record.CodexAccount
		view.placeholder = !record.Resume && len(record.Turns) == 0
		view.menuPlaceholder = view.placeholder && record.DesktopMenu
	}
	return view
}

// carryReaches: the carried messages of a completed handoff still have the
// conversation they continue: the target's, or the one a /clear in it began.
func (record *mobileRecord) carryReaches() bool {
	sw := record.Switch
	return sw != nil && (record.CLIID == sw.TargetID || record.clearedPart(sw.TargetID) != nil)
}

func (record *mobileRecord) snapshot() mobileSession {
	view := record.mobileSession
	view.LaunchModel, view.LaunchEffort = record.DiscussionModel, record.DiscussionEffort
	view.AccountID = record.Account.ID
	view.EarlierParts = record.earlierParts()
	if record.codex() {
		view.CodexAccountID = record.CodexAccount
	}
	if sw := record.Switch; sw != nil {
		view.AccountSwitch = &claudeSwitchView{ID: sw.ID, Phase: sw.Phase, TargetLabel: sw.TargetLabel, Error: sw.Error, SourceLabel: sw.SourceLabel, Reason: sw.Reason, ResetsAt: sw.ResetsAt, Automatic: sw.Automatic, At: sw.At}
		var left []string
		for _, message := range sw.Carry {
			if sw.Phase == "completed" && !message.Delivered {
				view.AccountSwitch.carry = view.AccountSwitch.carry || record.carryReaches()
				left = append(left, "「"+message.Text+"」")
			}
		}
		if len(left) > 0 && !record.carryReaches() {
			view.AccountSwitch.carry = false
			view.ConnectionNotice = strings.TrimSpace(view.ConnectionNotice + "\n账号交接时未送达的消息：" + strings.Join(left, "、") + "。这段会话已换成另一段对话，消息没有发出：需要时请重新发送。")
		}
	}
	if !record.Terminal {
		view.Active = record.turnActive()
	}
	view.mediaWorkingDir = record.GuestWorkspace
	view.TerminalAvailable = record.Terminal && !record.codex()
	view.DesktopTerminalID = record.TerminalID
	if record.CustomTitle != "" {
		view.Title = record.CustomTitle
	}
	view.Turns = append([]mobileTurn{}, record.Turns...)
	return view
}

func (record *mobileRecord) turnActive() bool {
	if len(record.Turns) == 0 {
		return false
	}
	status := record.Turns[len(record.Turns)-1].Status
	return status == "running" || status == "stopping" || status == "queued"
}

// Caller holds the store lock. The durable running marker prevents a restarted
// service from silently executing a previously accepted request twice.
func (m *mobileCLIStore) record(profile, id string) (*mobileRecord, error) {
	if !mobileID(id) {
		return nil, os.ErrNotExist
	}
	if run := m.active[id]; run != nil {
		if run.cancel == nil && writePrivate(mobileRecordPath(profile, id), run.record) == nil {
			delete(m.active, id)
		}
		return run.record, nil
	}
	path := mobileRecordPath(profile, id)
	if err := host.CheckPrivateFile(path); err != nil {
		return nil, err
	}
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if info.Size() > 4<<20 {
		return nil, errors.New("CLI 会话记录过大")
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var record mobileRecord
	if json.Unmarshal(b, &record) != nil || record.ID != id || !validCLIUUID(record.CLIID) || record.Workspace == "" || record.Turns == nil {
		return nil, errors.New("CLI 会话记录无效，请从备份恢复")
	}
	// Older "delete" actions only hid the row and kept the CLI transcript.
	if record.Deleted && !record.Purged {
		record.Deleted, record.Archived = false, true
		if err := writePrivate(path, &record); err != nil {
			return nil, err
		}
	}
	record.Generation = m.epochLocked()
	if n := len(record.Turns); n > 0 && !record.Terminal {
		turn := &record.Turns[n-1]
		if turn.Status == "running" || turn.Status == "stopping" {
			turn.Status, turn.Error = "interrupted", "主机服务重新启动。请检查本轮结果后再发送消息。"
			turn.Tools = cliconversation.CloseTasks(turn.Tools)
			record.changed()
			if err := writePrivate(path, &record); err != nil {
				return nil, err
			}
		}
	}
	return &record, nil
}
func (m *mobileCLIStore) summaries(profile string, granted map[string]bool, archived bool) ([]mobileSummary, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	list := []mobileSummary{}
	if m.catalog == nil {
		entries, err := os.ReadDir(filepath.Join(profile, "mobile-cli-sessions"))
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			return nil, err
		}
		catalog := make(map[string]mobileSummary, len(entries))
		for _, entry := range entries {
			id, ok := strings.CutSuffix(entry.Name(), ".json")
			if !ok || !mobileID(id) {
				continue
			}
			record, err := m.record(profile, id)
			if err != nil {
				return nil, err
			}
			catalog[id] = record.summary()
		}
		m.catalog = catalog
	}
	for id, summary := range m.catalog {
		if run := m.active[id]; run != nil {
			summary = run.record.summary()
			summary.Active = run.record.turnActive()
		}
		summary.Running = m.running[id] || m.codexLive[id]
		summary.ClaudeDesktop = summary.Running && m.desktop[id]
		if !summary.Running {
			summary.RunningTasks = 0 // nothing outlives its CLI process
		}
		if granted[summary.Workspace] && !summary.Deleted && summary.Archived == archived {
			if summary.CustomTitle != "" {
				summary.Title = summary.CustomTitle
			}
			list = append(list, summary)
		}
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].Pinned != list[j].Pinned {
			return list[i].Pinned
		}
		return list[i].UpdatedAt.After(list[j].UpdatedAt)
	})
	return list, nil
}
func (m *mobileCLIStore) create(profile, workspace, id string) (mobileSession, error) {
	return m.createProvider(profile, workspace, id, "", nil)
}

// createProvider runs prepare only for a new record. A retried creation ID
// returns the existing session and never changes its provider.
func (m *mobileCLIStore) createProvider(profile, workspace, id, provider string, prepare func(*mobileRecord)) (mobileSession, error) {
	return m.createWithGrant(profile, workspace, id, provider, prepare, nil)
}

var errBridgeSession = errors.New("桥接凭据无权访问此会话")

func (m *mobileCLIStore) createWithGrant(profile, workspace, id, provider string, prepare func(*mobileRecord), grant *bridgeGrant) (mobileSession, error) {
	return m.createRecord(profile, workspace, id, provider, prepare, grant, false)
}

func (m *mobileCLIStore) createRecord(profile, workspace, id, provider string, prepare func(*mobileRecord), grant *bridgeGrant, dispatchAuto bool) (mobileSession, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	record, err := m.record(profile, id)
	if err == nil {
		if grant != nil && (record.BridgeManaged == dispatchAuto || record.BridgeAuto != dispatchAuto || !bridgeOwns(record, *grant)) {
			return mobileSession{}, errBridgeSession
		}
		if record.Deleted || record.Archived {
			return mobileSession{}, errors.New("此会话已归档或删除，请从已归档会话恢复或新建会话")
		}
		if record.Workspace != workspace {
			return mobileSession{}, errors.New("创建请求已用于其他项目")
		}
		if record.Provider != provider {
			return mobileSession{}, errors.New("创建请求已用于另一类会话")
		}
		return record.snapshot(), nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return mobileSession{}, err
	}
	record = &mobileRecord{mobileSession: mobileSession{mobileSummary: mobileSummary{ID: id, Provider: provider, Workspace: workspace, Title: "新会话"}, Turns: []mobileTurn{}}, CLIID: uuid.NewString()}
	if grant != nil {
		record.BridgeManaged, record.BridgeAuto, record.BridgeOwner, record.PermissionMode = !dispatchAuto, dispatchAuto, grant.ID, "manual"
	}
	if prepare != nil {
		prepare(record)
	}
	record.Generation = m.epochLocked()
	record.changed()
	err = writePrivate(mobileRecordPath(profile, id), record)
	if err == nil {
		// The first record can also create mobile-cli-sessions itself.
		err = syncTerminalStateDirectory(profile)
	}
	if err == nil && m.catalog != nil {
		m.catalog[id] = record.summary()
	}
	return record.snapshot(), err
}
func mobileTrim(text string, limit int) string {
	if len(text) <= limit {
		return text
	}
	for limit > 0 && !utf8.RuneStart(text[limit]) {
		limit--
	}
	return text[:limit]
}
func (m *mobileCLIStore) activeAccounts() map[string]int {
	m.mu.Lock()
	defer m.mu.Unlock()
	count := map[string]int{}
	for _, run := range m.active {
		if run.cancel != nil {
			count[run.record.Account.ID]++
		}
	}
	return count
}

// Caller holds m.mu. A completed turn whose last write failed remains
// readable and retryable without consuming another session's execution slot.
func (m *mobileCLIStore) activeTurnCount() int {
	count := 0
	for _, run := range m.active {
		if run.cancel != nil {
			count++
		}
	}
	return count
}
func (m *mobileCLIStore) stopAll() {
	m.mu.Lock()
	done := make([]chan struct{}, 0, len(m.active))
	for _, run := range m.active {
		if run.cancel != nil {
			run.cancel()
			done = append(done, run.done)
		}
	}
	m.mu.Unlock()
	for _, ch := range done {
		<-ch
	}
}
