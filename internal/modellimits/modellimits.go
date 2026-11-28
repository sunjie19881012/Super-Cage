// Package modellimits says what a model's context window, reply limit,
// reasoning and image input are when the vendor's own model list leaves
// them out. It follows the rules magpie 0.1.4823 applies to the same
// question (internal/catalog and internal/provider there: Window,
// ListedWindow, NameWindow, ReplyLimit, OutputWithin, Decorate): the
// vendor's word first, then what most of models.dev's providers say of a
// model of the same bare id, then a window the id's name gives, else
// nothing, which leaves the agent's own default.
//
// The table is limits.json.gz, made by ./gen from models.dev's catalog. It
// is unpacked the first time a model is looked up, when a user fetches a
// model list, and never at start.
package modellimits

import (
	"bytes"
	"compress/gzip"
	_ "embed"
	"encoding/json"
	"io"
	"strconv"
	"strings"
	"sync"
)

//go:generate sh -c "curl -fsS https://models.dev/api.json | go run ./gen > limits.json.gz"

//go:embed limits.json.gz
var tableGz []byte

// LeastWindow is the smallest window a list is taken at its word for
// (magpie catalog.LeastWindow): less holds no agent's system prompt, and a
// relay listing 512 means it doesn't know.
const LeastWindow = 2048

// Facts is what the table holds for one bare id.
type Facts struct {
	Window    int
	Output    int
	Reasoning bool
	Images    bool
}

var table = sync.OnceValue(func() map[string]Facts {
	out := map[string]Facts{}
	zr, err := gzip.NewReader(bytes.NewReader(tableGz))
	if err != nil {
		return out
	}
	raw, err := io.ReadAll(zr)
	if err != nil {
		return out
	}
	var rows map[string][3]int
	if json.Unmarshal(raw, &rows) != nil {
		return out
	}
	for id, r := range rows {
		out[id] = Facts{Window: r[0], Output: r[1], Reasoning: r[2]&1 != 0, Images: r[2]&2 != 0}
	}
	return out
})

// Window is n as a context window: n, or 0 (not known) under LeastWindow.
func Window(n int) int {
	if n < LeastWindow {
		return 0
	}
	return n
}

// BareID is a model id in lower case without the vendor's prefix
// (openrouter's "anthropic/claude-sonnet-4.5" is "claude-sonnet-4.5").
func BareID(id string) string {
	id = strings.ToLower(strings.TrimSpace(id))
	if i := strings.LastIndexByte(id, '/'); i >= 0 {
		id = id[i+1:]
	}
	return id
}

var bedrockGeos = []string{"global.", "us.", "us-gov.", "eu.", "apac.", "jp.", "au.", "ca.", "in."}

// Lookup is what the table says of a model of this id: its bare id, else
// without a Bedrock geography, a "(…)" suffix or an Ollama-style ":tag"
// (magpie catalog.found).
func Lookup(id string) (Facts, bool) {
	t := table()
	b := BareID(id)
	if f, ok := t[b]; ok {
		return f, true
	}
	for _, g := range bedrockGeos {
		if r, ok := strings.CutPrefix(b, g); ok && strings.Contains(r, ".") {
			if f, ok := t[r]; ok {
				return f, true
			}
			b = r
			break
		}
	}
	if i := strings.IndexByte(b, '('); i > 0 && strings.HasSuffix(b, ")") {
		if f, ok := t[b[:i]]; ok {
			return f, true
		}
		b = b[:i]
	}
	if i := strings.IndexByte(b, ':'); i > 0 {
		f, ok := t[b[:i]]
		return f, ok
	}
	return Facts{}, false
}

// NameWindow is the window a model's name says it has ("qwen-3.8-27b-128k",
// "qwen:27b-128k"): a last part that is a number and k (4 to 2048) or m (1,
// 2, 4, 5, 8 or 10), set apart by "-", "_" or " " (magpie
// catalog.NameWindow). A size (27b), a date or a quant is no window.
func NameWindow(id string) int {
	b := BareID(id)
	if name, tag, ok := strings.Cut(b, ":"); ok {
		if n := nameWindow(tag); n > 0 {
			return n
		}
		if tag == "latest" || strings.HasSuffix(tag, "b") && strings.Trim(tag[:len(tag)-1], "0123456789.") == "" {
			return nameWindow(name)
		}
		return 0
	}
	return nameWindow(b)
}

func nameWindow(id string) int {
	i := strings.LastIndexAny(id, "-_ ")
	if i <= 0 || i+1 >= len(id) {
		return 0
	}
	tail := id[i+1:]
	unit := tail[len(tail)-1]
	if unit != 'k' && unit != 'm' {
		return 0
	}
	num := tail[:len(tail)-1]
	if num == "" || len(num) > 4 || num[0] == '0' || strings.Trim(num, "0123456789") != "" {
		return 0
	}
	n, _ := strconv.Atoi(num)
	switch {
	case unit == 'k' && n >= 4 && n <= 2048:
		return n * 1_000
	case unit == 'm' && (n == 1 || n == 2 || n == 4 || n == 5 || n == 8 || n == 10):
		return n * 1_000_000
	}
	return 0
}

// Where a resolved value came from.
const (
	FromUpstream = "upstream"
	FromCatalog  = "catalog"
	FromName     = "name"
)

// Upstream is what the vendor's list said of a model: 0 and nil are "said
// nothing".
type Upstream struct {
	Context   int
	Output    int
	Reasoning *bool
	Images    *bool
}

// Resolved is a model's facts as an agent is told them, each with where it
// came from ("" when nothing said it).
type Resolved struct {
	Window          int
	Output          int
	Reasoning       bool
	Images          bool
	WindowSource    string
	OutputSource    string
	ReasoningSource string
	ImagesSource    string
}

// Resolve answers each fact of model id from the vendor's list, then the
// table, then (the window alone) its name. The reply limit is kept within
// the window, as magpie hands the pair out (OutputWithin). A model reasons
// when either the list or the table says so (Decorate).
func Resolve(id string, up Upstream) Resolved {
	var r Resolved
	known, inTable := Lookup(id)
	switch {
	case Window(up.Context) > 0:
		r.Window, r.WindowSource = up.Context, FromUpstream
	case inTable && known.Window > 0:
		r.Window, r.WindowSource = known.Window, FromCatalog
	default:
		if n := NameWindow(id); n > 0 {
			r.Window, r.WindowSource = n, FromName
		}
	}
	switch {
	case up.Output > 0:
		r.Output, r.OutputSource = up.Output, FromUpstream
	case inTable && known.Output > 0:
		r.Output, r.OutputSource = known.Output, FromCatalog
	}
	if r.Window > 0 && r.Output > r.Window {
		r.Output = r.Window
	}
	switch {
	case up.Reasoning != nil && *up.Reasoning:
		r.Reasoning, r.ReasoningSource = true, FromUpstream
	case inTable && known.Reasoning:
		r.Reasoning, r.ReasoningSource = true, FromCatalog
	case up.Reasoning != nil:
		r.ReasoningSource = FromUpstream
	}
	switch {
	case up.Images != nil:
		r.Images, r.ImagesSource = *up.Images, FromUpstream
	case inTable:
		r.Images, r.ImagesSource = known.Images, FromCatalog
	}
	return r
}
