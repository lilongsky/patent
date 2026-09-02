package main

import (
	"bufio"
	"bytes"
	"context"
	cryptorand "crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	officialBaseURL = "https://connect.zhihuiya.com"
	p002Path        = "/search/patent/query-search-patent/v2"
	defaultMax      = 100
	maxResults      = 150
	maxQueryChars   = 3000
)

type rpcRequest struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      interface{}     `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params"`
}

type rpcResponse struct {
	JSONRPC string      `json:"jsonrpc"`
	ID      interface{} `json:"id"`
	Result  interface{} `json:"result,omitempty"`
	Error   *rpcError   `json:"error,omitempty"`
}

type rpcError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

type toolCallParams struct {
	Name      string          `json:"name"`
	Arguments json.RawMessage `json:"arguments"`
}

type toolContent struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

type toolResult struct {
	Content []toolContent `json:"content"`
	IsError bool          `json:"isError,omitempty"`
}

type searchArgs struct {
	QueryText     string `json:"query_text"`
	Probe         bool   `json:"probe"`
	MaxResults    int    `json:"max_results"`
	PubDateBefore string `json:"pub_date_before"`
	OutputFile    string `json:"output_file"`
	WorkspaceRoot string `json:"workspace_root"`
}

type searchRequestBody struct {
	QueryText string `json:"query_text"`
	Limit     int    `json:"limit"`
	Offset    int    `json:"offset"`
}

type requestEvidence struct {
	Method     string            `json:"method"`
	Path       string            `json:"path"`
	Query      map[string]string `json:"query,omitempty"`
	Body       string            `json:"body,omitempty"`
	OutputFile string            `json:"output_file,omitempty"`
	Probe      bool              `json:"probe,omitempty"`
	CallRole   string            `json:"call_role,omitempty"`
}

type responseEvidence struct {
	HTTPStatus int    `json:"http_status,omitempty"`
	Body       string `json:"body,omitempty"`
	Error      string `json:"error,omitempty"`
}

type queryValidationEvidence struct {
	NormalizedQuery string `json:"normalized_query"`
	HasTACD         bool   `json:"has_tacd"`
}

type evidence struct {
	SchemaVersion   string                   `json:"schema_version"`
	EvidenceSchema  int                      `json:"evidence_schema_version"`
	Provider        string                   `json:"provider"`
	Tool            string                   `json:"tool"`
	RecordedAt      string                   `json:"recorded_at"`
	QuerySHA256     string                   `json:"query_sha256,omitempty"`
	PubDateBefore   string                   `json:"pub_date_before,omitempty"`
	CallRole        string                   `json:"call_role,omitempty"`
	CallReceipt     string                   `json:"call_receipt,omitempty"`
	QueryValidation *queryValidationEvidence `json:"query_validation,omitempty"`
	Request         requestEvidence          `json:"request"`
	Response        responseEvidence         `json:"response"`
}

type httpCall struct {
	Request      requestEvidence
	HTTPStatus   int
	Body         string
	TransportErr string
}

type providerEnvelope struct {
	Status    *bool           `json:"status"`
	ErrorCode *int            `json:"error_code"`
	ErrorMsg  string          `json:"error_msg"`
	Data      json.RawMessage `json:"data"`
}

type searchData struct {
	Results                []json.RawMessage `json:"results"`
	ResultCount            *int64            `json:"result_count"`
	TotalSearchResultCount *int64            `json:"total_search_result_count"`
}

type patsnapClient struct {
	apiKey        string
	baseURL       string
	httpClient    *http.Client
	p002CallCap   int
	p002CallCount int
}

func newPatsnapClient(apiKey string, httpClient *http.Client, baseURL string) *patsnapClient {
	if httpClient == nil {
		httpClient = &http.Client{Timeout: 30 * time.Second}
	}
	if baseURL == "" {
		baseURL = officialBaseURL
	}
	return &patsnapClient{apiKey: apiKey, baseURL: strings.TrimRight(baseURL, "/"), httpClient: httpClient}
}

func (c *patsnapClient) redact(value string) string {
	if c.apiKey == "" {
		return value
	}
	return strings.ReplaceAll(value, c.apiKey, "[REDACTED]")
}

