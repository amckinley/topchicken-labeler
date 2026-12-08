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
// Which address is the client's: only what our own proxies vouch for, since
// anything a client sends in a header it can forge.
//
//   - SUBSCRIBE_CLIENT_IP_HEADER: a header the proxy in front always sets
//     itself, overwriting the client's (Cloudflare's Cf-Connecting-Ip).
//   - SUBSCRIBE_XFF_HOPS: else, how many proxies append to X-Forwarded-For in
//     front of us; the client is the entry that many places from the right
//     (Railway: 2, its edge and an internal proxy).
//   - Neither: the TCP peer.

import (
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

// maxWindows bounds the rate limiter's table. When it's full of live windows,
// new addresses are refused until some expire: a flood of distinct addresses
// can't grow memory or make every admission scan the table.
const maxWindows = 10000

type subscribeGuard struct {
	blocked   map[string]bool
	maxPerMin int
	ipHeader  string
	xffHops   int

	mu        sync.Mutex
	windows   map[string]*guardWindow
	lastPrune time.Time
}

type guardWindow struct {
	start time.Time
	count int
}

func newSubscribeGuardFromEnv() *subscribeGuard {
	g := &subscribeGuard{
		blocked:   map[string]bool{},
		maxPerMin: 6,
		ipHeader:  strings.TrimSpace(os.Getenv("SUBSCRIBE_CLIENT_IP_HEADER")),
		windows:   map[string]*guardWindow{},
	}
	for _, raw := range strings.Split(os.Getenv("SUBSCRIBE_BLOCKLIST"), ",") {
		if ip := strings.TrimSpace(raw); ip != "" {
			g.blocked[canonicalIP(ip)] = true
		}
	}
	if v := strings.TrimSpace(os.Getenv("SUBSCRIBE_MAX_PER_MIN")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			g.maxPerMin = n
		}
	}
	if v := strings.TrimSpace(os.Getenv("SUBSCRIBE_XFF_HOPS")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			g.xffHops = n
		}
	}
	return g
}

func (g *subscribeGuard) clientIP(r *http.Request) string {
	if g.ipHeader != "" {
		if ip := net.ParseIP(strings.TrimSpace(r.Header.Get(g.ipHeader))); ip != nil {
			return ip.String()
		}
	} else if g.xffHops > 0 {
		if hop, ok := xffFromRight(r.Header.Values("X-Forwarded-For"), g.xffHops); ok {
			if ip := net.ParseIP(hop); ip != nil {
				return ip.String()
			}
		}
	}
	if host, _, err := net.SplitHostPort(r.RemoteAddr); err == nil {
		return canonicalIP(host)
	}
	return r.RemoteAddr
}

// xffFromRight returns the n-th X-Forwarded-For entry counting from the right (1 = the last), across repeated
// headers, walking back from the end without splitting the whole (client-controlled) value.
func xffFromRight(values []string, n int) (string, bool) {
	for i := len(values) - 1; i >= 0; i-- {
		v := values[i]
		for {
			j := strings.LastIndexByte(v, ',')
			n--
			if n == 0 {
				return strings.TrimSpace(v[j+1:]), true
			}
			if j < 0 {
				break
			}
			v = v[:j]
		}
	}
	return "", false
}

// canonicalIP returns ip in Go's canonical form (so IPv6 spellings match), or unchanged if it isn't an address.
func canonicalIP(ip string) string {
	if parsed := net.ParseIP(ip); parsed != nil {
		return parsed.String()
	}
	return ip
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
	w := g.windows[ip]
	if w != nil && now.Sub(w.start) < time.Minute {
		w.count++
		if w.count > g.maxPerMin {
			return http.StatusTooManyRequests
		}
		return 0
	}
	if w == nil && len(g.windows) >= maxWindows {
		// Prune expired windows at most once a second, so a full table costs one scan per second, not one per request.
		if now.Sub(g.lastPrune) >= time.Second {
			g.lastPrune = now
			for k, old := range g.windows {
				if now.Sub(old.start) >= time.Minute {
					delete(g.windows, k)
				}
			}
		}
		if len(g.windows) >= maxWindows {
			return http.StatusTooManyRequests
		}
	}
	g.windows[ip] = &guardWindow{start: now, count: 1}
	return 0
}
