#!/usr/bin/env python3
"""Top Chicken poller.

Reads the canonical crowning announcements (dave.9000ish.uk + topchicken.bsky.social),
derives the label state, and POSTs labels to the local bsky-watch/labeler admin API.
The labeler binary handles all signing / serving / PLC — this is the only logic we own.

Labels (all on account DIDs except top-chicken-post and top-chicken-eligible which are
on post URIs):
  top-chicken           current daily holder        (single; moved by negation)
  top-chicken-alumni    ever held the crown         (sticky)
  tiptop-chicken        all-time record holder      (single; moved by negation)
  top-chicken-post      the specific winning post   (record-level, sticky)
  top-chicken-eligible  currently in the running    (record-level, transient; negated
                        once the post has been judged in a daily crowning)

The bsky-watch admin API is declarative-ish: POST {uri, val} adds a label, POST
{uri, val, neg:true} negates it. It dedupes (returns 200 vs 201), so re-POSTing a
label already present is a harmless no-op — which makes the poller naturally
idempotent and lets us just re-assert the full desired state each cycle.

CAUTION: the server matches the entry to negate on (src, val, uri, cid) exactly,
and returns 200 (as if deduped) when nothing matches. A negation must therefore
carry the same cid the assertion did, or it silently does nothing — see the
"negations must carry the same cid" gotcha in README.md.
"""
import datetime
import json
import os
import re
import tempfile
import time
import urllib.request
import urllib.parse

import starterpack

BOT_HANDLES = ["dave.9000ish.uk", "topchicken.bsky.social"]
APPVIEW = "https://api.bsky.app"
PDS = os.environ.get("PDS_URL", "https://bsky.social")
ADMIN = os.environ.get("ADMIN_URL", "http://127.0.0.1:8081/label")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_S", "300"))
IDENT = os.environ["BSKY_IDENTIFIER"]
PW = os.environ["BSKY_APP_PASSWORD"]
LABELER_DID = os.environ.get("LABELER_DID", "")
# Set STARTER_PACK=1 to keep a "Top Chickens" starter pack synced with the alumni set.
STARTER_PACK = os.environ.get("STARTER_PACK", "1") not in ("", "0", "false")
# Set ELIGIBLE_POSTS=0 to disable the eligible-post sweep.
ELIGIBLE_POSTS = os.environ.get("ELIGIBLE_POSTS", "1") not in ("", "0", "false")
ELIGIBLE_SWEEP_INTERVAL_S = int(os.environ.get("ELIGIBLE_SWEEP_INTERVAL_S", "1200"))
POOL_ACTOR = os.environ.get("POOL_ACTOR", "dave.9000ish.uk")
_vol = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "")
ELIGIBLE_STATE_PATH = os.environ.get(
    "ELIGIBLE_STATE_PATH",
    f"{_vol}/eligible-posts.json" if _vol else "./eligible-posts.json",
)

CROWN_RE = re.compile(r"New Top Chicken!\s*@([\w.\-]+)'s post got ([\d,]+) likes")

L_CURRENT = "top-chicken"
L_ALUMNI = "top-chicken-alumni"
L_RECORD = "tiptop-chicken"
L_POST = "top-chicken-post"
L_ELIGIBLE = "top-chicken-eligible"

# The Grace Limit is Grace's own follower count: dave raises the cap by hand as she
# grows ("I saw she'd past previous followers limit so I upped it", 2026-06-20), and
# she and accounts between 7000 and her count keep winning. So contenders may have
# up to Grace's current count (inclusive), never less than the original 7000.
GRACE_HANDLE = "gracekind.net"
GRACE_LIMIT_FLOOR = 7000
# The judging window (dave, 2026-07-11: "Eligibility window: 2026-07-10T00:00:00Z
# to 2026-07-11T00:00:00Z (38h lookback, 14h minimum age; as-of
# 2026-07-11T14:00:00Z)"): the bot runs at 14:00 UK time and judges every post
# indexed during the previous UTC day, likes as at run time. Matching on
# indexedAt fits all 159 winners since then (createdAt misses one posted at
# 23:59:59.6 and indexed after midnight). Replies count (11 of 226 winners were
# replies); reposts don't.
ELIGIBLE_MAX_PAGES = 30     # safety cap per account (replies included)
# Eligible labels are only ever asserted on posts newer than cutoff_ts, so any
# stranded label (one we asserted but lost track of) belongs to a post created
# in [cutoff_ts − HEAL_WINDOW_S, cutoff_ts). Negating every top-level post in
# that window each sweep cleans up stranded labels without relying solely on the
# state file.
HEAL_WINDOW_S = 24 * 3600
# Retraction guard: a crowning the announcer deletes (2026-07-07: Grace announced,
# then deleted and re-announced as cee.wtf) must lose its labels, but a partial
# feed fetch must not mass-negate. Retract only when the fetched crowning count
# hasn't dropped by more than this.
RETRACT_MAX_DROP = 2
CROWN_STATE_PATH = os.environ.get(
    "CROWN_STATE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(ELIGIBLE_STATE_PATH)), "crown-state.json"),
)
POOL_CACHE_PATH = os.environ.get(
    "POOL_CACHE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(ELIGIBLE_STATE_PATH)), "pool-cache.json"),
)


