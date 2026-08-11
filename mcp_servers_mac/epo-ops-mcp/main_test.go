package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestValidateCQLAcceptsCanonicalProximity(t *testing.T) {
	tests := []string{
		`ta=green prox/distance<=3 ta=energy`,
		`(ta=green prox/distance<=3 ta=energy) AND ti=battery`,
		`ta=adjust* prox/distance<=5/ordered=true ta=weight`,
		`ab=control prox/unit=sentence ab=threshold`,
	}

	for _, query := range tests {
		if err := validateCQL(query); err != nil {
			t.Errorf("validateCQL(%q) returned unexpected error: %v", query, err)
		}
	}
}

func TestValidateCQLRejectsFieldScopedProximityShorthand(t *testing.T) {
	query := `ta=(green prox/distance<=3 energy)`
	err := validateCQL(query)
	if err == nil {
		t.Fatal("expected shorthand proximity query to be rejected")
	}
	if !strings.Contains(err.Error(), "OPS 官方形式") {
		t.Fatalf("expected actionable canonical syntax message, got: %v", err)
	}
}

func TestValidateCQLRejectsMissingRightField(t *testing.T) {
	query := `ta=green prox/distance<=3 energy`
	err := validateCQL(query)
	if err == nil {
		t.Fatal("expected proximity query without right field to be rejected")
	}
	if !strings.Contains(err.Error(), "两侧必须显式携带字段") {
		t.Fatalf("expected missing-field message, got: %v", err)
	}
}

func TestValidateCQLRejectsCrossFieldProximity(t *testing.T) {
	query := `ti=green prox/distance<=3 ab=energy`
	err := validateCQL(query)
	if err == nil {
		t.Fatal("expected cross-field proximity query to be rejected")
	}
	if !strings.Contains(err.Error(), "两侧字段必须相同") {
		t.Fatalf("expected same-field message, got: %v", err)
	}
}

func TestValidateCQLRejectsMalformedProximityQualifier(t *testing.T) {
	query := `ta=green prox/distance=near ta=energy`
	err := validateCQL(query)
	if err == nil {
		t.Fatal("expected malformed proximity qualifier to be rejected")
	}
	if !strings.Contains(err.Error(), "prox 限定无效") {
		t.Fatalf("expected qualifier message, got: %v", err)
	}
}

func TestPublicationQueryUsesStrictlyEarlierCutoff(t *testing.T) {
	query, err := publicationQuery("ta=battery", "20240115")
	if err != nil {
		t.Fatalf("publicationQuery returned unexpected error: %v", err)
	}
	if !strings.Contains(query, `pd within "19000101 20240114"`) {
		t.Fatalf("query does not exclude the cutoff date: %s", query)
	}
	if _, err := publicationQuery("ta=battery", "20240230"); err == nil {
		t.Fatal("expected invalid calendar date to fail")
	}
}

func TestSearchOutputMetadataUsesDeterministicRequestBinding(t *testing.T) {
	args := SearchArgs{Keywords: "ta=battery", MaxResults: 80, PubDateBefore: "20240201"}
	request, queryHash, requestHash, queryID := buildSearchMetadata(args, `ta=battery AND pd within "19000101 20240131"`, "/workspace/evidence/epo.json")
	if request.OriginalKeywords != args.Keywords || request.NormalizedCQL == request.OriginalKeywords || request.MaxResults != 80 {
		t.Fatalf("unexpected request metadata: %#v", request)
	}
	if queryHash == requestHash || queryID != queryHash {
		t.Fatalf("query/request hashes are not independently bound: %q %q %q", queryHash, requestHash, queryID)
	}
	if framedSHA256("ab", "c") == framedSHA256("a", "bc") {
		t.Fatal("length framing must distinguish concatenation boundaries")
	}
	changed := args
	changed.OutputFile = "/workspace/evidence/other.json"
	_, _, changedRequestHash, _ := buildSearchMetadata(changed, request.NormalizedCQL, changed.OutputFile)
	if changedRequestHash == requestHash {
		t.Fatal("output path must be part of request hash")
	}
}

