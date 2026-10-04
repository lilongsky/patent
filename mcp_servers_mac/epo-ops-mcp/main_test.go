package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	epo "github.com/patent-dev/epo-ops"
)

func TestMCPDeadlineThenExplicitStopSuppressesFailurePublication(t *testing.T) {
	for _, stop := range []string{"cancel", "eof", "deadline_only"} {
		t.Run(stop, func(t *testing.T) {
			caller := t.TempDir()
			root := filepath.Join(caller, "workspace", "case")
			if err := os.MkdirAll(root, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(root, "workflow_state.json"), []byte(`{"revision":0}`), 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
			artifact := filepath.Join(root, "failure.json")
			inputR, inputW := io.Pipe()
			outputR, outputW := io.Pipe()
			defer inputR.Close()
			defer inputW.Close()
			defer outputR.Close()
			defer outputW.Close()
			deadlineReached, release, finished := make(chan struct{}), make(chan struct{}), make(chan struct{})
			executions := make(chan *toolExecution, 1)
			responses := make(chan map[string]interface{}, 8)
			go func() {
				defer close(responses)
				scanner := bufio.NewScanner(outputR)
				for scanner.Scan() {
					var response map[string]interface{}
					if json.Unmarshal(scanner.Bytes(), &response) == nil {
						responses <- response
					}
				}
			}()
			go func() {
				serveMCP(inputR, outputW, 30*time.Millisecond, func(ctx context.Context, _ ToolCallParams) (string, error) {
					executions <- ctx.Value(executionKey{}).(*toolExecution)
					<-ctx.Done()
					close(deadlineReached)
					<-release
					handle, err := openWorkspaceOutputForRoot(root, artifact)
					if err != nil {
						return "", err
					}
					defer handle.Close()
					err = publishSearchForRequest(ctx, handle, SearchOutput{EvidenceSchemaVersion: 3, Status: "failed", Error: "deadline reached", Results: []SearchResultItem{}})
					return "", err
				})
				outputW.Close()
				close(finished)
			}()
			send := func(value interface{}) {
				raw, _ := json.Marshal(value)
				if _, err := fmt.Fprintf(inputW, "%s\n", raw); err != nil {
					t.Fatal(err)
				}
			}
			send(map[string]interface{}{"id": 2, "method": "tools/call", "params": map[string]interface{}{"name": "controlled", "arguments": map[string]interface{}{}}})
			select {
			case <-deadlineReached:
			case <-time.After(2 * time.Second):
				t.Fatal("deadline not reached")
			}
			execution := <-executions
			if stop == "cancel" {
				send(map[string]interface{}{"method": "notifications/cancelled", "params": map[string]interface{}{"requestId": 2}})
				send(map[string]interface{}{"id": 3, "method": "tools/list"})
				select {
				case response := <-responses:
					if response["id"] != float64(3) {
						t.Fatalf("unexpected before release: %v", response)
					}
				case <-time.After(2 * time.Second):
					t.Fatal("cancel/list dispatcher stalled")
				}
			} else if stop == "eof" {
				inputW.Close()
				until := time.Now().Add(2 * time.Second)
				for {
					execution.mu.Lock()
					cancelled := execution.explicitlyCancelled
					execution.mu.Unlock()
					if cancelled {
						break
					}
					if time.Now().After(until) {
						t.Fatal("EOF not processed")
					}
					time.Sleep(time.Millisecond)
				}
			}
			close(release)
			emitted := false
			if stop == "deadline_only" {
				select {
				case response := <-responses:
					emitted = response["id"] == float64(2)
				case <-time.After(2 * time.Second):
					t.Fatal("honest deadline failure response missing")
				}
			}
			inputW.Close()
			select {
			case <-finished:
			case <-time.After(2 * time.Second):
				t.Fatal("stdio server did not finish")
			}
			for response := range responses {
				emitted = emitted || response["id"] == float64(2)
			}
			raw, err := os.ReadFile(artifact)
			published := err == nil
			if stop == "deadline_only" {
				if !published || !emitted || !strings.Contains(string(raw), `"status": "failed"`) {
					t.Fatalf("deadline failure must remain visible: %s emitted=%v err=%v", raw, emitted, err)
				}
			} else if published || emitted {
				t.Fatalf("late publication/response after %s: published=%v emitted=%v", stop, published, emitted)
			}
		})
	}
}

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

func TestPublicationQueryScopesCutoffOverTopLevelOr(t *testing.T) {
	query, err := publicationQuery("ta=report* OR ta=source*", "20230210")
	if err != nil {
		t.Fatalf("publicationQuery returned unexpected error: %v", err)
	}
	want := `(ta=report* OR ta=source*) AND pd within "19000101 20230209"`
	if query != want {
		t.Fatalf("publicationQuery returned %q, want %q", query, want)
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

func TestSearchEmptyArgumentsExplainCorrectionBeforeProviderAccess(t *testing.T) {
	for _, raw := range []json.RawMessage{nil, json.RawMessage(``), json.RawMessage(` `)} {
		// A nil client ensures malformed tool arguments never reach the provider.
		_, err := handleSearchPatents(context.Background(), nil, raw)
		if err == nil {
			t.Fatal("empty search arguments were accepted")
		}
		for _, hint := range []string{"invalid arguments", "search_patents", "JSON object", "keywords", "workspace_root", "output_file", "no EPO request was made"} {
			if !strings.Contains(err.Error(), hint) {
				t.Fatalf("empty argument error lacks correction hint %q: %v", hint, err)
			}
		}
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

func TestSearchFailurePublishesTypedEvidence(t *testing.T) {
	caller := t.TempDir()
	caseRoot := strictCaseRoot(t, caller, "CN1A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
	evidenceDir := filepath.Join(caseRoot, "evidence")
	if err := os.Mkdir(evidenceDir, 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, "provider is unavailable", http.StatusInternalServerError)
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	output := filepath.Join(evidenceDir, "epo-search.json")
	raw, err := json.Marshal(SearchArgs{
		Keywords:      "ta=battery",
		MaxResults:    80,
		PubDateBefore: "20240201",
		OutputFile:    output,
		WorkspaceRoot: caseRoot,
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := handleSearchPatents(context.Background(), client, raw); err == nil {
		t.Fatal("expected EPO service failure")
	}
	payload, err := os.ReadFile(output)
	if err != nil {
		t.Fatalf("typed failure evidence was not published: %v", err)
	}
	var evidence SearchOutput
	if err := json.Unmarshal(payload, &evidence); err != nil {
		t.Fatal(err)
	}
	if evidence.EvidenceSchemaVersion != searchOutputEvidenceSchemaVersion || evidence.Status != "failed" || evidence.FailureClass != "service_failure" {
		t.Fatalf("unexpected typed failure evidence: %#v", evidence)
	}
	if evidence.TotalResults != 0 || evidence.Range != "1-0" || len(evidence.Results) != 0 || !strings.Contains(evidence.Error, "EPO HTTP 500") {
		t.Fatalf("failure evidence did not preserve the provider error shape: %#v", evidence)
	}
	if evidence.Request.NormalizedCQL == evidence.Request.OriginalKeywords || evidence.QueryID != evidence.QuerySHA256 || evidence.RequestSHA256 == evidence.QuerySHA256 {
		t.Fatalf("failure evidence lost deterministic request binding: %#v", evidence)
	}
}

func TestSearchEntityNotFoundFaultIsTypedZeroResult(t *testing.T) {
	caller := t.TempDir()
	caseRoot := strictCaseRoot(t, caller, "CN1A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
	if err := os.MkdirAll(filepath.Join(caseRoot, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/xml")
		w.WriteHeader(http.StatusNotFound)
		_, _ = io.WriteString(w, `<fault xmlns="http://ops.epo.org"><code>SERVER.EntityNotFound</code><message>No results found</message></fault>`)
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	output := filepath.Join(caseRoot, "evidence", "epo-search.json")
	raw, err := json.Marshal(SearchArgs{
		Keywords:      "ta=definitely_missing",
		MaxResults:    80,
		PubDateBefore: "20240201",
		OutputFile:    output,
		WorkspaceRoot: caseRoot,
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := handleSearchPatents(context.Background(), client, raw); err != nil {
		t.Fatalf("recognized no-results fault returned an error: %v", err)
	}
	payload, err := os.ReadFile(output)
	if err != nil {
		t.Fatal(err)
	}
	var evidence SearchOutput
	if err := json.Unmarshal(payload, &evidence); err != nil {
		t.Fatal(err)
	}
	if evidence.Status != "" || evidence.FailureClass != "" || evidence.Error != "" {
		t.Fatalf("no-results fault was recorded as a failure: %#v", evidence)
	}
	if evidence.TotalResults != 0 || evidence.Range != "1-0" || len(evidence.Results) != 0 {
		t.Fatalf("unexpected typed zero-result shape: %#v", evidence)
	}
	if !strings.Contains(evidence.ProviderResponse, "SERVER.EntityNotFound") {
		t.Fatalf("recognized provider fault was not retained for diagnostics: %#v", evidence)
	}
}

func TestSearchOtherNotFoundResponseRemainsFailure(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, `{"code":"SERVER.Other","message":"missing endpoint"}`, http.StatusNotFound)
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	_, err := client.search(context.Background(), "biblio", "ta=missing", "1-80")
	if err == nil || !strings.Contains(err.Error(), "EPO HTTP 404") {
		t.Fatalf("other 404 was not retained as a failure: %v", err)
	}
}

func searchTestPublications(start, count int) []string {
	publications := make([]string, count)
	for index := range publications {
		publications[index] = fmt.Sprintf("EP%dA1", start+index)
	}
	return publications
}

func searchTestXML(total int, publications []string) string {
	return searchTestXMLWithRange(total, publications, "")
}

func searchTestXMLWithRange(total int, publications []string, rangeElement string) string {
	var documents strings.Builder
	for _, publication := range publications {
		docdb, err := abstractDocDB(publication)
		if err != nil {
			panic(err)
		}
		parts := strings.Split(docdb, ".")
		documents.WriteString(fmt.Sprintf(
			`<exchange-document xmlns="http://www.epo.org/exchange"><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>%s</country><doc-number>%s</doc-number><kind>%s</kind><date>20240101</date></document-id></publication-reference><invention-title>Title %s</invention-title></bibliographic-data><abstract><p>Abstract %s</p></abstract></exchange-document>`,
			parts[0], parts[1], parts[2], publication, publication,
		))
	}
	return fmt.Sprintf(
		`<world-patent-data xmlns="http://www.epo.org/exchange" xmlns:ops="http://ops.epo.org"><biblio-search total-result-count="%d">%s<exchange-documents>%s</exchange-documents></biblio-search></world-patent-data>`,
		total, rangeElement, documents.String(),
	)
}

type searchTestSlot struct {
	Publication     string
	Status          string
	StatusPresent   bool
	StatusQualified bool
}

// These fixtures intentionally exercise only the official exchange-document
// status contract. The OPS guide does not publish the unavailable record's
// complete XML shape, so the reduced invalid-result body is synthetic and is
// not presented as captured provider wire.
func searchTestXMLWithSlots(total int, slots []searchTestSlot, rangeElement string) string {
	var documents strings.Builder
	for _, slot := range slots {
		status := ""
		if slot.StatusPresent {
			if slot.StatusQualified {
				status = fmt.Sprintf(` xmlns:fixture="urn:fixture" fixture:status="%s"`, slot.Status)
			} else {
				status = fmt.Sprintf(` status="%s"`, slot.Status)
			}
		}
		if slot.Publication == "" {
			documents.WriteString(fmt.Sprintf(`<exchange-document xmlns="http://www.epo.org/exchange"%s>This record is not available through OPS</exchange-document>`, status))
			continue
		}
		docdb, err := abstractDocDB(slot.Publication)
		if err != nil {
			panic(err)
		}
		parts := strings.Split(docdb, ".")
		documents.WriteString(fmt.Sprintf(
			`<exchange-document xmlns="http://www.epo.org/exchange"%s><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>%s</country><doc-number>%s</doc-number><kind>%s</kind><date>20240101</date></document-id></publication-reference><invention-title>Title %s</invention-title></bibliographic-data><abstract><p>Abstract %s</p></abstract></exchange-document>`,
			status, parts[0], parts[1], parts[2], slot.Publication, slot.Publication,
		))
	}
	return fmt.Sprintf(
		`<world-patent-data xmlns="http://www.epo.org/exchange" xmlns:ops="http://ops.epo.org"><biblio-search total-result-count="%d">%s<exchange-documents>%s</exchange-documents></biblio-search></world-patent-data>`,
		total, rangeElement, documents.String(),
	)
}

func decodeSearchOutput(t *testing.T, client *publishedSearchClient, args SearchArgs) SearchOutput {
	t.Helper()
	raw, err := json.Marshal(args)
	if err != nil {
		t.Fatal(err)
	}
	response, err := handleSearchPatents(context.Background(), client, raw)
	if err != nil {
		t.Fatalf("search handler failed: %v", err)
	}
	var output SearchOutput
	if err := json.Unmarshal([]byte(response), &output); err != nil {
		t.Fatalf("search handler returned invalid SearchOutput: %v\n%s", err, response)
	}
	return output
}

func sameStrings(left, right []string) bool {
	if len(left) != len(right) {
		return false
	}
	for index := range left {
		if left[index] != right[index] {
			return false
		}
	}
	return true
}

func sameInts(left, right []int) bool {
	if len(left) != len(right) {
		return false
	}
	for index := range left {
		if left[index] != right[index] {
			return false
		}
	}
	return true
}

func TestSearchResultWindowsAndProviderCallMetadata(t *testing.T) {
	tests := []struct {
		name        string
		maxResults  int
		total       int
		wantResults int
		wantMax     int
		wantCalls   int
		wantRanges  []string
		wantThrough *int
	}{
		{name: "zero defaults to one hundred", maxResults: 0, total: 0, wantResults: 0, wantMax: 100, wantRanges: []string{"1-100"}},
		{name: "eighty", maxResults: 80, total: 80, wantResults: 80, wantMax: 80, wantRanges: []string{"1-80"}},
		{name: "one hundred", maxResults: 100, total: 100, wantResults: 100, wantMax: 100, wantRanges: []string{"1-100"}},
		{name: "one hundred one", maxResults: 101, total: 101, wantResults: 101, wantMax: 101, wantCalls: 2, wantRanges: []string{"1-100", "101-101"}, wantThrough: intPointer(101)},
		{name: "one hundred thirty", maxResults: 130, total: 130, wantResults: 130, wantMax: 130, wantCalls: 2, wantRanges: []string{"1-100", "101-130"}, wantThrough: intPointer(130)},
		{name: "one hundred sixty with sixty continuation", maxResults: 160, total: 200, wantResults: 160, wantMax: 160, wantCalls: 2, wantRanges: []string{"1-100", "101-160"}, wantThrough: intPointer(160)},
		{name: "one hundred sixty zero results", maxResults: 160, total: 0, wantResults: 0, wantMax: 160, wantCalls: 1, wantRanges: []string{"1-100"}, wantThrough: intPointer(0)},
		{name: "over one hundred sixty is capped", maxResults: 200, total: 200, wantResults: 160, wantMax: 160, wantCalls: 2, wantRanges: []string{"1-100", "101-160"}, wantThrough: intPointer(160)},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			firstCount := test.wantResults
			if firstCount > searchFirstRangeMax {
				firstCount = searchFirstRangeMax
			}
			first := searchTestPublications(1, firstCount)
			secondCount := test.wantResults - len(first)
			second := searchTestPublications(searchFirstRangeMax+1, secondCount)
			calls := []string{}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				rangeValue := r.URL.Query().Get("Range")
				calls = append(calls, rangeValue)
				switch rangeValue {
				case "1-80", "1-100":
					fmt.Fprint(w, searchTestXML(test.total, first))
				default:
					fmt.Fprint(w, searchTestXML(test.total, second))
				}
			}))
			defer server.Close()

			output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
				Keywords:   "ta=fixture",
				MaxResults: test.maxResults,
			})
			if len(calls) != len(test.wantRanges) || !sameStrings(calls, test.wantRanges) {
				t.Fatalf("provider ranges = %v, want %v", calls, test.wantRanges)
			}
			if output.Request.MaxResults != test.wantMax || output.TotalResults != test.total || len(output.Results) != test.wantResults {
				t.Fatalf("unexpected output metadata/results: request=%#v total=%d result_count=%d", output.Request, output.TotalResults, len(output.Results))
			}
			if output.Range != fmt.Sprintf("1-%d", test.wantResults) {
				t.Fatalf("output range = %q, want 1-%d", output.Range, test.wantResults)
			}
			for index, item := range output.Results {
				if item.Rank != index+1 {
					t.Fatalf("result %d has rank %d", index, item.Rank)
				}
			}
			if test.wantCalls == 0 {
				if output.ProviderCallsUsed != 0 {
					t.Fatalf("legacy search unexpectedly exposed provider_calls_used=%d", output.ProviderCallsUsed)
				}
				if output.RetrievedThrough != nil {
					t.Fatalf("legacy search unexpectedly exposed retrieved_through=%v", *output.RetrievedThrough)
				}
			} else if output.ProviderCallsUsed != test.wantCalls {
				t.Fatalf("provider_calls_used=%d, want %d", output.ProviderCallsUsed, test.wantCalls)
			}
			if test.wantThrough == nil {
				if output.RetrievedThrough != nil {
					t.Fatalf("retrieved_through = %d, want omitted", *output.RetrievedThrough)
				}
			} else if output.RetrievedThrough == nil || *output.RetrievedThrough != *test.wantThrough {
				got := "<nil>"
				if output.RetrievedThrough != nil {
					got = fmt.Sprint(*output.RetrievedThrough)
				}
				t.Fatalf("retrieved_through = %s, want %d", got, *test.wantThrough)
			}
		})
	}
}

func intPointer(value int) *int {
	return &value
}

func TestSearchContinuationWindowAtMostOneProviderRange(t *testing.T) {
	ranges := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rangeValue := r.URL.Query().Get("Range")
		ranges = append(ranges, rangeValue)
		if rangeValue != "161-240" {
			http.Error(w, "unexpected range", http.StatusBadRequest)
			return
		}
		fmt.Fprint(w, searchTestXML(240, searchTestPublications(161, 80)))
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:      "ta=fixture",
		MaxResults:    80,
		StartPosition: 161,
	})
	if !sameStrings(ranges, []string{"161-240"}) {
		t.Fatalf("provider ranges = %v", ranges)
	}
	if output.Request.StartPosition != 161 || output.Request.MaxResults != 80 {
		t.Fatalf("continuation request metadata = %#v", output.Request)
	}
	if output.ProviderCallsUsed != 1 || output.RetrievedThrough == nil || *output.RetrievedThrough != 240 {
		t.Fatalf("continuation window metadata = calls %d, through %v", output.ProviderCallsUsed, output.RetrievedThrough)
	}
	if output.TotalResults != 240 || len(output.Results) != 80 || output.Range != "1-80" {
		t.Fatalf("unexpected continuation output: %#v", output)
	}
}

func TestSearchContinuationDeduplicatesRanksAndRetainsPartialSummary(t *testing.T) {
	caller := t.TempDir()
	caseRoot := strictCaseRoot(t, caller, "CN1A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
	evidenceDir := filepath.Join(caseRoot, "evidence")
	if err := os.Mkdir(evidenceDir, 0o700); err != nil {
		t.Fatal(err)
	}
	first := searchTestPublications(1, 99)
	first = append(first, first[0])
	ranges := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rangeValue := r.URL.Query().Get("Range")
		ranges = append(ranges, rangeValue)
		if rangeValue == "1-100" {
			fmt.Fprint(w, searchTestXML(130, first))
			return
		}
		http.Error(w, "continuation provider unavailable", http.StatusInternalServerError)
	}))
	defer server.Close()
	outputPath := filepath.Join(evidenceDir, "epo-search.json")
	raw, err := json.Marshal(SearchArgs{
		Keywords:      "ta=fixture",
		MaxResults:    130,
		OutputFile:    outputPath,
		WorkspaceRoot: caseRoot,
	})
	if err != nil {
		t.Fatal(err)
	}
	response, err := handleSearchPatents(context.Background(), abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), raw)
	if err != nil {
		t.Fatalf("partial search returned an error: %v", err)
	}
	if !sameStrings(ranges, []string{"1-100", "101-130"}) {
		t.Fatalf("provider ranges = %v", ranges)
	}
	var summary SearchSummary
	if err := json.Unmarshal([]byte(response), &summary); err != nil {
		t.Fatalf("invalid partial SearchSummary: %v\n%s", err, response)
	}
	if summary.ProviderCallsUsed != 2 || summary.RetrievedThrough == nil || *summary.RetrievedThrough != 100 || summary.Status != "partial" || !strings.Contains(summary.ContinuationError, "EPO HTTP 500") {
		t.Fatalf("unexpected partial summary: %#v", summary)
	}
	payload, err := os.ReadFile(outputPath)
	if err != nil {
		t.Fatal(err)
	}
	var output SearchOutput
	if err := json.Unmarshal(payload, &output); err != nil {
		t.Fatal(err)
	}
	if output.Status != "partial" || output.ProviderCallsUsed != 2 || output.RetrievedThrough == nil || *output.RetrievedThrough != 100 || output.TotalResults != 130 || output.Range != "1-99" || len(output.Results) != 99 {
		t.Fatalf("unexpected partial output: %#v", output)
	}
	for index, item := range output.Results {
		if item.Rank != index+1 {
			t.Fatalf("partial result %d has rank %d", index, item.Rank)
		}
	}
}