def _req(url, token=None, method="GET", body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or "{}", strict=False), r.status


def login():
    d, _ = _req(f"{PDS}/xrpc/com.atproto.server.createSession", method="POST",
                body={"identifier": IDENT, "password": PW})
    return d["accessJwt"]


def author_feed(token, actor):
    out, cursor = [], None
    for _ in range(80):
        qs = {"actor": actor, "limit": "100", "filter": "posts_with_replies"}
        if cursor:
            qs["cursor"] = cursor
        d, _ = _req(f"{APPVIEW}/xrpc/app.bsky.feed.getAuthorFeed?" + urllib.parse.urlencode(qs), token)
        feed = d.get("feed", [])
        out.extend(feed)
        cursor = d.get("cursor")
        if not cursor or not feed:
            break
    return out


def winner_did(record, handle):
    """DID from the mention facet matching @handle; fall back to first mention."""
    text = record.get("text", "")
    tb = text.encode("utf-8")
    target = f"@{handle}"
    first = None
    for facet in record.get("facets", []):
        idx = facet.get("index", {})
        seg = tb[idx.get("byteStart", 0):idx.get("byteEnd", 0)].decode("utf-8", "ignore")
        for feat in facet.get("features", []):
            if "mention" not in feat.get("$type", ""):
                continue
            if first is None:
                first = feat.get("did")
            if seg == target:
                return feat.get("did")
    if first:
        return first
    # No mention facet at all (dave's first crowning, 2026-05-08): resolve the handle.
    try:
        d, _ = _req(f"{APPVIEW}/xrpc/com.atproto.identity.resolveHandle?"
                    + urllib.parse.urlencode({"handle": handle}))
        return d.get("did")
    except Exception as e:
        print(f"  ! resolveHandle {handle}: {e}", flush=True)
        return None


def winning_post(record):
    """(uri, cid) of the quote-embedded winning post, if present."""
    emb = record.get("embed", {})
    if emb.get("$type") == "app.bsky.embed.record":
        rec = emb.get("record", {})
        if rec.get("uri"):
            return rec.get("uri"), rec.get("cid")
    return None, None


def build_state(token):
    """Parse all crownings -> (current, alumni:set, record, winning_posts:list)."""
    crownings = []  # (ts, did, likes, post_uri, post_cid)
    for actor in BOT_HANDLES:
        for it in author_feed(token, actor):
            rec = it.get("post", {}).get("record", {})
            m = CROWN_RE.search(rec.get("text", ""))
            if not m:
                continue
            did = winner_did(rec, m.group(1))
            if not did:
                continue
            ts = (rec.get("createdAt") or "")[:19]
            likes = int(m.group(2).replace(",", ""))
            puri, pcid = winning_post(rec)
            crownings.append((ts, did, likes, puri, pcid))

    # Dedupe identical crownings across the handover, sort chronological.
    seen, deduped = set(), []
    for c in sorted(crownings):
        key = (c[0][:10], c[1], c[2])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(c)

    if not deduped:
        return None

    alumni = {c[1] for c in deduped}
    current = deduped[-1][1]
    record_did, record_likes = None, -1
    for _, did, likes, _, _ in deduped:
        if likes > record_likes:
            record_did, record_likes = did, likes
    winning_posts = [(c[3], c[4]) for c in deduped if c[3]]
    return {
        "crownings": len(deduped),
        "current": current,
        "alumni": alumni,
        "record": record_did,
        "winning_posts": winning_posts,
        "all_dids": alumni,
        "last_crowning_ts": deduped[-1][0],
    }


