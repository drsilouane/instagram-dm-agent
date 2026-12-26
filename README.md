# Siha Academy: multilingual Instagram AI agent

An AI assistant that answers Siha Academy's Instagram DMs 24/7 in **English, French, Modern
Standard Arabic and Algerian Darija** (including Darija in Latin letters and mixed messages).
It answers questions about the courses, recommends the right course for each profile, explains
registration, payment, certificates and CPD, supports students, and hands over to the team when
a human is needed. It speaks for **the academy**, never for a personal account.

Powered by Claude (Anthropic). The team updates prices, courses, promotions, FAQ and quick
replies by editing simple files in `knowledge/`, without touching the code.

---

## What the team edits: the `knowledge/` folder

| File | What's in it |
|---|---|
| `academy.yaml` | Name, website, platform, email, positioning, registration link |
| `courses.yaml` | Every course: price (DA), what it includes, who it's for, CPD status, link. Also **promotions** and free activities |
| `recommendations.yaml` | Which course to suggest for each profession or goal |
| `policies.md` | Rules for registration, payment, discounts, certificates, CPD and escalation (with the 4-language escalation messages) |
| `faq.md` | How to answer the 82 common questions |
| `quick_replies.yaml` | Ready-made replies in en / fr / ar / dz (welcome, prices, registration, payment, certificate, CPD, student discount, support, speaking group, VIP coaching, human support) |

Rules that keep the agent honest:
- Anything written `to_confirm` (or left out) is treated as unknown: the agent never guesses, and
  hands the question to the team.
- A course is only described as officially CPD-accredited when its `cpd_status` is `confirmed`.
- Links stay empty (`""`) until you have the exact link; the agent never invents one.

After editing, redeploy, or call `POST /admin/reload-knowledge` (see Admin below). Files are
checked when loaded: a typo (for example a price written in words) returns a clear error and the
old knowledge stays active.

