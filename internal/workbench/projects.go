package workbench

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"al.essio.dev/pkg/shellescape"
	"github.com/lima-vm/sshocker/pkg/reversesshfs"
)

// connectProject is the shared project entry point. Callers hold the lifecycle
// lock. Consumers may reconnect an existing grant; only adding a project grants
// access to a new host directory.
func (s *Server) connectProject(path string, add bool) (string, error) {
	path, connect, err := s.prepareProject(path, add)
	if err != nil {
		return "", err
	}
	if err = connect(); err != nil {
		return "", err
	}
	return path, nil
}

// prepareProject resolves the project path as connectProject does, from local
// state only, and returns the step that reaches the guest. A caller that needs
// the guest for something else too can run that step alongside it, which
// matters for a terminal: opening the project's shares and choosing an account
// both wait on guest reads. The step has the same lifecycle-lock requirements
// as connectProject.
func (s *Server) prepareProject(path string, add bool) (string, func() error, error) {
	if path == "" {
		path = s.workspace()
	}
	if isClientMountPath(path) {
		resolved, err := s.clientMountWorkspace(path)
		return resolved, func() error { return nil }, err
	}
	path, err := validateWorkspace(path, s.profile)
	if err != nil {
		return "", nil, err
	}
	if !add {
		if path, err = s.projectWorkspace(path); err != nil {
			return "", nil, err
		}
	}
	return path, func() error { return s.shareProject(path, add) }, nil
}

func (s *Server) shareProject(path string, add bool) error {
	if err := s.ensureProjectShare(path); err != nil {
		return err
	}
	if !add {
		folders, err := s.projectFolders(path)
		if err != nil {
			return err
		}
		for _, folder := range folders {
			if folder != path {
				if err := s.ensureProjectShare(folder); err != nil {
					return err
				}
			}
		}
	}
	if add {
		return s.rememberSharedProject(path)
	}
	return nil
}

func (s *Server) openProject(w http.ResponseWriter, r *http.Request) {
	var input struct {
		Workspace string `json:"workspace"`
		Add       bool   `json:"add"`
		Activate  bool   `json:"activate"`
	}
	if !readJSON(w, r, &input) {
		return
	}
	if input.Workspace == "" {
		http.Error(w, "请选择项目文件夹", 400)
		return
	}
	if !s.lockProjectOperation(r.Context()) {
		w.Header().Set("X-Cage-Recovery", "project-operation-busy")
		http.Error(w, "另一个操作仍在进行，请稍候", 409)
		return
	}
	defer s.op.Unlock()
	s.mu.Lock()
	ready, closing, preferences := s.ready, s.closing, s.preferences
	s.mu.Unlock()
	if closing || !ready || s.busy() {
		http.Error(w, "环境尚未就绪或正在处理其他操作，请稍后重试", 409)
		return
	}
	workspace, err := s.connectProject(input.Workspace, input.Add)
	if err != nil {
		s.projectConnectionError(w, err, input.Workspace)
		return
	}
	if input.Activate && isClientMountPath(workspace) {
		s.mu.Lock()
		if m := s.clientMounts[workspace]; m == nil || !m.live() {
			s.mu.Unlock()
			requestError(w, errClientMountGone)
			return
		}
		s.clientWorkspace = workspace
		s.mu.Unlock()
	} else if input.Activate {
		preferences.Workspace = workspace
		if err = writePrivate(filepath.Join(s.profile, "workbench.json"), preferences); err != nil {
			requestError(w, err)
			return
		}
		s.mu.Lock()
		s.clientWorkspace = ""
		s.preferences.Workspace = workspace
		s.mu.Unlock()
	}
	jsonReply(w, map[string]string{"workspace": workspace})
}

type projectTransport struct {
	io.ReadCloser
	io.WriteCloser
}

func (p projectTransport) Close() error { _ = p.ReadCloser.Close(); return p.WriteCloser.Close() }

type projectShare struct {
	cmd            *exec.Cmd
	transport      projectTransport
	done           chan struct{}
	once           sync.Once
	detach         func()
	approval       string
	approvalTimer  *time.Timer
	windowsProject *windowsProjectBinding
	stderr         *fileControlStderr
}

func (p *projectShare) stop() {
	p.once.Do(func() {
		if p.cmd != nil && p.cmd.Process != nil {
			_ = p.cmd.Process.Kill()
		}
		if p.transport.ReadCloser != nil {
			_ = p.transport.Close()
		}
	})
}

