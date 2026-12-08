package workbench

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/sylvinus/agent-vm/internal/cage"
	"github.com/sylvinus/agent-vm/internal/diagnostics"
	"github.com/sylvinus/agent-vm/internal/usererror"
)

type claudeDesktopState struct {
	Installed         bool    `json:"installed"`
	Version           string  `json:"version"`
	Running           bool    `json:"running"`
	Failed            bool    `json:"failed"`
	Managed           bool    `json:"managed"`
	NativeUserSession bool    `json:"native_user_session,omitempty"`
	DisplayScale      float64 `json:"display_scale,omitempty"`
	FailureReason     string  `json:"failure_reason,omitempty"`
}

const claudeDesktopSnapshot = `python3 - <<'CAGE_DESKTOP_STATE'
import json, subprocess
from pathlib import Path
def run(*args):
    return subprocess.run(args, capture_output=True, text=True).stdout.strip()
package=run('dpkg-query','-W','-f=${Status}\n${Version}','claude-desktop').splitlines()
installed=bool(package and package[0]=='install ok installed')
state=run('systemctl','is-active','cage-claude-desktop.service')
result=run('systemctl','show','--property=Result','--value','cage-claude-desktop.service') if state=='failed' else ''
print(json.dumps({'installed':installed,'version':package[1] if installed else '', 'running':state=='active','failed':state=='failed','managed':Path('/run/cage-desktop/keyring-ready').exists(),'failure_reason':'oom-kill' if result=='oom-kill' else ''}))
CAGE_DESKTOP_STATE`

