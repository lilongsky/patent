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
	if len(tools) != 2 {
		t.Fatalf("expected exactly two tools, got %d", len(tools))
	}
	names := map[string]bool{}
	for _, raw := range tools {
		tool := raw.(map[string]interface{})
		name := tool["name"].(string)
		names[name] = true
		schema := tool["inputSchema"].(map[string]interface{})
		if schema["additionalProperties"] != false {
			t.Fatalf("%s schema must reject unknown arguments", name)
		}
		properties := schema["properties"].(map[string]interface{})
		switch name {
		case "search_patents":
			if _, ok := properties["query_text"]; !ok {
				t.Fatal("search schema missing query_text")
			}
			if _, ok := properties["probe"]; !ok {
				t.Fatal("search schema missing probe")
			}
			if _, ok := properties["max_results"]; !ok {
				t.Fatal("search schema missing max_results")
			}
			if _, ok := properties["pub_date_before"]; !ok {
				t.Fatal("search schema missing pub_date_before")
			}
		case "get_simple_bibliography":
			if _, ok := schema["oneOf"]; ok {
				t.Fatal("bibliography schema must not use top-level oneOf because Claude rejects the tool")
			}
			if _, ok := properties["patent_ids"]; !ok {
				t.Fatal("bibliography schema missing patent_ids")
			}
			if _, ok := properties["patent_numbers"]; !ok {
				t.Fatal("bibliography schema missing patent_numbers")
			}
		}
		if strings.Contains(string(output.Bytes()), "base_url") {
			t.Fatal("tools/list must not expose base_url injection")
		}
	}
	if !names["search_patents"] || !names["get_simple_bibliography"] {
		t.Fatalf("unexpected tools: %#v", names)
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

func TestP011CallCapStopsBeforeProvider(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits++
		fmt.Fprint(w, `{"status":true,"error_code":0,"data":[{"bibliographic_data":{"abstracts":[{"lang":"en","text":"abstract"}]}}]}`)
	}))
	defer server.Close()
	client := fakeClient(server, "key")
	client.p011CallCap = 1
	arguments := func(name, patent string) json.RawMessage {
		return json.RawMessage(fmt.Sprintf(`{"patent_numbers":[%q],"output_file":%q}`, patent, filepath.Join(workspace, name)))
	}
	if _, err := handleSimpleBibliography(context.Background(), client, arguments("first.json", "A")); err != nil {
		t.Fatal(err)
	}
	if _, err := handleSimpleBibliography(context.Background(), client, arguments("second.json", "B")); err == nil || !strings.Contains(err.Error(), "call cap reached") {
		t.Fatalf("expected P011 call cap error, got %v", err)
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
	const query = "CPC:(H01M*) AND TACD:(battery W/2 sensor)"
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
			if !strings.Contains(body.QueryText, "PBDT:[* TO 20240201]") {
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
		{name: "Analytics UI W syntax", args: searchArgs{QueryText: "TACD:(battery $W2 sensor)", OutputFile: filepath.Join(workspace, "ui-w.json")}},
		{name: "Analytics UI sentence syntax", args: searchArgs{QueryText: "TACD:(battery $SEN sensor)", OutputFile: filepath.Join(workspace, "ui-sen.json")}},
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
	if err != nil || !strings.HasSuffix(withDate, " AND PBDT:[* TO 20240101]") {
		t.Fatalf("date-appended auxiliary query rejected or changed incorrectly: %q, %v", withDate, err)
	}
}

func TestEffectiveSearchQueryRejectsOnlyLegacyProximityOperators(t *testing.T) {
	tests := []struct {
		name    string
		query   string
		rejects bool
	}{
		{name: "legacy W2", query: "TACD:(battery $W2 sensor)", rejects: true},
		{name: "legacy W20", query: "TACD:(battery $W20 sensor)", rejects: true},
		{name: "legacy sentence", query: "TACD:(battery $SEN sensor)", rejects: true},
		{name: "W prefix word", query: "TACD:(battery $Wavelength sensor)", rejects: false},
		{name: "sentence prefix word", query: "TACD:(battery $SENSOR sensor)", rejects: false},
		{name: "W operator prefix", query: "TACD:(battery $W2foo sensor)", rejects: false},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			_, err := effectiveSearchQuery(test.query, "")
			if test.rejects && err == nil {
				t.Fatal("legacy proximity syntax was accepted")
			}
			if !test.rejects && err != nil && strings.Contains(err.Error(), "Analytics UI") {
				t.Fatalf("ordinary token was classified as legacy syntax: %v", err)
			}
		})
	}
}