func TestSearchContinuationRejectsInvalidResponsesWithoutAdvancingRange(t *testing.T) {
	tests := []struct {
		name string
		body string
	}{
		{
			name: "malformed XML",
			body: strings.TrimSuffix(searchTestXML(130, searchTestPublications(101, 30)), "</world-patent-data>"),
		},
		{
			name: "HTML envelope",
			body: "<html>upstream failure</html>",
		},
		{
			name: "error envelope",
			body: `<fault xmlns="http://ops.epo.org"><code>SERVER.Internal</code><message>upstream failure</message></fault>`,
		},
		{
			name: "empty valid search page",
			body: searchTestXML(130, nil),
		},
		{
			name: "short valid search page",
			body: searchTestXML(130, searchTestPublications(101, 20)),
		},
		{
			name: "overlong valid search page",
			body: searchTestXML(130, searchTestPublications(101, 31)),
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			first := searchTestPublications(1, 100)
			ranges := []string{}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				rangeValue := r.URL.Query().Get("Range")
				ranges = append(ranges, rangeValue)
				if rangeValue == "1-100" {
					fmt.Fprint(w, searchTestXML(130, first))
					return
				}
				fmt.Fprint(w, test.body)
			}))
			defer server.Close()

			output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
				Keywords:   "ta=fixture",
				MaxResults: 130,
			})
			if !sameStrings(ranges, []string{"1-100", "101-130"}) {
				t.Fatalf("provider ranges = %v", ranges)
			}
			if output.TotalResults != 130 || output.Range != "1-100" || len(output.Results) != 100 {
				t.Fatalf("invalid continuation advanced or discarded the first page: %#v", output)
			}
			if output.Status != "partial" || output.ContinuationError == "" {
				t.Fatalf("invalid continuation was not typed as partial: %#v", output)
			}
			if output.ProviderCallsUsed != 2 || output.RetrievedThrough == nil || *output.RetrievedThrough != 100 {
				t.Fatalf("invalid continuation advanced retrieved_through: calls=%d through=%v", output.ProviderCallsUsed, output.RetrievedThrough)
			}
		})
	}
}