func (c *patsnapClient) call(ctx context.Context, method, path string, query url.Values, body []byte) (httpCall, error) {
	call := httpCall{Request: requestEvidence{Method: method, Path: path}}
	if len(query) > 0 {
		call.Request.Query = make(map[string]string, len(query))
		for key := range query {
			call.Request.Query[key] = c.redact(query.Get(key))
		}
	}
	if len(body) > 0 {
		call.Request.Body = c.redact(string(body))
	}

	endpoint, err := url.Parse(c.baseURL + path)
	if err != nil {
		return call, fmt.Errorf("build provider request: %w", err)
	}
	endpoint.RawQuery = query.Encode()
	req, err := http.NewRequestWithContext(ctx, method, endpoint.String(), bytes.NewReader(body))
	if err != nil {
		return call, fmt.Errorf("build provider request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+c.apiKey)
	req.Header.Set("Accept", "application/json")
	if len(body) > 0 {
		req.Header.Set("Content-Type", "application/json")
	}

	resp, err := c.httpClient.Do(req)
	if err != nil {
		call.TransportErr = c.redact(err.Error())
		return call, fmt.Errorf("provider request failed")
	}
	defer resp.Body.Close()
	call.HTTPStatus = resp.StatusCode
	bodyBytes, readErr := io.ReadAll(resp.Body)
	call.Body = c.redact(string(bodyBytes))
	if readErr != nil {
		call.TransportErr = c.redact(readErr.Error())
		return call, fmt.Errorf("read provider response failed")
	}
	return call, nil
}

func (c *patsnapClient) reserveP002Call() error {
	if c.p002CallCap > 0 && c.p002CallCount >= c.p002CallCap {
		return fmt.Errorf("P002 call cap reached (%d)", c.p002CallCap)
	}
	c.p002CallCount++
	return nil
}

func validateProviderResponse(c *patsnapClient, call httpCall, callErr error) (providerEnvelope, error) {
	if callErr != nil {
		if call.TransportErr != "" {
			return providerEnvelope{}, fmt.Errorf("provider request failed: %s", call.TransportErr)
		}
		return providerEnvelope{}, callErr
	}
	if call.HTTPStatus < http.StatusOK || call.HTTPStatus >= http.StatusMultipleChoices {
		return providerEnvelope{}, fmt.Errorf("provider returned HTTP %d", call.HTTPStatus)
	}
	var envelope providerEnvelope
	if err := json.Unmarshal([]byte(call.Body), &envelope); err != nil {
		return providerEnvelope{}, fmt.Errorf("provider returned invalid JSON")
	}
	if envelope.Status == nil {
		return providerEnvelope{}, fmt.Errorf("provider response missing status")
	}
	if envelope.ErrorCode == nil {
		return providerEnvelope{}, fmt.Errorf("provider response missing error_code")
	}
	if !*envelope.Status {
		return providerEnvelope{}, providerError(c, "status=false", envelope.ErrorCode, envelope.ErrorMsg)
	}
	if *envelope.ErrorCode != 0 {
		return providerEnvelope{}, providerError(c, "error_code", envelope.ErrorCode, envelope.ErrorMsg)
	}
	return envelope, nil
}

func providerError(c *patsnapClient, kind string, code *int, message string) error {
	message = c.redact(strings.TrimSpace(message))
	if code != nil && message != "" {
		return fmt.Errorf("provider %s=%d: %s", kind, *code, message)
	}
	if code != nil {
		return fmt.Errorf("provider %s=%d", kind, *code)
	}
	if message != "" {
		return fmt.Errorf("provider %s: %s", kind, message)
	}
	return fmt.Errorf("provider %s", kind)
}

func makeEvidenceWithRole(tool string, call httpCall, queryHash, cutoff, outputFile, role string, probe bool, normalizedQuery string) evidence {
	call.Request.OutputFile = outputFile
	call.Request.Probe = probe
	call.Request.CallRole = role
	response := responseEvidence{HTTPStatus: call.HTTPStatus, Body: call.Body, Error: call.TransportErr}
	item := evidence{
		SchemaVersion:  "patsnap-mcp-evidence-v1",
		EvidenceSchema: 3,
		Provider:       "patsnap",
		Tool:           tool,
		RecordedAt:     time.Now().UTC().Format(time.RFC3339Nano),
		QuerySHA256:    queryHash,
		PubDateBefore:  cutoff,
		CallRole:       role,
		Request:        call.Request,
		Response:       response,
	}
	if normalizedQuery != "" {
		item.QueryValidation = &queryValidationEvidence{NormalizedQuery: normalizedQuery, HasTACD: hasTACDField(normalizedQuery)}
	}
	item.CallReceipt = callReceipt(item.Request, response, item.RecordedAt)
	return item
}

func callReceipt(request requestEvidence, response responseEvidence, recordedAt string) string {
	query := ""
	if len(request.Query) > 0 {
		keys := make([]string, 0, len(request.Query))
		for key := range request.Query {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		parts := make([]string, 0, len(keys))
		for _, key := range keys {
			parts = append(parts, key+"="+request.Query[key])
		}
		query = strings.Join(parts, "&")
	}
	values := []string{
		request.Method,
		request.Path,
		query,
		request.Body,
		request.OutputFile,
		request.CallRole,
		strconv.FormatBool(request.Probe),
		strconv.Itoa(response.HTTPStatus),
		response.Body,
		response.Error,
		recordedAt,
	}
	var framed strings.Builder
	for _, value := range values {
		framed.WriteString(strconv.Itoa(len([]byte(value))))
		framed.WriteByte(':')
		framed.WriteString(value)
	}
	sum := sha256.Sum256([]byte(framed.String()))
	return fmt.Sprintf("%x", sum[:])
}

func writeEvidence(outputFile string, item evidence) error {
	handle, err := openWorkspaceOutput(outputFile)
	if err != nil {
		return err
	}
	defer handle.Close()
	return handle.publishEvidence(item)
}

func writeClientEvidence(c *patsnapClient, handle *workspaceOutputHandle, item evidence) error {
	if err := handle.publishEvidence(item); err != nil {
		return fmt.Errorf("%s", c.redact(err.Error()))
	}
	return nil
}

func ensureOutputAvailable(outputFile string) error {
	if _, err := os.Lstat(outputFile); err == nil {
		return fmt.Errorf("output_collision: output_file already exists")
	} else if !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("check output_file: %w", err)
	}
	return nil
}

func workspaceOutputPath(outputFile string) (string, error) {
	if !filepath.IsAbs(outputFile) {
		return "", fmt.Errorf("output_file must be an absolute path under PATENT_WORKSPACE_ROOT")
	}
	root := strings.TrimSpace(os.Getenv("PATENT_WORKSPACE_ROOT"))
	if root == "" {
		return "", fmt.Errorf("PATENT_WORKSPACE_ROOT must be set before writing output_file")
	}
	rootPath, err := filepath.Abs(root)
	if err != nil {
		return "", fmt.Errorf("invalid PATENT_WORKSPACE_ROOT: %w", err)
	}
	rootPath, err = filepath.EvalSymlinks(rootPath)
	if err != nil {
		return "", fmt.Errorf("resolve PATENT_WORKSPACE_ROOT: %w", err)
	}
	outputPath, err := filepath.Abs(outputFile)
	if err != nil {
		return "", fmt.Errorf("invalid output_file: %w", err)
	}
	outputDir, err := filepath.EvalSymlinks(filepath.Dir(outputPath))
	if err != nil {
		return "", fmt.Errorf("output_file parent must already exist: %w", err)
	}
	outputPath = filepath.Join(outputDir, filepath.Base(outputPath))
	relative, err := filepath.Rel(rootPath, outputPath)
	if err != nil || relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)) {
		return "", fmt.Errorf("output_file must stay under PATENT_WORKSPACE_ROOT")
	}
	return outputPath, nil
}

