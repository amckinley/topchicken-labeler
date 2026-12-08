package server

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestSubscribeGuard(t *testing.T) {
	t.Setenv("SUBSCRIBE_BLOCKLIST", " 1.2.3.4 ,5.6.7.8")
	t.Setenv("SUBSCRIBE_MAX_PER_MIN", "3")
	g := newSubscribeGuardFromEnv()
	now := time.Unix(1000, 0)

	if got := g.admit("1.2.3.4", now); got != http.StatusForbidden {
		t.Fatalf("blocked ip: got %d", got)
	}
	for i := 0; i < 3; i++ {
		if got := g.admit("9.9.9.9", now); got != 0 {
			t.Fatalf("attempt %d: got %d", i, got)
		}
	}
	if got := g.admit("9.9.9.9", now.Add(30*time.Second)); got != http.StatusTooManyRequests {
		t.Fatalf("4th attempt: got %d", got)
	}
	if got := g.admit("8.8.8.8", now); got != 0 {
		t.Fatalf("other ip limited: got %d", got)
	}
	if got := g.admit("9.9.9.9", now.Add(61*time.Second)); got != 0 {
		t.Fatalf("after window: got %d", got)
	}
}

func TestClientIP(t *testing.T) {
	r := httptest.NewRequest("GET", "/", nil)
	r.RemoteAddr = "100.64.0.5:1234"
	if got := clientIP(r); got != "100.64.0.5" {
		t.Fatalf("peer: %q", got)
	}
	r.Header.Set("X-Forwarded-For", "149.56.131.111, 152.233.23.194")
	if got := clientIP(r); got != "149.56.131.111" {
		t.Fatalf("xff: %q", got)
	}
}