func TestSearchInitialResponseRejectsIncompleteBiblioPage(t *testing.T) {
	caller := t.TempDir()
	caseRoot := strictCaseRoot(t, caller, "CN1A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
	evidenceDir := filepath.Join(caseRoot, "evidence")
	if err := os.Mkdir(evidenceDir, 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, searchTestXML(130, nil))
	}))
	defer server.Close()

	outputPath := filepath.Join(evidenceDir, "epo-search.json")
	_, err := handleSearchPatents(context.Background(), abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), json.RawMessage(mustJSON(SearchArgs{
		Keywords:      "ta=fixture",
		MaxResults:    130,
		OutputFile:    outputPath,
		WorkspaceRoot: caseRoot,
	})))
	if err == nil || !strings.Contains(err.Error(), "want 100") {
		t.Fatalf("incomplete initial page was accepted: %v", err)
	}
	payload, readErr := os.ReadFile(outputPath)
	if readErr != nil {
		t.Fatal(readErr)
	}
	var output SearchOutput
	if err := json.Unmarshal(payload, &output); err != nil {
		t.Fatal(err)
	}
	if output.Status != "failed" || output.FailureClass == "" || output.ProviderCallsUsed != 1 || output.RetrievedThrough == nil || *output.RetrievedThrough != 0 || len(output.Results) != 0 {
		t.Fatalf("incomplete initial page did not publish typed failure evidence: %#v", output)
	}
}

func TestSearchInitialPageMissingDocNumberDoesNotCountCoverage(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `<world-patent-data xmlns="http://www.epo.org/exchange"><biblio-search total-result-count="1"><exchange-documents><exchange-document xmlns="http://www.epo.org/exchange"><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>EP</country><kind>A1</kind><date>20240101</date></document-id></publication-reference><invention-title>Title</invention-title></bibliographic-data><abstract><p>Abstract</p></abstract></exchange-document></exchange-documents></biblio-search></world-patent-data>`)
	}))
	defer server.Close()

	_, err := handleSearchPatents(context.Background(), abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), json.RawMessage(mustJSON(SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 1,
	})))
	if err == nil || !strings.Contains(err.Error(), "want 1") {
		t.Fatalf("record without doc-number counted as provider coverage: %v", err)
	}
}

func TestSearchInitialPageTracksInvalidResultPositions(t *testing.T) {
	publications := searchTestPublications(1, 2)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, searchTestXMLWithSlots(5, []searchTestSlot{
			{Status: "invalid result", StatusPresent: true},
			{Publication: publications[0]},
			{Publication: publications[0]},
			{Status: "invalid result", StatusPresent: true},
			{Publication: publications[1]},
		}, ""))
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 5,
	})
	if !sameInts(output.UnavailablePositions, []int{1, 4}) {
		t.Fatalf("unavailable positions = %v, want [1 4]", output.UnavailablePositions)
	}
	if output.TotalResults != 5 || output.Range != "1-2" || len(output.Results) != 2 || output.Status != "" {
		t.Fatalf("unexpected mixed initial output: %#v", output)
	}
	if output.ProviderCallsUsed != 1 || output.RetrievedThrough == nil || *output.RetrievedThrough != 5 {
		t.Fatalf("unavailable initial page did not expose cursor metadata: %#v", output)
	}
}

func TestSearchAllInvalidResultPagesCompleteCoverage(t *testing.T) {
	invalidSlots := func(count int) []searchTestSlot {
		slots := make([]searchTestSlot, count)
		for index := range slots {
			slots[index] = searchTestSlot{Status: "invalid result", StatusPresent: true}
		}
		return slots
	}
	ranges := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rangeValue := r.URL.Query().Get("Range")
		ranges = append(ranges, rangeValue)
		switch rangeValue {
		case "1-100":
			fmt.Fprint(w, searchTestXMLWithSlots(130, invalidSlots(100), `<ops:range begin="1" end="100"/>`))
		case "101-130":
			fmt.Fprint(w, searchTestXMLWithSlots(130, invalidSlots(30), `<ops:range begin="101" end="130"/>`))
		default:
			http.Error(w, "unexpected range", http.StatusBadRequest)
		}
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	wantPositions := make([]int, 130)
	for index := range wantPositions {
		wantPositions[index] = index + 1
	}
	if !sameStrings(ranges, []string{"1-100", "101-130"}) || !sameInts(output.UnavailablePositions, wantPositions) {
		t.Fatalf("all-invalid coverage metadata = ranges %v positions %v", ranges, output.UnavailablePositions)
	}
	if output.TotalResults != 130 || output.Range != "1-0" || len(output.Results) != 0 || output.Status != "" || output.ContinuationError != "" {
		t.Fatalf("all-invalid pages were not successful: %#v", output)
	}
	if output.ProviderCallsUsed != 2 || output.RetrievedThrough == nil || *output.RetrievedThrough != 130 {
		t.Fatalf("all-invalid pages did not complete provider cursor: %#v", output)
	}
}

func TestSearchContinuationTracksInvalidResultPositionsAndDuplicates(t *testing.T) {
	first := searchTestPublications(1, 100)
	continuation := make([]searchTestSlot, 30)
	for index := range continuation {
		continuation[index] = searchTestSlot{Publication: searchTestPublications(101+index, 1)[0]}
	}
	continuation[0] = searchTestSlot{Status: "invalid result", StatusPresent: true}
	continuation[14] = searchTestSlot{Status: "invalid result", StatusPresent: true}
	continuation[15] = searchTestSlot{Publication: first[0]}
	continuation[29] = searchTestSlot{Status: "invalid result", StatusPresent: true}
	ranges := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rangeValue := r.URL.Query().Get("Range")
		ranges = append(ranges, rangeValue)
		switch rangeValue {
		case "1-100":
			fmt.Fprint(w, searchTestXML(130, first))
		case "101-130":
			fmt.Fprint(w, searchTestXMLWithSlots(130, continuation, `<ops:range begin="101" end="130"/>`))
		default:
			http.Error(w, "unexpected range", http.StatusBadRequest)
		}
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	if !sameStrings(ranges, []string{"1-100", "101-130"}) || !sameInts(output.UnavailablePositions, []int{101, 115, 130}) {
		t.Fatalf("continuation position metadata = ranges %v positions %v", ranges, output.UnavailablePositions)
	}
	if output.TotalResults != 130 || output.Range != "1-126" || len(output.Results) != 126 || output.Status != "" || output.ContinuationError != "" {
		t.Fatalf("unexpected continuation output: %#v", output)
	}
	if output.RetrievedThrough == nil || *output.RetrievedThrough != 130 {
		t.Fatalf("continuation cursor = %v, want 130", output.RetrievedThrough)
	}
}

func TestSearchRejectsUnknownExchangeDocumentStatusEvenWithID(t *testing.T) {
	for _, test := range []struct {
		name            string
		status          string
		statusQualified bool
	}{
		{name: "unknown unqualified status", status: "other"},
		{name: "qualified invalid result", status: "invalid result", statusQualified: true},
		{name: "invalid result with whitespace", status: " invalid result "},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				fmt.Fprint(w, searchTestXMLWithSlots(1, []searchTestSlot{
					{Publication: searchTestPublications(1, 1)[0], Status: test.status, StatusPresent: true, StatusQualified: test.statusQualified},
				}, ""))
			}))
			defer server.Close()

			_, err := handleSearchPatents(context.Background(), abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), json.RawMessage(mustJSON(SearchArgs{
				Keywords:   "ta=fixture",
				MaxResults: 1,
			})))
			if err == nil || !strings.Contains(err.Error(), "unknown EPO exchange-document status") {
				t.Fatalf("unknown status was accepted: %v", err)
			}
		})
	}
}

func TestSearchRejectsExchangeDocumentFromWrongNamespace(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `<world-patent-data xmlns="http://www.epo.org/exchange"><biblio-search total-result-count="1"><exchange-documents><exchange-document xmlns="urn:wrong"><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>EP</country><doc-number>1</doc-number><kind>A1</kind></document-id></publication-reference></bibliographic-data></exchange-document></exchange-documents></biblio-search></world-patent-data>`)
	}))
	defer server.Close()

	_, err := handleSearchPatents(context.Background(), abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), json.RawMessage(mustJSON(SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 1,
	})))
	if err == nil || !strings.Contains(err.Error(), "provider positions") {
		t.Fatalf("wrong exchange namespace counted as a provider slot: %v", err)
	}
}

