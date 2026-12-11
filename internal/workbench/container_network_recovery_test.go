package workbench

import (
	"errors"
	"testing"

	"github.com/sylvinus/agent-vm/internal/containerenv"
)

func TestStartMissingContainerNetwork(t *testing.T) {
	startErr := errors.New("network worker could not start")
	for _, tc := range []struct {
		name  string
		state containerenv.State
		start bool
	}{
		{"running with missing network worker", containerenv.State{Running: true, MountsReady: true, ResourcesVerified: true}, true},
		{"healthy", containerenv.State{Running: true, Ready: true, MountsReady: true, ResourcesVerified: true}, false},
		{"stopped", containerenv.State{MountsReady: true, ResourcesVerified: true}, false},
		{"missing mounts", containerenv.State{Running: true, ResourcesVerified: true}, false},
		{"unverified resources", containerenv.State{Running: true, MountsReady: true}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			called := false
			err := startMissingContainerNetwork(tc.state, func() error {
				called = true
				return startErr
			})
			if called != tc.start || tc.start && !errors.Is(err, startErr) || !tc.start && err != nil {
				t.Fatalf("start called=%t, err=%v, expected start=%t", called, err, tc.start)
			}
		})
	}
}