func (s *Server) claudeDesktopStatus(w http.ResponseWriter, r *http.Request) {
	if s.remoteWindowsDesktopUnavailable(w) {
		return
	}
	if !s.vmRunning() {
		http.Error(w, "请先启动 Super Cage 环境", 409)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	b, err := s.desktopStatus.read(ctx, s.lifetimeContext(), func(ctx context.Context) ([]byte, error) {
		ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
		defer cancel()
		if s.windowsGuest != nil {
			var result claudeDesktopState
			if err := s.windowsDesktopQuick(ctx, "status", nil, &result); err != nil {
				return nil, err
			}
			return json.Marshal(result)
		}
		return s.guestQuick(ctx, claudeDesktopSnapshot)
	})
	var state claudeDesktopState
	if err != nil {
		_ = diagnostics.New(s.profile).Record("warn", "claude-desktop", fmt.Sprintf("read state: %v", err))
		http.Error(w, usererror.Wrap("读取 Claude Desktop 状态", err, "请确认环境仍在运行；重新连接后再打开应用。持续失败时导出诊断包。").Error(), 502)
		return
	}
	if json.Unmarshal(b, &state) != nil {
		http.Error(w, "读取 Claude Desktop 状态失败：环境返回的应用状态格式无效。请更新环境组件；仍失败时导出诊断包。", 502)
		return
	}
	jsonReply(w, state)
}

func (s *Server) claudeDesktopAction(w http.ResponseWriter, r *http.Request) {
	action := r.PathValue("action")
	if action != "install" && action != "update" && action != "start" && action != "stop" {
		http.NotFound(w, r)
		return
	}
	var input struct{}
	if !readJSON(w, r, &input) {
		return
	}
	if s.remoteWindowsDesktopUnavailable(w) {
		return
	}
	if !s.vmRunning() {
		http.Error(w, "请先启动 Super Cage 环境", 409)
		return
	}
	s.launch(w, "claude-desktop-"+action, func() error {
		s.desktopStatus.invalidate()
		defer s.desktopStatus.invalidate()
		if s.windowsGuest != nil {
			if action == "update" {
				return errors.New("请使用 Claude Desktop 应用内的更新入口")
			}
			if action == "install" {
				return errors.New("Windows 客机的自动安装尚未接通，请保留已有官方应用")
			}
			return s.windowsDesktopRequest(s.operationContext(), action, nil, nil)
		}
		switch action {
		case "install", "update":
			s.mu.Lock()
			allowed := s.toolsNetworkAllowedLocked()
			s.mu.Unlock()
			if !allowed {
				return errors.New("工作台正在退出，请稍后重试安装")
			}
			monitorContext, stopMonitor := context.WithCancel(s.operationContext())
			done := make(chan struct{})
			go func() {
				defer close(done)
				ticker := time.NewTicker(10 * time.Second)
				defer ticker.Stop()
				for {
					select {
					case <-monitorContext.Done():
						return
					case <-ticker.C:
						s.monitorSafety()
					}
				}
			}()
			defer func() {
				stopMonitor()
				s.mu.Lock()
				if s.monitorCancel != nil {
					s.monitorCancel()
				}
				s.mu.Unlock()
				<-done
			}()
			s.setMessage("正在下载并安装 Claude Desktop，可在操作详情查看进度…")
			script := cage.ClaudeDesktopInstallScript()
			if action == "update" {
				script = "set -e\nsudo systemctl stop cage-claude-desktop.service\n" + script
			}
			return RunMaintenanceScript(s.operationContext(), s.configPath, script, s.jobs.execution(), s.jobs.execution())
		case "start":
			return s.startClaudeDesktop()
		default:
			s.setMessage("正在关闭 Claude Desktop…")
			return s.runDesktopScript("sudo systemctl stop cage-claude-desktop.service", 30*time.Second)
		}
	})
}

func (s *Server) startClaudeDesktop() error {
	defer func() { s.desktopViews.reset(); s.desktopViews.background(s.changeDesktopVisibility) }()
	s.desktopStatus.invalidate()
	defer s.desktopStatus.invalidate()
	s.setMessage("正在打开 Claude Desktop…")
	key, err := s.account.desktopKey()
	if err != nil {
		return err
	}
	defer clear(key)
	script := `test "$(dpkg-query -W -f='${Status}' claude-desktop 2>/dev/null)" = 'install ok installed' || { echo '请先安装 Claude Desktop。'; exit 1; }
` + cage.ClaudeDesktopProvisionScript()
	if err = s.runDesktopScript(script, 20*time.Second); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(s.operationContext(), 55*time.Second)
	defer cancel()
	cmd := s.sshCommand(ctx, "-T", s.sshTarget(), "--", "/usr/local/bin/cage-claude-start")
	cmd.Stdin = bytes.NewReader(key)
	cmd.Stdout, cmd.Stderr = s.jobs.execution(), s.jobs.execution()
	if err = cmd.Run(); err != nil {
		return executionFailure("打开 Claude Desktop", errors.Join(ctx.Err(), err), s.jobs.snapshot().Log)
	}
	return nil
}

func (s *Server) runDesktopScript(script string, timeout time.Duration) error {
	ctx, cancel := context.WithTimeout(s.operationContext(), timeout)
	defer cancel()
	// A guest cgroup owns apt and all descendants, including across SSH loss.
	// The application's persistent service is separate from this operation.
	command := fmt.Sprintf("sudo systemd-run --quiet --pipe --wait --collect --unit=cage-desktop-operation --property=User=cage --property=RuntimeMaxSec=%d --property=KillMode=control-group --setenv=HOME=/home/cage --working-directory=/home/cage /bin/bash -se", int(timeout.Seconds()))
	var renderErr error
	command, renderErr = s.linuxTemplate(command)
	if renderErr != nil {
		return renderErr
	}
	script, renderErr = s.linuxTemplate(script)
	if renderErr != nil {
		return renderErr
	}
	cmd := s.sshCommand(ctx, "-T", s.sshTarget(), "--", command)
	cmd.Stdin = strings.NewReader(script)
	cmd.Stdout, cmd.Stderr = s.jobs.execution(), s.jobs.execution()
	if err := cmd.Run(); err != nil {
		if ctx.Err() != nil {
			cleanup, finish := context.WithTimeout(context.Background(), 5*time.Second)
			defer finish()
			_, _ = s.guest(cleanup, "sudo systemctl stop cage-desktop-operation.service")
			return ctx.Err()
		}
		return executionFailure("准备或关闭 Claude Desktop", err, s.jobs.snapshot().Log)
	}
	return nil
}

func (s *Server) claudeDesktopCredentials(w http.ResponseWriter, r *http.Request) {
	if s.windowsGuest != nil {
		s.windowsDesktopCredentials(w, r)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	b, err := s.guestQuick(ctx, `set -eu
systemctl is-active --quiet cage-claude-desktop.service
password=$(cat "$HOME/.config/claude-cage/desktop-password")
printf '%s\n' "$password"
if test -f /run/cage-desktop/base-display-scale; then cat /run/cage-desktop/base-display-scale
elif test -f /run/cage-desktop/display-scale; then cat /run/cage-desktop/display-scale
else echo; fi
if test -f /run/cage-desktop/xsettings.pid; then echo dynamic; fi`)
	password, scale, _ := strings.Cut(strings.TrimSpace(string(b)), "\n")
	if err != nil || len(password) != 8 {
		http.Error(w, "Claude Desktop 尚未启动", 409)
		return
	}
	// With a settings manager the viewer chooses the density of its own screen.
	scale, dynamic, _ := strings.Cut(scale, "\n")
	density := 2.0
	if scale == "1.5" {
		density = 1.5
	}
	jsonReply(w, map[string]any{"password": password, "display_scale": density, "dynamic_scale": dynamic == "dynamic"})
}

// The zero value is a viewer that leaves the display's density alone.
func validDisplayDensity(scale float64) bool {
	return scale == 0 || scale >= 0.75 && scale <= 4
}

func (s *Server) claudeDesktopResize(w http.ResponseWriter, r *http.Request) {
	if s.remoteWindowsDesktopUnavailable(w) {
		return
	}
	var input struct {
		Width  int     `json:"width"`
		Height int     `json:"height"`
		Scale  float64 `json:"scale"`
	}
	if !readJSON(w, r, &input) {
		return
	}
	if input.Width < 320 || input.Height < 240 || input.Width > 8192 || input.Height > 8192 || !validDisplayDensity(input.Scale) {
		http.Error(w, "画面尺寸无效", 400)
		return
	}
	if s.windowsGuest != nil {
		ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
		defer cancel()
		if err := s.windowsDesktopRequest(ctx, "resize", map[string]any{"width": input.Width, "height": input.Height}, nil); err != nil {
			http.Error(w, err.Error(), 502)
			return
		}
		jsonReply(w, map[string]bool{"ok": true})
		return
	}
	scale := ""
	if input.Scale != 0 {
		scale = strconv.FormatFloat(input.Scale, 'f', -1, 64)
	}
	script := desktopResizeScript(input.Width, input.Height, scale)
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	output, err := s.guestQuick(ctx, script)
	if err != nil {
		http.Error(w, "Claude Desktop 画面尺寸未能调整", 502)
		return
	}
	reply := map[string]any{"ok": true}
	if applied, _, _ := strings.Cut(string(output), "\n"); scale != "" && strings.TrimSpace(applied) == "scale "+scale {
		reply["scale"] = input.Scale
	}
	jsonReply(w, reply)
}

// Fixed commands and validated numbers only; no host shell executes input.
// scale is empty for a viewer that leaves the display's density alone.
func desktopResizeScript(wid, hei int, scale string) string {
	return fmt.Sprintf(`set -eu
export DISPLAY=:78 XAUTHORITY=/run/cage-desktop/Xauthority
exec 9>/run/cage-desktop/resize.lock
flock 9
requested=%s
manager=
if test -r /run/cage-desktop/xsettings.pid; then
  manager=$(cat /run/cage-desktop/xsettings.pid)
  if test "$(cat "/proc/$manager/comm" 2>/dev/null)" != xsettingsd; then manager=; fi
fi
# A fixed-density session ignores the request, and its viewer sizes for that
# density. A viewer that names none sized its display for the configured one.
scale=
if test -n "$manager"; then
  scale=${requested:-$(cat /run/cage-desktop/base-display-scale 2>/dev/null || echo 2)}
  if test -n "$requested"; then echo "scale $scale"; fi
fi
printf '%%s %%s %%s\n' %d %d "$scale" > /run/cage-desktop/desktop-size
# A phone holds the display. Its release applies this size and density.
if test -f /run/cage-phone-desktop/layout.json; then exit 0; fi
if test -n "$manager" && test "$(cat /run/cage-desktop/display-scale 2>/dev/null)" != "$scale"; then
  dpi=$(awk -v scale="$scale" 'BEGIN {printf "%%.0f", scale * 96 * 1024}')
  # A session started by an earlier version has no list of its other settings.
  { printf 'Xft/DPI %%s\nGdk/WindowScalingFactor 1\nGdk/UnscaledDPI %%s\n' "$dpi" "$dpi"
    cat /run/cage-desktop/xsettings.fixed 2>/dev/null || printf 'Gtk/DecorationLayout ":"\n'; } > /run/cage-desktop/xsettings.conf.new
  mv /run/cage-desktop/xsettings.conf.new /run/cage-desktop/xsettings.conf
  kill -HUP "$manager"
  printf '%%s\n' "$scale" > /run/cage-desktop/display-scale
fi
name=cage-%dx%d
# The last four sizes stay defined. Switching to one of them is one xrandr
# call, so a sidebar that opens and closes does not rebuild a mode each time;
# a new size takes three. Older modes go after the switch, in the background
# and outside the lock, so that no viewer waits for a removal.
modes=/run/cage-desktop/resize-modes
sweep=
if test -f "$modes" && grep -qx -- "$name" "$modes" && xrandr --output VNC-0 --mode "$name" 2>/dev/null; then
  :
else
  # The mode may exist already, created by an earlier run or an earlier
  # version and perhaps on the output too. Only the switch has to succeed.
  xrandr --newmode "$name" %.3f %d %d %d %d %d %d %d %d +HSync -VSync 2>/dev/null || true
  xrandr --addmode VNC-0 "$name" 2>/dev/null || true
  xrandr --output VNC-0 --mode "$name"
fi
# Without a list, modes of an earlier version may be left over.
test -f "$modes" || sweep=1
{ grep -vx -- "$name" "$modes" 2>/dev/null || true; printf '%%s\n' "$name"; } > "$modes.new"
if test "$(awk 'END {print NR}' "$modes.new")" -gt 4; then sweep=1; fi
tail -n 4 "$modes.new" > "$modes.keep"
mv "$modes.keep" "$modes"
rm -f "$modes.new"
if test -n "$sweep"; then
  # Closing the lock and the output lets the caller's session finish now.
  ( for old in $(xrandr --query | awk '/^ +cage-[0-9]+x[0-9]+ / {print $1}'); do
      if ! grep -qx -- "$old" "$modes"; then xrandr --delmode VNC-0 "$old" || true; xrandr --rmmode "$old" || true; fi
    done ) </dev/null >/dev/null 2>&1 9>&- &
fi`, scale, wid, hei, wid, hei, float64((wid+32)*(hei+8)*60)/1000000, wid, wid+8, wid+16, wid+32, hei, hei+1, hei+2, hei+8)
}

func (s *Server) claudeDesktopVNC(w http.ResponseWriter, r *http.Request) {
	if s.windowsGuest != nil {
		s.windowsDesktopVNC(w, r)
		return
	}
	if !s.vmRunning() {
		http.Error(w, "环境尚未启动", 409)
		return
	}
	// The application's windows are restored in the background, in parallel
	// with the connection to the display below.
	viewer := s.joinDesktopView()
	defer viewer.close()
	s.streamGuestDisplay(w, r, "exec socat STDIO UNIX-CONNECT:/run/cage-desktop/vnc.sock", viewer)
}

func (s *Server) streamGuestDisplay(w http.ResponseWriter, r *http.Request, command string, viewer *displayViewer) {
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	// No extra localhost port or public VNC listener on the host. SSH is bound
	// to this profile's single guest and carries the authenticated RFB session.
	cmd := s.sshCommand(ctx, "-T", s.sshTarget(), "--", command)
	reader, err := cmd.StdoutPipe()
	if err != nil {
		http.Error(w, "无法连接应用画面", 502)
		return
	}
	writer, err := cmd.StdinPipe()
	if err != nil {
		_ = reader.Close()
		http.Error(w, "无法连接应用画面", 502)
		return
	}
	if err = cmd.Start(); err != nil {
		_ = reader.Close()
		_ = writer.Close()
		http.Error(w, "无法连接应用画面", 502)
		return
	}
	defer func() { cancel(); writer.Close(); reader.Close(); _ = cmd.Wait() }()
	s.streamDisplay(w, r, reader, writer, func() { cancel(); _ = writer.Close(); _ = reader.Close() }, viewer)
}