func (p *projectShare) close() {
	if p.approvalTimer != nil {
		p.approvalTimer.Stop()
	}
	p.stop()
	if p.done != nil {
		<-p.done
	}
	if p.detach != nil {
		p.detach()
	}
}

// The local SFTP server owns the host authorization boundary for both macOS
// and Linux mounts. The remote shell receives only that directory's byte stream.
func startProjectTransport(cmd *exec.Cmd, path string) (*projectShare, error) {
	output, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	input, err := cmd.StdinPipe()
	if err != nil {
		_ = output.Close()
		return nil, err
	}
	share := &projectShare{cmd: cmd, transport: projectTransport{output, input}, done: make(chan struct{})}
	if err = cmd.Start(); err != nil {
		_ = share.transport.Close()
		return nil, err
	}
	go func() {
		defer close(share.done)
		_ = reversesshfs.ServeConfined(share.transport, path, false, nil)
		share.stop()
		_ = cmd.Wait()
	}()
	return share, nil
}

// Called under the lifecycle lock. Each SFTP server is rooted in exactly the
// directory the user opened; switching projects keeps existing mounts alive.
func (s *Server) ensureProjectShare(path string) (returned error) {
	s.mu.Lock()
	closing := s.closing
	s.mu.Unlock()
	if closing {
		return errJobsClosed
	}
	path, err := validateWorkspace(path, s.profile)
	if err != nil {
		return err
	}
	defer func() {
		if returned != nil {
			if _, err := s.projectWorkspace(path); err != nil {
				return
			}
		}
		s.setProjectError(path, returned)
	}()
	if s.windowsGuest != nil {
		return s.ensureWindowsProjectShare(path)
	}
	if s.macosGuest != nil {
		return s.ensureMacOSProjectShare(path)
	}
	if path == s.environmentDir() {
		return nil
	}

	s.mu.Lock()
	current := s.projectShares[path]
	s.mu.Unlock()
	if current != nil {
		select {
		case <-current.done:
			current.close()
		default:
			return nil
		}
	}
	ctx, cancel := context.WithTimeout(s.operationContext(), 15*time.Second)
	defer cancel()
	quoted := shellescape.Quote(guestPath(path))
	// Stale FUSE mounts can remain after a control-service restart. Only reconnect
	// this explicitly authorized path, without changing other projects' mounts.
	prepare := "if mountpoint -q " + quoted + "; then fusermount3 -uz " + quoted + "; fi; sudo mkdir -p " + quoted + " && sudo chown \"$(id -u):$(id -g)\" " + quoted
	if git := projectGitScript(guestPath(path)); git != "" {
		prepare += " && { (" + git + ") >/dev/null 2>&1 || true; }"
	}
	if _, err = s.guest(ctx, prepare); err != nil {
		return errors.New("无法在 Super Cage 中准备项目目录")
	}
	probe, err := os.CreateTemp(path, ".cage-mount-probe-*")
	if err != nil {
		return fmt.Errorf("无法验证项目目录的读写权限：%w", err)
	}
	defer os.Remove(probe.Name())
	challenge := randomToken()
	if _, err = probe.WriteString(challenge); err != nil {
		_ = probe.Close()
		return err
	}
	if err = probe.Close(); err != nil {
		return err
	}
	// Present shared files as owned by the guest user. Host UID/GID values differ
	// across platforms and otherwise make Git reject an explicitly shared repo.
	s.mu.Lock()
	cache := s.preferences.ProjectFileCache
	s.mu.Unlock()
	script := "exec sshfs " + shellescape.Quote(":"+filepath.ToSlash(path)) + " " + quoted + " -o " + projectShareOptions(cache)
	cmd := s.sshCommand(s.lifetimeContext(), "-T", s.sshTarget(), "--", script)
	share, err := startProjectTransport(cmd, path)
	if err != nil {
		return err
	}
	for {
		if err = s.projectMountReady(ctx, quoted, guestPath(probe.Name()), challenge); err == nil {
			break
		}
		select {
		case <-ctx.Done():
			share.close()
			return errors.New("项目文件夹连接超时，原有环境与会话保持运行")
		case <-share.done:
			share.close()
			return errors.New("项目文件夹未能连接，原有环境与会话保持运行")
		case <-time.After(100 * time.Millisecond):
		}
	}
	s.mu.Lock()
	if s.projectShares == nil {
		s.projectShares = map[string]*projectShare{}
	}
	s.projectShares[path] = share
	s.mu.Unlock()
	return nil
}