func TestSearchPlaceholderInitialPagePositionsSurviveBadContinuation(t *testing.T) {
	first := make([]searchTestSlot, 100)
	for index := range first {
		first[index] = searchTestSlot{Publication: searchTestPublications(index+1, 1)[0]}
	}
	first[0] = searchTestSlot{Status: "invalid result", StatusPresent: true}
	first[99] = searchTestSlot{Status: "invalid result", StatusPresent: true}
	badContinuation := strings.TrimSuffix(searchTestXML(130, searchTestPublications(101, 30)), "</world-patent-data>")
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Query().Get("Range") {
		case "1-100":
			fmt.Fprint(w, searchTestXMLWithSlots(130, first, `<ops:range begin="1" end="100"/>`))
		case "101-130":
			fmt.Fprint(w, badContinuation)
		default:
			http.Error(w, "unexpected range", http.StatusBadRequest)
		}
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	if output.Status != "partial" || output.ContinuationError == "" || output.RetrievedThrough == nil || *output.RetrievedThrough != 100 {
		t.Fatalf("bad continuation was not typed partial: %#v", output)
	}
	if !sameInts(output.UnavailablePositions, []int{1, 100}) || len(output.Results) != 98 || output.Range != "1-98" {
		t.Fatalf("bad continuation changed first-page positions/candidates: %#v", output)
	}
}

func TestSearchContinuationDoesNotMergeUnknownStatusPage(t *testing.T) {
	first := searchTestPublications(1, 100)
	continuation := make([]searchTestSlot, 30)
	for index := range continuation {
		continuation[index] = searchTestSlot{Publication: searchTestPublications(101+index, 1)[0]}
	}
	continuation[0] = searchTestSlot{Status: "provider-private", StatusPresent: true}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Query().Get("Range") {
		case "1-100":
			fmt.Fprint(w, searchTestXML(130, first))
		case "101-130":
			fmt.Fprint(w, searchTestXMLWithSlots(130, continuation, `<ops:range begin="101" end="130"/>`))
		default:
			http.Error(w, "unexpected range", http.StatusBadRequest)
		}
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	if output.Status != "partial" || !strings.Contains(output.ContinuationError, "unknown EPO exchange-document status") {
		t.Fatalf("unknown continuation status was not typed partial: %#v", output)
	}
	if len(output.Results) != 100 || len(output.UnavailablePositions) != 0 || output.RetrievedThrough == nil || *output.RetrievedThrough != 100 {
		t.Fatalf("failed continuation page leaked positions or candidates: %#v", output)
	}
}

func TestSearchContinuationAcceptsDuplicateProviderSlots(t *testing.T) {
	first := searchTestPublications(1, 100)
	continuation := searchTestPublications(1, 30)
	ranges := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rangeValue := r.URL.Query().Get("Range")
		ranges = append(ranges, rangeValue)
		switch rangeValue {
		case "1-100":
			fmt.Fprint(w, searchTestXMLWithRange(130, first, `<ops:range begin="1" end="100"/>`))
		case "101-130":
			fmt.Fprint(w, searchTestXMLWithRange(130, continuation, `<ops:range begin="101" end="130"/>`))
		default:
			http.Error(w, "unexpected range", http.StatusBadRequest)
		}
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	if !sameStrings(ranges, []string{"1-100", "101-130"}) {
		t.Fatalf("provider ranges = %v", ranges)
	}
	if output.Status != "" || output.ContinuationError != "" || output.RetrievedThrough == nil || *output.RetrievedThrough != 130 {
		t.Fatalf("duplicate provider slots were treated as incomplete: %#v", output)
	}
	if output.TotalResults != 130 || output.Range != "1-100" || len(output.Results) != 100 {
		t.Fatalf("duplicate slots changed deduplicated output: %#v", output)
	}
}

func TestSearchContinuationRejectsMismatchedProviderRange(t *testing.T) {
	first := searchTestPublications(1, 100)
	continuation := searchTestPublications(101, 30)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("Range") == "1-100" {
			fmt.Fprint(w, searchTestXMLWithRange(130, first, `<ops:range begin="1" end="100"/>`))
			return
		}
		fmt.Fprint(w, searchTestXMLWithRange(130, continuation, `<ops:range begin="102" end="131"/>`))
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	if output.Status != "partial" || output.ContinuationError == "" || output.RetrievedThrough == nil || *output.RetrievedThrough != 100 {
		t.Fatalf("mismatched provider range was accepted: %#v", output)
	}
	if output.Range != "1-100" || len(output.Results) != 100 {
		t.Fatalf("mismatched continuation altered first-page output: %#v", output)
	}
}

func TestSearchContinuationRejectsChangedTotal(t *testing.T) {
	first := searchTestPublications(1, 100)
	continuation := searchTestPublications(101, 30)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("Range") == "1-100" {
			fmt.Fprint(w, searchTestXML(130, first))
			return
		}
		fmt.Fprint(w, searchTestXML(129, continuation))
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	if output.Status != "partial" || !strings.Contains(output.ContinuationError, "changed") || output.RetrievedThrough == nil || *output.RetrievedThrough != 100 {
		t.Fatalf("changed provider total was accepted: %#v", output)
	}
	if output.Range != "1-100" || len(output.Results) != 100 {
		t.Fatalf("changed continuation altered first-page output: %#v", output)
	}
}

func TestSearchInitialPageAcceptsEchoedOrClampedTailRange(t *testing.T) {
	for _, test := range []struct {
		name         string
		rangeElement string
	}{
		{name: "echoed requested end", rangeElement: `<ops:range begin="1" end="100"/>`},
		{name: "clamped available end", rangeElement: `<ops:range begin="1" end="80"/>`},
	} {
		t.Run(test.name, func(t *testing.T) {
			ranges := []string{}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				ranges = append(ranges, r.URL.Query().Get("Range"))
				fmt.Fprint(w, searchTestXMLWithRange(80, searchTestPublications(1, 80), test.rangeElement))
			}))
			defer server.Close()

			output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
				Keywords:   "ta=fixture",
				MaxResults: 130,
			})
			if !sameStrings(ranges, []string{"1-100"}) {
				t.Fatalf("provider ranges = %v", ranges)
			}
			if output.TotalResults != 80 || len(output.Results) != 80 || output.Status != "" || output.RetrievedThrough == nil || *output.RetrievedThrough != 80 {
				t.Fatalf("tail range was not accepted: %#v", output)
			}
		})
	}
}

func TestSearchInitialResponseRejectsNonSearchXML(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `<html>upstream failure</html>`)
	}))
	defer server.Close()

	_, err := handleSearchPatents(context.Background(), abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), json.RawMessage(mustJSON(SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})))
	if err == nil || !strings.Contains(err.Error(), "invalid EPO search response") {
		t.Fatalf("invalid initial response was accepted: %v", err)
	}
}

func TestSearchValidZeroResultXMLRemainsSuccessful(t *testing.T) {
	ranges := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ranges = append(ranges, r.URL.Query().Get("Range"))
		fmt.Fprint(w, searchTestXML(0, nil))
	}))
	defer server.Close()

	output := decodeSearchOutput(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), SearchArgs{
		Keywords:   "ta=fixture",
		MaxResults: 130,
	})
	if !sameStrings(ranges, []string{"1-100"}) {
		t.Fatalf("valid zero-result response triggered an unexpected continuation: %v", ranges)
	}
	if output.TotalResults != 0 || output.Range != "1-0" || len(output.Results) != 0 || output.Status != "" || output.ContinuationError != "" {
		t.Fatalf("valid zero-result response was not preserved: %#v", output)
	}
	if output.ProviderCallsUsed != 1 || output.RetrievedThrough == nil || *output.RetrievedThrough != 0 {
		t.Fatalf("valid zero-result metadata = calls %d through %v", output.ProviderCallsUsed, output.RetrievedThrough)
	}
}

func TestSearchContinuationStartsAtExplicitProviderPosition(t *testing.T) {
	ranges := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rangeValue := r.URL.Query().Get("Range")
		ranges = append(ranges, rangeValue)
		switch rangeValue {
		case "161-260":
			fmt.Fprint(w, searchTestXML(320, searchTestPublications(161, 100)))
		case "261-320":
			fmt.Fprint(w, searchTestXML(320, searchTestPublications(261, 60)))
		default:
			http.Error(w, "unexpected range", http.StatusBadRequest)
		}
	}))
	defer server.Close()
	authenticator := &abstractTestAuthenticator{token: "test-token"}
	output := decodeSearchOutput(t, abstractTestClient(server, authenticator), SearchArgs{
		Keywords:      "ta=fixture",
		MaxResults:    160,
		StartPosition: 161,
	})
	if !sameStrings(ranges, []string{"161-260", "261-320"}) {
		t.Fatalf("provider ranges = %v", ranges)
	}
	if output.Request.StartPosition != 161 || output.Request.MaxResults != 160 {
		t.Fatalf("continuation request metadata = %#v", output.Request)
	}
	if output.QueryID != output.QuerySHA256+":161" {
		t.Fatalf("continuation query id = %q, want %q", output.QueryID, output.QuerySHA256+":161")
	}
	if output.TotalResults != 320 || output.Range != "1-160" || len(output.Results) != 160 || output.ProviderCallsUsed != 2 || output.RetrievedThrough == nil || *output.RetrievedThrough != 320 {
		t.Fatalf("unexpected continuation output: %#v", output)
	}
	for index, item := range output.Results {
		if item.Rank != index+1 {
			t.Fatalf("continuation result %d has local rank %d", index, item.Rank)
		}
	}
}

