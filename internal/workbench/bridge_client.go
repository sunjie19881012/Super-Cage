package workbench

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/sylvinus/agent-vm/internal/host"
)

// BridgeAgentRequest uses only the scoped credential and its private local
// socket. It neither reads control.json nor establishes a desktop session.
func BridgeAgentRequest(ctx context.Context, file, method, path string, body io.Reader, contentType string) (AgentResponse, error) {
	var result AgentResponse
	u, err := url.Parse(path)
	if err != nil || u.IsAbs() || u.Host != "" || u.RawPath != "" || u.Fragment != "" ||
		!strings.HasPrefix(u.Path, "/api/") || !agentPlainPath(u.Path) || strings.ContainsAny(path, "\r\n\\#") {
		return result, &AgentError{Code: "invalid_input", Message: "Bridge requests need a relative /api/ path."}
	}
	if err := host.CheckPrivateFile(file); err != nil {
		return result, &AgentError{Code: "bridge_credential_invalid", Message: "Use a private Cage bridge credential file."}
	}
	f, err := os.Open(file)
	if err != nil {
		return result, err
	}
	raw, err := io.ReadAll(io.LimitReader(f, (8<<10)+1))
	_ = f.Close()
	var key bridgeCredential
	if err != nil || len(raw) > 8<<10 || json.Unmarshal(raw, &key) != nil || !mobileID(key.ID) ||
		!proofSecret.MatchString(key.Secret) || !filepath.IsAbs(key.Socket) ||
		key.Socket != filepath.Clean(key.Socket) || filepath.Base(key.Socket) != bridgeSocketName {
		return result, &AgentError{Code: "bridge_credential_invalid", Message: "The Cage bridge credential has an invalid format."}
	}
	parent, err := os.Lstat(filepath.Dir(key.Socket))
	if err != nil || !parent.IsDir() || parent.Mode().Perm()&0077 != 0 {
		return result, &AgentError{Code: "service_unavailable", Message: "The private local Cage bridge socket is unavailable."}
	}
	socket, err := os.Lstat(key.Socket)
	if err != nil || socket.Mode()&os.ModeSocket == 0 || socket.Mode().Perm()&0077 != 0 {
		return result, &AgentError{Code: "service_unavailable", Message: "The private local Cage bridge socket is unavailable."}
	}

	dialer := net.Dialer{Timeout: 4 * time.Second}
	transport := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return dialer.DialContext(ctx, "unix", key.Socket)
	}}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: 90 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
	req, err := http.NewRequestWithContext(ctx, method, "http://bridge.local"+path, body)
	if err != nil {
		return result, err
	}
	req.Header.Set("Authorization", "Bearer "+key.ID+"."+key.Secret)
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	response, err := client.Do(req)
	if err != nil {
		return result, &AgentError{Code: "outcome_unknown", Message: "The bridge request did not return a receipt. Inspect the session before retrying."}
	}
	defer response.Body.Close()
	result.HTTPStatus, result.ContentType = response.StatusCode, response.Header.Get("Content-Type")
	data, err := io.ReadAll(io.LimitReader(response.Body, (4<<20)+1))
	if err != nil || len(data) > 4<<20 {
		return result, &AgentError{Code: "invalid_response", Message: "Cage bridge response could not be read."}
	}
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		refusal := agentHTTPError(response.StatusCode)
		switch response.StatusCode {
		case http.StatusForbidden:
			refusal.Code = "bridge_forbidden"
		case http.StatusUnauthorized:
			refusal.Code = "bridge_credential_invalid"
		}
		refusal.Message += " " + agentRedact(strings.TrimSpace(string(data)))
		return result, refusal
	}
	if response.StatusCode == http.StatusNoContent || method == http.MethodHead {
		return result, nil
	}
	if !json.Valid(data) {
		return result, errors.New("invalid Cage bridge JSON response")
	}
	result.Data = data
	return result, nil
}
