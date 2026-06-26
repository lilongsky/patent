package main

import (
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
