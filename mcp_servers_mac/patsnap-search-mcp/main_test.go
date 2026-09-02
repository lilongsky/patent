package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func fakeClient(server *httptest.Server, key string) *patsnapClient {
	return newPatsnapClient(key, server.Client(), server.URL)
}

func readEvidence(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var value interface{}
	if err := json.Unmarshal(data, &value); err != nil {
		t.Fatalf("evidence is not JSON: %v", err)
	}
	return string(data)
}

func TestStdioToolsListContainsOnlyRequiredToolsAndSchemas(t *testing.T) {
	var output bytes.Buffer
	client := newPatsnapClient("unused", nil, "http://127.0.0.1:1")
	input := `{"jsonrpc":"2.0","id":1,"method":"tools/list"}` + "\n"
	if err := serve(strings.NewReader(input), &output, client); err != nil {
		t.Fatal(err)
	}
	var response map[string]interface{}
	if err := json.Unmarshal(output.Bytes(), &response); err != nil {
		t.Fatal(err)
	}
	result := response["result"].(map[string]interface{})
	tools := result["tools"].([]interface{})
	if len(tools) != 1 {
		t.Fatalf("expected exactly one tool, got %d", len(tools))
	}
	tool := tools[0].(map[string]interface{})
	if tool["name"] != "search_patents" {
		t.Fatalf("unexpected tool: %#v", tool["name"])
	}
	schema := tool["inputSchema"].(map[string]interface{})
	if schema["additionalProperties"] != false {
		t.Fatal("search schema must reject unknown arguments")
	}
	properties := schema["properties"].(map[string]interface{})
	for _, property := range []string{"query_text", "probe", "max_results", "pub_date_before"} {
		if _, ok := properties[property]; !ok {
			t.Fatalf("search schema missing %s", property)
		}
	}
	if strings.Contains(string(output.Bytes()), "get_simple_bibliography") || strings.Contains(string(output.Bytes()), "base_url") {
		t.Fatal("tools/list exposes removed or unsafe capability")
	}
	var unknown bytes.Buffer
	input = `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_simple_bibliography","arguments":{}}}` + "\n"
	if err := serve(strings.NewReader(input), &unknown, client); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(unknown.String(), `"isError":true`) || !strings.Contains(unknown.String(), "unknown tool") {
		t.Fatalf("removed tool call was not rejected: %s", unknown.String())
	}
}

func TestP002CallCapStopsBeforeProvider(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits++
		fmt.Fprint(w, `{"status":true,"error_code":0,"data":{"results":[],"result_count":0,"total_search_result_count":0}}`)
	}))
	defer server.Close()
	client := fakeClient(server, "key")
	client.p002CallCap = 1
	arguments := func(name string) json.RawMessage {
		return json.RawMessage(fmt.Sprintf(`{"query_text":"TACD:(sensor)","probe":true,"output_file":%q}`, filepath.Join(workspace, name)))
	}
	if _, err := handleSearchPatents(context.Background(), client, arguments("first.json")); err != nil {
		t.Fatal(err)
	}
	if _, err := handleSearchPatents(context.Background(), client, arguments("second.json")); err == nil || !strings.Contains(err.Error(), "call cap reached") {
		t.Fatalf("expected P002 call cap error, got %v", err)
	}
	if hits != 1 {
		t.Fatalf("provider received %d requests, want 1", hits)
	}
	if _, err := os.Stat(filepath.Join(workspace, "second.json")); !os.IsNotExist(err) {
		t.Fatalf("capped call created evidence: %v", err)
	}
}