func validateCaseWorkspaceRoot(workspaceRoot string) (string, string, error) {
	if !filepath.IsAbs(workspaceRoot) {
		return "", "", fmt.Errorf("workspace_root must be an absolute path")
	}
	caller := strings.TrimSpace(os.Getenv("MCP_CALLER_WORKSPACE_ROOT"))
	if caller == "" || !filepath.IsAbs(caller) {
		return "", "", fmt.Errorf("MCP_CALLER_WORKSPACE_ROOT must be set to an absolute directory")
	}
	configuredCaller, err := filepath.Abs(caller)
	if err != nil {
		return "", "", fmt.Errorf("invalid MCP_CALLER_WORKSPACE_ROOT: %w", err)
	}
	callerPath, err := filepath.EvalSymlinks(configuredCaller)
	if err != nil {
		return "", "", fmt.Errorf("resolve MCP_CALLER_WORKSPACE_ROOT: %w", err)
	}
	callerInfo, err := os.Stat(callerPath)
	if err != nil || !callerInfo.IsDir() {
		return "", "", fmt.Errorf("MCP_CALLER_WORKSPACE_ROOT must be a directory")
	}
	home, _ := os.UserHomeDir()
	if callerPath == filepath.Dir(callerPath) || (home != "" && callerPath == home) {
		return "", "", fmt.Errorf("MCP_CALLER_WORKSPACE_ROOT must not be / or the user home")
	}
	configuredRoot, err := filepath.Abs(workspaceRoot)
	if err != nil {
		return "", "", fmt.Errorf("invalid workspace_root: %w", err)
	}
	rootPath, err := filepath.EvalSymlinks(configuredRoot)
	if err != nil {
		return "", "", fmt.Errorf("resolve workspace_root: %w", err)
	}
	rootInfo, err := os.Stat(rootPath)
	if err != nil || !rootInfo.IsDir() {
		return "", "", fmt.Errorf("workspace_root must be an existing directory")
	}
	if rootPath == filepath.Dir(rootPath) || (home != "" && rootPath == home) {
		return "", "", fmt.Errorf("workspace_root must not be / or the user home")
	}
	relative, err := filepath.Rel(callerPath, rootPath)
	if err != nil || relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)) {
		return "", "", fmt.Errorf("workspace_root must stay under MCP_CALLER_WORKSPACE_ROOT")
	}
	components := strings.Split(relative, string(filepath.Separator))
	hasWorkspace := false
	for _, component := range components[:len(components)-1] {
		if component == "workspace" {
			hasWorkspace = true
			break
		}
	}
	if !hasWorkspace {
		return "", "", fmt.Errorf("workspace_root must stay under MCP_CALLER_WORKSPACE_ROOT/workspace")
	}
	validSentinel := false
	for _, name := range []string{"workflow_state.json", "workflow.sqlite"} {
		stateInfo, err := os.Lstat(filepath.Join(rootPath, name))
		if err == nil && stateInfo.Mode()&os.ModeSymlink == 0 && stateInfo.Mode().IsRegular() {
			validSentinel = true
			break
		}
	}
	if !validSentinel {
		return "", "", fmt.Errorf("workspace_root must contain workflow_state.json or workflow.sqlite")
	}
	return configuredRoot, rootPath, nil
}