func TestToolHandlersRejectUnknownArguments(t *testing.T) {
	if _, err := handleSearchPatents(nil, nil, json.RawMessage(`{"keywords":"ta=battery","unknown":true}`)); err == nil {
		t.Fatal("search handler accepted an unknown argument")
	}
	if _, err := handleGetPatentFulltext(nil, nil, json.RawMessage(`{"doc_id":"EP1A1","unknown":true}`)); err == nil {
		t.Fatal("fulltext handler accepted an unknown argument")
	}
	if _, err := handleGetUsageStats(nil, nil, json.RawMessage(`{"time_range":"01/01/2026","unknown":true}`)); err == nil {
		t.Fatal("usage handler accepted an unknown argument")
	}
}

func TestToolsListSchemasRejectUnknownArguments(t *testing.T) {
	result := toolsListResult().(map[string]interface{})
	for _, raw := range result["tools"].([]map[string]interface{}) {
		schema := raw["inputSchema"].(map[string]interface{})
		if schema["additionalProperties"] != false {
			t.Fatalf("%s schema does not reject unknown arguments", raw["name"])
		}
	}
}

func TestSearchOutputCarriesVersionedToolRequestEvidence(t *testing.T) {
	args := SearchArgs{Keywords: "ta=battery", MaxResults: 80, PubDateBefore: "20240201"}
	request, queryHash, requestHash, queryID := buildSearchMetadata(args, "ta=battery", "")
	output := SearchOutput{
		EvidenceSchemaVersion: searchOutputEvidenceSchemaVersion,
		QueryID:               queryID,
		Request:               request,
		QuerySHA256:           queryHash,
		RequestSHA256:         requestHash,
		Results:               []SearchResultItem{{ID: "EP.1.A1", Rank: 1}},
		TotalResults:          1,
		Range:                 "1-1",
	}
	payload, err := json.Marshal(output)
	if err != nil {
		t.Fatal(err)
	}
	var decoded map[string]interface{}
	if err := json.Unmarshal(payload, &decoded); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"evidence_schema_version", "query_id", "request", "query_sha256", "request_sha256", "results", "total_results", "range"} {
		if _, ok := decoded[key]; !ok {
			t.Fatalf("SearchOutput missing %q: %s", key, payload)
		}
	}
	requestPayload, ok := decoded["request"].(map[string]interface{})
	if !ok {
		t.Fatalf("SearchOutput request is not an object: %s", payload)
	}
	for _, key := range []string{"original_keywords", "normalized_cql", "cutoff", "max_results", "output_path"} {
		if _, ok := requestPayload[key]; !ok {
			t.Fatalf("SearchOutput.request missing %q: %s", key, payload)
		}
	}
}

func TestWriteSearchOutputDoesNotReplaceSealedTarget(t *testing.T) {
	path := filepath.Join(t.TempDir(), "epo-search.json")
	t.Setenv("PATENT_WORKSPACE_ROOT", filepath.Dir(path))
	args := SearchArgs{Keywords: "ta=battery", MaxResults: 80, PubDateBefore: "20240201"}
	request, queryHash, requestHash, queryID := buildSearchMetadata(args, "ta=battery", path)
	output := SearchOutput{
		EvidenceSchemaVersion: searchOutputEvidenceSchemaVersion,
		QueryID:               queryID,
		Request:               request,
		QuerySHA256:           queryHash,
		RequestSHA256:         requestHash,
		Results:               []SearchResultItem{{ID: "EP.1.A1", Rank: 1}},
		TotalResults:          1,
		Range:                 "1-1",
	}
	if err := writeSearchOutput(path, output); err != nil {
		t.Fatalf("first publication failed: %v", err)
	}
	sealed, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	output.QueryID = "replacement"
	if err := writeSearchOutput(path, output); err == nil {
		t.Fatal("expected existing sealed output to reject replacement")
	}
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(sealed) {
		t.Fatalf("existing sealed output changed: before %q after %q", sealed, got)
	}
}

