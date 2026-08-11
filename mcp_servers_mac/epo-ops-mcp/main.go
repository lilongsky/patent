package main

import (
	"bufio"
	"bytes"
	"context"
	cryptorand "crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	epo "github.com/patent-dev/epo-ops"
)

// ─── MCP JSON-RPC types ───────────────────────────────────────────────────────

type Request struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      interface{}     `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params"`
}

type Response struct {
	JSONRPC string      `json:"jsonrpc"`
	ID      interface{} `json:"id"`
	Result  interface{} `json:"result,omitempty"`
	Error   *RPCError   `json:"error,omitempty"`
}

type RPCError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

type ToolCallParams struct {
	Name      string          `json:"name"`
	Arguments json.RawMessage `json:"arguments"`
}

type ToolContent struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

type ToolResult struct {
	Content []ToolContent `json:"content"`
	IsError bool          `json:"isError,omitempty"`
}

// ─── Search tool types ────────────────────────────────────────────────────────

type SearchArgs struct {
	Keywords      string `json:"keywords"`
	MaxResults    int    `json:"max_results"`
	PubDateBefore string `json:"pub_date_before"`
	OutputFile    string `json:"output_file"`
}

type SearchResultItem struct {
	ID              string `json:"id"`
	Title           string `json:"title"`
	Abstract        string `json:"abstract"`
	Rank            int    `json:"rank"`
	PublicationDate string `json:"publication_date,omitempty"`
}

type SearchRequestMetadata struct {
	OriginalKeywords string `json:"original_keywords"`
	NormalizedCQL    string `json:"normalized_cql"`
	Cutoff           string `json:"cutoff"`
	MaxResults       int    `json:"max_results"`
	OutputPath       string `json:"output_path"`
}

type SearchOutput struct {
	EvidenceSchemaVersion int                   `json:"evidence_schema_version"`
	QueryID               string                `json:"query_id"`
	Request               SearchRequestMetadata `json:"request"`
	QuerySHA256           string                `json:"query_sha256"`
	RequestSHA256         string                `json:"request_sha256"`
	Results               []SearchResultItem    `json:"results"`
	TotalResults          int                   `json:"total_results"`
	Range                 string                `json:"range"`
}

type SearchSummary struct {
	TotalResults int                `json:"total_results"`
	SavedTo      string             `json:"saved_to"`
	Preview      []SearchResultItem `json:"preview"`
}

const searchOutputEvidenceSchemaVersion = 3

func framedSHA256(parts ...string) string {
	hash := sha256.New()
	for _, part := range parts {
		encoded := []byte(part)
		_, _ = hash.Write([]byte(strconv.Itoa(len(encoded))))
		_, _ = hash.Write([]byte{':'})
		_, _ = hash.Write(encoded)
	}
	return hex.EncodeToString(hash.Sum(nil))
}

func buildSearchMetadata(args SearchArgs, normalizedQuery, outputFile string) (SearchRequestMetadata, string, string, string) {
	request := SearchRequestMetadata{
		OriginalKeywords: args.Keywords,
		NormalizedCQL:    normalizedQuery,
		Cutoff:           args.PubDateBefore,
		MaxResults:       args.MaxResults,
		OutputPath:       outputFile,
	}
	querySHA256 := framedSHA256("epo-search-query-v1", request.NormalizedCQL)
	requestSHA256 := framedSHA256(
		"epo-search-request-v1",
		request.OriginalKeywords,
		request.NormalizedCQL,
		request.Cutoff,
		strconv.Itoa(request.MaxResults),
		request.OutputPath,
	)
	return request, querySHA256, requestSHA256, querySHA256
}