func TestSimpleBibliographyUsesExclusiveInputAndCorrectQueryParameters(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	const key = "bibliography-secret"
	requestCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requestCount++
		if r.Method != http.MethodGet || r.URL.Path != p011Path {
			t.Errorf("unexpected P011 request: %s %s", r.Method, r.URL.Path)
		}
		if r.Header.Get("Authorization") != "Bearer "+key {
			t.Errorf("missing P011 bearer header")
		}
		if requestCount == 1 {
			if r.URL.Query().Get("patent_id") != "id-1,id-2" || r.URL.Query().Get("patent_number") != "" {
				t.Errorf("unexpected patent_id query: %v", r.URL.Query())
			}
		} else if r.URL.Query().Get("patent_number") != "US1A1,US2A1" || r.URL.Query().Get("patent_id") != "" {
			t.Errorf("unexpected patent_number query: %v", r.URL.Query())
		}
		_, _ = io.WriteString(w, `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":[{"text":"summary"}]}}],"debug":"bibliography-secret"}`)
	}))
	defer server.Close()
	client := fakeClient(server, key)

	idsOutput := filepath.Join(workspace, "ids.json")
	idsRaw := []byte(fmt.Sprintf(`{"patent_ids":["id-1","id-2"],"output_file":%q}`, idsOutput))
	idsSummary, err := handleSimpleBibliography(context.Background(), client, idsRaw)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(idsSummary, key) {
		t.Fatal("API key leaked into P011 summary")
	}
	numbersOutput := filepath.Join(workspace, "numbers.json")
	numbersRaw := []byte(fmt.Sprintf(`{"patent_numbers":["US1A1","US2A1"],"output_file":%q}`, numbersOutput))
	if _, err := handleSimpleBibliography(context.Background(), client, numbersRaw); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(readEvidence(t, idsOutput), key) || strings.Contains(readEvidence(t, numbersOutput), key) {
		t.Fatal("API key leaked into P011 evidence")
	}
	if requestCount != 2 {
		t.Fatalf("got %d P011 requests, want 2", requestCount)
	}
}

