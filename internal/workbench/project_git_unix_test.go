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
	if os.Geteuid() != 0 {
		if err := os.Chmod(config, 0); err != nil {
			t.Fatal(err)
		}
		run(strings.ReplaceAll(projectGitScript(other), shellescape.Quote(projectGitConfig), shellescape.Quote(config)))
		if got := git(other, "config", "--get", "core.checkStat"); got != "" {
			t.Fatalf("an unreadable config was included: core.checkStat = %q", got)
		}
		if data, _ := os.ReadFile(system); strings.Count(string(data), "includeIf") != 1 {
			t.Fatalf("an unreadable config was included: %q", data)
		}
	}
	if projectGitScript("/a\nb") != "" {
		t.Fatal("a path Git cannot store got a script")
	}
}
