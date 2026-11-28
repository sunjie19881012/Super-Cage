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
	// A second connection finds everything in place.
	for range 2 {
		cmd := exec.Command("bash", "--noprofile", "--norc", "-c", "sudo() { \"$@\"; }\n"+script)
		cmd.Env = env
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("script failed: %v %s", err, out)
		}
	}
	if got := git(shared, "config", "--get", "core.checkStat"); got != "minimal" {
		t.Fatalf("shared repository: core.checkStat = %q", got)
	}
	if got := git(other, "config", "--get", "core.checkStat"); got != "" {
		t.Fatalf("a repository outside the share: core.checkStat = %q", got)
	}
	if data, err := os.ReadFile(system); err != nil || strings.Count(string(data), "includeIf") != 1 {
		t.Fatalf("system config: %q %v", data, err)
	}
	if projectGitScript("/a\nb") != "" {
		t.Fatal("a path Git cannot store got a script")
	}
}
