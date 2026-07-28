package main

import (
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
