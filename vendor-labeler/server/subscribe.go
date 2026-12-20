package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strconv"
	"time"

	"github.com/gorilla/websocket"
	"github.com/rs/zerolog"
	"gorm.io/gorm"

	comatproto "github.com/bluesky-social/indigo/api/atproto"

	"bsky.watch/labeler/sign"
)

// Subscribe returns HTTP handler that implements [com.atproto.label.subscribeLabels](https://github.com/bluesky-social/atproto/blob/main/lexicons/com/atproto/label/subscribeLabels.json) XRPC method.
func (s *Server) Subscribe() http.Handler {
	upgrader := &websocket.Upgrader{
		// Compression disabled: Railway's edge proxy appears to break the
		// permessage-deflate WebSocket upgrade for the AppView ingester (Vortex),
		// causing it to connect and immediately disconnect before any labels
		// transfer. Plain frames connect fine.
		EnableCompression: false,
	}
	guard := newSubscribeGuardFromEnv()

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := r.Context()
		log := zerolog.Ctx(ctx).With().Str("remote", r.RemoteAddr).Logger()

		remote := r.RemoteAddr
		if forwarded := r.Header.Get("X-Forwarded-For"); forwarded != "" {
			remote = fmt.Sprintf("%s (via %s)", forwarded, r.RemoteAddr)
			log = log.With().Str("forwarded_for", forwarded).Logger()
		}

		// Local change: refuse blocklisted / over-rate clients before the
		// upgrade and before any DB work (see subscribe_guard.go).
		client := guard.clientIP(r)
		log = log.With().Str("client", client).Logger()
		if status := guard.admit(client, time.Now()); status != 0 {
			log.Debug().Msgf("Subscription refused (%d) for %q", status, remote)
			http.Error(w, http.StatusText(status), status)
			return
		}

		log.Info().Msgf("Subscription request from %q", remote)

		cursor := int64(-1)
		if s := r.FormValue("cursor"); s != "" {
			n, err := strconv.ParseUint(s, 10, 64)
			if err != nil {
				http.Error(w, "bad cursor", http.StatusBadRequest)
				log.Debug().Msgf("Bad cursor value: %q", s)
				return
			}
			cursor = int64(n)
		}

		c, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			http.Error(w, fmt.Sprintf("connection upgrade failed: %s", err), http.StatusBadRequest)
			log.Debug().Err(err).Msgf("Connection upgrade failed: %s", err)
			return
		}
		remote = client // the address the guard admitted, for the per-subscriber metrics
		s.streamLabels(log.WithContext(ctx), c, cursor, remote)
		log.Info().Msgf("Connection closed")
	})
}

const (
	pacingWindow  = 250
	pacingTimeout = 10 * time.Minute
)