func TestSearchFirstSegmentFailureRemainsTyped(t *testing.T) {
	caller := t.TempDir()
	caseRoot := strictCaseRoot(t, caller, "CN1A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
	evidenceDir := filepath.Join(caseRoot, "evidence")
	if err := os.Mkdir(evidenceDir, 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, "first provider failure", http.StatusInternalServerError)
	}))
	defer server.Close()
	outputPath := filepath.Join(evidenceDir, "epo-search.json")
	raw, err := json.Marshal(SearchArgs{
		Keywords:      "ta=fixture",
		MaxResults:    160,
		OutputFile:    outputPath,
		WorkspaceRoot: caseRoot,
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := handleSearchPatents(context.Background(), abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), raw); err == nil {
		t.Fatal("first segment failure was accepted")
	}
	payload, err := os.ReadFile(outputPath)
	if err != nil {
		t.Fatal(err)
	}
	var output SearchOutput
	if err := json.Unmarshal(payload, &output); err != nil {
		t.Fatal(err)
	}
	if output.Status != "failed" || output.FailureClass != "service_failure" || output.ProviderCallsUsed != 1 || output.RetrievedThrough == nil || *output.RetrievedThrough != 0 || len(output.Results) != 0 || output.Range != "1-0" {
		t.Fatalf("unexpected first-segment failure output: %#v", output)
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

func TestTemporaryNameReplacementFailsClosedAndPreservesCompetitor(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	handle, err := openWorkspaceOutput(filepath.Join(root, "epo-search.json"))
	if err != nil {
		t.Fatal(err)
	}
	defer handle.Close()
	temporary, temporaryName, temporaryInfo, err := handle.createTemporary()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := temporary.WriteString("ours\n"); err != nil {
		t.Fatal(err)
	}
	if err := temporary.Close(); err != nil {
		t.Fatal(err)
	}
	temporaryPath := filepath.Join(root, temporaryName)
	if err := os.Remove(temporaryPath); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(temporaryPath, []byte("competitor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := handle.publishTemporary(temporaryName, temporaryInfo); err == nil {
		t.Fatal("temporary name replacement was accepted")
	}
	got, err := os.ReadFile(temporaryPath)
	if err != nil || string(got) != "competitor\n" {
		t.Fatalf("temporary competitor was not preserved: %q %v", got, err)
	}
	if _, err := os.Stat(filepath.Join(root, "epo-search.json")); !os.IsNotExist(err) {
		t.Fatalf("competitor was published as final output: %v", err)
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

type abstractTestAuthenticator struct {
	token  string
	gets   int
	clears int
}

func (a *abstractTestAuthenticator) GetToken(context.Context) (string, error) {
	a.gets++
	return a.token, nil
}

func (a *abstractTestAuthenticator) ClearToken() {
	a.clears++
}

func abstractTestClient(server *httptest.Server, authenticator *abstractTestAuthenticator) *publishedSearchClient {
	return &publishedSearchClient{
		baseURL:       server.URL,
		httpClient:    server.Client(),
		authenticator: authenticator,
	}
}

func abstractTestXML(publications []string, reverse bool) string {
	return abstractTestXMLWithEmpty(publications, reverse, nil)
}

func abstractTestXMLWithEmpty(publications []string, reverse bool, empty map[string]bool) string {
	ordered := append([]string(nil), publications...)
	if reverse {
		for left, right := 0, len(ordered)-1; left < right; left, right = left+1, right-1 {
			ordered[left], ordered[right] = ordered[right], ordered[left]
		}
	}
	var documents strings.Builder
	for _, publication := range ordered {
		docdb, err := abstractDocDB(publication)
		if err != nil {
			panic(err)
		}
		parts := strings.Split(docdb, ".")
		abstract := fmt.Sprintf(`<abstract lang="en"><p>Abstract %s</p></abstract>`, publication)
		if empty[publication] {
			abstract = `<abstract lang="en"></abstract>`
		}
		documents.WriteString(fmt.Sprintf(
			`<exchange-document xmlns="http://www.epo.org/exchange"><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>%s</country><doc-number>%s</doc-number><kind>%s</kind><date>20240101</date></document-id></publication-reference><invention-title>Title %s</invention-title></bibliographic-data>%s</exchange-document>`,
			parts[0], parts[1], parts[2], publication, abstract,
		))
	}
	return `<world-patent-data xmlns="http://www.epo.org/exchange"><exchange-documents>` + documents.String() + `</exchange-documents></world-patent-data>`
}

type abstractTestVariant struct {
	abstract string
	language string
	title    string
	date     string
}

func abstractTestXMLVariants(publication string, variants []abstractTestVariant) string {
	docdb, err := abstractDocDB(publication)
	if err != nil {
		panic(err)
	}
	parts := strings.Split(docdb, ".")
	var documents strings.Builder
	for _, variant := range variants {
		language := variant.language
		if language == "" {
			language = "en"
		}
		abstract := `<abstract lang="en"></abstract>`
		if variant.abstract != "" {
			abstract = fmt.Sprintf(`<abstract lang="%s"><p>%s</p></abstract>`, language, variant.abstract)
		} else {
			abstract = fmt.Sprintf(`<abstract lang="%s"></abstract>`, language)
		}
		documents.WriteString(fmt.Sprintf(
			`<exchange-document xmlns="http://www.epo.org/exchange"><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>%s</country><doc-number>%s</doc-number><kind>%s</kind><date>%s</date></document-id></publication-reference><invention-title>%s</invention-title></bibliographic-data>%s</exchange-document>`,
			parts[0], parts[1], parts[2], variant.date, variant.title, abstract,
		))
	}
	return `<world-patent-data xmlns="http://www.epo.org/exchange"><exchange-documents>` + documents.String() + `</exchange-documents></world-patent-data>`
}

func abstractTestNestedWhitespaceXML(publication string) string {
	docdb, err := abstractDocDB(publication)
	if err != nil {
		panic(err)
	}
	parts := strings.Split(docdb, ".")
	return fmt.Sprintf(
		`<world-patent-data xmlns="http://www.epo.org/exchange"><exchange-documents><exchange-document xmlns="http://www.epo.org/exchange"><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>%s</country><doc-number>%s</doc-number><kind>%s</kind><date>20240101</date></document-id></publication-reference><invention-title>Title %s</invention-title></bibliographic-data><abstract lang="en"><p>
 alpha   <b>beta</b>
 gamma </p><p> delta
 epsilon </p><p>left<b>middle</b>right</p></abstract></exchange-document></exchange-documents></world-patent-data>`,
		parts[0], parts[1], parts[2], publication,
	)
}

func abstractTestAmbiguousXML(publication string) string {
	docdb, err := abstractDocDB(publication)
	if err != nil {
		panic(err)
	}
	parts := strings.Split(docdb, ".")
	return fmt.Sprintf(
		`<world-patent-data xmlns="http://www.epo.org/exchange"><exchange-documents><exchange-document xmlns="http://www.epo.org/exchange"><bibliographic-data><publication-reference><document-id document-id-type="docdb"><country>%s</country><doc-number>%s</doc-number><kind>%s</kind></document-id><document-id document-id-type="docdb"><country>%s</country><doc-number>%s</doc-number><kind>%s</kind></document-id></publication-reference></bibliographic-data></exchange-document></exchange-documents></world-patent-data>`,
		parts[0], parts[1], parts[2], parts[0], parts[1], parts[2],
	)
}

func abstractTestPublications(count int) []string {
	publications := make([]string, count)
	for index := range publications {
		publications[index] = fmt.Sprintf("CN%dA1", index+1)
	}
	return publications
}

func callPatentAbstracts(t *testing.T, client *publishedSearchClient, root string, publications []string) (string, error) {
	t.Helper()
	output := filepath.Join(root, "evidence", "epo_abstracts.json")
	raw, err := json.Marshal(AbstractArgs{PublicationNumbers: publications, OutputFile: output})
	if err != nil {
		t.Fatal(err)
	}
	return handleGetPatentAbstracts(context.Background(), client, raw)
}

func TestPatentAbstractPublicationDatesAreRealAndBeforeCutoff(t *testing.T) {
	valid := abstractTestXML([]string{"CN1A1"}, false)
	if _, err := parsePatentAbstractsXML(valid, "20240201"); err != nil {
		t.Fatalf("valid publication date rejected: %v", err)
	}
	for _, date := range []string{"20240201", "20240202", "20240230", ""} {
		body := strings.Replace(valid, "<date>20240101</date>", "<date>"+date+"</date>", 1)
		if _, err := parsePatentAbstractsXML(body, "20240201"); err == nil {
			t.Fatalf("publication date %q was accepted", date)
		}
	}
}

func TestPatentAbstractDuplicateConflictingDatesFailClosed(t *testing.T) {
	body := abstractTestXMLVariants("CN1A1", []abstractTestVariant{
		{abstract: "first", date: "20240101"},
		{abstract: "second", date: "20240102"},
	})
	parsed, err := parsePatentAbstractsXML(body)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mergeParsedAbstract(parsed[0], parsed[1]); err == nil {
		t.Fatal("conflicting publication dates were accepted")
	}
}

func TestPatentAbstractDuplicateInvalidDateIsNonfatalAndValidDateWins(t *testing.T) {
	validFirst, err := parsePatentAbstractsXML(abstractTestXMLVariants("CN1A1", []abstractTestVariant{
		{abstract: "invalid", date: "not-a-date"},
		{abstract: "valid", date: "20240101"},
	}))
	if err != nil {
		t.Fatal(err)
	}
	merged, err := mergeParsedAbstract(validFirst[0], validFirst[1])
	if err != nil {
		t.Fatal(err)
	}
	if merged.DateUnavailable || merged.Date != "20240101" {
		t.Fatalf("valid duplicate date did not win: %#v", merged)
	}

	invalidOnly, err := parsePatentAbstractsXML(abstractTestXMLVariants("CN1A1", []abstractTestVariant{
		{date: "", title: "first"},
		{date: "not-a-date", title: "second"},
	}))
	if err != nil {
		t.Fatal(err)
	}
	merged, err = mergeParsedAbstract(invalidOnly[0], invalidOnly[1])
	if err != nil {
		t.Fatal(err)
	}
	if !merged.DateUnavailable || merged.Date != "not-a-date" {
		t.Fatalf("invalid duplicate dates were not retained deterministically: %#v", merged)
	}
}

func TestPatentAbstractsBatchesAtMost100AndRestoresInputOrder(t *testing.T) {
	for _, count := range []int{1, 100, 101, 201} {
		t.Run(fmt.Sprintf("count_%d", count), func(t *testing.T) {
			root := t.TempDir()
			t.Setenv("PATENT_WORKSPACE_ROOT", root)
			if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
				t.Fatal(err)
			}
			publications := abstractTestPublications(count)
			requestSizes := []int{}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/published-data/publication/docdb/biblio" {
					t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
				}
				body, err := io.ReadAll(r.Body)
				if err != nil {
					t.Errorf("read request: %v", err)
				}
				lines := strings.Split(strings.TrimSpace(string(body)), "\n")
				requestSizes = append(requestSizes, len(lines))
				requested := make([]string, 0, len(lines))
				for _, line := range lines {
					requested = append(requested, strings.ReplaceAll(line, ".", ""))
				}
				w.Header().Set("Content-Type", "application/exchange+xml")
				fmt.Fprint(w, abstractTestXML(requested, true))
			}))
			defer server.Close()

			authenticator := &abstractTestAuthenticator{token: "test-token"}
			client := abstractTestClient(server, authenticator)
			if _, err := callPatentAbstracts(t, client, root, publications); err != nil {
				t.Fatal(err)
			}
			if len(requestSizes) != (count+99)/100 {
				t.Fatalf("got %d requests, want %d", len(requestSizes), (count+99)/100)
			}
			for _, size := range requestSizes {
				if size < 1 || size > 100 {
					t.Fatalf("request batch size %d is outside 1..100", size)
				}
			}
			data, err := os.ReadFile(filepath.Join(root, "evidence", "epo_abstracts.json"))
			if err != nil {
				t.Fatal(err)
			}
			var evidence abstractEvidence
			if err := json.Unmarshal(data, &evidence); err != nil {
				t.Fatal(err)
			}
			if len(evidence.Batches) != (count+99)/100 || len(evidence.Results) != count {
				t.Fatalf("unexpected evidence sizes: batches=%d results=%d", len(evidence.Batches), len(evidence.Results))
			}
			for index, result := range evidence.Results {
				if result.RequestedPublicationNumber != publications[index] || result.PublicationNumber != publications[index] || result.Status != "found" {
					t.Fatalf("result %d is not input-ordered: %#v", index, result)
				}
			}
		})
	}
}