func TestWriteSearchOutputRejectsHardlinkAndSymlinkTargets(t *testing.T) {
	t.Run("hardlink", func(t *testing.T) {
		root := t.TempDir()
		t.Setenv("PATENT_WORKSPACE_ROOT", root)
		source := filepath.Join(root, "sealed-source.json")
		output := filepath.Join(root, "sealed-output.json")
		sealed := []byte("sealed bytes\n")
		if err := os.WriteFile(source, sealed, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Link(source, output); err != nil {
			t.Fatal(err)
		}
		before, err := os.Stat(source)
		if err != nil {
			t.Fatal(err)
		}
		if err := writeSearchOutput(output, testSearchOutput(output)); err == nil {
			t.Fatal("hardlink target was replaced")
		}
		after, err := os.Stat(source)
		if err != nil || !os.SameFile(before, after) {
			t.Fatalf("hardlink inode changed: before=%v after=%v err=%v", before, after, err)
		}
		got, err := os.ReadFile(source)
		if err != nil || string(got) != string(sealed) {
			t.Fatalf("hardlink bytes changed: %q err=%v", got, err)
		}
	})

	t.Run("symlink", func(t *testing.T) {
		root := t.TempDir()
		t.Setenv("PATENT_WORKSPACE_ROOT", root)
		target := filepath.Join(root, "sealed-target.json")
		output := filepath.Join(root, "sealed-output.json")
		sealed := []byte("sealed bytes\n")
		if err := os.WriteFile(target, sealed, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(target, output); err != nil {
			t.Fatal(err)
		}
		if err := writeSearchOutput(output, testSearchOutput(output)); err == nil {
			t.Fatal("symlink target was replaced")
		}
		got, err := os.ReadFile(target)
		if err != nil || string(got) != string(sealed) {
			t.Fatalf("symlink target bytes changed: %q err=%v", got, err)
		}
		info, err := os.Lstat(output)
		if err != nil || info.Mode()&os.ModeSymlink == 0 {
			t.Fatalf("output symlink changed: %#v err=%v", info, err)
		}
	})
}

func testSearchOutput(path string) SearchOutput {
	args := SearchArgs{Keywords: "ta=battery", MaxResults: 80, PubDateBefore: "20240201", OutputFile: path}
	request, querySHA256, requestSHA256, queryID := buildSearchMetadata(args, "ta=battery", path)
	return SearchOutput{
		EvidenceSchemaVersion: searchOutputEvidenceSchemaVersion,
		QueryID:               queryID,
		Request:               request,
		QuerySHA256:           querySHA256,
		RequestSHA256:         requestSHA256,
		Results:               []SearchResultItem{{ID: "EP.1.A1", Rank: 1}},
		TotalResults:          1,
		Range:                 "1-1",
	}
}

func TestWriteSearchOutputRejectsReplacedParent(t *testing.T) {
	root := t.TempDir()
	parent := filepath.Join(root, "evidence")
	if err := os.Mkdir(parent, 0o700); err != nil {
		t.Fatal(err)
	}
	outside := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	output := filepath.Join(parent, "raw.json")
	if err := os.Rename(parent, filepath.Join(root, "evidence-sealed")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, parent); err != nil {
		t.Fatal(err)
	}
	if err := writeSearchOutput(output, testSearchOutput(output)); err == nil {
		t.Fatal("replaced parent was accepted")
	}
	if _, err := os.Stat(filepath.Join(outside, "raw.json")); !os.IsNotExist(err) {
		t.Fatalf("replaced parent received output: %v", err)
	}
	if leftovers, err := filepath.Glob(filepath.Join(outside, ".epo-search-*.json")); err != nil || len(leftovers) != 0 {
		t.Fatalf("temporary files leaked outside held parent: %v %v", leftovers, err)
	}
}

func TestWorkspaceOutputHandleRejectsParentReplacementAfterOpen(t *testing.T) {
	root := t.TempDir()
	parent := filepath.Join(root, "evidence")
	if err := os.Mkdir(parent, 0o700); err != nil {
		t.Fatal(err)
	}
	outside := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	output := filepath.Join(parent, "raw.json")
	handle, err := openWorkspaceOutput(output)
	if err != nil {
		t.Fatal(err)
	}
	sealedParent := filepath.Join(root, "evidence-sealed")
	if err := os.Rename(parent, sealedParent); err != nil {
		handle.Close()
		t.Fatal(err)
	}
	if err := os.Symlink(outside, parent); err != nil {
		handle.Close()
		t.Fatal(err)
	}
	err = handle.publish(testSearchOutput(output))
	closeErr := handle.Close()
	if err == nil {
		t.Fatal("parent replacement after open was accepted")
	}
	if closeErr != nil {
		t.Fatalf("closing output handle: %v", closeErr)
	}
	if _, statErr := os.Stat(filepath.Join(outside, "raw.json")); !os.IsNotExist(statErr) {
		t.Fatalf("replaced parent received output: %v", statErr)
	}
	if leftovers, globErr := filepath.Glob(filepath.Join(sealedParent, ".epo-search-*.json")); globErr != nil || len(leftovers) != 0 {
		t.Fatalf("temporary files leaked in held parent: %v %v", leftovers, globErr)
	}
}

func TestWriteSearchOutputRejectsReplacedWorkspaceRoot(t *testing.T) {
	root := t.TempDir()
	rootLink := filepath.Join(t.TempDir(), "workspace")
	if err := os.Symlink(root, rootLink); err != nil {
		t.Fatal(err)
	}
	parent := filepath.Join(root, "evidence")
	if err := os.Mkdir(parent, 0o700); err != nil {
		t.Fatal(err)
	}
	outside := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", rootLink)
	output := filepath.Join(rootLink, "evidence", "raw.json")
	if err := os.Remove(rootLink); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, rootLink); err != nil {
		t.Fatal(err)
	}
	if err := writeSearchOutput(output, testSearchOutput(output)); err == nil {
		t.Fatal("replaced workspace root was accepted")
	}
	if _, err := os.Stat(filepath.Join(outside, "evidence", "raw.json")); !os.IsNotExist(err) {
		t.Fatalf("replaced workspace root received output: %v", err)
	}
}

func TestWriteSearchOutputRejectsReplacedParentSymlink(t *testing.T) {
	root := t.TempDir()
	target := filepath.Join(root, "evidence-target")
	if err := os.Mkdir(target, 0o700); err != nil {
		t.Fatal(err)
	}
	parent := filepath.Join(root, "evidence")
	if err := os.Symlink(target, parent); err != nil {
		t.Fatal(err)
	}
	outside := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	output := filepath.Join(parent, "raw.json")
	if err := os.Remove(parent); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, parent); err != nil {
		t.Fatal(err)
	}
	if err := writeSearchOutput(output, testSearchOutput(output)); err == nil {
		t.Fatal("replaced parent symlink was accepted")
	}
	if _, err := os.Stat(filepath.Join(outside, "raw.json")); !os.IsNotExist(err) {
		t.Fatalf("replaced parent symlink received output: %v", err)
	}
}