func (s *Server) streamLabels(ctx context.Context, conn *websocket.Conn, cursor int64, remoteAddr string) {
	log := zerolog.Ctx(ctx)

	conn.EnableWriteCompression(false)
	defer conn.Close()

	// Local change: read from the client for as long as it's connected. gorilla/websocket handles control frames
	// only while something reads, so without this the labeler never answered a client's pings. Bluesky's appview
	// ingester pings and drops the connection when no pong comes (~43 s), mid-backfill, and retries with growing
	// backoff (2026-12-19, after the move off Railway, whose proxy had been answering pings). The reader also
	// notices a client hanging up, which ends the stream (ctx) instead of waiting for the next failed write.
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	// Pongs to our own pings, for pacing the backfill (send).
	pongCh := make(chan struct{}, 1)
	conn.SetPongHandler(func(string) error {
		select {
		case pongCh <- struct{}{}:
		default:
		}
		return nil
	})
	go func() {
		defer cancel()
		for {
			if _, _, err := conn.NextReader(); err != nil {
				return
			}
		}
	}()

	wakeCh := make(chan struct{}, 1)

	s.mu.Lock()
	s.wakeChans = append(s.wakeChans, wakeCh)
	activeSubscriptions.WithLabelValues(s.did).Set(float64(len(s.wakeChans)))
	s.mu.Unlock()
	defer func() {
		subscriberCursor.DeleteLabelValues(s.did, remoteAddr)
		s.mu.Lock()
		s.wakeChans = slices.DeleteFunc(s.wakeChans, func(ch chan struct{}) bool { return ch == wakeCh })
		activeSubscriptions.WithLabelValues(s.did).Set(float64(len(s.wakeChans)))
		s.mu.Unlock()
	}()

	// Local change: pace the stream. Every pacingWindow labels, ping and wait for the client's pong, so the labeler
	// never runs more than that far ahead of what the client has read. Without it a backfill fills every buffer on
	// the way (Cloudflare's included), and a client that reads slowly sees its own pings answered only after it has
	// worked through all of that, later than its ping timeout.
	sent := 0
	send := func(seq int64, label comatproto.LabelDefs_Label) error {
		if err := s.sendLabel(ctx, conn, seq, label); err != nil {
			return err
		}
		sent++
		if sent%pacingWindow != 0 {
			return nil
		}
		select {
		case <-pongCh:
		default:
		}
		if err := conn.WriteControl(websocket.PingMessage, []byte("pace"), time.Now().Add(5*time.Second)); err != nil {
			return err
		}
		select {
		case <-pongCh:
			return nil
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(pacingTimeout):
			return fmt.Errorf("no pong within %s after %d labels", pacingTimeout, sent)
		}
	}

	var lastKey int64
	if cursor >= 0 {
		futureCursor := false
		if empty, err := s.IsEmpty(); err != nil {
			log.Error().Err(err).Msgf("Failed to check if DB is empty: %s", err)
			return
		} else if !empty {
			var labelCount int64
			err := s.db.Model(&Entry{}).Where("seq >= ?", cursor).Count(&labelCount).Error
			if err != nil {
				log.Error().Err(err).Msgf("Failed to check if the cursor is valid: %s", err)
				return
			}
			futureCursor = labelCount == 0
		} else if empty {
			futureCursor = cursor > 0
		}

		if futureCursor {
			err := conn.WriteMessage(websocket.BinaryMessage, []byte("\xa1bop \xa1eerrorlFutureCursor"))
			if err != nil {
				log.Warn().Err(err).Msgf("Failed to send FutureCursor error to the client: %s", err)
			}
			return
		}

		subscriberCursor.WithLabelValues(s.did, remoteAddr).Set(float64(cursor))

		var entries []Entry
		err := s.db.Model(&entries).Where("seq > ?", cursor).Order("seq asc").FindInBatches(&entries, 100, func(tx *gorm.DB, batch int) error {
			for _, e := range entries {
				if err := send(e.Seq, e.ToLabel()); err != nil {
					return err
				}
				lastKey = e.Seq
				subscriberCursor.WithLabelValues(s.did, remoteAddr).Set(float64(lastKey))
			}
			return nil
		}).Error
		if err != nil {
			log.Error().Err(err).Msgf("Failed to query labels to send: %s", err)
			return
		}
	} else {
		err := s.db.Model(&Entry{}).Select("seq").Order("seq desc").Limit(1).Pluck("seq", &lastKey).Error
		if err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				lastKey = 0
			} else {
				log.Error().Err(err).Msgf("Failed to query last existing key: %s", err)
				return
			}
		}
		subscriberCursor.WithLabelValues(s.did, remoteAddr).Set(float64(lastKey))
	}
	err := conn.WriteControl(websocket.PingMessage, []byte("ping"), time.Now().Add(5*time.Second))
	if err != nil {
		log.Error().Err(err).Msgf("Ping failed: %s", err)
		return
	}

	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			err := conn.WriteControl(websocket.PingMessage, []byte("ping"), time.Now().Add(5*time.Second))
			if err != nil {
				log.Error().Err(err).Msgf("Ping failed: %s", err)
				return
			}
		case <-wakeCh:
			log.Trace().Msgf("Waking up")
			var entries []Entry
			err := s.db.Model(&entries).Where("seq > ?", lastKey).Order("seq asc").FindInBatches(&entries, 100, func(tx *gorm.DB, batch int) error {
				for _, e := range entries {
					if err := send(e.Seq, e.ToLabel()); err != nil {
						return err
					}
					lastKey = e.Seq
					subscriberCursor.WithLabelValues(s.did, remoteAddr).Set(float64(lastKey))
				}
				return nil
			}).Error
			if err != nil {
				log.Error().Err(err).Msgf("Failed to query new labels to send: %s", err)
				return
			}
		}
	}
}

func (s *Server) sendLabel(ctx context.Context, conn *websocket.Conn, seq int64, label comatproto.LabelDefs_Label) error {
	if err := sign.Sign(ctx, s.privateKey, &label); err != nil {
		return err
	}

	msg := &comatproto.LabelSubscribeLabels_Labels{
		Seq:    seq,
		Labels: []*comatproto.LabelDefs_Label{&label},
	}

	w, err := conn.NextWriter(websocket.BinaryMessage)
	if err != nil {
		return err
	}

	// Header: {op:1, t:"#labels"}
	_, err = w.Write([]byte("\xa2atg#labelsbop\x01"))
	if err != nil {
		return err
	}

	if err := msg.MarshalCBOR(w); err != nil {
		return err
	}
	return w.Close()
}