func TestSearchPatentsProbeMaterializeBearerDateAndQueryHash(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	const key = "test-search-secret"
	const query = "CPC:(H01M*) AND TACD:(battery $W2 sensor)"
	requestCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requestCount++
		if r.Method != http.MethodPost || r.URL.Path != p002Path {
			t.Errorf("unexpected P002 request: %s %s", r.Method, r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer "+key {
			t.Errorf("unexpected authorization header: %q", got)
		}
		if strings.Contains(r.URL.String(), key) {
			t.Errorf("API key leaked into URL: %s", r.URL.String())
		}
		var body searchRequestBody
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if requestCount == 1 {
			if body.Limit != 1 {
				t.Errorf("probe limit = %d, want 1", body.Limit)
			}
			if !strings.Contains(body.QueryText, "PBDT:[* TO 20240131]") {
				t.Errorf("date cutoff missing from actual query: %s", body.QueryText)
			}
		} else if body.Limit != 150 {
			t.Errorf("materialize limit = %d, want 150", body.Limit)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"status":true,"error_code":0,"data":{"results":[{"pn":"CN1"}],"result_count":1,"total_search_result_count":42},"debug":"test-search-secret"}`)
	}))
	defer server.Close()
	client := fakeClient(server, key)

	probeOutput := filepath.Join(workspace, "probe.json")
	probeRaw, _ := json.Marshal(searchArgs{
		QueryText:     query,
		Probe:         true,
		MaxResults:    150,
		PubDateBefore: "20240201",
		OutputFile:    probeOutput,
	})
	probeSummary, err := handleSearchPatents(context.Background(), client, probeRaw)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(probeSummary, key) {
		t.Fatal("API key leaked into search summary")
	}
	effective, _ := effectiveSearchQuery(query, "20240201")
	if !strings.Contains(probeSummary, querySHA256(effective)) || !strings.Contains(probeSummary, `"total_results":42`) {
		t.Fatalf("probe summary lacks total/query hash: %s", probeSummary)
	}
	if strings.Contains(readEvidence(t, probeOutput), key) {
		t.Fatal("API key leaked into probe evidence")
	}

	materializeOutput := filepath.Join(workspace, "materialize.json")
	materializeRaw, _ := json.Marshal(searchArgs{
		QueryText:  query,
		MaxResults: 150,
		OutputFile: materializeOutput,
	})
	materializeSummary, err := handleSearchPatents(context.Background(), client, materializeRaw)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(materializeSummary, `"returned_results":1`) {
		t.Fatalf("materialize summary lacks returned count: %s", materializeSummary)
	}
	if requestCount != 2 {
		t.Fatalf("got %d P002 requests, want 2", requestCount)
	}
}

func TestSearchPatentsRejectsMissingTACDTooLongAndTooManyResults(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits++ }))
	defer server.Close()
	client := fakeClient(server, "key")
	tests := []struct {
		name string
		args searchArgs
	}{
		{name: "missing TACD", args: searchArgs{QueryText: "CPC:(H01M*)", OutputFile: filepath.Join(workspace, "a.json")}},
		{name: "TACD quoted in TTL", args: searchArgs{QueryText: `TTL:("ordinary text says TACD:(battery)")`, OutputFile: filepath.Join(workspace, "quoted-ttl.json")}},
		{name: "TACD quoted in ABST", args: searchArgs{QueryText: `ABST:(ordinary text TACD: battery)`, OutputFile: filepath.Join(workspace, "quoted-abst.json")}},
		{name: "too long", args: searchArgs{QueryText: "TACD:" + strings.Repeat("a", maxQueryChars), OutputFile: filepath.Join(workspace, "b.json")}},
		{name: "max results", args: searchArgs{QueryText: "TACD:(battery)", MaxResults: 151, OutputFile: filepath.Join(workspace, "c.json")}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			raw, _ := json.Marshal(test.args)
			if _, err := handleSearchPatents(context.Background(), client, raw); err == nil {
				t.Fatal("expected local validation error")
			}
		})
	}
	if hits != 0 {
		t.Fatalf("validation errors made %d provider requests", hits)
	}
}

func TestSearchPatentsRejectsUnknownArgumentsBeforeProvider(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits++ }))
	defer server.Close()
	output := filepath.Join(workspace, "unknown.json")
	raw := []byte(fmt.Sprintf(`{"query_text":"TACD:(battery)","output_file":%q,"accepted":true}`, output))
	if _, err := handleSearchPatents(context.Background(), fakeClient(server, "key"), raw); err == nil {
		t.Fatal("unknown argument was accepted")
	}
	if hits != 0 {
		t.Fatalf("unknown argument made %d provider requests", hits)
	}
}

func TestTACDScannerAcceptsAuxiliaryFieldsAndRejectsPseudoFields(t *testing.T) {
	cases := []struct {
		query string
		valid bool
	}{
		{query: "TACD:(battery)", valid: true},
		{query: "((TACD:(battery)))", valid: true},
		{query: "  ( ( tacd : (battery) ) ) AND PBDT:[* TO 20240101]", valid: true},
		{query: "CPC:(H01M*) AND TACD:(battery)", valid: true},
		{query: "IPC:(H01M*) AND (TACD:(battery))", valid: true},
		{query: "TACD:(battery) AND PBDT:[* TO 20240101]", valid: true},
		{query: "TACD:(data W/2 acquisition)", valid: true},
		{query: "TACD:(data $W2 acquisition)", valid: true},
		{query: "TACD:(data $SEN acquisition)", valid: true},
		{query: "TACD:(acquisi*)", valid: true},
		{query: `TACD:(CPC:(battery))`, valid: true},
		{query: `TTL:("ordinary text says TACD:(battery)")`, valid: false},
		{query: `ABST:(ordinary text TACD: battery)`, valid: false},
		{query: `CPC:(TACD:(battery))`, valid: false},
		{query: `CPC:H01M TACD:(battery)`, valid: false},
		{query: `TTL:"TACD:(battery)"`, valid: false},
		{query: `"TACD:(battery)"`, valid: false},
		{query: `TTL:("ordinary text says \" TACD:(battery)")`, valid: false},
	}
	for _, test := range cases {
		_, err := effectiveSearchQuery(test.query, "")
		if test.valid && err != nil {
			t.Errorf("valid TACD query rejected: %q: %v", test.query, err)
		}
		if !test.valid && err == nil {
			t.Errorf("伪 TACD query accepted: %q", test.query)
		}
	}
	withDate, err := effectiveSearchQuery("CPC:(H01M*) AND (TACD:(battery))", "20240101")
	if err != nil || !strings.HasSuffix(withDate, " AND PBDT:[* TO 20231231]") {
		t.Fatalf("date-appended auxiliary query rejected or changed incorrectly: %q, %v", withDate, err)
	}
}

func TestEffectiveSearchQueryAcceptsCanonicalProximityOperators(t *testing.T) {
	tests := []struct {
		name  string
		query string
	}{
		{name: "canonical W2", query: "TACD:(battery $W2 sensor)"},
		{name: "canonical W20", query: "TACD:(battery $W20 sensor)"},
		{name: "canonical sentence", query: "TACD:(battery $SEN sensor)"},
		{name: "W prefix word", query: "TACD:(battery $Wavelength sensor)"},
		{name: "sentence prefix word", query: "TACD:(battery $SENSOR sensor)"},
		{name: "W operator prefix", query: "TACD:(battery $W2foo sensor)"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			_, err := effectiveSearchQuery(test.query, "")
			if err != nil {
				t.Fatalf("query was rejected before HTTP: %v", err)
			}
		})
	}
}

func TestEffectiveSearchQueryUsesDayBeforeCutoff(t *testing.T) {
	query, err := effectiveSearchQuery("TACD:(battery)", "20240101")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(query, " AND PBDT:[* TO 20231231]") {
		t.Fatalf("query must end at the day before the cutoff: %q", query)
	}
}

func TestPBDTUpperBoundHandlesCalendarBoundaries(t *testing.T) {
	tests := []struct {
		cutoff string
		want   string
	}{
		{cutoff: "20240301", want: "20240229"}, // leap day
		{cutoff: "20240101", want: "20231231"}, // year boundary
		{cutoff: "20240331", want: "20240330"}, // month end
	}
	for _, test := range tests {
		t.Run(test.cutoff, func(t *testing.T) {
			got, err := pbdtUpperBound(test.cutoff)
			if err != nil {
				t.Fatalf("pbdtUpperBound(%q) returned error: %v", test.cutoff, err)
			}
			if got != test.want {
				t.Fatalf("pbdtUpperBound(%q) = %q, want %q", test.cutoff, got, test.want)
			}
		})
	}
}

func TestPBDTUpperBoundRejectsInvalidOrUnrepresentableCutoffs(t *testing.T) {
	for _, cutoff := range []string{"20240230", "20241301", "2024-02-01", "19000101", "18991231"} {
		t.Run(cutoff, func(t *testing.T) {
			if got, err := pbdtUpperBound(cutoff); err == nil {
				t.Fatalf("pbdtUpperBound(%q) = %q, want an error", cutoff, got)
			}
		})
	}
}

func TestEffectiveSearchQueryCountsDateCutoffInLimit(t *testing.T) {
	prefix, suffix := "TACD:(", ")"
	query := prefix + strings.Repeat("a", maxQueryChars-len(prefix)-len(suffix)) + suffix
	if len(query) != maxQueryChars {
		t.Fatalf("test query length = %d, want %d", len(query), maxQueryChars)
	}
	if _, err := effectiveSearchQuery(query, "20240101"); err == nil {
		t.Fatal("expected date-appended query to fail the provider length limit")
	}
}

func TestProviderHTTPJSONAndBusinessErrorsAreSavedWithoutKey(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	const key = "error-secret"
	cases := []struct {
		name       string
		statusCode int
		body       string
	}{
		{name: "http", statusCode: http.StatusBadGateway, body: `{"status":false,"error_code":68300005,"error_msg":"error-secret"}`},
		{name: "invalid json", statusCode: http.StatusOK, body: `not-json error-secret`},
		{name: "status false", statusCode: http.StatusOK, body: `{"status":false,"error_code":68300004,"error_msg":"bad error-secret"}`},
		{name: "error code", statusCode: http.StatusOK, body: `{"status":true,"error_code":67200005,"error_msg":"quota error-secret"}`},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(test.statusCode)
				_, _ = io.WriteString(w, test.body)
			}))
			defer server.Close()
			client := fakeClient(server, key)
			output := filepath.Join(workspace, test.name+".json")
			raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", OutputFile: output})
			_, err := handleSearchPatents(context.Background(), client, raw)
			if err == nil {
				t.Fatal("expected provider error")
			}
			if strings.Contains(err.Error(), key) {
				t.Fatalf("provider error leaked API key: %v", err)
			}
			if strings.Contains(readEvidence(t, output), key) {
				t.Fatal("provider evidence leaked API key")
			}
		})
	}
}

func TestSearchSuccessSchemaNormalizesEmptyDataAndFailsClosed(t *testing.T) {
	cases := []struct {
		name    string
		body    string
		wantErr string
	}{
		{
			name:    "HTTP 200 empty data",
			body:    `{"status":true,"error_code":0,"data":{}}`,
			wantErr: "",
		},
		{
			name:    "missing total result count",
			body:    `{"status":true,"error_code":0,"data":{"results":[],"result_count":0}}`,
			wantErr: "provider response missing data.total_search_result_count",
		},
		{
			name:    "null result count",
			body:    `{"status":true,"error_code":0,"data":{"results":[],"result_count":null,"total_search_result_count":0}}`,
			wantErr: "provider response has invalid search data",
		},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			workspace := t.TempDir()
			t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
			hits := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits++
				_, _ = io.WriteString(w, test.body)
			}))
			defer server.Close()
			output := filepath.Join(workspace, "failure.json")
			raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", OutputFile: output})
			summary, err := handleSearchPatents(context.Background(), fakeClient(server, "schema-key"), raw)
			if test.wantErr == "" {
				if err != nil || !strings.Contains(summary, `"total_results":0`) {
					t.Fatalf("empty success was not normalized: summary=%q err=%v", summary, err)
				}
			} else if err == nil || !strings.Contains(err.Error(), test.wantErr) || summary != "" {
				t.Fatalf("schema failure was reported as success: summary=%q err=%v", summary, err)
			}
			if hits != 1 {
				t.Fatalf("got %d provider requests, want 1", hits)
			}
			var stored struct {
				Response struct {
					Body string `json:"body"`
				} `json:"response"`
			}
			if evidence := readEvidence(t, output); json.Unmarshal([]byte(evidence), &stored) != nil || stored.Response.Body != test.body {
				t.Fatal("failure evidence did not preserve provider response")
			}
		})
	}
}

func TestSearchEvidenceBindsRoleOutputAndReceipt(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"status":true,"error_code":0,"data":{"results":[],"result_count":0,"total_search_result_count":1}}`)
	}))
	defer server.Close()
	output := filepath.Join(workspace, "probe.json")
	resolvedOutput, err := workspaceOutputPath(output)
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", Probe: true, PubDateBefore: "20240201", OutputFile: output})
	if _, err := handleSearchPatents(context.Background(), fakeClient(server, "receipt-key"), raw); err != nil {
		t.Fatal(err)
	}
	var stored evidence
	contents, err := os.ReadFile(output)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(contents, &stored); err != nil {
		t.Fatal(err)
	}
	if stored.EvidenceSchema != 3 || stored.CallRole != "probe" || stored.PubDateBefore != "20240201" {
		t.Fatalf("unexpected evidence identity: %#v", stored)
	}
	if stored.Request.OutputFile != resolvedOutput || !stored.Request.Probe || stored.Request.CallRole != "probe" {
		t.Fatalf("request is not bound to call role/output: %#v", stored.Request)
	}
	if stored.QueryValidation == nil || stored.QueryValidation.NormalizedQuery != "TACD:(battery) AND PBDT:[* TO 20240131]" || !stored.QueryValidation.HasTACD {
		t.Fatalf("missing query validation facts: %#v", stored.QueryValidation)
	}
	if stored.CallReceipt == "" || stored.CallReceipt != callReceipt(stored.Request, stored.Response, stored.RecordedAt) {
		t.Fatalf("invalid call receipt: %q", stored.CallReceipt)
	}
}

