package server

// Local change (topchicken): per-IP admission control for subscribeLabels.
//
// A misbehaving subscriber that reconnects every few seconds and asks for a
// replay from an old cursor makes us stream megabytes per attempt, then drops
// the connection before the replay finishes and starts over. On a host that
// bills egress that was ~$100/month. The guard runs before the WebSocket
// upgrade and before any DB work:
//
//   - SUBSCRIBE_BLOCKLIST: comma-separated client IPs refused with 403.
//   - SUBSCRIBE_MAX_PER_MIN: connection attempts allowed per client IP per
//     minute (default 6; 0 disables). Over the limit gets 429.
//
// The client IP is the first X-Forwarded-For entry when present (the edge
// proxy appends its own hops after it), else the TCP peer address.

import (
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

type subscribeGuard struct {
	blocked   map[string]bool
	maxPerMin int

	mu      sync.Mutex
	windows map[string]*guardWindow
}

type guardWindow struct {
	start time.Time
	count int
}

func newSubscribeGuardFromEnv() *subscribeGuard {
	g := &subscribeGuard{
		blocked:   map[string]bool{},
		maxPerMin: 6,
		windows:   map[string]*guardWindow{},
	}
	for _, ip := range strings.Split(os.Getenv("SUBSCRIBE_BLOCKLIST"), ",") {
		if ip = strings.TrimSpace(ip); ip != "" {
			g.blocked[ip] = true
		}
	}
	if v := strings.TrimSpace(os.Getenv("SUBSCRIBE_MAX_PER_MIN")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			g.maxPerMin = n
		}
	}
	return g
}

func clientIP(r *http.Request) string {
	if fwd := r.Header.Get("X-Forwarded-For"); fwd != "" {
		return strings.TrimSpace(strings.SplitN(fwd, ",", 2)[0])
	}
	if host, _, err := net.SplitHostPort(r.RemoteAddr); err == nil {
		return host
	}
	return r.RemoteAddr
}

// admit returns 0 if the request may proceed, else the HTTP status to refuse with.
func (g *subscribeGuard) admit(ip string, now time.Time) int {
	if g.blocked[ip] {
		return http.StatusForbidden
	}
	if g.maxPerMin == 0 {
		return 0
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if len(g.windows) > 10000 {
		for k, w := range g.windows {
			if now.Sub(w.start) >= time.Minute {
				delete(g.windows, k)
			}
		}
	}
	w := g.windows[ip]
	if w == nil || now.Sub(w.start) >= time.Minute {
		g.windows[ip] = &guardWindow{start: now, count: 1}
		return 0
	}
	w.count++
	if w.count > g.maxPerMin {
		return http.StatusTooManyRequests
	}
	return 0
}