// projectMountReady succeeds once the guest's mount shows the probe file this
// host just wrote, which proves it is this host's share. It is polled until the
// mount appears, so it shares the guest's control connection instead of
// opening an SSH connection per attempt.
func (s *Server) projectMountReady(ctx context.Context, quotedMount, probeGuestPath, challenge string) error {
	_, err := s.guestQuick(ctx, "mountpoint -q "+quotedMount+" && test \"$(cat "+shellescape.Quote(probeGuestPath)+")\" = "+shellescape.Quote(challenge))
	return err
}

// projectFileCacheSeconds is how long the guest may answer from what it
// already knows about a shared file before asking the host again.
const projectFileCacheSeconds = 20

// projectShareOptions are the sshfs options of a project folder in a Linux
// guest. Every lookup and attribute read is otherwise a round trip to the
// host, and tools repeat them constantly: a status check of a repository
// asks about each of its files, and looks for an ignore file in each folder.
// With the cache the guest kernel keeps names, attributes and names found
// missing for projectFileCacheSeconds, so a file the host creates, changes,
// deletes or extends can show as it was for that long; directory listings
// and file contents are always read from the host. The cache is the kernel's
// rather than sshfs's own because only the kernel's can be dropped on request
// (refreshProjectFiles).
//
// The options leave out remember and noforget, which would keep sshfs's inode
// numbers stable: with them, libfuse 3.17 aborts on an assertion when the
// guest renames onto a name the host removed meanwhile, and the project
// folder is gone until it reconnects. projectGitScript deals with the inode
// numbers instead.
func projectShareOptions(cache bool) string {
	options := `slave,allow_other,cache=no,nodev,nosuid,uid="$(id -u)",gid="$(id -g)"`
	if cache {
		options += fmt.Sprintf(",entry_timeout=%d,attr_timeout=%d,negative_timeout=%d", projectFileCacheSeconds, projectFileCacheSeconds, projectFileCacheSeconds)
	}
	return options
}

// projectGitConfig is the file in a Linux guest that projectGitScript points
// Git at for shared folders.
const projectGitConfig = "/etc/claude-cage/project-share.gitconfig"

// projectGitScript makes Git in a Linux guest compare the files of the shared
// folder at guestPath by size and whole-second modification time only
// (core.checkStat=minimal). SFTP has no inode numbers, so sshfs makes them up
// and gives a path a new one whenever the guest kernel forgets it: under
// memory pressure, or after refreshProjectFiles. An index written by Git on
// the host holds the host's numbers. Git compares inode numbers by default, so
// in either case each status read every tracked file back from the host, and
// Claude Code's status (--no-optional-locks) never rewrites the index that
// would end it. What minimal leaves out carries nothing on the share: sshfs
// reports whole seconds, a ctime equal to the mtime and the guest user as
// owner. The setting is in the guest's system Git config, limited to the
// folder with includeIf, so the project's .git/config and the user's own Git
// config stay as they are; removing the project takes it out again
// (projectGitForgetScript). It is best effort: a guest without Git, or a
// path Git's pattern cannot spell, keeps Git's default.
func projectGitScript(guestPath string) string {
	k := projectGitKey(guestPath)
	if k == "" {
		return ""
	}
	return `command -v git >/dev/null 2>&1 || exit 0
f=` + shellescape.Quote(projectGitConfig) + `; k=` + shellescape.Quote(k) + `
if [ "$(cat "$f" 2>/dev/null)" != "$(printf '[core]\n\tcheckStat = minimal')" ]; then
  # written whole beside it and renamed over it: a Git starting meanwhile
  # reads the old file or the new one, never half of one
  printf '[core]\n\tcheckStat = minimal\n' | sudo sh -c 'umask 022 && mkdir -p "${1%/*}" && t="$1.$$" && cat >"$t" && chmod 644 "$t" && mv -f "$t" "$1" || { rm -f "$t"; exit 1; }' sh "$f" || exit 0
fi
# Git stops at a config file it cannot read, in every repository if it is
# the system one. sudo keeps a strict umask of the user's, so set one that
# leaves new files readable, and include only a file this user can read. A
# system config such a umask left owner-only (0600) is made readable again,
# when root owns it.
s=${GIT_CONFIG_SYSTEM:-/etc/gitconfig}
if [ -n "$(find "$s" -prune -perm 600 2>/dev/null)" ]; then
  sudo sh -c '[ -O "$1" ] && chmod 644 "$1"' sh "$s" || true
fi
[ -r "$f" ] || exit 0
# Projects that connect at once take turns at the config's lock.
for i in 1 2 3 4 5; do
  [ "$(git config --system --get "$k")" = "$f" ] && exit 0
  sudo sh -c 'umask 022 && git config --system "$1" "$2"' sh "$k" "$f" && exit 0
  sleep 0.2
done`
}

