package main

import (
	"os"
	"testing"
	"time"
)

func TestClearanceSourceReloadsOnChange(t *testing.T) {
	p := writeClearance(t, "first", "ua-1")
	c := newClearanceSource(p)
	if ck, ua := c.get(); ck != "first" || ua != "ua-1" {
		t.Fatalf("got %q %q", ck, ua)
	}
	// cf-renew replaces the file; mtime moves on, the content differs.
	next := writeClearance(t, "second-cookie", "ua-2")
	b, _ := os.ReadFile(next)
	if err := os.WriteFile(p, b, 0o600); err != nil {
		t.Fatal(err)
	}
	later := time.Now().Add(time.Second)
	_ = os.Chtimes(p, later, later)
	if ck, ua := c.get(); ck != "second-cookie" || ua != "ua-2" {
		t.Fatalf("after rewrite got %q %q", ck, ua)
	}
}

func TestClearanceSourceKeepsLastGoodPair(t *testing.T) {
	p := writeClearance(t, "good", "ua")
	c := newClearanceSource(p)
	c.get()
	if err := os.WriteFile(p, []byte(`{"cf_clearance":`), 0o600); err != nil {
		t.Fatal(err)
	}
	later := time.Now().Add(time.Second)
	_ = os.Chtimes(p, later, later)
	if ck, _ := c.get(); ck != "good" {
		t.Fatalf("a truncated file dropped the cookie: %q", ck)
	}
	if err := os.Remove(p); err != nil {
		t.Fatal(err)
	}
	if ck, _ := c.get(); ck != "good" {
		t.Fatalf("a missing file dropped the cookie: %q", ck)
	}
}

func TestClearanceSourceUnset(t *testing.T) {
	var c *clearanceSource = newClearanceSource("")
	if c.configured() {
		t.Fatal("empty path must mean not configured")
	}
	if ck, ua := c.get(); ck != "" || ua != "" {
		t.Fatalf("got %q %q", ck, ua)
	}
	w := &Worker{cfg: Config{KonachanComBase: "https://konachan.com", KonachanLogin: "l", KonachanPasswordHash: "h"}}
	if w.konachanComConfigured() {
		t.Fatal("range backfill must stay disabled without a clearance file")
	}
	w.clearance = newClearanceSource("/nonexistent/clearance.json")
	if !w.konachanComConfigured() {
		t.Fatal("a configured file path enables range backfill even before cf-renew wrote it")
	}
	if _, err := w.newKonachanComRequest(t.Context(), "", 1); err == nil {
		t.Fatal("a request without a cookie must fail instead of going out bare")
	}
}