func TestPatentAbstractsRejectsCrossBatchUnboundPublication(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	publications := abstractTestPublications(101)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		body, _ := io.ReadAll(r.Body)
		requested := []string{}
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			requested = append(requested, strings.ReplaceAll(line, ".", ""))
		}
		if hits == 1 {
			requested = []string{requested[0], publications[100]}
		}
		fmt.Fprint(w, abstractTestXML(requested, false))
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, publications); err == nil {
		t.Fatal("cross-batch response binding was accepted")
	}
	if _, err := os.Stat(filepath.Join(root, "evidence", "epo_abstracts.json")); !os.IsNotExist(err) {
		t.Fatalf("cross-batch response published output: %v", err)
	}
	leftovers, err := filepath.Glob(filepath.Join(root, "evidence", ".epo-search-*.json"))
	if err != nil || len(leftovers) != 0 {
		t.Fatalf("temporary outputs leaked: %v %v", leftovers, err)
	}
}

func TestPatentAbstractsRejectsCrossBatchDuplicateWithoutPublishing(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	publications := abstractTestPublications(101)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		body, _ := io.ReadAll(r.Body)
		requested := []string{}
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			requested = append(requested, strings.ReplaceAll(line, ".", ""))
		}
		if hits == 2 {
			requested = []string{publications[0], requested[0]}
		}
		fmt.Fprint(w, abstractTestXML(requested, false))
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, publications); err == nil {
		t.Fatal("cross-batch duplicate was accepted")
	}
	if _, err := os.Stat(filepath.Join(root, "evidence", "epo_abstracts.json")); !os.IsNotExist(err) {
		t.Fatalf("cross-batch duplicate published output: %v", err)
	}
	leftovers, err := filepath.Glob(filepath.Join(root, "evidence", ".epo-search-*.json"))
	if err != nil || len(leftovers) != 0 {
		t.Fatalf("temporary outputs leaked: %v %v", leftovers, err)
	}
}

func TestPatentAbstractsRejectsExtraResponseWithoutPublishing(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	publications := []string{"CN1A1", "CN2A1"}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		requested := []string{}
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			requested = append(requested, strings.ReplaceAll(line, ".", ""))
		}
		fmt.Fprint(w, abstractTestXML(append(requested, "CN999A1"), false))
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, publications); err == nil {
		t.Fatal("extra response was accepted")
	}
	if _, err := os.Stat(filepath.Join(root, "evidence", "epo_abstracts.json")); !os.IsNotExist(err) {
		t.Fatalf("extra response published output: %v", err)
	}
}

func TestPatentAbstractsCoalescesIdenticalDuplicateAndPreservesRequestedStatuses(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	responseBody := abstractTestXML([]string{"CN1547358A", "CN1547358A"}, false)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, responseBody)
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, []string{"CN1547358A", "CN1282339C"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(root, "evidence", "epo_abstracts.json"))
	if err != nil {
		t.Fatal(err)
	}
	var evidence abstractEvidence
	if err := json.Unmarshal(data, &evidence); err != nil {
		t.Fatal(err)
	}
	if len(evidence.Results) != 2 || evidence.Results[0].Status != "found" || evidence.Results[0].PublicationNumber != "CN1547358A" || evidence.Results[1].Status != "publication_not_found" {
		t.Fatalf("unexpected A/C duplicate projection: %#v", evidence.Results)
	}
	if len(evidence.Batches) != 1 || evidence.Batches[0].Response.Body != responseBody {
		t.Fatal("raw duplicate response body was not retained")
	}
}

func TestPatentAbstractsCoalescesDuplicateWithDeterministicFieldSelection(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	responseBody := abstractTestXMLVariants("CN1A1", []abstractTestVariant{
		{abstract: "", language: "fr", title: "Title first", date: "20240101"},
		{abstract: "French abstract", language: "fr", title: "Title later", date: "20240101"},
		{abstract: "", language: "en", title: "Title empty english", date: "20240101"},
		{abstract: "English abstract", language: "en", title: "Title english", date: "20240101"},
		{abstract: "German abstract", language: "de", title: "Title last", date: "20240101"},
	})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, responseBody)
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, []string{"CN1A1"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(root, "evidence", "epo_abstracts.json"))
	if err != nil {
		t.Fatal(err)
	}
	var evidence abstractEvidence
	if err := json.Unmarshal(data, &evidence); err != nil {
		t.Fatal(err)
	}
	if len(evidence.Results) != 1 || evidence.Results[0].Status != "found" || evidence.Results[0].Abstract != "English abstract" || evidence.Results[0].AbstractLanguage != "en" || evidence.Results[0].Title != "Title first" || evidence.Results[0].PublicationDate != "20240101" {
		t.Fatalf("unexpected compatible duplicate projection: %#v", evidence.Results)
	}
}

func TestPatentAbstractsLaterBatchFailureDoesNotPublish(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	count := 101
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		if hits == 1 {
			body, _ := io.ReadAll(r.Body)
			requested := []string{}
			for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
				requested = append(requested, strings.ReplaceAll(line, ".", ""))
			}
			fmt.Fprint(w, abstractTestXML(requested, false))
			return
		}
		http.Error(w, "provider failure", http.StatusInternalServerError)
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, abstractTestPublications(count)); err == nil {
		t.Fatal("later batch failure was accepted")
	}
	if _, err := os.Stat(filepath.Join(root, "evidence", "epo_abstracts.json")); !os.IsNotExist(err) {
		t.Fatalf("later batch failure published output: %v", err)
	}
	leftovers, err := filepath.Glob(filepath.Join(root, "evidence", ".epo-search-*.json"))
	if err != nil || len(leftovers) != 0 {
		t.Fatalf("temporary outputs leaked: %v %v", leftovers, err)
	}
}

func TestPatentAbstractsMissingAndEmptyAbstractStatuses(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		requested := []string{}
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			requested = append(requested, strings.ReplaceAll(line, ".", ""))
		}
		fmt.Fprint(w, abstractTestXMLWithEmpty(requested[:1], false, map[string]bool{requested[0]: true}))
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, []string{"CN1A1", "CN2A1"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(root, "evidence", "epo_abstracts.json"))
	if err != nil {
		t.Fatal(err)
	}
	var evidence abstractEvidence
	if err := json.Unmarshal(data, &evidence); err != nil {
		t.Fatal(err)
	}
	if evidence.Results[0].Status != "abstract_unavailable" || evidence.Results[1].Status != "publication_not_found" {
		t.Fatalf("unexpected missing/empty statuses: %#v", evidence.Results)
	}
}

func TestPatentAbstractsMixedInvalidDatePublishesUnavailableItem(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body := abstractTestXML([]string{"CN1A1", "CN2A1"}, false)
		body = strings.Replace(body, "<date>20240101</date>", "<date>not-a-date</date>", 1)
		fmt.Fprint(w, body)
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, []string{"CN1A1", "CN2A1"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(root, "evidence", "epo_abstracts.json"))
	if err != nil {
		t.Fatal(err)
	}
	var evidence abstractEvidence
	if err := json.Unmarshal(data, &evidence); err != nil {
		t.Fatal(err)
	}
	if len(evidence.Results) != 2 || evidence.Results[0].Status != "publication_date_unavailable" || evidence.Results[0].PublicationNumber != "CN1A1" || evidence.Results[0].Abstract != "" || evidence.Results[0].Title != "" || evidence.Results[0].PublicationDate != "" {
		t.Fatalf("invalid-date item was not projected as unavailable: %#v", evidence.Results)
	}
	if evidence.Results[1].Status != "found" || evidence.Results[1].PublicationNumber != "CN2A1" {
		t.Fatalf("valid item was not retained: %#v", evidence.Results)
	}
	if evidence.Batches[0].Response.Body == "" || !strings.Contains(evidence.Batches[0].Response.Body, "not-a-date") {
		t.Fatal("raw XML did not retain invalid date")
	}
}

func TestPatentAbstractsCanonicalizesNestedWhitespace(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, abstractTestNestedWhitespaceXML("CN1A1"))
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, []string{"CN1A1"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(root, "evidence", "epo_abstracts.json"))
	if err != nil {
		t.Fatal(err)
	}
	var evidence abstractEvidence
	if err := json.Unmarshal(data, &evidence); err != nil {
		t.Fatal(err)
	}
	if len(evidence.Results) != 1 || evidence.Results[0].Abstract != "alpha beta gamma delta epsilon leftmiddleright" {
		t.Fatalf("unexpected canonical abstract: %#v", evidence.Results)
	}
}

func TestPatentAbstractsRejectsAmbiguousDocDBXMLWithoutPublishing(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, abstractTestAmbiguousXML("CN1A1"))
	}))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	if _, err := callPatentAbstracts(t, client, root, []string{"CN1A1"}); err == nil {
		t.Fatal("ambiguous DOCDB XML was accepted")
	}
	if _, err := os.Stat(filepath.Join(root, "evidence", "epo_abstracts.json")); !os.IsNotExist(err) {
		t.Fatalf("ambiguous DOCDB XML published output: %v", err)
	}
}

func TestPatentAbstractsRefreshesBearerAfterAuthFailure(t *testing.T) {
	for _, failure := range []struct {
		name   string
		status int
		body   string
	}{
		{"unauthorized", http.StatusUnauthorized, ""},
		{"expired_token", http.StatusBadRequest, "invalid_access_token: Access token has expired"},
	} {
		t.Run(failure.name, func(t *testing.T) {
			root := t.TempDir()
			t.Setenv("PATENT_WORKSPACE_ROOT", root)
			if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
				t.Fatal(err)
			}
			hits := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits++
				if hits == 1 {
					w.WriteHeader(failure.status)
					fmt.Fprint(w, failure.body)
					return
				}
				body, _ := io.ReadAll(r.Body)
				requested := []string{}
				for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
					requested = append(requested, strings.ReplaceAll(line, ".", ""))
				}
				fmt.Fprint(w, abstractTestXML(requested, false))
			}))
			defer server.Close()
			authenticator := &abstractTestAuthenticator{token: "test-token"}
			if _, err := callPatentAbstracts(t, abstractTestClient(server, authenticator), root, []string{"CN1A1"}); err != nil {
				t.Fatal(err)
			}
			if hits != 2 || authenticator.clears != 1 || authenticator.gets != 2 {
				t.Fatalf("unexpected auth lifecycle: hits=%d clears=%d gets=%d", hits, authenticator.clears, authenticator.gets)
			}
		})
	}
}

