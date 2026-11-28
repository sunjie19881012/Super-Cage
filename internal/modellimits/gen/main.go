// Command gen writes limits.json.gz, the table internal/modellimits answers
// from, out of a models.dev catalog (https://models.dev/api.json, MIT).
//
//	curl -fsS https://models.dev/api.json | go run ./internal/modellimits/gen > internal/modellimits/limits.json.gz
//	go run ./internal/modellimits/gen -in api.json.gz > internal/modellimits/limits.json.gz
//
// Each model is counted under its bare id (lower case, without the vendor's
// prefix) once for every provider that lists it, as magpie 0.1.4823 counts
// it (internal/catalog/catalog.go, loadGen): the window is the input limit
// where one is given (held to the context when that is smaller), a window
// or reply limit is the size most providers give (a tie goes to the
// smaller), and a model reasons or takes images when more providers say so
// than say not. Sizes under 2048 say nothing. Routers (auto, default, free)
// are not models.
package main

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"sort"
	"strings"
)

type model struct {
	ID        string `json:"id"`
	Reasoning bool   `json:"reasoning"`
	Options   []struct {
		Type   string   `json:"type"`
		Values []string `json:"values"`
	} `json:"reasoning_options"`
	Modalities struct {
		Input []string `json:"input"`
	} `json:"modalities"`
	Limit struct {
		Context int `json:"context"`
		Input   int `json:"input"`
		Output  int `json:"output"`
	} `json:"limit"`
}

type provider struct {
	Models map[string]model `json:"models"`
}

const leastWindow = 2048

func window(n int) int {
	if n < leastWindow {
		return 0
	}
	return n
}

// promptWindow is magpie's mdModel.window.
func (m model) promptWindow() int {
	in, ctx := window(m.Limit.Input), window(m.Limit.Context)
	if in > 0 {
		if ctx > 0 && ctx < in {
			return ctx
		}
		return in
	}
	return ctx
}

func (m model) efforts() bool {
	for _, o := range m.Options {
		if o.Type == "effort" && len(o.Values) > 0 {
			return true
		}
	}
	return false
}

func bareID(id string) string {
	id = strings.ToLower(id)
	if i := strings.LastIndexByte(id, '/'); i >= 0 {
		id = id[i+1:]
	}
	return id
}

var routers = map[string]bool{"auto": true, "default": true, "free": true}

// mostGiven is magpie's: the size most providers give, a tie to the smaller.
func mostGiven(by map[int]int) int {
	best, n := 0, 0
	for w, c := range by {
		if c > n || c == n && w < best {
			best, n = w, c
		}
	}
	return best
}

func main() {
	in := flag.String("in", "", "models.dev api.json or api.json.gz (default: standard input)")
	flag.Parse()
	var r io.Reader = os.Stdin
	if *in != "" {
		f, err := os.Open(*in)
		if err != nil {
			fail(err)
		}
		defer f.Close()
		r = f
	}
	raw, err := io.ReadAll(r)
	if err != nil {
		fail(err)
	}
	if bytes.HasPrefix(raw, []byte{0x1f, 0x8b}) {
		zr, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			fail(err)
		}
		if raw, err = io.ReadAll(zr); err != nil {
			fail(err)
		}
	}
	var catalog map[string]provider
	if err := json.Unmarshal(raw, &catalog); err != nil {
		fail(err)
	}
	sizes, outs := map[string]map[int]int{}, map[string]map[int]int{}
	reasons, images := map[string]int{}, map[string]int{}
	for _, p := range catalog {
		for id, m := range p.Models {
			b := bareID(id)
			if routers[b] {
				continue
			}
			if m.Reasoning || m.efforts() {
				reasons[b]++
			} else {
				reasons[b]--
			}
			seen := false
			for _, k := range m.Modalities.Input {
				seen = seen || k == "image"
			}
			if seen {
				images[b]++
			} else {
				images[b]--
			}
			if w := m.promptWindow(); w > 0 {
				if sizes[b] == nil {
					sizes[b] = map[int]int{}
				}
				sizes[b][w]++
			}
			if o := m.Limit.Output; o > 0 {
				if outs[b] == nil {
					outs[b] = map[int]int{}
				}
				outs[b][o]++
			}
		}
	}
	ids := make([]string, 0, len(reasons))
	for b := range reasons {
		ids = append(ids, b)
	}
	sort.Strings(ids)
	// [window, reply limit, flags]: flags 1 = reasons, 2 = takes images
	var body bytes.Buffer
	body.WriteString("{")
	for i, b := range ids {
		flags := 0
		if reasons[b] > 0 {
			flags |= 1
		}
		if images[b] > 0 {
			flags |= 2
		}
		key, _ := json.Marshal(b)
		if i > 0 {
			body.WriteString(",")
		}
		fmt.Fprintf(&body, "%s:[%d,%d,%d]", key, mostGiven(sizes[b]), mostGiven(outs[b]), flags)
	}
	body.WriteString("}\n")
	zw, err := gzip.NewWriterLevel(os.Stdout, gzip.BestCompression)
	if err != nil {
		fail(err)
	}
	if _, err := zw.Write(body.Bytes()); err != nil {
		fail(err)
	}
	if err := zw.Close(); err != nil {
		fail(err)
	}
}

func fail(err error) {
	fmt.Fprintln(os.Stderr, "gen:", err)
	os.Exit(1)
}
