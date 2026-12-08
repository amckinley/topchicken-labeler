package server

import (
	"fmt"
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

func TestSubscribeGuardTableBound(t *testing.T) {
	t.Setenv("SUBSCRIBE_MAX_PER_MIN", "3")
	t.Setenv("SUBSCRIBE_BLOCKLIST", "")
	g := newSubscribeGuardFromEnv()
	now := time.Unix(1000, 0)
	for i := 0; i < maxWindows; i++ {
		if got := g.admit(fmt.Sprintf("10.%d.%d.%d", i>>16, (i>>8)&255, i&255), now); got != 0 {
			t.Fatalf("fill %d: got %d", i, got)
		}
	}
	if got := g.admit("11.0.0.1", now); got != http.StatusTooManyRequests {
		t.Fatalf("new ip with a full table: got %d", got)
	}
	if got := g.admit("10.0.0.1", now); got != 0 {
		t.Fatalf("known ip with a full table: got %d", got)
	}
	if got := g.admit("11.0.0.1", now.Add(61*time.Second)); got != 0 {
		t.Fatalf("new ip after the windows expired: got %d", got)
	}
	if len(g.windows) != 1 {
		t.Fatalf("expired windows not pruned: %d left", len(g.windows))
	}
}

func TestClientIP(t *testing.T) {
	req := func(xff, cf string) *http.Request {
		r := httptest.NewRequest("GET", "/", nil)
		r.RemoteAddr = "100.64.0.5:1234"
		if xff != "" {
			r.Header.Set("X-Forwarded-For", xff)
		}
		if cf != "" {
			r.Header.Set("Cf-Connecting-Ip", cf)
		}
		return r
	}
	cases := []struct {
		name, header, hops, xff, cf, want string
	}{
		{"peer by default, headers ignored", "", "", "6.6.6.6", "7.7.7.7", "100.64.0.5"},
		{"railway: two hops", "", "2", "149.56.131.111, 152.233.23.194", "", "149.56.131.111"},
		{"railway: spoofed prefix ignored", "", "2", "6.6.6.6, 149.56.131.111, 152.233.23.194", "", "149.56.131.111"},
		{"too few hops: peer", "", "2", "152.233.23.194", "", "100.64.0.5"},
		{"cloudflare header", "Cf-Connecting-Ip", "", "6.6.6.6", "149.56.131.111", "149.56.131.111"},
		{"railway: repeated headers", "", "2", "", "", "149.56.131.111"},
		{"cloudflare header missing: peer", "Cf-Connecting-Ip", "", "6.6.6.6", "", "100.64.0.5"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			t.Setenv("SUBSCRIBE_CLIENT_IP_HEADER", c.header)
			t.Setenv("SUBSCRIBE_XFF_HOPS", c.hops)
			g := newSubscribeGuardFromEnv()
			r := req(c.xff, c.cf)
			if c.name == "railway: repeated headers" {
				r.Header.Add("X-Forwarded-For", "6.6.6.6, 149.56.131.111")
				r.Header.Add("X-Forwarded-For", "152.233.23.194")
			}
			if got := g.clientIP(r); got != c.want {
				t.Fatalf("got %q, want %q", got, c.want)
			}
		})
	}
}

func TestBlocklistIPv6Canonical(t *testing.T) {
	t.Setenv("SUBSCRIBE_BLOCKLIST", "2001:DB8:0:0:0:0:0:1")
	g := newSubscribeGuardFromEnv()
	if got := g.admit(canonicalIP("2001:db8::1"), time.Unix(0, 0)); got != http.StatusForbidden {
		t.Fatalf("got %d", got)
	}
}