func publicationQuery(keywords, cutoff string) (string, error) {
	if cutoff == "" {
		return keywords, nil
	}
	date, err := time.Parse("20060102", cutoff)
	if err != nil || date.Format("20060102") != cutoff {
		return "", fmt.Errorf("pub_date_before must be a real YYYYMMDD date")
	}
	upper := date.AddDate(0, 0, -1)
	if upper.Format("20060102") < "19000101" {
		return "", fmt.Errorf("pub_date_before must be after 19000101")
	}
	return fmt.Sprintf(`%s AND pd within "19000101 %s"`, keywords, upper.Format("20060102")), nil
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

func resolveWorkspaceOutput(outputFile string) (string, string, string, string, error) {
	if !filepath.IsAbs(outputFile) {
		return "", "", "", "", fmt.Errorf("output_file must be an absolute path under PATENT_WORKSPACE_ROOT")
	}
	root := strings.TrimSpace(os.Getenv("PATENT_WORKSPACE_ROOT"))
	if root == "" {
		return "", "", "", "", fmt.Errorf("PATENT_WORKSPACE_ROOT must be set before writing output_file")
	}
	configuredRootPath, err := filepath.Abs(root)
	if err != nil {
		return "", "", "", "", fmt.Errorf("invalid PATENT_WORKSPACE_ROOT: %w", err)
	}
	rootPath, err := filepath.EvalSymlinks(configuredRootPath)
	if err != nil {
		return "", "", "", "", fmt.Errorf("resolve PATENT_WORKSPACE_ROOT: %w", err)
	}
	outputPath, err := filepath.Abs(outputFile)
	if err != nil {
		return "", "", "", "", fmt.Errorf("invalid output_file: %w", err)
	}
	requestedParentPath := filepath.Dir(outputPath)
	parentPath, err := filepath.EvalSymlinks(requestedParentPath)
	if err != nil {
		return "", "", "", "", fmt.Errorf("output_file parent must already exist: %w", err)
	}
	parentInfo, err := os.Stat(parentPath)
	if err != nil || !parentInfo.IsDir() {
		return "", "", "", "", fmt.Errorf("output_file parent must be a directory: %w", err)
	}
	outputPath = filepath.Join(parentPath, filepath.Base(outputPath))
	relative, err := filepath.Rel(rootPath, parentPath)
	if err != nil || relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)) {
		return "", "", "", "", fmt.Errorf("output_file must stay under PATENT_WORKSPACE_ROOT")
	}
	return outputPath, configuredRootPath, rootPath, requestedParentPath, nil
}

func workspaceOutputPath(outputFile string) (string, error) {
	outputPath, _, _, _, err := resolveWorkspaceOutput(outputFile)
	return outputPath, err
}