func TestSimpleBibliographyRejectsBothEmptyAndOverBatch(t *testing.T) {
	workspace := t.TempDir()
	t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
	hits := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
	}))
	defer server.Close()
	client := fakeClient(server, "key")
	out := filepath.Join(workspace, "out.json")
	tests := [][]byte{
		[]byte(fmt.Sprintf(`{"output_file":%q}`, out)),
		[]byte(fmt.Sprintf(`{"patent_ids":[],"output_file":%q}`, out)),
		[]byte(fmt.Sprintf(`{"patent_ids":["id"],"patent_numbers":["US1A1"],"output_file":%q}`, out)),
		[]byte(fmt.Sprintf(`{"patent_ids":["id,2"],"output_file":%q}`, out)),
		[]byte(fmt.Sprintf(`{"patent_numbers":["US1,A1"],"output_file":%q}`, out)),
	}
	for _, value := range []string{"id-1\n", "\tid-1", "id-1\r", "id-1\t"} {
		raw, err := json.Marshal(map[string]interface{}{"patent_ids": []string{value}, "output_file": out})
		if err != nil {
			t.Fatal(err)
		}
		tests = append(tests, raw)
	}
	over := make([]string, 101)
	for i := range over {
		over[i] = fmt.Sprintf("id-%d", i)
	}
	overJSON, _ := json.Marshal(map[string]interface{}{"patent_ids": over, "output_file": out})
	tests = append(tests, overJSON)
	commaInHundred := make([]string, 100)
	for i := range commaInHundred {
		commaInHundred[i] = fmt.Sprintf("id-%d", i)
	}
	commaInHundred[42] = "id-42,extra"
	commaJSON, _ := json.Marshal(map[string]interface{}{"patent_ids": commaInHundred, "output_file": out})
	tests = append(tests, commaJSON)
	controlInHundred := make([]string, 100)
	for i := range controlInHundred {
		controlInHundred[i] = fmt.Sprintf("id-%d", i)
	}
	controlInHundred[99] = "id-99\t"
	controlJSON, _ := json.Marshal(map[string]interface{}{"patent_ids": controlInHundred, "output_file": out})
	tests = append(tests, controlJSON)
	for _, raw := range tests {
		if _, err := handleSimpleBibliography(context.Background(), client, raw); err == nil {
			t.Errorf("expected P011 validation error for %s", raw)
		}
	}
	if hits != 0 {
		t.Fatalf("invalid P011 input made %d provider requests", hits)
	}
	if _, err := os.Stat(out); !os.IsNotExist(err) {
		t.Fatalf("invalid P011 input created output file: %v", err)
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

func TestSearchSuccessSchemaFailsClosedAndSavesFailureEvidence(t *testing.T) {
	cases := map[string]string{
		"missing status":        `{"error_code":0,"data":{"total_search_result_count":1}}`,
		"missing error code":    `{"status":true,"data":{"total_search_result_count":1}}`,
		"missing data":          `{"status":true,"error_code":0}`,
		"null data":             `{"status":true,"error_code":0,"data":null}`,
		"missing total":         `{"status":true,"error_code":0,"data":{}}`,
		"null total":            `{"status":true,"error_code":0,"data":{"total_search_result_count":null}}`,
		"object results":        `{"status":true,"error_code":0,"data":{"results":{},"result_count":1,"total_search_result_count":1}}`,
		"string result count":   `{"status":true,"error_code":0,"data":{"results":[],"result_count":"1","total_search_result_count":1}}`,
		"negative result count": `{"status":true,"error_code":0,"data":{"results":[],"result_count":-1,"total_search_result_count":1}}`,
		"negative total":        `{"status":true,"error_code":0,"data":{"results":[],"result_count":0,"total_search_result_count":-1}}`,
	}
	for name, body := range cases {
		t.Run(name, func(t *testing.T) {
			workspace := t.TempDir()
			t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
			hits := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits++
				_, _ = io.WriteString(w, body)
			}))
			defer server.Close()
			output := filepath.Join(workspace, "failure.json")
			raw, _ := json.Marshal(searchArgs{QueryText: "TACD:(battery)", OutputFile: output})
			summary, err := handleSearchPatents(context.Background(), fakeClient(server, "schema-key"), raw)
			if err == nil || summary != "" {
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
			if evidence := readEvidence(t, output); json.Unmarshal([]byte(evidence), &stored) != nil || stored.Response.Body != body {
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
	if stored.EvidenceSchema != 3 || stored.CallRole != "probe" {
		t.Fatalf("unexpected evidence identity: %#v", stored)
	}
	if stored.Request.OutputFile != resolvedOutput || !stored.Request.Probe || stored.Request.CallRole != "probe" {
		t.Fatalf("request is not bound to call role/output: %#v", stored.Request)
	}
	if stored.QueryValidation == nil || stored.QueryValidation.NormalizedQuery != "TACD:(battery) AND PBDT:[* TO 20240201]" || !stored.QueryValidation.HasTACD {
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

func TestBibliographyDataSchemaAllowsUnavailableAbstractsButFailsMalformedData(t *testing.T) {
	cases := map[string]struct {
		body      string
		wantError bool
	}{
		"missing data":          {body: `{"status":true,"error_code":0}`, wantError: true},
		"null data":             {body: `{"status":true,"error_code":0,"data":null}`, wantError: true},
		"object data":           {body: `{"status":true,"error_code":0,"data":{}}`, wantError: true},
		"string data":           {body: `{"status":true,"error_code":0,"data":"wrong"}`, wantError: true},
		"missing abstracts":     {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{}}]}`, wantError: false},
		"null abstracts":        {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":null}}]}`, wantError: false},
		"empty abstracts":       {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":[]}}]}`, wantError: false},
		"missing abstract text": {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":[{}]}}]}`, wantError: false},
		"blank abstract":        {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":[{"text":" "}]}}]}`, wantError: false},
		"non-string text":       {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":[{"text":1}]}}]}`, wantError: true},
		"non-string lang":       {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":[{"lang":1,"text":"summary"}]}}]}`, wantError: true},
		"valid bibliography":    {body: `{"status":true,"error_code":0,"data":[{"pn":"US1A1","bibliographic_data":{"abstracts":[{"lang":"en","text":"summary"}]}}]}`, wantError: false},
		"empty array":           {body: `{"status":true,"error_code":0,"data":[]}`, wantError: false},
	}
	for name, test := range cases {
		t.Run(name, func(t *testing.T) {
			workspace := t.TempDir()
			t.Setenv("PATENT_WORKSPACE_ROOT", workspace)
			hits := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits++
				_, _ = io.WriteString(w, test.body)
			}))
			defer server.Close()
			output := filepath.Join(workspace, "bibliography.json")
			raw := []byte(fmt.Sprintf(`{"patent_ids":["id"],"output_file":%q}`, output))
			summary, err := handleSimpleBibliography(context.Background(), fakeClient(server, "schema-key"), raw)
			if test.wantError {
				if err == nil || summary != "" {
					t.Fatalf("schema failure was reported as success: summary=%q err=%v", summary, err)
				}
			} else if err != nil || !strings.Contains(summary, `"returned_count":`) {
				t.Fatalf("valid bibliography should succeed: summary=%q err=%v", summary, err)
			}
			if hits != 1 {
				t.Fatalf("got %d provider requests, want 1", hits)
			}
			if _, err := os.Stat(output); err != nil {
				t.Fatalf("expected evidence file: %v", err)
			}
		})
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
		Request:       requestEvidence{Method: http.MethodGet, Path: p011Path},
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
		Request:       requestEvidence{Method: http.MethodGet, Path: p011Path},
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