### To confirm before going live
Done:
- [x] Registration link: https://siha-academy.com (learning platform: https://app.siha-academy.com)
- [x] CPD: the academy is registered with the CPD Standards Office (Provider #51309); Medical English
      Mastery's accreditation is confirmed, the other courses' is not
- [x] Student offer: Medical English Mastery at 6,000 DA instead of 12,000 DA, limited places,
      until December 31, 2026 (the agent stops offering it after that date)
- [x] Healthcare Sign Language kept hidden (mentioned only if asked, then handed to the team)

Still open (left as `to_confirm`, so the agent hands these questions to the team):
- [ ] Speaking Group price and how to join
- [ ] Saturday webinar schedule (not mentioned until `status: confirmed`)
- [ ] When another course's CPD accreditation is confirmed: set its `cpd_status: confirmed`
- [ ] After December 31, 2026: remove the promotion from `promotions` in `courses.yaml`, and the
      50% offer from `faq.md` and `quick_replies.yaml`
- [ ] Payment methods: kept with the team on purpose (the agent says the team sends them)

---

## How it works

```
Instagram DM -> Meta webhook -> app/main.py -> app/agent.py -> app/brain.py (Claude + knowledge/)
                                                   |
                       reply to Instagram <--------+--> conversation DB, analytics, leads
                                                   +--> handoff alert to the team (Slack/Make/Zapier)
```

| Module | File |
|---|---|
| Instagram integration (signature check, events, sending) | `app/instagram.py` |
| AI conversation engine | `app/brain.py` |
| Knowledge base, FAQ, quick replies (loading + validation) | `app/knowledge.py` + `knowledge/` |
| Language detection | Claude returns the language of each message (`en`, `fr`, `ar`, `dz`) in `app/brain.py` |
| Course recommendation | `knowledge/recommendations.yaml`, applied by Claude; chosen course ids are logged |
| Human escalation | `knowledge/policies.md` + `app/agent.py` (pauses the bot, alerts the team) |
| Conversation history, leads, analytics | `app/store.py` (SQLite) |
| Web server and admin endpoints | `app/main.py` |
| Settings | environment variables, see `.env.example` |

Behaviour built in:
- Replies in seconds; several short messages in a row get one combined reply.
- Knows when a chat came from an ad, a story reply, or contains a voice note or photo.
- Collects name, profession, phone, email and interest as leads, and alerts the team.
- Escalates complaints, refunds, payment checks, missing access, special discounts, unusual
  registrations, accreditation questions, partnerships, instructor questions and anything not in
  the knowledge files, using the escalation message in the person's language.
- When a team member replies by hand in the Instagram app, the agent stays quiet in that chat for
  12 hours (`HUMAN_PAUSE_HOURS`).
- Respects Meta's 24-hour window: it never sends a message more than 24 hours after the person's
  last message, and never sends unprompted messages.
- If Claude is unavailable it sends a short holding message (French + Arabic) and alerts the team.

---

## Setup steps

### 1. Instagram account
Switch the academy's Instagram to a **Professional (Business)** account, link it to the Siha Academy
Facebook Page, and in Instagram settings -> Messages -> Connected tools, turn on
**Allow access to messages**.

### 2. Meta app
1. developers.facebook.com -> Create app (type Business) -> add the **Instagram** product ->
   **API setup with Instagram login**.
2. Add the academy's Instagram account and generate an access token (`IG_ACCESS_TOKEN`); note the
   account id (`IG_ACCOUNT_ID`) and the app secret (`IG_APP_SECRET`).
3. Permissions: `instagram_business_basic` and `instagram_business_manage_messages`.
   Check the current requirements on Meta's developer docs when you create the app; they change.
4. Tokens last 60 days: refresh them before they expire, or the agent stops replying.

### 3. Claude API key
Create a key at platform.claude.com (add billing): `ANTHROPIC_API_KEY`.

### 4. Check the knowledge files
Go through the "To confirm" list above, then test the agent's answers with your key:

```bash
pip install -r requirements-dev.txt
ANTHROPIC_API_KEY=... python -m scripts.try_conversations
ANTHROPIC_API_KEY=... python -m scripts.try_conversations "Salam, chhal Medical English?"
```

It runs the sample messages in `scripts/sample_conversations.yaml` (Darija, French, Arabic,
English) and flags any wrong language or missed handoff. Add the real questions you receive.

### 5. Deploy (runs 24/7)
On **Render** or **Railway**: create a web service from this GitHub repository (it uses the
`Dockerfile`), add the variables from `.env.example`, attach a **persistent disk** at `/data` with
`DATABASE_PATH=/data/agent.db`, choose a plan that never sleeps, and run **one** instance.
Check `https://YOUR-APP/health` shows `{"ok": true}`.

### 6. Connect the webhook
Meta app -> Instagram -> Configure webhooks: callback `https://YOUR-APP/webhook`, verify token =
`IG_VERIFY_TOKEN`, subscribe to **messages** and **comments** (and `messaging_referral` if
offered). Send a test DM from another account.

### 7. App Review (to answer everyone)
In development mode only people with a role on the app get replies. Switch to Live and request
Advanced Access for `instagram_business_manage_messages` and `instagram_business_manage_comments`
(with a Facebook-login token: `instagram_manage_messages` and `instagram_manage_comments`), with a
privacy policy URL and a screen recording of the agent answering. Complete Business Verification if asked.

### 8. Ads, alerts, weekly review
- Click-to-Instagram-Direct ads (Engagement or Leads -> Messages) with ice breakers such as
  "Chhal Medical English?", "Quelle formation pour moi ?", "Do I get a certificate?".
- `NOTIFY_WEBHOOK_URL`: a Slack incoming webhook or a Make/Zapier webhook (e.g. to WhatsApp or
  Google Sheets) for every handoff and new lead.
- Every week, read some conversations and `GET /admin/stats`; add missing answers to `knowledge/`.

---

## Keyword campaign (`knowledge/keywords.yaml`)
Reels ask people to comment or DM a keyword (SYMPTOMS, MED, WARD...) to get a free resource.
- A **comment** with a keyword gets the public `comment_reply` under it, then a DM with `dm_reply`.
- A **DM** with a keyword gets `dm_reply`, sent exactly as written (no AI involved, so the link is
  never changed). A person who already got a resource gets `again_dm` (just the link).
- Matching ignores case, emoji and small typos, and understands the aliases listed (e.g.
  pronounciation -> PRONOUNCE). In a message longer than 3 words, a keyword counts only in CAPITALS,
  so "I'm a med student" does not send the MED guide; Claude still sends the resource when someone
  asks for it in their own words.
- Keywords work only between `start` and `end`. Edit dates, texts or links in the file.
- Comments without a keyword get no automatic reply (quiz answers are left to the team).

## Admin endpoints
All need the header `Authorization: Bearer <ADMIN_TOKEN>`.

| Endpoint | What it does |
|---|---|
| `GET /admin/stats?days=30` | Conversations, AI replies, handoffs by reason, languages, intents, courses recommended, new leads |
| `GET /admin/leads` | All leads (name, profession, phone, email, interest) |
| `GET /admin/quick-replies` | The quick replies in 4 languages |
| `POST /admin/reload-knowledge` | Reload `knowledge/` without restarting |
| `POST /admin/resume/<user_id>` | Give a paused conversation back to the agent |

## Settings (environment variables)

| Variable | Default | What it does |
|---|---|---|
| `CLAUDE_MODEL` | `claude-haiku-5-5` | Claude model. Haiku is the cheapest; Opus is much more expensive |
| `CLAUDE_EFFORT` | `medium` | `low` is faster and cheaper; `medium` gives better Darija and judgement |
| `DEBOUNCE_SECONDS` | `4` | Wait for more messages before replying |
| `HUMAN_PAUSE_HOURS` | `12` | Bot stays quiet after a handoff or a human reply |
| `KNOWLEDGE_DIR` | `knowledge` | Folder with the knowledge files |
| `FALLBACK_REPLY` | French + Arabic holding message | Sent if Claude is unavailable |

Secrets (API key, tokens, app secret) only go in environment variables, never in the repository
(`.env` is git-ignored).

## For developers

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
cp .env.example .env   # fill it in
set -a && source .env && set +a && uvicorn app.main:app --reload
```