func TestPatentAbstractsRetries429And503(t *testing.T) {
	for _, status := range []int{http.StatusTooManyRequests, http.StatusServiceUnavailable} {
		t.Run(fmt.Sprintf("status_%d", status), func(t *testing.T) {
			root := t.TempDir()
			t.Setenv("PATENT_WORKSPACE_ROOT", root)
			if err := os.Mkdir(filepath.Join(root, "evidence"), 0o700); err != nil {
				t.Fatal(err)
			}
			hits := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits++
				if hits == 1 {
					w.WriteHeader(status)
					return
				}
				body, _ := io.ReadAll(r.Body)
				requested := []string{}
				for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
					requested = append(requested, strings.ReplaceAll(line, ".", ""))
				}
				fmt.Fprint(w, abstractTestXML(requested, false))
			}))
			defer server.Close()
			if _, err := callPatentAbstracts(t, abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"}), root, []string{"CN1A1"}); err != nil {
				t.Fatal(err)
			}
			if hits != 2 {
				t.Fatalf("status %d was not retried exactly once: hits=%d", status, hits)
			}
		})
	}
}

func TestPatentAbstractsRejectsUnknownArgumentsAndToolsListExposesContract(t *testing.T) {
	if _, err := handleGetPatentAbstracts(context.Background(), nil, json.RawMessage(`{"publication_numbers":["CN1A1"],"output_file":"/tmp/x","unknown":true}`)); err == nil {
		t.Fatal("abstract handler accepted an unknown argument")
	}
	result := toolsListResult().(map[string]interface{})
	names := []string{}
	for _, raw := range result["tools"].([]map[string]interface{}) {
		names = append(names, raw["name"].(string))
	}
	if !containsString(names, "get_patent_abstracts") || containsString(names, "get_simple_bibliography") {
		t.Fatalf("unexpected tools list: %v", names)
	}
}

func containsString(values []string, wanted string) bool {
	for _, value := range values {
		if value == wanted {
			return true
		}
	}
	return false
}

func strictCaseRoot(t *testing.T, caller, name string) string {
	t.Helper()
	root := filepath.Join(caller, "patent", "workspace", name)
	if err := os.MkdirAll(root, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "workflow_state.json"), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	return root
}

func TestExplicitWorkspaceRootBoundaryMatrix(t *testing.T) {
	caller := t.TempDir()
	caseRoot := strictCaseRoot(t, caller, "CN1A1")
	sibling := strictCaseRoot(t, caller, "CN2A1")
	outsideCaller := t.TempDir()
	outsideCase := strictCaseRoot(t, outsideCaller, "CN3A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)

	insideParent := filepath.Join(caseRoot, "attempts")
	if err := os.Mkdir(insideParent, 0o700); err != nil {
		t.Fatal(err)
	}
	if handle, err := openWorkspaceOutputForRoot(caseRoot, filepath.Join(insideParent, "evidence.json")); err != nil {
		t.Fatal(err)
	} else if err := handle.Close(); err != nil {
		t.Fatal(err)
	}
	nestedCase := filepath.Join(caller, "workspace", "run-1", "CN2A1")
	if err := os.MkdirAll(nestedCase, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(nestedCase, "workflow.sqlite"), []byte("sqlite"), 0o600); err != nil {
		t.Fatal(err)
	}
	if handle, err := openWorkspaceOutputForRoot(nestedCase, filepath.Join(nestedCase, "evidence.json")); err != nil {
		t.Fatal(err)
	} else if err := handle.Close(); err != nil {
		t.Fatal(err)
	}

	outside := t.TempDir()
	link := filepath.Join(caseRoot, "escape")
	if err := os.Symlink(outside, link); err != nil {
		t.Fatal(err)
	}
	checks := []struct {
		name string
		root string
		path string
		want string
	}{
		{"sibling", caseRoot, filepath.Join(sibling, "evidence.json"), "workspace_root"},
		{"caller escape", caseRoot, filepath.Join(outsideCase, "evidence.json"), "workspace_root"},
		{"relative root", "relative", filepath.Join(caseRoot, "evidence.json"), "absolute"},
		{"relative output", caseRoot, "relative.json", "absolute"},
		{"symlink escape", caseRoot, filepath.Join(link, "evidence.json"), "workspace_root"},
	}
	for _, check := range checks {
		t.Run(check.name, func(t *testing.T) {
			if _, err := openWorkspaceOutputForRoot(check.root, check.path); err == nil || !strings.Contains(err.Error(), check.want) {
				t.Fatalf("got %v, want error containing %q", err, check.want)
			}
		})
	}
	missingState := filepath.Join(caller, "patent", "workspace", "missing")
	if err := os.MkdirAll(missingState, 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := openWorkspaceOutputForRoot(missingState, filepath.Join(missingState, "evidence.json")); err == nil || !strings.Contains(err.Error(), "workflow_state.json or workflow.sqlite") {
		t.Fatalf("missing state was accepted: %v", err)
	}
	stateLink := filepath.Join(caller, "patent", "workspace", "state-link")
	if err := os.MkdirAll(stateLink, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(outside, "state.json"), filepath.Join(stateLink, "workflow_state.json")); err != nil {
		t.Fatal(err)
	}
	if _, err := openWorkspaceOutputForRoot(stateLink, filepath.Join(stateLink, "evidence.json")); err == nil || !strings.Contains(err.Error(), "workflow_state.json or workflow.sqlite") {
		t.Fatalf("state symlink was accepted: %v", err)
	}
}

func TestExplicitWorkspaceRootRejectsBeforeEPORequest(t *testing.T) {
	caller := t.TempDir()
	valid := strictCaseRoot(t, caller, "CN1A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, _ *http.Request) { hits++ }))
	defer server.Close()
	client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
	missing := filepath.Join(caller, "patent", "workspace", "missing")
	output := filepath.Join(valid, "evidence.json")
	raw, err := json.Marshal(SearchArgs{Keywords: "ta=battery", OutputFile: output, WorkspaceRoot: missing})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := handleSearchPatents(context.Background(), client, raw); err == nil {
		t.Fatal("invalid workspace_root reached EPO")
	}
	if hits != 0 {
		t.Fatalf("EPO received %d requests before workspace validation", hits)
	}
}

func TestExplicitWorkspaceRootDoesNotLeakLegacyOutputHandle(t *testing.T) {
	fdDir := "/dev/fd"
	if runtime.GOOS == "linux" {
		fdDir = "/proc/self/fd"
	}
	countFDs := func() int {
		directory, err := os.Open(fdDir)
		if err != nil {
			t.Skipf("fd directory unavailable: %v", err)
		}
		entries, err := directory.Readdirnames(-1)
		_ = directory.Close()
		if err != nil {
			t.Skipf("fd directory unavailable: %v", err)
		}
		return len(entries)
	}

	t.Run("search", func(t *testing.T) {
		caller := t.TempDir()
		caseRoot := strictCaseRoot(t, caller, "CN1A1")
		t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
		t.Setenv("PATENT_WORKSPACE_ROOT", caller)
		raw, err := json.Marshal(SearchArgs{
			Keywords:      "(",
			OutputFile:    filepath.Join(caseRoot, "evidence.json"),
			WorkspaceRoot: caseRoot,
		})
		if err != nil {
			t.Fatal(err)
		}
		before := countFDs()
		for range 4 {
			if _, err := handleSearchPatents(context.Background(), nil, raw); err == nil {
				t.Fatal("invalid CQL unexpectedly passed")
			}
		}
		if leaked := countFDs() - before; leaked > 1 {
			t.Fatalf("explicit workspace search leaked %d file descriptors", leaked)
		}
	})

	t.Run("abstracts", func(t *testing.T) {
		caller := t.TempDir()
		caseRoot := strictCaseRoot(t, caller, "CN1A1")
		t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
		t.Setenv("PATENT_WORKSPACE_ROOT", caller)
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = io.WriteString(w, abstractTestXML([]string{"CN1A1"}, false))
		}))
		defer server.Close()
		client := abstractTestClient(server, &abstractTestAuthenticator{token: "test-token"})
		before := countFDs()
		for index := range 4 {
			raw, err := json.Marshal(AbstractArgs{
				PublicationNumbers: []string{"CN1A1"},
				OutputFile:         filepath.Join(caseRoot, fmt.Sprintf("abstract-%d.json", index)),
				WorkspaceRoot:      caseRoot,
			})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := handleGetPatentAbstracts(context.Background(), client, raw); err != nil {
				t.Fatal(err)
			}
		}
		server.CloseClientConnections()
		if leaked := countFDs() - before; leaked > 1 {
			t.Fatalf("explicit workspace abstracts leaked %d file descriptors", leaked)
		}
	})
}

// This subprocess executes the production public stdio dispatcher and real
// HTTP clients against the parent test's loopback OPS. No real key/provider.
type loopbackAuthenticator struct{ url string }

func (a *loopbackAuthenticator) GetToken(ctx context.Context) (string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, a.url+"/auth", nil)
	if err != nil {
		return "", err
	}
	response, err := http.DefaultClient.Do(req)
	if err != nil {
		return "", err
	}
	defer response.Body.Close()
	if _, err := io.Copy(io.Discard, response.Body); err != nil {
		return "", err
	}
	return "public-test-token", nil
}
func (a *loopbackAuthenticator) ClearToken() {}

func TestMCPPublicStdioHelper(t *testing.T) {
	if os.Getenv("EPO_STDIO_TEST_CHILD") != "1" {
		return
	}
	base := os.Getenv("EPO_STDIO_TEST_URL")
	duration, err := time.ParseDuration(os.Getenv("EPO_STDIO_TEST_BUDGET"))
	if err != nil {
		panic(err)
	}
	client := &publishedSearchClient{baseURL: base, httpClient: &http.Client{Timeout: time.Second},
		authenticator: &loopbackAuthenticator{url: base}}
	fulltext, err := epo.NewClient(&epo.Config{ConsumerKey: "public-test", ConsumerSecret: "public-test",
		BaseURL: base, AuthURL: base + "/token"})
	if err != nil {
		panic(err)
	}
	serveMCP(os.Stdin, os.Stdout, duration, func(ctx context.Context, params ToolCallParams) (string, error) {
		switch params.Name {
		case "search_patents":
			return handleSearchPatents(ctx, client, params.Arguments)
		case "get_patent_abstracts":
			return handleGetPatentAbstracts(ctx, client, params.Arguments)
		case "get_patent_fulltext":
			return handleGetPatentFulltext(ctx, fulltext, params.Arguments)
		default:
			return "", fmt.Errorf("unexpected test tool")
		}
	})
	os.Exit(0)
}