func workspaceOutputPathForRoot(workspaceRoot, outputFile string) (string, error) {
	_, rootPath, err := validateCaseWorkspaceRoot(workspaceRoot)
	if err != nil {
		return "", err
	}
	if !filepath.IsAbs(outputFile) {
		return "", fmt.Errorf("output_file must be an absolute path under workspace_root")
	}
	outputPath, err := filepath.Abs(outputFile)
	if err != nil {
		return "", fmt.Errorf("invalid output_file: %w", err)
	}
	parentPath, err := filepath.EvalSymlinks(filepath.Dir(outputPath))
	if err != nil {
		return "", fmt.Errorf("output_file parent must already exist: %w", err)
	}
	if info, statErr := os.Stat(parentPath); statErr != nil || !info.IsDir() {
		return "", fmt.Errorf("output_file parent must be a directory: %w", statErr)
	}
	outputPath = filepath.Join(parentPath, filepath.Base(outputPath))
	relative, err := filepath.Rel(rootPath, parentPath)
	if err != nil || relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)) {
		return "", fmt.Errorf("output_file must stay under workspace_root")
	}
	return outputPath, nil
}

type workspaceOutputHandle struct {
	workspaceRoot       *os.Root
	parentRoot          *os.Root
	configuredRootPath  string
	rootPath            string
	requestedParentPath string
	parentPath          string
	outputPath          string
	outputName          string
	rootInfo            os.FileInfo
	parentInfo          os.FileInfo
}

func (h *workspaceOutputHandle) Close() error {
	var firstErr error
	if h.parentRoot != nil {
		if err := h.parentRoot.Close(); err != nil {
			firstErr = err
		}
	}
	if h.workspaceRoot != nil {
		if err := h.workspaceRoot.Close(); firstErr == nil && err != nil {
			firstErr = err
		}
	}
	return firstErr
}

func openWorkspaceOutput(outputFile string) (*workspaceOutputHandle, error) {
	return openWorkspaceOutputWithRoot(strings.TrimSpace(os.Getenv("PATENT_WORKSPACE_ROOT")), outputFile, false)
}

func openWorkspaceOutputForRoot(workspaceRoot, outputFile string) (*workspaceOutputHandle, error) {
	return openWorkspaceOutputWithRoot(workspaceRoot, outputFile, true)
}

func openWorkspaceOutputWithRoot(root, outputFile string, strict bool) (*workspaceOutputHandle, error) {
	if !filepath.IsAbs(outputFile) {
		return nil, fmt.Errorf("output_file must be an absolute path under PATENT_WORKSPACE_ROOT")
	}
	var configuredRootPath, rootPath string
	var err error
	if strict {
		configuredRootPath, rootPath, err = validateCaseWorkspaceRoot(root)
	} else {
		if root == "" {
			return nil, fmt.Errorf("PATENT_WORKSPACE_ROOT must be set before writing output_file")
		}
		configuredRootPath, err = filepath.Abs(root)
		if err == nil {
			rootPath, err = filepath.EvalSymlinks(configuredRootPath)
		}
	}
	if err != nil {
		return nil, fmt.Errorf("resolve workspace root: %w", err)
	}
	outputPath, err := filepath.Abs(outputFile)
	if err != nil {
		return nil, fmt.Errorf("invalid output_file: %w", err)
	}
	requestedParentPath := filepath.Dir(outputPath)
	parentPath, err := filepath.EvalSymlinks(requestedParentPath)
	if err != nil {
		return nil, fmt.Errorf("output_file parent must already exist: %w", err)
	}
	parentInfo, err := os.Stat(parentPath)
	if err != nil || !parentInfo.IsDir() {
		return nil, fmt.Errorf("output_file parent must be a directory: %w", err)
	}
	outputPath = filepath.Join(parentPath, filepath.Base(outputPath))
	relative, err := filepath.Rel(rootPath, parentPath)
	if err != nil || relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)) {
		return nil, fmt.Errorf("output_file must stay under PATENT_WORKSPACE_ROOT")
	}
	workspaceRoot, err := os.OpenRoot(rootPath)
	if err != nil {
		return nil, fmt.Errorf("open workspace root: %w", err)
	}
	closeRoot := true
	defer func() {
		if closeRoot {
			_ = workspaceRoot.Close()
		}
	}()
	rootInfo, err := workspaceRoot.Stat(".")
	if err != nil {
		return nil, fmt.Errorf("snapshot workspace root: %w", err)
	}
	parentRelative, err := filepath.Rel(rootPath, parentPath)
	if err != nil || parentRelative == ".." || strings.HasPrefix(parentRelative, ".."+string(filepath.Separator)) {
		return nil, fmt.Errorf("output_file parent must stay under PATENT_WORKSPACE_ROOT")
	}
	parentRoot, err := workspaceRoot.OpenRoot(parentRelative)
	if err != nil {
		return nil, fmt.Errorf("open output parent: %w", err)
	}
	handle := &workspaceOutputHandle{
		workspaceRoot:       workspaceRoot,
		parentRoot:          parentRoot,
		configuredRootPath:  configuredRootPath,
		rootPath:            rootPath,
		requestedParentPath: requestedParentPath,
		parentPath:          parentPath,
		outputPath:          outputPath,
		outputName:          filepath.Base(outputPath),
		rootInfo:            rootInfo,
		parentInfo:          parentInfo,
	}
	handle.parentInfo, err = parentRoot.Stat(".")
	if err != nil {
		_ = parentRoot.Close()
		return nil, fmt.Errorf("snapshot output parent: %w", err)
	}
	if err := handle.verifyDirectories(); err != nil {
		_ = parentRoot.Close()
		return nil, err
	}
	if _, err := parentRoot.Lstat(handle.outputName); err == nil {
		_ = parentRoot.Close()
		return nil, fmt.Errorf("output_collision: output_file already exists")
	} else if !errors.Is(err, os.ErrNotExist) {
		_ = parentRoot.Close()
		return nil, fmt.Errorf("inspect output_file target: %w", err)
	}
	closeRoot = false
	return handle, nil
}

