package workbench

import (
	"context"
	_ "embed"
	"net/http"
	"strings"
	"time"

	"al.essio.dev/pkg/shellescape"
	"github.com/sylvinus/agent-vm/internal/containerenv"
)

//go:embed manual-browser.sh
var manualBrowserSession string

//go:embed manual-browser-close.sh
var manualBrowserClose string

const manualBrowserActive = "systemctl is-active --quiet cage-manual-browser.service"

func (s *Server) manualBrowserAvailable() bool {
	return !s.clientOnly && s.windowsGuest == nil && s.macosGuest == nil && containerenv.Configured(s.profile)
}

func (s *Server) requireManualBrowser(w http.ResponseWriter) bool {
	if !s.manualBrowserAvailable() {
		http.Error(w, "手动浏览器仅适用于 Linux 容器环境", http.StatusNotFound)
		return false
	}
	s.mu.Lock()
	ready := s.ready
	s.mu.Unlock()
	if !ready {
		http.Error(w, "环境尚未就绪", http.StatusConflict)
	}
	return ready
}

func manualBrowserStartCommand() string {
	return `sudo -n systemd-run --quiet --collect --expand-environment=no \
  --unit=cage-manual-browser --slice=cage-browser.slice \
  --property=User=cage-browser --property=WorkingDirectory=/home/cage-browser \
  --property=RuntimeDirectory=cage-manual-browser --property=RuntimeDirectoryMode=0700 \
  --property=Type=notify --property=NotifyAccess=all --property=KillMode=mixed \
  --property=TimeoutStartSec=25s --property=TimeoutStopSec=15s --setenv=HOME=/home/cage-browser \
  /bin/bash -c ` + shellescape.Quote(manualBrowserClose+"\n"+manualBrowserSession)
}

func (s *Server) manualBrowserStatus(w http.ResponseWriter, r *http.Request) {
	if !s.requireManualBrowser(w) {
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	result, err := s.guestQuick(ctx, "if "+manualBrowserActive+"; then printf running; fi")
	if err != nil {
		http.Error(w, "无法获取手动浏览器状态", http.StatusBadGateway)
		return
	}
	jsonReply(w, map[string]bool{"running": string(result) == "running"})
}

func (s *Server) manualBrowserAction(w http.ResponseWriter, r *http.Request) {
	if !s.requireManualBrowser(w) {
		return
	}
	var command string
	switch r.PathValue("action") {
	case "start":
		command = "if ! " + manualBrowserActive + "; then\n" + manualBrowserStartCommand() + "\nfi"
	case "stop":
		command = "if " + manualBrowserActive + "; then sudo -n systemctl stop cage-manual-browser.service; fi"
	default:
		http.NotFound(w, r)
		return
	}
	// Serialize start and stop across concurrent workbench clients. systemd owns
	// the browser, so closing this request or its viewer preserves the session.
	script, err := s.linuxTemplate(`set -eu
mkdir -p "$HOME/.local/state/claude-cage"
exec 9>"$HOME/.local/state/claude-cage/manual-browser.lock"
flock -w 28 9
` + command)
	if err != nil {
		requestError(w, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 58*time.Second)
	defer cancel()
	if _, err := s.guestControl(ctx, script, "manual-browser"); err != nil {
		http.Error(w, "手动浏览器操作失败，请检查容器中的 Chromium 和图形组件后重试", http.StatusBadGateway)
		return
	}
	jsonReply(w, map[string]bool{"running": r.PathValue("action") == "start"})
}

func (s *Server) manualBrowserCredentials(w http.ResponseWriter, r *http.Request) {
	if !s.requireManualBrowser(w) {
		return
	}
	script, err := s.linuxTemplate(manualBrowserActive + " && sudo -n -u cage-browser /bin/cat /run/cage-manual-browser/password")
	if err != nil {
		requestError(w, err)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	result, err := s.guestQuick(ctx, script)
	password := strings.TrimSpace(string(result))
	if err != nil || len(password) != 8 {
		http.Error(w, "手动浏览器尚未启动", http.StatusConflict)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	jsonReply(w, map[string]string{"password": password})
}

func (s *Server) manualBrowserVNC(w http.ResponseWriter, r *http.Request) {
	if !s.requireManualBrowser(w) {
		return
	}
	command, err := s.linuxTemplate("exec sudo -n -u cage-browser /usr/bin/socat STDIO UNIX-CONNECT:/run/cage-manual-browser/vnc.sock")
	if err != nil {
		requestError(w, err)
		return
	}
	s.streamGuestDisplay(w, r, command, nil)
}
