package containerenv

import (
	"errors"
	"net"
	"net/netip"
	"path/filepath"
	"testing"
	"time"

	"github.com/sylvinus/agent-vm/internal/cage"
)

func TestPrivateSSHPolicy(t *testing.T) {
	profile := t.TempDir()
	routes, err := loadPrivateSSH(profile)
	if err != nil || len(routes) != 0 {
		t.Fatalf("unexpected default routes: %v, %v", routes, err)
	}
	path := filepath.Join(profile, privateSSHFile)
	err = writePrivateJSON(path, []string{"127.0.0.1:22022", "172.16.100.100:22", "172.16.100.101:22", "172.16.100.100:48001", "172.16.100.100:48003", "172.16.100.100:48010"})
	if err != nil {
		t.Fatal(err)
	}
	routes, err = loadPrivateSSH(profile)
	if err != nil {
		t.Fatal(err)
	}
	for _, pair := range [][2]string{
		{GatewayIP + ":22022", "127.0.0.1:22022"},
		{"172.16.100.100:22", "172.16.100.100:22"},
		{"172.16.100.101:22", "172.16.100.101:22"},
		{"172.16.100.100:48001", "172.16.100.100:48001"},
		{"172.16.100.100:48003", "172.16.100.100:48003"},
		{"172.16.100.100:48010", "172.16.100.100:48010"},
	} {
		if got := routes[netip.MustParseAddrPort(pair[0])]; got.String() != pair[1] {
			t.Fatalf("%s maps to %s, want %s", pair[0], got, pair[1])
		}
	}
}

func TestPrivateSSHRejectsUnlistedAndAmbiguousTargets(t *testing.T) {
	for _, targets := range [][]string{
		{"172.16.100.100:443"},
		{"172.16.100.100:48002"},
		{"172.16.100.100:48004"},
		{"172.16.100.101:48001"},
		{"172.16.100.99:48010"},
		{"172.16.100.0/24"},
		{"server.example:22"},
		{"1.1.1.1:22"},
		{"169.254.169.254:22"},
		{"[::ffff:172.16.100.100]:22"},
		{GatewayIP + ":22"},
		{"127.0.0.1:53"},
		{"172.16.100.100:22", "172.16.100.100:22"},
	} {
		profile := t.TempDir()
		if err := writePrivateJSON(filepath.Join(profile, privateSSHFile), targets); err != nil {
			t.Fatal(err)
		}
		if _, err := loadPrivateSSH(profile); err == nil {
			t.Errorf("accepted %v", targets)
		}
	}
}

func TestPrivateSSHOnlyDialsAllowedTCPWhileGateIsOpen(t *testing.T) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	target := listener.Addr().(*net.TCPAddr).AddrPort()
	dst := netip.AddrPortFrom(netip.MustParseAddr(GatewayIP), target.Port())
	routes := privateSSHRoutes{dst: target}
	gate, err := cage.NewEgressGate(cage.DefaultConfig())
	if err != nil {
		t.Fatal(err)
	}
	defer gate.Close("test complete")
	config := networkConfiguration(gate, nil)
	routes.apply(gate, &config)

	if config.Outbound.Allows("tcp", dst) {
		t.Fatal("private SSH bypassed the closed gate")
	}
	if err := gate.BeginCheck(); err != nil {
		t.Fatal(err)
	}
	if config.Outbound.Allows("tcp", dst) {
		t.Fatal("private SSH bypassed the checking gate")
	}
	state, checkedAt := gate.Status(), time.Now()
	report := cage.SafetyReport{Policy: cage.SafetyPolicyVersion, ID: "private-ssh-test", RunID: state.RunID, CheckID: state.CheckID, Configuration: state.Configuration, CreatedAt: checkedAt}
	for _, id := range []string{"egress_policy", "proxy_transport", "dns_transport", "guest_settings", "browser_settings", "filesystem_boundary", "management_boundary", "fail_closed", "udp_policy", "ipv6_policy", "exit_consistency"} {
		report.Checks = append(report.Checks, cage.SafetyCheck{ID: id, Title: id, Critical: true, State: cage.CheckPassed, Evidence: "test fixture", CheckedAt: checkedAt})
	}
	if err := gate.Grant(report); err != nil {
		t.Fatal(err)
	}
	if !config.Outbound.Allows("tcp", dst) {
		t.Fatal("configured SSH destination denied")
	}
	conn, err := config.DialContext(t.Context(), "tcp", dst.String())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	accepted, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer accepted.Close()
	if accepted.RemoteAddr().String() != conn.LocalAddr().String() {
		t.Fatal("connection did not reach the configured listener")
	}
	if config.Outbound.Allows("udp", dst) {
		t.Fatal("SSH rule allowed UDP")
	}
	for _, address := range []string{GatewayIP + ":80", "172.16.100.99:22", "169.254.169.254:22"} {
		if config.Outbound.Allows("tcp", netip.MustParseAddrPort(address)) {
			t.Errorf("unexpected access to %s", address)
		}
		dialed, err := config.DialContext(t.Context(), "tcp", address)
		if dialed != nil {
			dialed.Close()
		}
		if !errors.Is(err, cage.ErrGateClosed) {
			t.Errorf("dial to %s should fail at the original public gate, got %v", address, err)
		}
	}
	publicAddress := netip.MustParseAddrPort("1.1.1.1:443")
	if config.Outbound.Allows("tcp", publicAddress) != gate.Allows("tcp", publicAddress) {
		t.Fatal("private SSH changed the public egress policy")
	}
	gate.Close("pause test")
	if config.Outbound.Allows("tcp", dst) {
		t.Fatal("paused gate still allows new SSH connections")
	}
	if _, err := conn.Write([]byte("SSH-2.0-test\r\n")); err == nil {
		t.Fatal("paused gate did not revoke the established SSH connection")
	}
}
