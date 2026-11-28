package modellimits

import "testing"

func TestWindowIgnoresTinyListedWindows(t *testing.T) {
	for n, want := range map[int]int{0: 0, 512: 0, 2047: 0, 2048: 2048, 128000: 128000} {
		if got := Window(n); got != want {
			t.Errorf("Window(%d) = %d, want %d", n, got, want)
		}
	}
}

func TestNameWindowReadsOnlyAWindowMark(t *testing.T) {
	cases := map[string]int{
		"qwen-3.8-27b-128k": 128_000,
		"Org/My_Model_32K":  32_000,
		"qwen:27b-128k":     128_000,
		"qwen3-128k:latest": 128_000,
		"qwen3-128k:8b":     128_000,
		"llama-3-1m":        1_000_000,
		"pythia-14m":        0,
		"smollm-135m":       0,
		"model-27b":         0,
		"128k":              0,
		"gpt-4o-2024-08-06": 0,
		"phi-3-mini-4k":     4_000,
		"model-0128k":       0,
		"model-3m":          0,
		"qwen:q4_k_m":       0,
	}
	for id, want := range cases {
		if got := NameWindow(id); got != want {
			t.Errorf("NameWindow(%q) = %d, want %d", id, got, want)
		}
	}
}

func TestLookupFindsBareIDsAndTheirSpellings(t *testing.T) {
	f, ok := Lookup("anthropic/claude-sonnet-4-5")
	if !ok || f.Window != 200000 || f.Output != 64000 || !f.Reasoning || !f.Images {
		t.Fatalf("claude-sonnet-4-5 = %+v, %v", f, ok)
	}
	// the prompt's limit where models.dev gives one (gpt-5.1: 272K of 400K)
	if f, ok := Lookup("GPT-5.1"); !ok || f.Window != 272000 || f.Output != 128000 {
		t.Fatalf("gpt-5.1 = %+v, %v", f, ok)
	}
	// a Bedrock inference profile: the geography comes off
	if f, ok := Lookup("us.anthropic.claude-sonnet-4-5-20250929-v1:0"); !ok || f.Window != 200000 {
		t.Fatalf("bedrock profile = %+v, %v", f, ok)
	}
	if f, ok := Lookup("gpt-4o:latest"); !ok || f.Window != 128000 || f.Images != true {
		t.Fatalf("gpt-4o:latest = %+v, %v", f, ok)
	}
	if _, ok := Lookup("auto"); ok {
		t.Fatal("a router is no model")
	}
	if _, ok := Lookup("no-such-model-anywhere"); ok {
		t.Fatal("an unknown id was found")
	}
}

func TestResolveOrder(t *testing.T) {
	yes, no := true, false
	// the vendor's list wins; a reply limit past the window is cut to it
	r := Resolve("claude-sonnet-4-5", Upstream{Context: 100000, Output: 200000, Images: &no})
	if r.Window != 100000 || r.WindowSource != FromUpstream || r.Output != 100000 || r.OutputSource != FromUpstream {
		t.Fatalf("upstream: %+v", r)
	}
	if r.Images || r.ImagesSource != FromUpstream || !r.Reasoning || r.ReasoningSource != FromCatalog {
		t.Fatalf("upstream flags: %+v", r)
	}
	// a window under LeastWindow says nothing: the table answers
	r = Resolve("openrouter/anthropic/claude-sonnet-4-5", Upstream{Context: 512})
	if r.Window != 200000 || r.WindowSource != FromCatalog || r.Output != 64000 || r.OutputSource != FromCatalog {
		t.Fatalf("catalog: %+v", r)
	}
	// unknown to the table: the name, else nothing
	r = Resolve("my-local-coder-64k", Upstream{Reasoning: &yes})
	if r.Window != 64000 || r.WindowSource != FromName || r.Output != 0 || r.OutputSource != "" || !r.Reasoning {
		t.Fatalf("name: %+v", r)
	}
	r = Resolve("my-local-coder", Upstream{})
	if r.Window != 0 || r.Output != 0 || r.Reasoning || r.Images || r.WindowSource != "" || r.ImagesSource != "" {
		t.Fatalf("unknown: %+v", r)
	}
}