func openWorkspaceOutput(outputFile string) (*workspaceOutputHandle, error) {
	outputPath, configuredRootPath, rootPath, requestedParentPath, err := resolveWorkspaceOutput(outputFile)
	if err != nil {
		return nil, err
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
	parentPath := filepath.Dir(outputPath)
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

func (h *workspaceOutputHandle) createTemporary() (*os.File, string, error) {
	for attempt := 0; attempt < 16; attempt++ {
		var random [16]byte
		if _, err := cryptorand.Read(random[:]); err != nil {
			return nil, "", fmt.Errorf("generate temporary output name: %w", err)
		}
		name := ".epo-search-" + hex.EncodeToString(random[:]) + ".json"
		file, err := h.parentRoot.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
		if errors.Is(err, os.ErrExist) {
			continue
		}
		if err != nil {
			return nil, "", fmt.Errorf("create output file: %w", err)
		}
		return file, name, nil
	}
	return nil, "", fmt.Errorf("create output file: temporary name collision")
}

func (h *workspaceOutputHandle) publish(output SearchOutput) error {
	if err := h.verifyDirectories(); err != nil {
		return err
	}
	temporary, temporaryName, err := h.createTemporary()
	if err != nil {
		return err
	}
	temporaryRemoved := false
	defer func() {
		if !temporaryRemoved {
			_ = h.parentRoot.Remove(temporaryName)
		}
	}()
	encoder := json.NewEncoder(temporary)
	encoder.SetIndent("", "  ")
	if err := encoder.Encode(output); err != nil {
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
	temporaryInfo, err := h.parentRoot.Stat(temporaryName)
	if err != nil {
		return fmt.Errorf("stat temporary output: %w", err)
	}
	removePublished := func() {
		finalInfo, statErr := h.parentRoot.Lstat(h.outputName)
		if statErr == nil && os.SameFile(temporaryInfo, finalInfo) {
			_ = h.parentRoot.Remove(h.outputName)
		}
	}
	if err := h.verifyDirectories(); err != nil {
		return err
	}
	if err := h.parentRoot.Link(temporaryName, h.outputName); err != nil {
		if errors.Is(err, os.ErrExist) {
			return fmt.Errorf("commit output: target already exists: %w", err)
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
	if err := h.parentRoot.Remove(temporaryName); err != nil {
		return fmt.Errorf("remove temporary output: %w", err)
	}
	temporaryRemoved = true
	return nil
}

func writeSearchOutput(outputFile string, output SearchOutput) error {
	handle, err := openWorkspaceOutput(outputFile)
	if err != nil {
		return err
	}
	defer handle.Close()
	return handle.publish(output)
}

type publishedSearchClient struct {
	baseURL       string
	httpClient    *http.Client
	authenticator *epo.Authenticator
}

func newPublishedSearchClient(key, secret string) *publishedSearchClient {
	baseClient := &http.Client{Timeout: 30 * time.Second}
	return &publishedSearchClient{
		baseURL:       "https://ops.epo.org/3.2/rest-services",
		httpClient:    baseClient,
		authenticator: epo.NewAuthenticator(key, secret, baseClient),
	}
}

func (c *publishedSearchClient) search(ctx context.Context, constituent, query, rangeStr string) (string, error) {
	token, err := c.authenticator.GetToken(ctx)
	if err != nil {
		return "", fmt.Errorf("failed to authenticate EPO search: %w", err)
	}

	endpoint, err := url.Parse(c.baseURL + "/published-data/search/" + url.PathEscape(constituent))
	if err != nil {
		return "", fmt.Errorf("failed to construct EPO search URL: %w", err)
	}
	params := endpoint.Query()
	params.Set("q", query)
	params.Set("Range", rangeStr)
	endpoint.RawQuery = params.Encode()

	var lastErr error
	for attempt := 1; attempt <= 3; attempt++ {
		req, reqErr := http.NewRequestWithContext(ctx, http.MethodGet, endpoint.String(), nil)
		if reqErr != nil {
			return "", fmt.Errorf("failed to create EPO search request: %w", reqErr)
		}
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Accept", "application/ops+xml")

		resp, doErr := c.httpClient.Do(req)
		if doErr != nil {
			lastErr = doErr
		} else {
			body, readErr := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if readErr != nil {
				return "", fmt.Errorf("failed to read EPO search response: %w", readErr)
			}
			if resp.StatusCode == http.StatusOK {
				return string(body), nil
			}
			if resp.StatusCode == http.StatusUnauthorized && attempt == 1 {
				c.authenticator.ClearToken()
				token, err = c.authenticator.GetToken(ctx)
				if err != nil {
					return "", fmt.Errorf("failed to refresh EPO search token: %w", err)
				}
				continue
			}
			lastErr = fmt.Errorf("EPO search HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
			if resp.StatusCode != http.StatusTooManyRequests && resp.StatusCode != http.StatusServiceUnavailable {
				return "", lastErr
			}
		}

		if attempt < 3 {
			select {
			case <-ctx.Done():
				return "", ctx.Err()
			case <-time.After(time.Duration(attempt) * time.Second):
			}
		}
	}
	return "", lastErr
}

// ─── Usage stats tool types ──────────────────────────────────────────────────

type UsageArgs struct {
	TimeRange string `json:"time_range"`
}

// ─── Fulltext tool types ──────────────────────────────────────────────────────

type FulltextArgs struct {
	DocID string `json:"doc_id"`
}

// ─── Search XML parsing ───────────────────────────────────────────────────────
// Parse the /search/biblio response which contains publication numbers,
// titles, abstracts, and dates in a single XML document.

const epoExchangeNS = "http://www.epo.org/exchange"

type parsedSearchResult struct {
	PubNumber string
	Title     string
	Abstract  string
	Date      string
}

// parseSearchBiblioXML extracts search results from the /search/biblio XML response.
// Mirrors the logic of Python's _parse_xml_response.
func parseSearchBiblioXML(xmlData string) ([]parsedSearchResult, int) {
	type docIDData struct {
		idType  string
		country string
		number  string
		kind    string
		date    string
	}

	var results []parsedSearchResult
	totalCount := 0

	dec := xml.NewDecoder(strings.NewReader(xmlData))

	// State machine
	var (
		inExchangeDoc  bool
		inBiblio       bool
		inPubRef       bool
		inDocID        bool
		currentDocID   *docIDData
		docdbDocID     *docIDData // the docdb-formatted ID (what we want)
		inInvTitle     bool
		titleText      strings.Builder
		titleCollected string
		inAbstract     bool
		inAbsPara      bool
		absParaText    strings.Builder
		abstractTexts  []string
		inBiblioSearch bool
	)

	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			break
		}

		switch t := tok.(type) {
		case xml.StartElement:
			local := t.Name.Local
			ns := t.Name.Space

			switch {
			// Total count from biblio-search element
			case local == "biblio-search":
				inBiblioSearch = true
				for _, a := range t.Attr {
					if a.Name.Local == "total-result-count" {
						fmt.Sscanf(a.Value, "%d", &totalCount)
					}
				}

			// exchange-document: start of a result
			case local == "exchange-document" && ns == epoExchangeNS:
				inExchangeDoc = true
				inBiblio = false
				inPubRef = false
				inDocID = false
				currentDocID = nil
				docdbDocID = nil
				titleCollected = ""
				abstractTexts = nil

			// bibliographic-data
			case local == "bibliographic-data" && ns == epoExchangeNS && inExchangeDoc:
				inBiblio = true

			// publication-reference
			case local == "publication-reference" && ns == epoExchangeNS && inBiblio:
				inPubRef = true

			// document-id within publication-reference
			case local == "document-id" && ns == epoExchangeNS && inPubRef:
				inDocID = true
				currentDocID = &docIDData{}
				for _, a := range t.Attr {
					if a.Name.Local == "document-id-type" {
						currentDocID.idType = a.Value
					}
				}

			// Sub-elements of document-id
			case local == "country" && inDocID && currentDocID != nil:
				// handled in CharData
			case local == "doc-number" && inDocID && currentDocID != nil:
				// handled in CharData
			case local == "kind" && inDocID && currentDocID != nil:
				// handled in CharData
			case local == "date" && inDocID && currentDocID != nil:
				// handled in CharData

			// invention-title
			case local == "invention-title" && ns == epoExchangeNS && inBiblio && titleCollected == "":
				inInvTitle = true
				titleText.Reset()

			// abstract (sibling of bibliographic-data, direct child of exchange-document)
			case local == "abstract" && ns == epoExchangeNS && inExchangeDoc && !inBiblio && len(abstractTexts) == 0:
				inAbstract = true

			// paragraph within abstract
			case local == "p" && inAbstract:
				inAbsPara = true
				absParaText.Reset()
			}

			// Track current field for CharData
			_ = inBiblioSearch

		case xml.EndElement:
			local := t.Name.Local
			ns := t.Name.Space

			switch {
			case local == "document-id" && ns == epoExchangeNS && inPubRef:
				inDocID = false
				if currentDocID != nil && currentDocID.idType == "docdb" {
					docdbDocID = currentDocID
				}
				currentDocID = nil

			case local == "publication-reference" && ns == epoExchangeNS:
				inPubRef = false

			case local == "bibliographic-data" && ns == epoExchangeNS:
				inBiblio = false

			case local == "invention-title" && ns == epoExchangeNS:
				if inInvTitle {
					titleCollected = strings.TrimSpace(titleText.String())
					inInvTitle = false
				}

			case local == "p" && inAbstract:
				if inAbsPara {
					text := strings.TrimSpace(absParaText.String())
					if text != "" {
						abstractTexts = append(abstractTexts, text)
					}
					inAbsPara = false
				}

			case local == "abstract" && ns == epoExchangeNS:
				inAbstract = false
				inAbsPara = false

			case local == "exchange-document" && ns == epoExchangeNS:
				inExchangeDoc = false
				if docdbDocID != nil && docdbDocID.country != "" {
					pubNum := normalizePatentID(docdbDocID.country + docdbDocID.number + docdbDocID.kind)
					results = append(results, parsedSearchResult{
						PubNumber: pubNum,
						Title:     titleCollected,
						Abstract:  strings.Join(abstractTexts, " "),
						Date:      docdbDocID.date,
					})
				}
			}

		case xml.CharData:
			text := string(t)

			// Collect document-id sub-fields
			if inDocID && currentDocID != nil {
				// We need to know which sub-element we're in.
				// Handled via token peeking is complex; use a simpler field tracker.
			}

			if inInvTitle {
				titleText.WriteString(text)
			}
			if inAbsPara {
				absParaText.WriteString(text)
			}
		}
	}
	return results, totalCount
}

// parseSearchBiblioXMLv2 uses a field-tracking approach to handle CharData correctly.
func parseSearchBiblioXMLFull(xmlData string) ([]parsedSearchResult, int) {
	var results []parsedSearchResult
	totalCount := 0

	dec := xml.NewDecoder(strings.NewReader(xmlData))

	type docIDData struct {
		idType  string
		country string
		number  string
		kind    string
		date    string
	}

	var (
		depth            int
		exchangeDocDepth int
		biblioDepth      int
		pubRefDepth      int
		docIDDepth       int
		abstractDepth    int
		paraDepth        int

		currentDocID *docIDData
		docdbDocID   *docIDData
		currentField string

		inInvTitle     bool
		titleCollected bool
		titleBuf       strings.Builder

		abstractDone bool
		absParaBuf   strings.Builder
		abstractBufs []string

		inPara bool
	)

	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			break
		}

		switch t := tok.(type) {
		case xml.StartElement:
			depth++
			local := t.Name.Local
			ns := t.Name.Space

			switch local {
			case "biblio-search":
				for _, a := range t.Attr {
					if a.Name.Local == "total-result-count" {
						fmt.Sscanf(a.Value, "%d", &totalCount)
					}
				}

			case "exchange-document":
				if ns == epoExchangeNS {
					exchangeDocDepth = depth
					docdbDocID = nil
					currentDocID = nil
					titleCollected = false
					titleBuf.Reset()
					abstractDone = false
					abstractBufs = nil
				}

			case "bibliographic-data":
				if ns == epoExchangeNS && exchangeDocDepth > 0 {
					biblioDepth = depth
				}

			case "publication-reference":
				if ns == epoExchangeNS && biblioDepth > 0 {
					pubRefDepth = depth
				}

			case "document-id":
				if ns == epoExchangeNS && pubRefDepth > 0 {
					docIDDepth = depth
					currentDocID = &docIDData{}
					for _, a := range t.Attr {
						if a.Name.Local == "document-id-type" {
							currentDocID.idType = a.Value
						}
					}
				}

			case "country", "doc-number", "kind", "date":
				if ns == epoExchangeNS && docIDDepth > 0 && currentDocID != nil {
					currentField = local
				}

			case "invention-title":
				if ns == epoExchangeNS && biblioDepth > 0 && !titleCollected {
					inInvTitle = true
					titleBuf.Reset()
				}

			case "abstract":
				if ns == epoExchangeNS && exchangeDocDepth > 0 && biblioDepth == 0 && !abstractDone {
					abstractDepth = depth
					abstractBufs = nil
				}

			case "p":
				if abstractDepth > 0 && depth == abstractDepth+1 {
					paraDepth = depth
					absParaBuf.Reset()
					inPara = true
				}
			}

		case xml.EndElement:
			local := t.Name.Local
			ns := t.Name.Space

			switch local {
			case "country", "doc-number", "kind", "date":
				if ns == epoExchangeNS {
					currentField = ""
				}

			case "document-id":
				if ns == epoExchangeNS && docIDDepth == depth {
					if currentDocID != nil && currentDocID.idType == "docdb" {
						docdbDocID = currentDocID
					}
					currentDocID = nil
					docIDDepth = 0
				}

			case "publication-reference":
				if ns == epoExchangeNS {
					pubRefDepth = 0
				}

			case "bibliographic-data":
				if ns == epoExchangeNS {
					biblioDepth = 0
				}

			case "invention-title":
				if ns == epoExchangeNS && inInvTitle {
					inInvTitle = false
					titleCollected = true
				}

			case "p":
				if paraDepth == depth && inPara {
					text := strings.TrimSpace(absParaBuf.String())
					if text != "" {
						abstractBufs = append(abstractBufs, text)
					}
					inPara = false
					paraDepth = 0
				}

			case "abstract":
				if ns == epoExchangeNS && abstractDepth == depth {
					abstractDone = true
					abstractDepth = 0
				}

			case "exchange-document":
				if ns == epoExchangeNS && exchangeDocDepth == depth {
					if docdbDocID != nil && docdbDocID.country != "" {
						pubNum := normalizePatentID(docdbDocID.country + docdbDocID.number + docdbDocID.kind)
						results = append(results, parsedSearchResult{
							PubNumber: pubNum,
							Title:     strings.TrimSpace(titleBuf.String()),
							Abstract:  strings.Join(abstractBufs, " "),
							Date:      docdbDocID.date,
						})
					}
					exchangeDocDepth = 0
				}
			}

			depth--

		case xml.CharData:
			text := string(t)
			if inInvTitle {
				titleBuf.WriteString(text)
			}
			if inPara {
				absParaBuf.WriteString(text)
			}
			if currentField != "" && currentDocID != nil {
				switch currentField {
				case "country":
					currentDocID.country += text
				case "doc-number":
					currentDocID.number += text
				case "kind":
					currentDocID.kind += text
				case "date":
					currentDocID.date += text
				}
			}
		}
	}
	return results, totalCount
}

// ─── Patent number helpers ────────────────────────────────────────────────────

var usNormRe = regexp.MustCompile(`(?i)^(US)(\d{10})(A\d|B\d)$`)

func normalizePatentID(docID string) string {
	m := usNormRe.FindStringSubmatch(docID)
	if m == nil {
		return docID
	}
	prefix, number, kind := m[1], m[2], m[3]
	number = number[:4] + "0" + number[4:]
	return strings.ToUpper(prefix) + number + strings.ToUpper(kind)
}

func toDocDB(docID string) (string, error) {
	docID = normalizePatentID(docID)
	if len(docID) < 3 {
		return "", fmt.Errorf("patent number too short: %s", docID)
	}
	country := strings.ToUpper(docID[:2])
	if country == "CN" {
		return "", fmt.Errorf("EPO OPS fulltext does not support CN publications: %s", docID)
	}
	rest := docID[2:]

	var number, kind string
	if len(rest) >= 2 {
		last2 := rest[len(rest)-2:]
		last1 := string(rest[len(rest)-1])
		if isLetter(last2[0]) {
			kind = last2
			number = rest[:len(rest)-2]
		} else if isLetter(last1[0]) {
			kind = last1
			number = rest[:len(rest)-1]
		} else {
			number = rest
		}
	} else {
		number = rest
	}

	if kind == "" {
		return country + "." + number, nil
	}
	return country + "." + number + "." + kind, nil
}

func isLetter(b byte) bool {
	return (b >= 'A' && b <= 'Z') || (b >= 'a' && b <= 'z')
}

// ─── CQL validation ───────────────────────────────────────────────────────────

var validFieldPrefixes = []string{"ti=", "ab=", "ta=", "pn=", "pd=", "pa=", "in=", "cpc="}

var (
	proxOperatorPattern      = regexp.MustCompile(`(?i)\bprox/(?:distance(?:<=|>=|=|<|>)\d+|unit=(?:word|sentence|paragraph))(?:/ordered=(?:true|false))?\b`)
	fieldAssignmentPattern   = regexp.MustCompile(`(?i)\b(ti|ab|ta)\s*=`)
	rightProxFieldPattern    = regexp.MustCompile(`(?i)^\s*\(?\s*(ti|ab|ta)\s*=`)
	fieldScopedProxShorthand = regexp.MustCompile(`(?i)\b(ti|ab|ta)\s*=\s*\([^)]*\bprox/`)
	bareProxPattern          = regexp.MustCompile(`(?i)\bprox\b`)
)

func validateProximitySyntax(query string) error {
	if fieldScopedProxShorthand.MatchString(query) {
		return fmt.Errorf(
			"CQL prox 语法无效：不要使用 ta=(foo prox/... bar) 形式；请使用 OPS 官方形式 (ta=foo prox/distance<=3 ta=bar)",
		)
	}
	for _, indexes := range bareProxPattern.FindAllStringIndex(query, -1) {
		if indexes[1] >= len(query) || query[indexes[1]] != '/' {
			return fmt.Errorf(
				"CQL prox 语法无效：prox 必须带 distance 或 unit 限定，例如 ta=foo prox/distance<=3 ta=bar",
			)
		}
	}

	operatorIndexes := proxOperatorPattern.FindAllStringIndex(query, -1)
	if strings.Contains(strings.ToLower(query), "prox/") && len(operatorIndexes) == 0 {
		return fmt.Errorf(
			"CQL prox 限定无效：支持 prox/distance<n、prox/distance<=n、prox/unit=word|sentence|paragraph，可选 /ordered=true|false",
		)
	}

	for _, indexes := range operatorIndexes {
		leftFields := fieldAssignmentPattern.FindAllStringSubmatch(query[:indexes[0]], -1)
		rightField := rightProxFieldPattern.FindStringSubmatch(query[indexes[1]:])
		if len(leftFields) == 0 || len(rightField) == 0 {
			return fmt.Errorf(
				"CQL prox 两侧必须显式携带字段，例如 ta=foo prox/distance<=3 ta=bar",
			)
		}
		leftField := strings.ToLower(leftFields[len(leftFields)-1][1])
		rightFieldName := strings.ToLower(rightField[1])
		if leftField != rightFieldName {
			return fmt.Errorf(
				"CQL prox 两侧字段必须相同：检测到 %s 与 %s；请改为同字段形式，例如 ta=foo prox/distance<=3 ta=bar",
				leftField,
				rightFieldName,
			)
		}
	}
	return nil
}

func validateCQL(query string) error {
	if strings.TrimSpace(query) == "" {
		return fmt.Errorf("CQL 检索式不能为空")
	}
	hasField := false
	for _, prefix := range validFieldPrefixes {
		if strings.Contains(query, prefix) {
			hasField = true
			break
		}
	}
	if !hasField {
		return fmt.Errorf("CQL 必须包含字段前缀（ti=、ab=、ta= 等）")
	}
	depth := 0
	for _, ch := range query {
		if ch == '(' {
			depth++
		} else if ch == ')' {
			depth--
		}
		if depth < 0 {
			return fmt.Errorf("CQL 括号不平衡：多余的右括号")
		}
	}
	if depth != 0 {
		return fmt.Errorf("CQL 括号不平衡：缺少 %d 个右括号", depth)
	}
	if err := validateProximitySyntax(query); err != nil {
		return err
	}
	return nil
}

// ─── Tool handlers ────────────────────────────────────────────────────────────

func handleSearchPatents(ctx context.Context, client *publishedSearchClient, raw json.RawMessage) (string, error) {
	var args SearchArgs
	if err := decodeToolArgs(raw, &args); err != nil {
		return "", fmt.Errorf("invalid arguments: %w", err)
	}
	if args.MaxResults <= 0 {
		args.MaxResults = 100
	}
	if args.MaxResults > 100 {
		args.MaxResults = 100
	}
	outputFile := ""
	var outputHandle *workspaceOutputHandle
	if args.OutputFile != "" {
		handle, err := openWorkspaceOutput(args.OutputFile)
		if err != nil {
			return "", err
		}
		outputHandle = handle
		defer outputHandle.Close()
		outputFile = handle.outputPath
	}

	if err := validateCQL(args.Keywords); err != nil {
		return "", err
	}

	query, err := publicationQuery(args.Keywords, args.PubDateBefore)
	if err != nil {
		return "", err
	}

	rangeStr := fmt.Sprintf("1-%d", args.MaxResults)

	// Use a direct Published-data request after local validation. The upstream
	// library's simplified CQL tokenizer misclassifies qualified prox operators
	// such as prox/distance<=3 as field names before the request reaches EPO.
	xmlData, err := client.search(ctx, "biblio", query, rangeStr)
	if err != nil {
		return "", fmt.Errorf("search failed: %w", err)
	}

	parsed, totalCount := parseSearchBiblioXMLFull(xmlData)

	items := make([]SearchResultItem, 0, len(parsed))
	for _, r := range parsed {
		items = append(items, SearchResultItem{
			ID:              r.PubNumber,
			Title:           r.Title,
			Abstract:        r.Abstract,
			Rank:            len(items) + 1,
			PublicationDate: r.Date,
		})
	}

	n := len(items)
	normalizedQuery := strings.TrimSpace(query)
	request, querySHA256, requestSHA256, queryID := buildSearchMetadata(args, normalizedQuery, outputFile)
	output := SearchOutput{
		EvidenceSchemaVersion: searchOutputEvidenceSchemaVersion,
		QueryID:               queryID,
		Request:               request,
		QuerySHA256:           querySHA256,
		RequestSHA256:         requestSHA256,
		Results:               items,
		TotalResults:          totalCount,
		Range:                 fmt.Sprintf("1-%d", n),
	}

	if outputHandle != nil {
		if err := outputHandle.publish(output); err != nil {
			return "", err
		}
		preview := items
		if len(preview) > 3 {
			preview = preview[:3]
		}
		summary := SearchSummary{
			TotalResults: totalCount,
			SavedTo:      outputFile,
			Preview:      preview,
		}
		b, _ := json.MarshalIndent(summary, "", "  ")
		return string(b), nil
	}

	b, _ := json.MarshalIndent(output, "", "  ")
	return string(b), nil
}

func handleGetPatentFulltext(ctx context.Context, client *epo.Client, raw json.RawMessage) (string, error) {
	var args FulltextArgs
	if err := decodeToolArgs(raw, &args); err != nil {
		return "", fmt.Errorf("invalid arguments: %w", err)
	}
	if args.DocID == "" {
		return "", fmt.Errorf("doc_id is required")
	}

	docdbRef, err := toDocDB(args.DocID)
	if err != nil {
		return "", fmt.Errorf("invalid patent number: %w", err)
	}

	var parts []string
	var claimsErr, descErr error

	claimsData, claimsErr := client.GetClaims(ctx, "publication", "docdb", docdbRef)
	if claimsErr == nil && claimsData != nil {
		var sb strings.Builder
		for _, c := range claimsData.Claims {
			sb.WriteString(fmt.Sprintf("%d. %s\n\n", c.Number, c.Text))
		}
		text := strings.TrimSpace(sb.String())
		if text != "" {
			parts = append(parts, "【权利要求书】\n"+text)
		}
	}

	descData, descErr := client.GetDescription(ctx, "publication", "docdb", docdbRef)
	if descErr == nil && descData != nil {
		var sb strings.Builder
		for _, p := range descData.Paragraphs {
			if p.Text != "" {
				sb.WriteString(p.Text + "\n\n")
			}
		}
		text := strings.TrimSpace(sb.String())
		if text != "" {
			parts = append(parts, "【说明书】\n"+text)
		}
	}

	if len(parts) == 0 {
		return "", fmt.Errorf("no fulltext available for %s (claims: %v, description: %v)", args.DocID, claimsErr, descErr)
	}

	result := map[string]string{
		"doc_id":   args.DocID,
		"fulltext": strings.Join(parts, "\n\n"),
	}
	b, _ := json.MarshalIndent(result, "", "  ")
	return string(b), nil
}

func handleGetUsageStats(ctx context.Context, client *epo.Client, raw json.RawMessage) (string, error) {
	var args UsageArgs
	if err := decodeToolArgs(raw, &args); err != nil {
		return "", fmt.Errorf("invalid arguments: %w", err)
	}
	if args.TimeRange == "" {
		return "", fmt.Errorf("time_range is required (format: dd/mm/yyyy or dd/mm/yyyy~dd/mm/yyyy)")
	}

	stats, err := client.GetUsageStats(ctx, args.TimeRange)
	if err != nil {
		return "", fmt.Errorf("failed to get usage stats: %w", err)
	}

	// Compute totals for convenience
	var totalBytes, totalMessages int64
	for _, e := range stats.Entries {
		totalBytes += e.TotalResponseSize
		totalMessages += int64(e.MessageCount)
	}

	result := map[string]interface{}{
		"time_range":     stats.TimeRange,
		"total_bytes":    totalBytes,
		"total_mb":       fmt.Sprintf("%.2f", float64(totalBytes)/1024/1024),
		"total_messages": totalMessages,
		"entries_count":  len(stats.Entries),
		"entries":        stats.Entries,
	}
	b, _ := json.MarshalIndent(result, "", "  ")
	return string(b), nil
}

func decodeToolArgs(raw json.RawMessage, target interface{}) error {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		return err
	}
	var extra interface{}
	if err := decoder.Decode(&extra); err != io.EOF {
		if err == nil {
			return errors.New("multiple JSON values")
		}
		return err
	}
	return nil
}

// ─── MCP server ───────────────────────────────────────────────────────────────

func toolsListResult() interface{} {
	return map[string]interface{}{
		"tools": []map[string]interface{}{
			{
				"name":        "search_patents",
				"description": "搜索专利，使用 EPO OPS Published-data CQL。必须包含字段前缀；prox 两侧必须显式重复相同字段，如 ta=green prox/distance<=3 ta=energy。",
				"inputSchema": map[string]interface{}{
					"type":                 "object",
					"additionalProperties": false,
					"required":             []string{"keywords"},
					"properties": map[string]interface{}{
						"keywords": map[string]interface{}{
							"type":        "string",
							"description": "完整 CQL，必须包含字段前缀。prox 使用官方形式 (ta=foo prox/distance<=3 ta=bar)，禁止 ta=(foo prox/... bar)",
						},
						"max_results": map[string]interface{}{
							"type":        "integer",
							"description": "最大返回条数（默认100，范围1-100）",
							"default":     100,
						},
						"pub_date_before": map[string]interface{}{
							"type":        "string",
							"description": "可选，公开日上限（格式 YYYYMMDD）",
						},
						"output_file": map[string]interface{}{
							"type":        "string",
							"description": "可选，将完整结果保存到 PATENT_WORKSPACE_ROOT 下、父目录已存在的绝对路径，仅返回总数和路径",
						},
					},
				},
			},
			{
				"name":        "get_patent_fulltext",
				"description": "获取专利全文（权利要求书 + 说明书），仅支持 EPO OPS 全文覆盖的非 CN 专利。",
				"inputSchema": map[string]interface{}{
					"type":                 "object",
					"additionalProperties": false,
					"required":             []string{"doc_id"},
					"properties": map[string]interface{}{
						"doc_id": map[string]interface{}{
							"type":        "string",
							"description": "专利号，如 EP3416029A1、US20220138450A1",
						},
					},
				},
			},
			{
				"name":        "get_usage_stats",
				"description": "查询 EPO OPS API 的用量统计，用于监控每周 4GB 配额消耗情况。",
				"inputSchema": map[string]interface{}{
					"type":                 "object",
					"additionalProperties": false,
					"required":             []string{"time_range"},
					"properties": map[string]interface{}{
						"time_range": map[string]interface{}{
							"type":        "string",
							"description": "时间范围，格式：单日 dd/mm/yyyy（如 19/04/2026），或区间 dd/mm/yyyy~dd/mm/yyyy",
						},
					},
				},
			},
		},
	}
}

func writeResponse(w io.Writer, resp Response) {
	b, _ := json.Marshal(resp)
	fmt.Fprintf(w, "%s\n", b)
}

func main() {
	key := os.Getenv("EPO_CLIENT_KEY")
	secret := os.Getenv("EPO_CLIENT_SECRET")
	if key == "" || secret == "" {
		log.Fatal("EPO_CLIENT_KEY and EPO_CLIENT_SECRET must be set")
	}

	client, err := epo.NewClient(&epo.Config{
		ConsumerKey:    key,
		ConsumerSecret: secret,
	})
	if err != nil {
		log.Fatalf("failed to create EPO client: %v", err)
	}
	searchClient := newPublishedSearchClient(key, secret)

	ctx := context.Background()
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 10*1024*1024), 10*1024*1024)

	for scanner.Scan() {
		line := scanner.Bytes()
		if len(line) == 0 {
			continue
		}

		var req Request
		if err := json.Unmarshal(line, &req); err != nil {
			continue
		}

		// Notifications (no id) — skip
		if req.ID == nil {
			continue
		}

		var resp Response
		resp.JSONRPC = "2.0"
		resp.ID = req.ID

		switch req.Method {
		case "initialize":
			resp.Result = map[string]interface{}{
				"protocolVersion": "2024-11-05",
				"capabilities":    map[string]interface{}{"tools": map[string]interface{}{}},
				"serverInfo":      map[string]interface{}{"name": "epo-ops-mcp", "version": "1.1.0"},
			}

		case "tools/list":
			resp.Result = toolsListResult()

		case "tools/call":
			var params ToolCallParams
			if err := json.Unmarshal(req.Params, &params); err != nil {
				resp.Error = &RPCError{Code: -32602, Message: "invalid params"}
				writeResponse(os.Stdout, resp)
				continue
			}

			var text string
			var callErr error

			switch params.Name {
			case "search_patents":
				text, callErr = handleSearchPatents(ctx, searchClient, params.Arguments)
			case "get_patent_fulltext":
				text, callErr = handleGetPatentFulltext(ctx, client, params.Arguments)
			case "get_usage_stats":
				text, callErr = handleGetUsageStats(ctx, client, params.Arguments)
			default:
				callErr = fmt.Errorf("unknown tool: %s", params.Name)
			}

			if callErr != nil {
				resp.Result = ToolResult{
					Content: []ToolContent{{Type: "text", Text: callErr.Error()}},
					IsError: true,
				}
			} else {
				resp.Result = ToolResult{
					Content: []ToolContent{{Type: "text", Text: text}},
				}
			}

		default:
			resp.Error = &RPCError{Code: -32601, Message: "method not found"}
		}

		writeResponse(os.Stdout, resp)
	}
}