func TestHTTP500EmptyBodyEvidenceIsRepresentable(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer server.Close()
	output := filepath.Join(workspace, "http-500.json")
	raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", OutputFile: output})
	if _, err := handleSearchPatents(context.Background(), fakeClient(server, "http-key"), raw); err == nil {
		t.Fatal("expected HTTP error")
	}
	var stored evidence
	contents, err := os.ReadFile(output)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(contents, &stored); err != nil {
		t.Fatal(err)
	}
	if stored.Response.HTTPStatus != http.StatusInternalServerError || stored.Response.Body != "" || stored.Response.Error != "" {
		t.Fatalf("empty HTTP error body was not preserved: %#v", stored.Response)
	}
	if stored.CallReceipt == "" || stored.CallReceipt != callReceipt(stored.Request, stored.Response, stored.RecordedAt) {
		t.Fatalf("invalid error receipt: %q", stored.CallReceipt)
	}
}

func TestWorkspacePathValidationAndAtomicEvidenceWrite(t *testing.T) {
	workspace := t.TempDir()
	output := filepath.Join(workspace, "nested", "evidence.json")
	t.Setenv("PATENT_WORKSPACE_ROOT", "")
	if _, err := workspaceOutputPath(output); err == nil {
		t.Fatal("expected unset workspace root to fail")
	}
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	if _, err := workspaceOutputPath(filepath.Join(workspace, "missing", "evidence.json")); err == nil {
		t.Fatal("expected missing parent to fail")
	}
	if _, err := workspaceOutputPath(filepath.Join(filepath.Dir(workspace), "outside.json")); err == nil {
		t.Fatal("expected workspace escape to fail")
	}
	if _, err := workspaceOutputPath("relative.json"); err == nil {
		t.Fatal("expected relative path to fail")
	}
	if err := os.Mkdir(filepath.Dir(output), 0755); err != nil {
		t.Fatal(err)
	}
	resolved, err := workspaceOutputPath(output)
	expectedDir, err := filepath.EvalSymlinks(filepath.Dir(output))
	if err != nil || resolved != filepath.Join(expectedDir, filepath.Base(output)) {
		t.Fatalf("unexpected valid path: %q, %v", resolved, err)
	}
	old := []byte("old evidence")
	if err := os.WriteFile(output, old, 0600); err != nil {
		t.Fatal(err)
	}
	oldHash := sha256.Sum256(old)
	if err := writeEvidence(output, evidence{
		SchemaVersion: "test",
		Provider:      "patsnap",
		Tool:          "test",
		RecordedAt:    "now",
		Request:       requestEvidence{Method: http.MethodGet, Path: "/test"},
		Response:      responseEvidence{HTTPStatus: http.StatusOK, Body: `{"status":true}`},
	}); err == nil || !strings.Contains(err.Error(), "output_collision") {
		t.Fatalf("expected output_collision, got %v", err)
	}
	got, err := os.ReadFile(output)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(old) || sha256.Sum256(got) != oldHash {
		t.Fatal("existing evidence changed after output collision")
	}
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits++ }))
	defer server.Close()
	client := fakeClient(server, "collision-key")
	raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", OutputFile: output})
	if _, err := handleSearchPatents(context.Background(), client, raw); err == nil || !strings.Contains(err.Error(), "output_collision") {
		t.Fatalf("expected handler output_collision, got %v", err)
	}
	if hits != 0 {
		t.Fatalf("output collision made %d provider requests", hits)
	}
	fresh := filepath.Join(filepath.Dir(output), "fresh.json")
	if err := writeEvidence(fresh, evidence{
		SchemaVersion: "test",
		Provider:      "patsnap",
		Tool:          "test",
		RecordedAt:    "now",
		Request:       requestEvidence{Method: http.MethodGet, Path: "/test"},
		Response:      responseEvidence{HTTPStatus: http.StatusOK, Body: `{"status":true}`},
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(fresh); err != nil {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(filepath.Dir(output))
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".patsnap-evidence-") {
			t.Fatalf("temporary evidence file left behind: %s", entry.Name())
		}
	}
	outside := t.TempDir()
	link := filepath.Join(workspace, "escape")
	if err := os.Symlink(outside, link); err != nil {
		t.Fatal(err)
	}
	if _, err := workspaceOutputPath(filepath.Join(link, "outside.json")); err == nil {
		t.Fatal("expected symlink escape to fail")
	}
}

