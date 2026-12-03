# Forum follow-up draft — “YouTube as a Scrobble Source”

> Target: https://support.last.fm/t/youtube-as-a-scrobble-source/121322
> Post this as a follow-up in the thread. Short, concrete, one link, one ask.

---

Following up with a concrete update: the reference implementation is now public.

**https://github.com/awwong1/youtube-to-lastfm-scrobbler**

It’s the shape of the “first-party YouTube scrobble source” from my original post, built and tested:

- a **decision pipeline** that owns the hard part — extracting artist/track from video titles *with confidence scoring* (low-confidence events are skipped, never guessed), filtering non-music, and per-user blacklists;
- **Last.fm’s own radio rules** for long mixes — 5-minute slices with `streamid`, per the API docs;
- a **config file** that is effectively the “YouTube settings page” I proposed (what counts, what’s blacklisted, how strict parsing is);
- thin clients: a ~80-line userscript for YouTube Music web, a CLI, and a loopback intake server. Metadata comes from the YouTube Data API with a **read-only OAuth scope** (PKCE desktop flow), with a keyless oEmbed fallback;
- MIT-licensed, Python, zero runtime dependencies, 30 hermetic tests.

I ran it against my own listening: a live YouTube Music beat resolves to the correct artist/track and dry-runs a scrobble with a machine-readable reason (screenshot in the README).

The point isn’t the code — it’s to show this feature is small and well-bounded, and that the interesting 90% (parsing, classification, policy, radio handling) is exactly the piece Last.fm could own centrally instead of every user reinventing it in extension settings.

So my ask is still the same two items: (1) treat “first-party scrobble client with per-user policy” as a feature request with a real decision — yes, no, or not-now are all fair; and (2) if it’s a no, one sentence of *why* (data quality? ToS? resourcing?) so the community can focus on the right gap.

Happy to answer anything about the repo.

---

## Notes (don’t post these)

- If a Last.fm staff member replies, keep follow-ups under ~150 words and always restate the single ask (a decision + one sentence of why).
- If they ask “why not Web Scrobbler?” — Web Scrobbler puts the policy in each user’s extension settings; this proposal is about who *owns* the policy and the data-quality rules.
- The radio-slice detail (streamid, 5-minute slices) is deliberate: it shows we read the API docs.
- If asked about hosting: GitHub is the public home; the private Forgejo instance is the development source of truth.
- Do not link the private Forgejo URL in any public context.