func (h *workspaceOutputHandle) verifyDirectories() error {
	currentRoot, err := os.Stat(h.configuredRootPath)
	if err != nil || !os.SameFile(currentRoot, h.rootInfo) {
		return fmt.Errorf("workspace root changed during output publication")
	}
	currentParentPath, err := filepath.EvalSymlinks(h.requestedParentPath)
	if err != nil || filepath.Clean(currentParentPath) != filepath.Clean(h.parentPath) {
		return fmt.Errorf("output parent changed during output publication")
	}
	currentParent, err := os.Stat(h.requestedParentPath)
	if err != nil || !os.SameFile(currentParent, h.parentInfo) {
		return fmt.Errorf("output parent changed during output publication")
	}
	heldRoot, err := h.workspaceRoot.Stat(".")
	if err != nil || !os.SameFile(heldRoot, h.rootInfo) {
		return fmt.Errorf("held workspace root identity changed")
	}
	heldParent, err := h.parentRoot.Stat(".")
	if err != nil || !os.SameFile(heldParent, h.parentInfo) {
		return fmt.Errorf("held output parent identity changed")
	}
	return nil
}

func (h *workspaceOutputHandle) createTemporary() (*os.File, string, os.FileInfo, error) {
	for attempt := 0; attempt < 16; attempt++ {
		var random [16]byte
		if _, err := cryptorand.Read(random[:]); err != nil {
			return nil, "", nil, fmt.Errorf("generate temporary output name: %w", err)
		}
		name := ".patsnap-evidence-" + hex.EncodeToString(random[:]) + ".json"
		file, err := h.parentRoot.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
		if errors.Is(err, os.ErrExist) {
			continue
		}
		if err != nil {
			return nil, "", nil, fmt.Errorf("create output file: %w", err)
		}
		info, err := file.Stat()
		if err != nil {
			_ = file.Close()
			return nil, "", nil, fmt.Errorf("stat temporary output: %w", err)
		}
		return file, name, info, nil
	}
	return nil, "", nil, fmt.Errorf("create output file: temporary name collision")
}

