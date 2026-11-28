//go:build !windows

package workbench

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"al.essio.dev/pkg/shellescape"
)

// The script runs as written against real Git, with sudo a no-op and the
// system config in a temporary folder.
func TestProjectGitScriptLimitsMinimalStatChecksToTheShare(t *testing.T) {
	for _, tool := range []string{"bash", "git"} {
		if _, err := exec.LookPath(tool); err != nil {
			t.Skip(tool + " is unavailable")
		}
	}
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	// Brackets, stars and question marks mean something in Git's pattern.
	shared, other := filepath.Join(root, "a [b] *c?"), filepath.Join(root, "a [b] *c?-other")
	system, config := filepath.Join(root, "etc", "gitconfig"), filepath.Join(root, "etc", "claude-cage", "share.gitconfig")
	env := append(os.Environ(), "GIT_CONFIG_SYSTEM="+system, "GIT_CONFIG_GLOBAL=/dev/null", "XDG_CONFIG_HOME="+root, "HOME="+root)
	git := func(dir string, args ...string) string {
		cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
		cmd.Env = env
		out, _ := cmd.Output()
		return strings.TrimSpace(string(out))
	}
	for _, dir := range []string{shared, other} {
		if err := os.Mkdir(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		git(dir, "init", "-q")
	}
	script := strings.ReplaceAll(projectGitScript(shared+"/"), shellescape.Quote(projectGitConfig), shellescape.Quote(config))
	run := func(script string) {
		t.Helper()
		// A strict umask, as sudo passes on the user's.
		cmd := exec.Command("bash", "--noprofile", "--norc", "-c", "umask 077; sudo() { \"$@\"; }\n"+script)
		cmd.Env = env
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("script failed: %v %s", err, out)
		}
	}
	// A second connection finds everything in place.
	run(script)
	run(script)
	if got := git(shared, "config", "--get", "core.checkStat"); got != "minimal" {
		t.Fatalf("shared repository: core.checkStat = %q", got)
	}
	if got := git(other, "config", "--get", "core.checkStat"); got != "" {
		t.Fatalf("a repository outside the share: core.checkStat = %q", got)
	}
	if data, err := os.ReadFile(system); err != nil || strings.Count(string(data), "includeIf") != 1 {
		t.Fatalf("system config: %q %v", data, err)
	}
	// Git stops at a config file it cannot read.
	for _, path := range []string{system, config} {
		if info, err := os.Stat(path); err != nil || info.Mode().Perm() != 0o644 {
			t.Fatalf("%s is not readable by everyone: %v %v", path, info.Mode(), err)
		}
	}
	if leftovers, _ := filepath.Glob(config + ".*"); len(leftovers) != 0 {
		t.Fatalf("the include file was not renamed into place: %v", leftovers)
	}
	if os.Geteuid() != 0 {
		// An include file that cannot be rewritten and cannot be read.
		if err := os.Chmod(config, 0); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(filepath.Dir(config), 0o555); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(filepath.Dir(config), 0o755) })
		run(strings.ReplaceAll(projectGitScript(other), shellescape.Quote(projectGitConfig), shellescape.Quote(config)))
		if got := git(other, "config", "--get", "core.checkStat"); got != "" {
			t.Fatalf("an unreadable config was included: core.checkStat = %q", got)
		}
		if data, _ := os.ReadFile(system); strings.Count(string(data), "includeIf") != 1 {
			t.Fatalf("an unreadable config was included: %q", data)
		}
	}
	if projectGitScript("/a\nb") != "" || projectGitForgetScript([]string{"/a\nb"}) != "" {
		t.Fatal("a path Git cannot store got a script")
	}
}

// Removing a project takes its includeIf out of the system config, and the
// shared include file once no folder uses it; the user's own entries stay.
// A system config a strict umask left 0600 is made readable when the sudo
// stand-in's root (here this user) owns it.
func TestProjectGitConfigComesOffWithTheProject(t *testing.T) {
	for _, tool := range []string{"bash", "git"} {
		if _, err := exec.LookPath(tool); err != nil {
			t.Skip(tool + " is unavailable")
		}
	}
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	shared, other := filepath.Join(root, "proj.a [x]"), filepath.Join(root, "proj.b")
	system, config := filepath.Join(root, "etc", "gitconfig"), filepath.Join(root, "etc", "claude-cage", "share.gitconfig")
	env := append(os.Environ(), "GIT_CONFIG_SYSTEM="+system, "GIT_CONFIG_GLOBAL=/dev/null", "XDG_CONFIG_HOME="+root, "HOME="+root)
	git := func(dir string, args ...string) string {
		cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
		cmd.Env = env
		out, _ := cmd.Output()
		return strings.TrimSpace(string(out))
	}
	for _, dir := range []string{shared, other} {
		if err := os.Mkdir(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		git(dir, "init", "-q")
	}
	if err := os.MkdirAll(filepath.Dir(system), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(system, []byte("[user]\n\tname = Someone\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	local := func(script string) string {
		return strings.ReplaceAll(script, shellescape.Quote(projectGitConfig), shellescape.Quote(config))
	}
	run := func(script string) {
		t.Helper()
		cmd := exec.Command("bash", "--noprofile", "--norc", "-c", "umask 077; sudo() { \"$@\"; }\n"+script)
		cmd.Env = env
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("script failed: %v %s\n%s", err, out, script)
		}
	}
	run(local(projectGitScript(shared)))
	if info, err := os.Stat(system); err != nil || info.Mode().Perm() != 0o644 {
		t.Fatalf("a 0600 system config stayed unreadable: %v %v", info.Mode(), err)
	}
	run(local(projectGitScript(other)))
	if git(shared, "config", "--get", "core.checkStat") != "minimal" || git(other, "config", "--get", "core.checkStat") != "minimal" {
		t.Fatal("both shares should compare by size and time")
	}
	sharedKey := projectGitKey(shared)
	cmd := exec.Command("git", "config", "--system", "--add", sharedKey, "/home/me/own.gitconfig")
	cmd.Env = env
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("the user's own include: %v %s", err, out)
	}

	run(local(projectGitForgetScript([]string{shared})))
	if got := git(shared, "config", "--get", "core.checkStat"); got != "" {
		t.Fatalf("a removed project still compares minimally: %q", got)
	}
	if got := git(other, "config", "--get", "core.checkStat"); got != "minimal" {
		t.Fatalf("the other project lost its setting: %q", got)
	}
	if got := git(root, "config", "--system", "--get-all", sharedKey); got != "/home/me/own.gitconfig" {
		t.Fatalf("the user's own include in that section: %q", got)
	}
	if _, err := os.Stat(config); err != nil {
		t.Fatalf("the include file went while another project uses it: %v", err)
	}
	run(local(projectGitForgetScript([]string{other})))
	run(local(projectGitForgetScript([]string{other})))
	if _, err := os.Stat(config); !os.IsNotExist(err) {
		t.Fatalf("the include file stayed with no project using it: %v", err)
	}
	data, err := os.ReadFile(system)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Count(string(data), "includeIf") != 1 || !strings.Contains(string(data), "own.gitconfig") || !strings.Contains(string(data), "name = Someone") {
		t.Fatalf("system config after removal:\n%s", data)
	}
}