func TestTemporaryNameReplacementFailsClosedAndPreservesCompetitor(t *testing.T) {
	root := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", root)
	handle, err := openWorkspaceOutput(filepath.Join(root, "evidence.json"))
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
	if _, err := os.Stat(filepath.Join(root, "evidence.json")); !os.IsNotExist(err) {
		t.Fatalf("competitor was published as final output: %v", err)
	}
}

func TestParentSwapDuringProviderCallbackIsRejectedWithoutOutsideWrite(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	parent := filepath.Join(workspace, "evidence")
	moved := filepath.Join(workspace, "evidence-moved")
	outside := t.TempDir()
	if err := os.Mkdir(parent, 0o700); err != nil {
		t.Fatal(err)
	}
	swapped := false
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if err := os.Rename(parent, moved); err != nil {
			t.Errorf("rename parent: %v", err)
			return
		}
		if err := os.Symlink(outside, parent); err != nil {
			t.Errorf("replace parent with symlink: %v", err)
			return
		}
		swapped = true
		_, _ = io.WriteString(w, `{"status":true,"error_code":0,"data":{"results":[],"result_count":0,"total_search_result_count":0}}`)
	}))
	defer server.Close()
	defer func() {
		if swapped {
			if err := os.Remove(parent); err != nil {
				t.Errorf("remove swapped parent: %v", err)
			}
			if err := os.Rename(moved, parent); err != nil {
				t.Errorf("restore parent: %v", err)
			}
		}
	}()
	client := fakeClient(server, "swap-key")
	output := filepath.Join(parent, "evidence.json")
	raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", Probe: true, OutputFile: output})
	if _, err := handleSearchPatents(context.Background(), client, raw); err == nil || !strings.Contains(err.Error(), "output parent changed") {
		t.Fatalf("parent swap was not rejected: %v", err)
	}
	entries, err := os.ReadDir(outside)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("outside directory received evidence: %v", entries)
	}
}