func (h *workspaceOutputHandle) removeOwned(name string, owned os.FileInfo) (bool, error) {
	current, err := h.parentRoot.Lstat(name)
	if errors.Is(err, os.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if !os.SameFile(owned, current) {
		return false, nil
	}
	if err := h.parentRoot.Remove(name); err != nil {
		return false, err
	}
	return true, nil
}

func (h *workspaceOutputHandle) publishTemporary(temporaryName string, temporaryInfo os.FileInfo) error {
	removePublished := func() {
		_, _ = h.removeOwned(h.outputName, temporaryInfo)
	}
	if err := h.verifyDirectories(); err != nil {
		return err
	}
	currentTemporary, err := h.parentRoot.Lstat(temporaryName)
	if err != nil {
		return fmt.Errorf("commit output: inspect temporary file: %w", err)
	}
	if !os.SameFile(temporaryInfo, currentTemporary) {
		return fmt.Errorf("commit output: temporary file identity mismatch")
	}
	if err := h.parentRoot.Link(temporaryName, h.outputName); err != nil {
		if errors.Is(err, os.ErrExist) {
			return fmt.Errorf("output_collision: output_file already exists")
		}
		return fmt.Errorf("commit output without replacement: %w", err)
	}
	finalInfo, err := h.parentRoot.Lstat(h.outputName)
	if err != nil || !os.SameFile(temporaryInfo, finalInfo) {
		removePublished()
		return fmt.Errorf("commit output: published file identity mismatch")
	}
	if err := h.verifyDirectories(); err != nil {
		removePublished()
		return err
	}
	removed, err := h.removeOwned(temporaryName, temporaryInfo)
	if err != nil {
		removePublished()
		return fmt.Errorf("remove temporary output: %w", err)
	}
	if !removed {
		removePublished()
		return fmt.Errorf("commit output: temporary file identity changed")
	}
	finalInfo, err = h.parentRoot.Lstat(h.outputName)
	if err != nil || !os.SameFile(temporaryInfo, finalInfo) {
		removePublished()
		return fmt.Errorf("commit output: published file identity changed")
	}
	return nil
}

func (h *workspaceOutputHandle) publishEvidence(item evidence) error {
	if err := h.verifyDirectories(); err != nil {
		return err
	}
	temporary, temporaryName, temporaryInfo, err := h.createTemporary()
	if err != nil {
		return err
	}
	temporaryRemoved := false
	defer func() {
		if !temporaryRemoved {
			_, _ = h.removeOwned(temporaryName, temporaryInfo)
		}
	}()
	encoder := json.NewEncoder(temporary)
	encoder.SetIndent("", "  ")
	if err := encoder.Encode(item); err != nil {
		_ = temporary.Close()
		return fmt.Errorf("encode output: %w", err)
	}
	if err := temporary.Sync(); err != nil {
		_ = temporary.Close()
		return fmt.Errorf("sync output: %w", err)
	}
	if err := temporary.Close(); err != nil {
		return fmt.Errorf("close output: %w", err)
	}
	if err := h.publishTemporary(temporaryName, temporaryInfo); err != nil {
		return err
	}
	temporaryRemoved = true
	return nil
}

func effectiveSearchQuery(queryText, pubDateBefore string) (string, error) {
	queryText = strings.TrimSpace(queryText)
	if queryText == "" {
		return "", fmt.Errorf("query_text must not be empty")
	}
	if utf8.RuneCountInString(queryText) > maxQueryChars {
		return "", fmt.Errorf("query_text must be at most %d characters", maxQueryChars)
	}
	if !hasTACDField(queryText) {
		return "", fmt.Errorf("query_text must contain a TACD field")
	}
	if pubDateBefore == "" {
		return queryText, nil
	}
	upperBound, err := pbdtUpperBound(pubDateBefore)
	if err != nil {
		return "", err
	}
	effective := fmt.Sprintf("%s AND PBDT:[* TO %s]", queryText, upperBound)
	if utf8.RuneCountInString(effective) > maxQueryChars {
		return "", fmt.Errorf("query_text with date cutoff must be at most %d characters", maxQueryChars)
	}
	return effective, nil
}

func pbdtUpperBound(pubDateBefore string) (string, error) {
	date, err := time.Parse("20060102", pubDateBefore)
	if err != nil || date.Format("20060102") != pubDateBefore {
		return "", fmt.Errorf("pub_date_before must be a real YYYYMMDD date")
	}
	upperBound := date.AddDate(0, 0, -1).Format("20060102")
	if upperBound < "19000101" {
		return "", fmt.Errorf("pub_date_before must be after 19000101")
	}
	return upperBound, nil
}

// ponytail: token-level TACD guard only; full query grammar remains M3 validation.
func hasTACDField(queryText string) bool {
	var parens []bool
	fieldValueDepth := 0
	fieldPending := false
	unparenthesizedField := false
	var quote rune
	escaped := false

	for i := 0; i < len(queryText); {
		r, size := utf8.DecodeRuneInString(queryText[i:])
		if escaped {
			escaped = false
			i += size
			continue
		}
		if r == '\\' {
			escaped = true
			i += size
			continue
		}
		if quote != 0 {
			if r == quote {
				quote = 0
			}
			i += size
			continue
		}
		if r == '"' || r == '\'' {
			quote = r
			i += size
			continue
		}

		if fieldPending {
			if unicode.IsSpace(r) {
				i += size
				continue
			}
			fieldPending = false
			if r == '(' {
				parens = append(parens, true)
				fieldValueDepth++
				i += size
				continue
			}
			unparenthesizedField = true
		}

		switch r {
		case '(':
			parens = append(parens, false)
			i += size
			continue
		case ')':
			if n := len(parens); n > 0 {
				if parens[n-1] {
					fieldValueDepth--
				}
				parens = parens[:n-1]
			}
			fieldPending = false
			unparenthesizedField = false
			i += size
			continue
		}

		if fieldValueDepth > 0 {
			i += size
			continue
		}
		if isFieldNameStart(queryText[i]) {
			end := i + 1
			for end < len(queryText) && isFieldNameChar(queryText[end]) {
				end++
			}
			name := queryText[i:end]
			colon := end
			for colon < len(queryText) {
				space, spaceSize := utf8.DecodeRuneInString(queryText[colon:])
				if !unicode.IsSpace(space) {
					break
				}
				colon += spaceSize
			}
			if colon < len(queryText) && queryText[colon] == ':' {
				if strings.EqualFold(name, "TACD") && !unparenthesizedField {
					return true
				}
				fieldPending = true
				i = colon + 1
				continue
			}
			if unparenthesizedField && (strings.EqualFold(name, "AND") || strings.EqualFold(name, "OR")) {
				unparenthesizedField = false
			}
			i = end
			continue
		}
		i += size
	}
	return false
}

func isFieldNameStart(value byte) bool {
	return value >= 'A' && value <= 'Z' || value >= 'a' && value <= 'z'
}

func isFieldNameChar(value byte) bool {
	return isFieldNameStart(value) || value >= '0' && value <= '9' || value == '_'
}

func querySHA256(query string) string {
	hash := sha256.Sum256([]byte(query))
	return fmt.Sprintf("%x", hash[:])
}

func parseSearchData(raw json.RawMessage) (searchData, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil || fields == nil {
		return searchData{}, fmt.Errorf("provider response has invalid search data")
	}
	if len(fields) == 0 {
		zero := int64(0)
		return searchData{Results: []json.RawMessage{}, ResultCount: &zero, TotalSearchResultCount: &zero}, nil
	}
	for _, field := range []string{"results", "result_count", "total_search_result_count"} {
		if _, ok := fields[field]; !ok {
			return searchData{}, fmt.Errorf("provider response missing data.%s", field)
		}
	}
	var data searchData
	if err := json.Unmarshal(raw, &data); err != nil || bytes.Equal(bytes.TrimSpace(fields["result_count"]), []byte("null")) {
		return searchData{}, fmt.Errorf("provider response has invalid search data")
	}
	if data.Results == nil || data.ResultCount == nil || data.TotalSearchResultCount == nil {
		return searchData{}, fmt.Errorf("provider response has invalid search data")
	}
	if *data.ResultCount < 0 || *data.TotalSearchResultCount < 0 {
		return searchData{}, fmt.Errorf("provider response has invalid search data")
	}
	return data, nil
}

func handleSearchPatents(ctx context.Context, c *patsnapClient, raw json.RawMessage) (string, error) {
	var args searchArgs
	if err := decodeToolArgs(raw, &args); err != nil {
		return "", fmt.Errorf("invalid search_patents arguments")
	}
	if strings.TrimSpace(args.WorkspaceRoot) == "" && strings.TrimSpace(os.Getenv("MCP_CALLER_WORKSPACE_ROOT")) != "" {
		return "", fmt.Errorf("workspace_root is required")
	}
	outputHandle, err := openWorkspaceOutput(args.OutputFile)
	if strings.TrimSpace(args.WorkspaceRoot) != "" {
		outputHandle, err = openWorkspaceOutputForRoot(args.WorkspaceRoot, args.OutputFile)
	}
	if err != nil {
		return "", err
	}
	defer outputHandle.Close()
	outputFile := outputHandle.outputPath
	effectiveQuery, err := effectiveSearchQuery(args.QueryText, args.PubDateBefore)
	if err != nil {
		return "", err
	}
	if args.MaxResults == 0 {
		args.MaxResults = defaultMax
	}
	if !args.Probe && (args.MaxResults < 1 || args.MaxResults > maxResults) {
		return "", fmt.Errorf("max_results must be between 1 and %d", maxResults)
	}
	limit := args.MaxResults
	if args.Probe {
		limit = 1
	}
	body, err := json.Marshal(searchRequestBody{QueryText: effectiveQuery, Limit: limit, Offset: 0})
	if err != nil {
		return "", fmt.Errorf("encode search request: %w", err)
	}
	if err := c.reserveP002Call(); err != nil {
		return "", err
	}
	queryHash := querySHA256(effectiveQuery)
	call, callErr := c.call(ctx, http.MethodPost, p002Path, nil, body)
	role := "materialize"
	if args.Probe {
		role = "probe"
	}
	evidenceItem := makeEvidenceWithRole("search_patents", call, queryHash, args.PubDateBefore, outputFile, role, args.Probe, effectiveQuery)
	provider, providerErr := validateProviderResponse(c, call, callErr)
	if providerErr == nil {
		data, err := parseSearchData(provider.Data)
		providerErr = err
		if providerErr == nil {
			result := map[string]interface{}{
				"provider":      "patsnap",
				"tool":          "search_patents",
				"probe":         args.Probe,
				"total_results": *data.TotalSearchResultCount,
				"limit":         limit,
				"query_sha256":  queryHash,
				"saved_to":      c.redact(outputFile),
			}
			if !args.Probe {
				result["returned_results"] = *data.ResultCount
			}
			if err := writeClientEvidence(c, outputHandle, evidenceItem); err != nil {
				return "", err
			}
			return marshalSummary(result)
		}
	}
	if err := writeClientEvidence(c, outputHandle, evidenceItem); err != nil {
		return "", err
	}
	return "", providerErr
}

func decodeToolArgs(raw json.RawMessage, target interface{}) error {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	return decoder.Decode(target)
}

func marshalSummary(value interface{}) (string, error) {
	encoded, err := json.Marshal(value)
	if err != nil {
		return "", fmt.Errorf("encode summary: %w", err)
	}
	return string(encoded), nil
}

func toolsListResult() interface{} {
	return map[string]interface{}{
		"tools": []map[string]interface{}{
			{
				"name":        "search_patents",
				"description": "调用智慧芽 P002 检索专利；query_text 必须包含 TACD 字段，并使用 $SEN/$Wn 位置符。probe 只取总数，完整 provider 证据写入 output_file。",
				"inputSchema": map[string]interface{}{
					"type":                 "object",
					"additionalProperties": false,
					"required":             []string{"query_text", "output_file", "workspace_root"},
					"properties": map[string]interface{}{
						"query_text": map[string]interface{}{
							"type": "string", "minLength": 1, "maxLength": maxQueryChars,
							"description": "PatSnap P002 检索式，必须包含 TACD 字段；位置符使用 $SEN/$Wn。",
						},
						"probe": map[string]interface{}{
							"type": "boolean", "default": false, "description": "仅获取总数，服务端 limit 固定为 1。",
						},
						"max_results": map[string]interface{}{
							"type": "integer", "minimum": 1, "maximum": maxResults, "default": defaultMax,
							"description": "非 probe 请求的返回上限，1–150；证据资格由 M3 validator 决定。",
						},
						"pub_date_before": map[string]interface{}{
							"type": "string", "pattern": "^[0-9]{8}$", "description": "可选，公开日截止条件，格式 YYYYMMDD。",
						},
						"output_file": map[string]interface{}{
							"type": "string", "description": "workspace_root 下、父目录已存在的绝对证据文件路径。",
						},
						"workspace_root": map[string]interface{}{
							"type": "string", "description": "绝对案件根；解析后必须位于 MCP_CALLER_WORKSPACE_ROOT 下，且相对路径的末尾前组件中包含 workspace（支持 workspace/<run>/<case> 和 caller/patent/workspace/<case>），并含普通非符号链接文件 workflow_state.json 或 workflow.sqlite。",
						},
					},
				},
			},
		},
	}
}

func writeResponse(w io.Writer, response rpcResponse) error {
	return json.NewEncoder(w).Encode(response)
}

func serve(in io.Reader, out io.Writer, client *patsnapClient) error {
	scanner := bufio.NewScanner(in)
	scanner.Buffer(make([]byte, 64*1024), 10*1024*1024)
	for scanner.Scan() {
		line := scanner.Bytes()
		if len(bytes.TrimSpace(line)) == 0 {
			continue
		}
		var request rpcRequest
		if err := json.Unmarshal(line, &request); err != nil || request.ID == nil {
			continue
		}
		response := rpcResponse{JSONRPC: "2.0", ID: request.ID}
		switch request.Method {
		case "initialize":
			response.Result = map[string]interface{}{
				"protocolVersion": "2024-11-05",
				"capabilities":    map[string]interface{}{"tools": map[string]interface{}{}},
				"serverInfo":      map[string]interface{}{"name": "patsnap-search-mcp", "version": "0.1.0"},
			}
		case "tools/list":
			response.Result = toolsListResult()
		case "tools/call":
			var params toolCallParams
			if err := json.Unmarshal(request.Params, &params); err != nil {
				response.Error = &rpcError{Code: -32602, Message: "invalid params"}
				if err := writeResponse(out, response); err != nil {
					return err
				}
				continue
			}
			var text string
			var callErr error
			switch params.Name {
			case "search_patents":
				text, callErr = handleSearchPatents(context.Background(), client, params.Arguments)
			default:
				callErr = fmt.Errorf("unknown tool: %s", params.Name)
			}
			if callErr != nil {
				response.Result = toolResult{Content: []toolContent{{Type: "text", Text: callErr.Error()}}, IsError: true}
			} else {
				response.Result = toolResult{Content: []toolContent{{Type: "text", Text: text}}}
			}
		default:
			response.Error = &rpcError{Code: -32601, Message: "method not found"}
		}
		if err := writeResponse(out, response); err != nil {
			return err
		}
	}
	return scanner.Err()
}

func main() {
	apiKey := strings.TrimSpace(os.Getenv("PATSNAP_API_KEY"))
	if apiKey == "" {
		fmt.Fprintln(os.Stderr, "PATSNAP_API_KEY must be set")
		os.Exit(1)
	}
	client := newPatsnapClient(apiKey, nil, officialBaseURL)
	if raw := strings.TrimSpace(os.Getenv("PATSNAP_P002_CALL_CAP")); raw != "" {
		cap, err := strconv.Atoi(raw)
		if err != nil || cap < 1 {
			fmt.Fprintln(os.Stderr, "PATSNAP_P002_CALL_CAP must be a positive integer")
			os.Exit(1)
		}
		client.p002CallCap = cap
	}
	if err := serve(os.Stdin, os.Stdout, client); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