def add_label(uri, val, neg=False, cid=None):
    # The bsky-watch admin API returns a plain-text body ("OK"), not JSON, so we
    # read only the status code (201 = newly created, 200 = already present/no-op).
    body = {"uri": uri, "val": val}
    if neg:
        body["neg"] = True
    if cid:
        body["cid"] = cid
    try:
        req = urllib.request.Request(
            ADMIN, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except Exception as e:
        print(f"  ! label failed {val} {uri[:30]}: {e}", flush=True)
        return None


ACCOUNT_LABELS = (L_RECORD, L_CURRENT, L_ALUMNI)


def desired_account_label(did, state):
    """The single account-level label a DID should carry, by priority:
    tiptop-chicken (all-time record) > top-chicken (current daily) > top-chicken-alumni.
    One badge per account: the record holder shows only 👑, the current holder only 🐔,
    everyone else who's ever held it shows the alum badge."""
    if did == state["record"]:
        return L_RECORD
    if did == state["current"]:
        return L_CURRENT
    return L_ALUMNI


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _save_json(path, data):
    dir_ = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=dir_, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def retract(state):
    """Negate crown labels whose crowning has disappeared from the announcer feeds.

    crown-state.json remembers what was asserted ({crownings, posts: {uri: cid},
    dids: [...]}). The first run only records the current set. Returns the number
    of labels negated."""
    prev = _load_json(CROWN_STATE_PATH, None)
    want_posts = {uri: cid for uri, cid in state["winning_posts"]}
    want_dids = set(state["alumni"])
    keep_posts, keep_dids, n = dict(want_posts), set(want_dids), 0
    count = state["crownings"]
    if prev is not None:
        gone_posts = {u: c for u, c in prev.get("posts", {}).items() if u not in want_posts}
        gone_dids = set(prev.get("dids", [])) - want_dids
        if (gone_posts or gone_dids) and state["crownings"] < prev.get("crownings", 0) - RETRACT_MAX_DROP:
            print(f"  ! retraction skipped: {state['crownings']} crownings fetched, "
                  f"{prev.get('crownings')} last time (partial feed?)", flush=True)
            keep_posts.update(gone_posts)
            keep_dids |= gone_dids
            count = prev.get("crownings", 0)  # keep the full count, or the next partial fetch passes
        else:
            for uri, cid in gone_posts.items():
                if add_label(uri, L_POST, neg=True, cid=cid) is None:
                    keep_posts[uri] = cid
                else:
                    n += 1
                    print(f"  retracted {L_POST} {uri}", flush=True)
            for did in gone_dids:
                ok = all(add_label(did, v, neg=True) is not None for v in ACCOUNT_LABELS)
                if ok:
                    n += 1
                    print(f"  retracted account labels {did}", flush=True)
                else:
                    keep_dids.add(did)
    _save_json(CROWN_STATE_PATH, {"crownings": count, "posts": keep_posts,
                                  "dids": sorted(keep_dids)})
    return n


def reconcile(state):
    """Assert the full desired label state. Each account carries exactly one
    account-level label (highest priority); the other two are negated. Idempotent —
    re-POSTing an unchanged label is a no-op."""
    n_new = 0
    # Account labels: one per account, negate the rest.
    for did in state["alumni"]:
        want = desired_account_label(did, state)
        if add_label(did, want) == 201:
            n_new += 1
        for other in ACCOUNT_LABELS:
            if other != want:
                add_label(did, other, neg=True)
    # Winning posts: record-level, sticky, independent of account labels.
    for uri, cid in state["winning_posts"]:
        if add_label(uri, L_POST, cid=cid) == 201:
            n_new += 1
    return n_new


def _load_eligible_state():
    """Load previous eligible-post state from disk. Returns {} on missing/corrupt file."""
    try:
        with open(ELIGIBLE_STATE_PATH, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        raise ValueError("state file is not a JSON object")
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, ValueError) as e:
        # Raise so the sweep aborts and does NOT overwrite the file with an
        # empty previous set, which would permanently strand aged-out labels.
        raise RuntimeError(f"eligible state unreadable: {e}") from e


def _save_eligible_state(state):
    """Write eligible-post state atomically via a temp file in the same directory."""
    path = ELIGIBLE_STATE_PATH
    dir_ = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=dir_, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _graph(rel):
    dids = set()
    cursor = None
    for _ in range(200):
        qs = {"actor": POOL_ACTOR, "limit": "100"}
        if cursor:
            qs["cursor"] = cursor
        d, _ = _req(f"{APPVIEW}/xrpc/app.bsky.graph.{rel}?" + urllib.parse.urlencode(qs))
        key = "followers" if rel == "getFollowers" else "follows"
        for acct in d.get(key, []):
            if acct.get("did"):
                dids.add(acct["did"])
        cursor = d.get("cursor")
        if not cursor:
            break
    return dids


def _vouched(followers_only, follows):
    """The followers-only accounts that at least one of POOL_ACTOR's follows follows.
    getRelationships from each candidate's side: followedBy is set when the other
    account follows the candidate. Batches of 30 others."""
    follows = sorted(follows)
    out = set()
    for did in followers_only:
        for i in range(0, len(follows), 30):
            qs = urllib.parse.urlencode([("actor", did)] + [("others", o) for o in follows[i:i + 30]])
            d, _ = _req(f"{APPVIEW}/xrpc/app.bsky.graph.getRelationships?{qs}")
            if any(r.get("followedBy") for r in d.get("relationships", [])):
                out.add(did)
                break
    return out


def _get_pool_dids():
    """POOL_ACTOR's follows, plus those followers whom someone POOL_ACTOR follows also
    follows (dave, 2026-06-01: "if it's a follower that isn't followed by anyone i'm
    following then i'm afraid it'll be passed over"). The vouching check costs a few
    thousand calls, so it runs once per UTC day (pool-cache.json); if it fails, every
    follower counts, as before."""
    follows = _graph("getFollows")
    followers = _graph("getFollowers")
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    cache = _load_json(POOL_CACHE_PATH, {})
    if cache.get("date") == today:
        vouched = set(cache.get("vouched", []))
        # Followers who appeared since the daily check: count them until tomorrow's.
        vouched |= followers - set(cache.get("checked", []))
    else:
        try:
            followers_only = followers - follows
            vouched = _vouched(followers_only, follows)
            _save_json(POOL_CACHE_PATH, {"date": today, "checked": sorted(followers_only),
                                         "vouched": sorted(vouched)})
            print(f"  pool: {len(follows)} follows, {len(vouched)}/{len(followers_only)} "
                  f"followers-only vouched for", flush=True)
        except Exception as e:
            print(f"  ! pool vouching check failed, counting every follower: {e}", flush=True)
            vouched = followers
    return follows | (followers & vouched) | (follows & followers)


_grace_limit = GRACE_LIMIT_FLOOR


def grace_limit():
    """Grace's current follower count (the cap, inclusive), floored at 7000. Keeps the
    last known value if the lookup fails."""
    global _grace_limit
    try:
        d, _ = _req(f"{APPVIEW}/xrpc/app.bsky.actor.getProfile?"
                    + urllib.parse.urlencode({"actor": GRACE_HANDLE}))
        if isinstance(d.get("followersCount"), int):
            _grace_limit = max(GRACE_LIMIT_FLOOR, d["followersCount"])
    except Exception as e:
        print(f"  ! grace limit lookup failed, keeping {_grace_limit}: {e}", flush=True)
    return _grace_limit


def _filter_under_limit(dids, limit):
    """Return (eligible, unknown) where eligible has followersCount <= limit (Grace's).

    unknown contains DIDs whose batch lookup failed or whose followersCount was
    missing/non-int — callers should carry over their previously-asserted labels
    rather than negating them on a flaky cycle. Batches of 25.
    """
    dids = list(dids)
    eligible = set()
    unknown = set()
    for i in range(0, len(dids), 25):
        batch = dids[i:i+25]
        qs = urllib.parse.urlencode([("actors", d) for d in batch])
        try:
            d, _ = _req(f"{APPVIEW}/xrpc/app.bsky.actor.getProfiles?{qs}")
        except Exception as e:
            print(f"  ! getProfiles batch error: {e}", flush=True)
            # Fail closed: without follower counts we can't prove eligibility.
            # Track as unknown so the caller preserves previous labels rather
            # than mass-negating on a transient error.
            unknown.update(batch)
            continue
        for profile in d.get("profiles", []):
            did = profile.get("did")
            if not did:
                continue
            followers_count = profile.get("followersCount")
            if isinstance(followers_count, int):
                if followers_count <= limit:
                    eligible.add(did)
                # else: known over-limit — neither eligible nor unknown, so its
                # previous labels land in to_negate and get negated correctly.
            else:
                # Missing/non-int count: can't prove eligibility either way.
                unknown.add(did)
    return eligible, unknown


def _sort_ts(post):
    """The author feed's ordering key: the earlier of createdAt and indexedAt."""
    rec = post.get("record", {})
    return min((rec.get("createdAt") or "")[:19], (post.get("indexedAt") or "")[:19])


def _eligible_posts_for_did(did, cutoff_ts, heal_floor_ts):
    """Fetch a DID's posts and replies (no reposts), judged by indexedAt as the bot does.

    Returns (eligible, heal) where:
      eligible — list of {uri, cid} with indexedAt >= cutoff_ts (not yet judged)
      heal     — list of {uri, cid} with indexedAt in [heal_floor_ts, cutoff_ts)
                 used to negate any stranded labels from a prior sweep window

    Raises on network/API failure.
    Pages until all non-repost items on a page sort before heal_floor_ts, or
    ELIGIBLE_MAX_PAGES is reached.
    """
    eligible = []
    heal = []
    cursor = None
    for _ in range(ELIGIBLE_MAX_PAGES):
        qs = {"actor": did, "limit": "100", "filter": "posts_with_replies"}
        if cursor:
            qs["cursor"] = cursor
        d, _ = _req(f"{APPVIEW}/xrpc/app.bsky.feed.getAuthorFeed?" + urllib.parse.urlencode(qs))
        feed = d.get("feed", [])
        for item in feed:
            # Skip reposts (reason present on the feed item).
            if item.get("reason"):
                continue
            post = item.get("post", {})
            # Only the account's own posts (replies included; the feed can carry others').
            if post.get("author", {}).get("did") not in (None, did):
                continue
            indexed_at = (post.get("indexedAt") or "")[:19]
            uri = post.get("uri")
            cid = post.get("cid")
            if not uri or not cid or not indexed_at:
                continue
            if indexed_at >= cutoff_ts:
                eligible.append({"uri": uri, "cid": cid})
            elif indexed_at >= heal_floor_ts:
                heal.append({"uri": uri, "cid": cid})
        # Stop paging when all non-repost items are older than the heal floor —
        # reverse-chronological ordering guarantees later pages are even older.
        non_repost = [it for it in feed if not it.get("reason")]
        if non_repost and all(_sort_ts(it.get("post", {})) < heal_floor_ts for it in non_repost):
            break
        cursor = d.get("cursor")
        if not cursor or not feed:
            break
    return eligible, heal


def eligible_cutoff(last_crowning_ts, now=None):
    """Oldest indexedAt still in the running (ISO, compared lexicographically).

    Each crowning judges the previous UTC day, so posts from the UTC day the last
    crowning happened on (and later) are unjudged: today's always, yesterday's
    until today's crowning is out. Never earlier than yesterday 00:00Z: a run only
    looks one day back, so older posts can't win even if a crowning was missed."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    floor = datetime.datetime.combine(now.date() - datetime.timedelta(days=1), datetime.time())
    crowned = datetime.datetime.combine(datetime.date.fromisoformat(last_crowning_ts[:10]), datetime.time())
    return max(floor, crowned).strftime("%Y-%m-%dT%H:%M:%S")


def eligible_sweep(last_crowning_ts):
    """Assert top-chicken-eligible on all unjudged posts and replies from pool accounts.

    Returns (pool_size, eligible_accounts, posts_labeled, negated, new_labels, skipped).
    """
    cutoff_ts = eligible_cutoff(last_crowning_ts)
    heal_floor_dt = (
        datetime.datetime.strptime(cutoff_ts, "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=datetime.timezone.utc)
        - datetime.timedelta(seconds=HEAL_WINDOW_S)
    )
    heal_floor_ts = heal_floor_dt.strftime("%Y-%m-%dT%H:%M:%S")

    previous = _load_eligible_state()  # {uri: {cid, did}}

    pool = _get_pool_dids()
    eligible_dids, unknown_dids = _filter_under_limit(pool, grace_limit())

    desired = {}        # {uri: {cid, did}}
    heal_posts = {}     # {uri: cid} — posts in [heal_floor_ts, cutoff_ts) to negate
    skipped = 0
    for did in eligible_dids:
        try:
            elig, heal = _eligible_posts_for_did(did, cutoff_ts, heal_floor_ts)
            for p in elig:
                desired[p["uri"]] = {"cid": p["cid"], "did": did}
            for p in heal:
                heal_posts[p["uri"]] = p["cid"]
        except Exception as e:
            print(f"  ! eligible fetch failed {did[:20]}: {e}", flush=True)
            skipped += 1
            # Carry over previously-asserted URIs for this account so a flaky cycle
            # doesn't mass-negate good labels.
            for uri, info in previous.items():
                if info.get("did") == did:
                    desired[uri] = info

    # Carry over previous labels for accounts whose profile batch failed — we
    # can't prove they're over the limit so we don't negate them this cycle.
    for uri, info in previous.items():
        if info.get("did") in unknown_dids:
            desired[uri] = info

    # Negations: URIs in previous but not in desired.
    # Must pass cid — writeLabel matches on (src, val, uri, cid); without it
    # the entry never matches and the negation silently becomes a no-op.
    to_negate = set(previous) - set(desired)
    failed_negate = set()
    for uri in to_negate:
        cid = previous[uri]["cid"]
        if add_label(uri, L_ELIGIBLE, neg=True, cid=cid) is None:
            # POST failed — keep in state so we retry next sweep.
            failed_negate.add(uri)

    # Assertions: everything in desired (idempotent).
    new_labels = 0
    for uri, info in desired.items():
        result = add_label(uri, L_ELIGIBLE, cid=info["cid"])
        if result == 201:
            new_labels += 1

    # Heal pass: negate every top-level post in [heal_floor_ts, cutoff_ts) with
    # its cid. Posts currently in desired are skipped (still eligible). This
    # cleans up labels stranded by a prior state-file loss or the cid-less
    # negation bug. Negating a never-labeled post is a harmless no-op (200).
    # Only count 201s (actual writes) so no-ops don't inflate the log counter.
    healed = 0
    for uri, cid in heal_posts.items():
        if uri not in desired:
            result = add_label(uri, L_ELIGIBLE, neg=True, cid=cid)
            if result == 201:
                healed += 1

    # New state = desired + any URIs whose negation failed.
    next_state = dict(desired)
    for uri in failed_negate:
        next_state[uri] = previous[uri]
    _save_eligible_state(next_state)

    negated = len(to_negate) - len(failed_negate)
    if healed:
        print(f"  eligible heal: healed={healed}", flush=True)
    return len(pool), len(eligible_dids), len(desired), negated, new_labels, skipped


def main():
    print(f"top chicken poller starting; admin={ADMIN} interval={POLL_INTERVAL}s", flush=True)
    last_eligible_sweep = 0.0
    last_crowning_ts = None
    while True:
        try:
            token = login()
            state = build_state(token)
            if not state:
                print("no crownings found", flush=True)
            else:
                last_crowning_ts = state["last_crowning_ts"]
                new = reconcile(state)
                retracted = retract(state)
                print(f"reconciled: current={state['current'][:20]} "
                      f"record={state['record'][:20]} alumni={len(state['alumni'])} "
                      f"posts={len(state['winning_posts'])} new_labels={new} "
                      f"retracted={retracted}", flush=True)
                # Keep the starter pack in sync (creates it once, appends new
                # winners as they're crowned). Failures here never block labeling.
                if STARTER_PACK and LABELER_DID:
                    try:
                        added = starterpack.sync(LABELER_DID, IDENT, PW, sorted(state["alumni"]))
                        if added:
                            print(f"starter pack: added {added} member(s)", flush=True)
                    except Exception as e:
                        print(f"starter pack sync error: {e}", flush=True)
        except Exception as e:
            print(f"poll error: {e}", flush=True)
        # Eligible-post sweep runs on its own slower cadence, independently of the
        # crown mirror above.
        # Never sweep before the crown state is known: without the last crowning the
        # window can't be placed (a restart whose first poll failed once labeled ~335
        # already-judged posts, 2026-12-18).
        if (ELIGIBLE_POSTS and last_crowning_ts
                and time.monotonic() - last_eligible_sweep >= ELIGIBLE_SWEEP_INTERVAL_S):
            try:
                pool_sz, elig_accts, posts_lbl, negated, new_lbl, skipped = eligible_sweep(last_crowning_ts)
                print(
                    f"eligible sweep: pool={pool_sz} eligible_accounts={elig_accts} "
                    f"posts={posts_lbl} negated={negated} new={new_lbl} skipped={skipped}",
                    flush=True,
                )
                last_eligible_sweep = time.monotonic()
            except Exception as e:
                print(f"eligible sweep error: {e}", flush=True)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