func TestFakeHTTPClientNeverTargetsOfficialConnectHost(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"status":true,"error_code":0,"data":{"results":[],"result_count":0,"total_search_result_count":0}}`)
	}))
	defer server.Close()
	baseTransport := server.Client().Transport
	officialHit := false
	transport := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "connect.zhihuiya.com" {
			officialHit = true
			return nil, fmt.Errorf("official host is forbidden in tests")
		}
		return baseTransport.RoundTrip(r)
	})
	client := newPatsnapClient("key", &http.Client{Transport: transport}, server.URL)
	raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", OutputFile: filepath.Join(workspace, "evidence.json")})
	if _, err := handleSearchPatents(context.Background(), client, raw); err != nil {
		t.Fatal(err)
	}
	if officialHit {
		t.Fatal("test request targeted connect.zhihuiya.com")
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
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
		{"sibling", caseRoot, filepath.Join(sibling, "evidence.json"), "output_file"},
		{"caller escape", caseRoot, filepath.Join(outsideCase, "evidence.json"), "output_file"},
		{"relative root", "relative", filepath.Join(caseRoot, "evidence.json"), "absolute"},
		{"relative output", caseRoot, "relative.json", "absolute"},
		{"symlink escape", caseRoot, filepath.Join(link, "evidence.json"), "output_file"},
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
	badSentinel := filepath.Join(caller, "patent", "workspace", "bad-sentinel")
	if err := os.MkdirAll(filepath.Join(badSentinel, "workflow_state.json"), 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := openWorkspaceOutputForRoot(badSentinel, filepath.Join(badSentinel, "evidence.json")); err == nil || !strings.Contains(err.Error(), "workflow_state.json or workflow.sqlite") {
		t.Fatalf("bad state sentinel was accepted: %v", err)
	}
}

func TestExplicitWorkspaceRootRejectsBeforePatSnapRequest(t *testing.T) {
	caller := t.TempDir()
	valid := strictCaseRoot(t, caller, "CN1A1")
	t.Setenv("MCP_CALLER_WORKSPACE_ROOT", caller)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, _ *http.Request) { hits++ }))
	defer server.Close()
	client := fakeClient(server, "test-key")
	missing := filepath.Join(caller, "patent", "workspace", "missing")
	args, err := json.Marshal(searchArgs{QueryText: "TACD:(battery)", OutputFile: filepath.Join(valid, "evidence.json"), WorkspaceRoot: missing})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := handleSearchPatents(context.Background(), client, args); err == nil {
		t.Fatal("invalid workspace_root reached PatSnap")
	}
	if hits != 0 {
		t.Fatalf("PatSnap received %d requests before workspace validation", hits)
	}
}
