package workbench

import (
	"errors"
	"os"
	"runtime"

	"github.com/sylvinus/agent-vm/internal/containerenv"
	"github.com/sylvinus/agent-vm/internal/diagnostics"
)

// Auto-start is a host service option for an already configured Linux
// container. It cannot resume a network the owner deliberately paused.
func (s *Server) autostartContainer() {
	if runtime.GOOS != "linux" || os.Getenv("CAGE_AUTOSTART_CONTAINER") != "1" ||
		s.windowsGuest != nil || s.macosGuest != nil || !containerenv.Configured(s.profile) {
		return
	}
	cfg, err := loadConfig(s.configPath)
	if err != nil || cfg.RequireManagedProxy(s.profile) != nil || !s.account.view().Exists {
		return
	}
	s.mu.Lock()
	if s.networkPaused || s.networkIntentError != "" {
		s.mu.Unlock()
		return
	}
	_, intentFailed, err := s.submitJobLocked("start", s.startRun(nil, ""))
	s.mu.Unlock()
	if intentFailed {
		_ = s.closeProxyGate("网络恢复意图无法保存，外网保持关闭")
	}
	if err != nil && !errors.Is(err, errJobBusy) && !errors.Is(err, errJobsClosed) {
		diagnostics.Log("warn", "controller", "container auto-start: "+err.Error())
	}
}