func TestMCPPublicStdioDeadlineAndCancellation(t *testing.T) {
	for _, mode := range []string{"normal", "authentication_deadline", "pagination_deadline", "retry_deadline", "cancel_request", "cancel_backoff", "fulltext_cancel", "abstract_normal", "abstract_deadline", "abstract_cancel"} {
		t.Run(mode, func(t *testing.T) {
			caller := t.TempDir()
			root := strictCaseRoot(t, caller, "CN1A1")
			if err := os.MkdirAll(filepath.Join(root, "evidence"), 0700); err != nil {
				t.Fatal(err)
			}
			statePath := filepath.Join(root, "workflow_state.json")
			stateBefore, err := os.ReadFile(statePath)
			if err != nil {
				t.Fatal(err)
			}
			output := filepath.Join(root, "evidence", "search.json")
			active := make(chan struct{}, 1)
			var authCalls, providerCalls atomic.Int32
			var claimsCalls, descriptionCalls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				if r.URL.Path == "/token" {
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprint(w, `{"access_token":"public-test-token","expires_in":"3600","token_type":"Bearer"}`)
					return
				}
				if r.URL.Path == "/auth" {
					authCalls.Add(1)
					if mode == "authentication_deadline" {
						select {
						case active <- struct{}{}:
						default:
						}
						<-r.Context().Done()
						return
					}
					if mode == "pagination_deadline" {
						select {
						case <-time.After(30 * time.Millisecond):
						case <-r.Context().Done():
							return
						}
					}
					fmt.Fprint(w, "public-test-token")
					return
				}
				if strings.HasSuffix(r.URL.Path, "/claims") {
					claimsCalls.Add(1)
					select {
					case active <- struct{}{}:
					default:
					}
					<-r.Context().Done()
					return
				}
				if strings.HasSuffix(r.URL.Path, "/description") {
					descriptionCalls.Add(1)
					t.Error("description after cancelled claims")
					return
				}
				providerCalls.Add(1)
				if (mode == "cancel_request" || mode == "abstract_cancel") && providerCalls.Load() == 1 {
					select {
					case active <- struct{}{}:
					default:
					}
					<-r.Context().Done()
					return
				}
				if (mode == "retry_deadline" || mode == "cancel_backoff") && providerCalls.Load() == 1 {
					w.WriteHeader(http.StatusServiceUnavailable)
					fmt.Fprint(w, "try later")
					select {
					case active <- struct{}{}:
					default:
					}
					return
				}
				if strings.HasPrefix(mode, "abstract_") && r.Method == http.MethodPost {
					ordinal := providerCalls.Load()
					if mode == "abstract_deadline" {
						delay := 40 * time.Millisecond
						if ordinal == 2 {
							delay = 300 * time.Millisecond
						}
						select {
						case <-time.After(delay):
						case <-r.Context().Done():
							return
						}
					}
					publications := searchTestPublications(1, 100)
					if ordinal == 2 {
						publications = searchTestPublications(101, 1)
					}
					fmt.Fprint(w, abstractTestXML(publications, false))
					return
				}
				rangeValue := r.URL.Query().Get("Range")
				if mode == "pagination_deadline" {
					delay := 40 * time.Millisecond
					if rangeValue == "101-101" {
						delay = 300 * time.Millisecond
					}
					select {
					case <-time.After(delay):
					case <-r.Context().Done():
						return
					}
				}
				publications := searchTestPublications(1, 100)
				if rangeValue == "101-101" {
					publications = searchTestPublications(101, 1)
				}
				fmt.Fprint(w, searchTestXML(101, publications))
			}))
			defer server.Close()
			budget := 200 * time.Millisecond
			command := exec.Command(os.Args[0], "-test.run=^TestMCPPublicStdioHelper$")
			command.Env = append(os.Environ(), "EPO_STDIO_TEST_CHILD=1", "EPO_STDIO_TEST_URL="+server.URL,
				"EPO_STDIO_TEST_BUDGET="+budget.String(), "MCP_CALLER_WORKSPACE_ROOT="+caller)
			stdin, err := command.StdinPipe()
			if err != nil {
				t.Fatal(err)
			}
			stdout, err := command.StdoutPipe()
			if err != nil {
				t.Fatal(err)
			}
			if err := command.Start(); err != nil {
				t.Fatal(err)
			}
			defer func() {
				stdin.Close()
				if err := command.Wait(); err != nil {
					t.Errorf("stdio child: %v", err)
				}
			}()
			responses := make(chan Response, 8)
			go func() {
				decoder := json.NewDecoder(stdout)
				for {
					var response Response
					if decoder.Decode(&response) != nil {
						return
					}
					responses <- response
				}
			}()
			send := func(value interface{}) {
				payload, _ := json.Marshal(value)
				if _, err := fmt.Fprintln(stdin, string(payload)); err != nil {
					t.Fatal(err)
				}
			}
			receive := func() Response {
				select {
				case response := <-responses:
					return response
				case <-time.After(2 * time.Second):
					t.Fatal("stdio deadline")
					return Response{}
				}
			}
			send(map[string]interface{}{"jsonrpc": "2.0", "id": 1, "method": "initialize"})
			if receive().ID != float64(1) {
				t.Fatal("initialize")
			}
			tool := "search_patents"
			arguments := interface{}(SearchArgs{Keywords: "ta=fixture", MaxResults: 101, PubDateBefore: "20250101", WorkspaceRoot: root, OutputFile: output})
			if mode == "fulltext_cancel" {
				tool = "get_patent_fulltext"
				arguments = map[string]string{"doc_id": "EP1000000A1"}
			}
			if strings.HasPrefix(mode, "abstract_") {
				tool = "get_patent_abstracts"
				arguments = AbstractArgs{PublicationNumbers: searchTestPublications(1, 101), WorkspaceRoot: root, OutputFile: output}
			}
			started := time.Now()
			send(map[string]interface{}{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": map[string]interface{}{"name": tool, "arguments": arguments}})
			cancelled := strings.HasPrefix(mode, "cancel_") || mode == "fulltext_cancel" || mode == "abstract_cancel"
			if cancelled {
				select {
				case <-active:
				case response := <-responses:
					t.Fatalf("operation returned before start: %#v", response)
				case <-time.After(time.Second):
					t.Fatal("operation did not start")
				}
				send(map[string]interface{}{"jsonrpc": "2.0", "method": "notifications/cancelled", "params": map[string]interface{}{"requestId": 2}})
				send(map[string]interface{}{"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
				if receive().ID != float64(3) {
					t.Fatal("cancelled operation blocked next request or returned a late success")
				}
				time.Sleep(100 * time.Millisecond)
				if _, err := os.Stat(output); !os.IsNotExist(err) {
					t.Fatalf("cancelled call published: %v", err)
				}
				select {
				case response := <-responses:
					t.Fatalf("response after cancellation: %#v", response)
				default:
				}
				// The same connection must be able to execute a fresh valid
				// business request after its cancelled operation has exited.
				normalOutput := filepath.Join(root, "evidence", "normal.json")
				send(map[string]interface{}{"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": map[string]interface{}{
					"name": "search_patents", "arguments": SearchArgs{Keywords: "ta=fixture", MaxResults: 101,
						PubDateBefore: "20250101", WorkspaceRoot: root, OutputFile: normalOutput}}})
				resumed := receive()
				encoded, _ := json.Marshal(resumed.Result)
				var result ToolResult
				if err := json.Unmarshal(encoded, &result); err != nil || result.IsError || resumed.ID != float64(4) {
					t.Fatalf("fresh business request after cancel: %s (%v)", encoded, err)
				}
				if _, err := os.Stat(normalOutput); err != nil {
					t.Fatal(err)
				}
			} else {
				response := receive()
				encoded, _ := json.Marshal(response.Result)
				var result ToolResult
				if err := json.Unmarshal(encoded, &result); err != nil {
					t.Fatal(err)
				}
				if result.IsError != (mode != "normal" && mode != "abstract_normal") {
					t.Fatalf("mode %s error=%t result=%s", mode, result.IsError, encoded)
				}
				if time.Since(started) > time.Second {
					t.Fatal("whole-call deadline exceeded")
				}
				if mode == "abstract_deadline" {
					if providerCalls.Load() != 2 {
						t.Fatal("both abstract batches not exercised")
					}
					if _, err := os.Stat(output); !os.IsNotExist(err) {
						t.Fatal("partial abstracts published as complete")
					}
				} else {
					data, err := os.ReadFile(output)
					if err != nil {
						t.Fatal(err)
					}
					if mode == "abstract_normal" {
						var abstracts abstractEvidence
						if err := json.Unmarshal(data, &abstracts); err != nil {
							t.Fatal(err)
						}
						if len(abstracts.Results) != 101 || len(abstracts.Batches) != 2 {
							t.Fatal("normal abstract batches incomplete")
						}
					}
					var evidence SearchOutput
					if err := json.Unmarshal(data, &evidence); err != nil {
						t.Fatal(err)
					}
					if mode == "normal" && (len(evidence.Results) != 101 || evidence.ProviderCallsUsed != 2) {
						t.Fatalf("normal pagination incomplete: %#v", evidence)
					}
					if mode == "pagination_deadline" && (evidence.Status != "partial" || len(evidence.Results) != 100) {
						t.Fatal("partial first range lost or reported complete")
					}
					if (mode == "authentication_deadline" || mode == "retry_deadline") && evidence.Status != "failed" {
						t.Fatal("deadline misreported as successful/zero-result")
					}
				}
			}
			if mode == "authentication_deadline" && providerCalls.Load() != 0 {
				t.Fatal("provider called after authentication deadline")
			}
			if mode == "retry_deadline" && providerCalls.Load() != 1 {
				t.Fatal("retry escaped original deadline/cancellation")
			}
			if mode == "cancel_backoff" && providerCalls.Load() != 3 {
				t.Fatal("cancelled retry continued or fresh pagination missing")
			}
			if mode == "pagination_deadline" && authCalls.Load() != 2 {
				t.Fatal("pagination/authentication path not exercised")
			}
			if mode == "fulltext_cancel" && (claimsCalls.Load() != 1 || descriptionCalls.Load() != 0) {
				t.Fatal("fulltext cancellation did not bound all constituent requests")
			}
			stateAfter, err := os.ReadFile(statePath)
			if err != nil || string(stateAfter) != string(stateBefore) {
				t.Fatal("input state changed")
			}
		})
	}
}

func TestToolBudgetAndCancelledPublication(t *testing.T) {
	for _, value := range []string{"", "invalid", "100", "-1", "NaN", "Inf"} {
		t.Setenv("EPO_TOOL_TIMEOUT_SECONDS", value)
		if budget := toolTimeout(); budget != 55*time.Second {
			t.Fatalf("%s: %v", value, budget)
		}
	}
	t.Setenv("EPO_TOOL_TIMEOUT_SECONDS", "0.1")
	if toolTimeout() != 100*time.Millisecond {
		t.Fatal("short configured budget")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	called := false
	err := publishForRequest(ctx, func() error { called = true; return nil }, true)
	if !errors.Is(err, context.Canceled) || called {
		t.Fatal("cancelled request published a failure receipt")
	}
}