// projectGitKey is the system Git config key that points Git at
// projectGitConfig for the shared folder at guestPath; "" for a path Git
// cannot store or its pattern cannot spell.
func projectGitKey(guestPath string) string {
	if strings.ContainsAny(guestPath, "\n\x00") {
		return ""
	}
	var pattern strings.Builder
	for _, r := range strings.TrimRight(guestPath, "/") + "/" {
		if strings.ContainsRune(`\*?[`, r) {
			pattern.WriteByte('\\')
		}
		pattern.WriteRune(r)
	}
	return "includeIf.gitdir:" + pattern.String() + ".path"
}

// projectGitForgetScript takes the shared folders at guestPaths out of the
// guest's system Git config, the includeIf projectGitScript wrote for each
// and nothing else of the section, and the shared include file once no
// folder points at it. Git leaves a section's header behind when its last
// key goes, so an emptied section goes too. Best effort, as projectGitScript.
func projectGitForgetScript(guestPaths []string) string {
	var body strings.Builder
	for _, guestPath := range guestPaths {
		k := projectGitKey(guestPath)
		if k == "" {
			continue
		}
		section := strings.TrimSuffix(k, ".path")
		// --list prints the section name in lower case, the subsection as written
		listed := "includeif" + strings.TrimPrefix(section, "includeIf") + "."
		body.WriteString("k=" + shellescape.Quote(k) + "; sec=" + shellescape.Quote(section) + "; p=" + shellescape.Quote(listed) + `
if [ -n "$(git config --system --get-all "$k" "$v" 2>/dev/null)" ]; then
  sudo sh -c 'umask 022 && git config --system --unset-all "$1" "$2"' sh "$k" "$v" || exit 0
  if ! git config --system --name-only --list 2>/dev/null | P="$p" awk 'index($0, ENVIRON["P"]) == 1 { found = 1 } END { exit !found }'; then
    sudo sh -c 'umask 022 && git config --system --remove-section "$1"' sh "$sec" >/dev/null 2>&1 || true
  fi
fi
`)
	}
	if body.Len() == 0 {
		return ""
	}
	// v matches the include file's path and nothing else (a value pattern is
	// a regular expression; --fixed-value needs Git 2.30)
	return `command -v git >/dev/null 2>&1 || exit 0
f=` + shellescape.Quote(projectGitConfig) + `; v="^$(printf '%s' "$f" | sed 's|[][\.*^$]|\\&|g')\$"
` + body.String() + `[ -n "$(git config --system --get-regexp '^includeif\..*\.path$' "$v" 2>/dev/null)" ] || sudo rm -f "$f"`
}

// forgetProjectGitConfig runs projectGitForgetScript for folders whose share
// ended, in a running Linux guest; a stopped one keeps the entries, which
// only name folders no longer mounted.
func (s *Server) forgetProjectGitConfig(folders []string) {
	if s.windowsGuest != nil || s.macosGuest != nil {
		return
	}
	s.mu.Lock()
	ready, closing := s.ready, s.closing
	s.mu.Unlock()
	if !ready || closing {
		return
	}
	paths := make([]string, 0, len(folders))
	for _, folder := range folders {
		if folder != s.environmentDir() {
			paths = append(paths, guestPath(folder))
		}
	}
	script := projectGitForgetScript(paths)
	if script == "" {
		return
	}
	ctx, cancel := context.WithTimeout(s.operationContext(), 10*time.Second)
	defer cancel()
	_, _ = s.guest(ctx, "{ ("+script+") >/dev/null 2>&1 || true; }")
}

