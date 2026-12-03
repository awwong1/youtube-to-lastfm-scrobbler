# Forum reply draft — “YouTube as a Scrobble Source”

> Target: https://support.last.fm/t/youtube-as-a-scrobble-source/121322
> Tone: collaborative, concrete, no begging. Ask for a decision, not sympathy.

---

Thanks for the quick, straight answer — and on the protocol point we agree: a *native* integration inside YouTube is a request to Google, and I can see the open thread in the YouTube Music Ideas forum.

I do want to split one thing in that reply, though, because I think two different asks got merged:

1. **YouTube calling Last.fm’s API** — yes, that’s Google’s to build. Nothing I can do about it in this thread.
2. **A first-party scrobbler client with YouTube-specific scrobble policy** — that is entirely within Last.fm’s power, and it is the part I’m actually proposing.

The reason I keep coming back to (2): the community solution (Web Scrobbler) works, but it leaves the genuinely hard part — *what counts as a scrobble, and how do we get artist/track out of a video title* — in the hands of every individual user. That’s exactly where the data-quality risk lives: 8-hour mixes, vlogs, unknown artists, “Artist – Title” vs. “Song (Cover by Someone)”.

So rather than asking Last.fm to build it from a blank page, I built the reference implementation:

**https://github.com/awwong1/youtube-to-lastfm-scrobbler**

MIT-licensed, Python, zero runtime dependencies, 30 passing tests. It does the things I think a first-party client would need to own:

- a **decision pipeline**: enrich → blacklists → artist/track parsing **with confidence scoring** (low-confidence events are *skipped, not guessed*) → transparent music/non-music classification → **your radio rules** (5-minute slices with `streamid` for long mixes, per the API docs);
- a **config file that is the “YouTube settings page” from my original post** — what counts, what’s blacklisted, how strict parsing should be;
- thin clients: a ~80-line userscript for YouTube Music web, a CLI, and a loopback intake server. The “brain” lives in one place so clients can stay dumb;
- metadata via the YouTube Data API with a **read-only OAuth scope** (PKCE desktop flow), with a keyless oEmbed fallback — so even the “we need video metadata” objection has a cheap answer.

The point of the repo isn’t the code — it’s to show the feature is small and well-bounded, and that the interesting 90% (parsing, classification, policy) is exactly the piece Last.fm could own centrally instead of every user reinventing it in extension settings.

So my ask, as small as I can make it:

1. Treat “first-party scrobble client with per-user policy (blacklists, parse strictness)” as a feature request with a real decision — a yes, a no, or “not now” are all fair answers.
2. If it’s a no, I’d love the one sentence of *why* (data quality? ToS? resourcing?) so I can stop re-proposing it and point community tools at the right gap.

Happy to answer anything about the repo — and happy to be told “no” plainly; that’s a perfectly reasonable answer and I’ll build around it.

---

## Notes (don’t post these)

- The public home is now the GitHub repo (private Forgejo is the source of truth; if they ask for a “real” hosting home, the GitHub link is already the one we post).
- If they ask “why not just Web Scrobbler?” — because Web Scrobbler puts the policy in the user’s extension settings; the proposal is about who *owns* the policy and the data-quality rules.
- The radio-slice detail (streamid, 5-min slices) is deliberate: it shows we read their API docs, not just the marketing page.
- Keep any follow-up under ~300 words. One decision, one sentence of why.