func TestToDocDBRejectsUnsupportedCNFulltext(t *testing.T) {
	if _, err := toDocDB("CN112668069A"); err == nil || !strings.Contains(err.Error(), "does not support CN") {
		t.Fatalf("expected CN fulltext to be rejected locally, got: %v", err)
	}
	if got, err := toDocDB("EP3416029A1"); err != nil || got != "EP.3416029.A1" {
		t.Fatalf("expected non-CN publication to remain supported, got %q, %v", got, err)
	}
}

func TestWorkspaceOutputPathRequiresConfiguredWorkspaceContainment(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	output := filepath.Join(workspace, "CN1", "attempts", "search.json")
	if err := os.MkdirAll(filepath.Dir(output), 0755); err != nil {
		t.Fatal(err)
	}
	resolved, err := workspaceOutputPath(output)
	expectedDir, err := filepath.EvalSymlinks(filepath.Dir(output))
	expected := filepath.Join(expectedDir, filepath.Base(output))
	if err != nil || resolved != expected {
		t.Fatalf("expected contained output path, got %q, %v", resolved, err)
	}
	if _, err := workspaceOutputPath(filepath.Join(filepath.Dir(workspace), "outside.json")); err == nil {
		t.Fatal("expected path outside workspace to fail")
	}
	if _, err := workspaceOutputPath("relative.json"); err == nil {
		t.Fatal("expected relative path to fail")
	}
	outside := t.TempDir()
	link := filepath.Join(workspace, "escape")
	if err := os.Symlink(outside, link); err != nil {
		t.Fatal(err)
	}
	if _, err := workspaceOutputPath(filepath.Join(link, "outside.json")); err == nil {
		t.Fatal("expected symlinked path outside workspace to fail")
	}
}