// refreshProjectFiles makes the guest forget what it cached about shared
// files, names found missing included, so that changes made on the host are
// visible at once. A file some process holds open keeps its cached attributes
// until they expire.
func (s *Server) refreshProjectFiles(w http.ResponseWriter, r *http.Request) {
	if s.windowsGuest != nil || s.macosGuest != nil {
		http.Error(w, "此环境的项目文件始终直接读取，无需刷新", 409)
		return
	}
	s.mu.Lock()
	ready, closing := s.ready, s.closing
	s.mu.Unlock()
	if closing || !ready {
		http.Error(w, "环境尚未就绪，请稍后重试", 409)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
	defer cancel()
	// Unused directory entries and inodes of every filesystem; nothing is lost.
	if _, err := s.guest(ctx, "echo 2 | sudo -n tee /proc/sys/vm/drop_caches >/dev/null"); err != nil {
		http.Error(w, "项目文件未能刷新，请稍后重试", 502)
		return
	}
	jsonReply(w, map[string]bool{"refreshed": true})
}

type sharedProjects struct {
	Paths  []string       `json:"paths"`
	Groups []projectGroup `json:"groups,omitempty"`
}

type projectShareError struct {
	Path     string `json:"path"`
	Message  string `json:"message"`
	Recovery string `json:"recovery,omitempty"`
}

func (e *projectShareError) Error() string { return e.Message }

func projectShareFailure(path string, err error) projectShareError {
	value := projectShareError{Path: path, Message: err.Error()}
	var failure *projectShareError
	if errors.As(err, &failure) {
		value.Recovery = failure.Recovery
	}
	return value
}

func (s *Server) setProjectError(path string, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for i, failure := range s.projectErrors {
		if failure.Path == path {
			if err == nil {
				s.projectErrors = append(s.projectErrors[:i], s.projectErrors[i+1:]...)
			} else {
				s.projectErrors[i] = projectShareFailure(path, err)
			}
			return
		}
	}
	if err != nil {
		s.projectErrors = append(s.projectErrors, projectShareFailure(path, err))
	}
}

// The saved directory grants are the project list. Retain a legacy current
// selection as an ordinary project, without granting the transfer directory.
func (s *Server) projectPaths() ([]string, error) {
	var saved sharedProjects
	if b, err := os.ReadFile(filepath.Join(s.profile, "projects.json")); err == nil {
		if err = json.Unmarshal(b, &saved); err != nil {
			return nil, err
		}
	} else if !os.IsNotExist(err) {
		return nil, err
	}
	paths := []string{}
	s.mu.Lock()
	current := s.preferences.Workspace
	s.mu.Unlock()
	for _, path := range append(saved.Paths, current) {
		found := path == ""
		for _, existing := range paths {
			found = found || path == existing
		}
		if !found {
			paths = append(paths, path)
		}
	}
	return s.appendClientMounts(paths), nil
}

func (s *Server) projectWorkspace(path string) (string, error) {
	if path == "" {
		path = s.workspace()
	}
	if isClientMountPath(path) {
		return s.clientMountWorkspace(path)
	}
	paths, err := s.projectPaths()
	if err != nil {
		return "", errors.New("无法读取项目列表，请检查项目配置")
	}
	for _, authorized := range paths {
		if path == authorized {
			return validateWorkspace(path, s.profile)
		}
	}
	return "", errors.New("请先通过打开项目添加该文件夹")
}

func (s *Server) rememberSharedProject(path string) error {
	var saved sharedProjects
	if b, err := os.ReadFile(filepath.Join(s.profile, "projects.json")); err == nil {
		if err = json.Unmarshal(b, &saved); err != nil {
			return err
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	for _, p := range saved.Paths {
		if p == path {
			return nil
		}
	}
	saved.Paths = append(saved.Paths, path)
	return writePrivate(filepath.Join(s.profile, "projects.json"), saved)
}
func (s *Server) restoreProjectShares() {
	var saved sharedProjects
	if b, err := os.ReadFile(filepath.Join(s.profile, "projects.json")); err == nil {
		_ = json.Unmarshal(b, &saved)
	}
	s.mu.Lock()
	current := s.preferences.Workspace
	s.mu.Unlock()
	if current != "" {
		found := false
		for _, p := range saved.Paths {
			found = found || p == current
		}
		if !found {
			saved.Paths = append(saved.Paths, current)
		}
	}
	var failures []projectShareError
	for _, path := range saved.Paths {
		if err := s.ensureProjectShare(path); err != nil {
			failures = append(failures, projectShareFailure(path, err))
		} else if err := s.rememberSharedProject(path); err != nil {
			failures = append(failures, projectShareError{Path: path, Message: "项目已连接，但未能保存项目记录：" + err.Error()})
		}
	}
	s.mu.Lock()
	s.projectErrors = failures
	s.mu.Unlock()
}
func (s *Server) closeProjectShares() {
	s.closeClientMounts()
	s.mu.Lock()
	shares := s.projectShares
	s.projectShares = nil
	s.mu.Unlock()
	for _, share := range shares {
		share.stop()
	}
	for _, share := range shares {
		share.close()
	}
}
