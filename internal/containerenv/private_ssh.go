package containerenv

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"path/filepath"

	"github.com/containers/gvisor-tap-vsock/pkg/types"
	"github.com/sylvinus/agent-vm/internal/cage"
	"github.com/sylvinus/agent-vm/internal/host"
)

const privateSSHFile = "private-ssh.json"

type privateSSHRoutes map[netip.AddrPort]netip.AddrPort

// The policy belongs to the container host. It is not part of the guest's
// public proxy configuration or the directories shared with the guest.
func loadPrivateSSH(profile string) (privateSSHRoutes, error) {
	path := filepath.Join(profile, privateSSHFile)
	if err := host.CheckPrivateFile(path); err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, fmt.Errorf("%s: %w", privateSSHFile, err)
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()

	const maxPolicySize = 4096
	data, err := io.ReadAll(io.LimitReader(file, maxPolicySize+1))
	if err != nil {
		return nil, err
	}
	var targets []netip.AddrPort
	if len(data) > maxPolicySize || json.Unmarshal(data, &targets) != nil || targets == nil {
		return nil, fmt.Errorf("%s must contain a JSON array of numeric TCP destinations", privateSSHFile)
	}
	if len(targets) > 32 {
		return nil, fmt.Errorf("%s supports up to 32 private TCP destinations", privateSSHFile)
	}

	gateway := netip.MustParseAddr(GatewayIP)
	subnet := netip.PrefixFrom(gateway, 24).Masked()
	loopback := netip.MustParseAddr("127.0.0.1")
	routes := make(privateSSHRoutes, len(targets))
	for _, target := range targets {
		address, port := target.Addr(), target.Port()
		guest := target
		if !cage.IsPrivateForwardTarget(target) || subnet.Contains(address) {
			return nil, fmt.Errorf("%s: invalid private TCP destination %q", privateSSHFile, target)
		}
		if address == loopback {
			guest = netip.AddrPortFrom(gateway, port)
		}
		if _, exists := routes[guest]; exists {
			return nil, fmt.Errorf("%s: duplicate private TCP destination %q", privateSSHFile, target)
		}
		routes[guest] = target
	}
	return routes, nil
}

func (routes privateSSHRoutes) apply(gate *cage.EgressGate, configuration *types.Configuration) {
	if len(routes) == 0 {
		return
	}
	publicOutbound, publicDial := configuration.Outbound, configuration.DialContext
	configuration.Outbound = func(network string, dst netip.AddrPort) bool {
		if _, ok := routes[dst]; network == "tcp" && ok {
			return gate.PrivateForwardAllowed()
		}
		return publicOutbound.Allows(network, dst)
	}
	configuration.DialContext = func(request context.Context, network, address string) (net.Conn, error) {
		dst, _ := netip.ParseAddrPort(address)
		if target, ok := routes[dst]; network == "tcp" && ok {
			return gate.DialPrivateForward(request, target)
		}
		return publicDial(request, network, address)
	}
}
