# Instagram DM agent for the Academy

An AI assistant that answers your Instagram DMs 24/7, including the surge of messages
your ads bring in. It uses Claude to write each reply from your own knowledge base.

What it does:
- Answers every DM within seconds, day and night, in the customer's language.
- Waits a few seconds when someone sends several short messages in a row, then sends one reply.
- Knows when a person came from an ad, a story reply, or sent a voice note or photo.
- Collects name, phone, email and the program they want, and saves them as leads.
- Hands the conversation to your team when needed (complaint, refund, unknown question,
  "I want to talk to a human") and alerts you on Slack, Make or Zapier.
- Steps back for 12 hours (you can change this) as soon as someone from your team
  replies by hand from the Instagram app, so the bot and a person never talk over each other.
- Never makes up prices or dates: if the answer isn't in your knowledge base, it hands off.

```
Customer DM --> Instagram --> Meta webhook --> this server --> Claude
                                                    |
                                     reply <--------+--> leads DB + alerts to your team
```

---

## Step 1: Prepare the Instagram account (about 15 minutes)

1. In the Instagram app: Settings -> Account type -> switch to a **Professional (Business)** account.
2. Link it to the Academy's Facebook Page (Meta Business Suite -> Settings -> Instagram accounts).
   This is needed for Click-to-Instagram-Direct ads.
3. Instagram app -> Settings -> Messages and story replies -> Message controls / Connected tools ->
   turn on **Allow access to messages**.

## Step 2: Create the Meta app (about 30 minutes)

1. Go to developers.facebook.com -> My Apps -> **Create app** -> type **Business**.
2. Add the **Instagram** product and choose **API setup with Instagram login**.
3. Under "Generate access tokens", add the Academy's Instagram account and generate a token.
   Copy it: that's `IG_ACCESS_TOKEN`. Also copy the account id: `IG_ACCOUNT_ID`.
4. App settings -> Basic (or the Instagram API setup page) -> copy the **App secret**: `IG_APP_SECRET`.
5. Make sure the app has the `instagram_business_basic` and `instagram_business_manage_messages` permissions.

Tokens last 60 days. Refresh them before they expire (Meta documents a refresh endpoint),
or the agent stops replying.

## Step 3: Get a Claude API key (5 minutes)

1. Create an account at platform.claude.com, add billing, and create an API key.
2. That's `ANTHROPIC_API_KEY`.

## Step 4: Write the knowledge base (the most important step)

Open `knowledge_base.md` and replace everything in [brackets]: programs, prices, start dates,
current ad offers, the signup or booking link, FAQs, refund policy, tone. The agent only knows
what is written there. Tip: copy the 20-30 questions you get most often from your current DMs.

## Step 5: Deploy the server so it runs 24/7 (about 30 minutes)

Any host that runs a Docker container or Python works. The simplest options are
**Render** or **Railway**:

1. Put this folder in a GitHub repository (keep `.env` out of it; `.gitignore` already does that).
2. On Render: New -> Web Service -> pick the repo -> it detects the `Dockerfile`.
3. Add the environment variables from `.env.example` (fill in your values).
   Pick any random strings for `IG_VERIFY_TOKEN` and `ADMIN_TOKEN`.
4. Add a **persistent disk** mounted at `/data` and set `DATABASE_PATH=/data/agent.db`,
   so conversations and leads survive restarts.
5. Use a paid plan that never sleeps (free plans go to sleep and miss messages).
6. Deploy. Open `https://YOUR-APP-URL/health`: it should show `{"ok": true}`.

Run **one** instance only: the agent keeps track of conversations in progress in memory.

## Step 6: Connect Instagram to the server

1. In the Meta app -> Instagram -> API setup with Instagram login -> **Configure webhooks**.
2. Callback URL: `https://YOUR-APP-URL/webhook`
3. Verify token: the same value as `IG_VERIFY_TOKEN`. Click **Verify and save**.
4. Subscribe to the **messages** field (also `messaging_referral` if listed, for ad info).
5. Send a DM to the Academy account from another Instagram account. You should get a reply
   within a few seconds.

## Step 7: Go live for the public (App Review)

While the app is in development mode, only people with a role on the app (admins, testers)
get replies. To answer everyone:

1. Switch the app to **Live** mode.
2. Request **Advanced Access** for `instagram_business_manage_messages` via **App Review**.
   You'll need a privacy policy URL and a short screen recording of the agent answering a DM.
3. Complete **Business Verification** if Meta asks for it.

Review usually takes a few days. Test thoroughly in the meantime.

## Step 8: Connect your ads

- Create campaigns with the **Engagement** or **Leads** objective and pick **Messages ->
  Instagram** as the destination (Click-to-Instagram-Direct).
- Add **ice breakers** (preset questions such as "What are the prices?" or "When is the next start date?")
  in the ad's message template so people start with one tap.
- The agent sees that the conversation came from an ad and can follow the offer you
  described in the knowledge base.

## Step 9: Alerts and leads

- Set `NOTIFY_WEBHOOK_URL` to a **Slack incoming webhook** (or a Make/Zapier webhook that
  sends to WhatsApp, email or Google Sheets). You'll get a message for every handoff and new lead.
- See all leads: `GET https://YOUR-APP-URL/admin/leads` with header `Authorization: Bearer <ADMIN_TOKEN>`.
- Give a conversation back to the bot early:
  `POST https://YOUR-APP-URL/admin/resume/<user_id>` with the same header.

## Step 10: Review every week

Read a sample of conversations in the Instagram inbox. Whenever the agent was unsure or wrong,
add the answer to `knowledge_base.md` and redeploy. This is what makes it better over time.

---

## Meta rules built into the agent

- **24-hour window:** automated replies are only allowed within 24 hours of the customer's last
  message. The agent replies in seconds, and it skips anything older.
- **Human takeover:** when your team replies by hand, the agent stops replying in that conversation.
- **Honesty:** if asked, the agent says it is the Academy's AI assistant.

## Settings you can change (environment variables)

| Variable | Default | What it does |
|---|---|---|
| `CLAUDE_MODEL` | `claude-opus-5-5` | Claude model. `claude-sonnet-5-5` is cheaper if volume is very high. |
| `CLAUDE_EFFORT` | `low` | `low` = fastest and cheapest replies; `medium` = more careful. |
| `DEBOUNCE_SECONDS` | `4` | How long to wait for more messages before replying. |
| `HUMAN_PAUSE_HOURS` | `12` | How long the bot stays quiet after a handoff or a human reply. |
| `FALLBACK_REPLY` | "Thanks for your message!..." | Sent if Claude is unavailable; the chat is then handed off. |

## Run it on your computer (for developers)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
cp .env.example .env   # fill it in
set -a && source .env && set +a && uvicorn app.main:app --reload
```

To receive real webhooks locally, expose the port with a tunnel such as ngrok and use
that URL in Step 6.

## Code map

- `app/main.py`: web server (webhook, health, admin endpoints)
- `app/agent.py`: per-conversation logic (bursts, human takeover, handoffs, alerts)
- `app/brain.py`: the Claude prompt and the structured answer (reply, handoff, lead)
- `app/instagram.py`: webhook signature check, event parsing, sending messages
- `app/store.py`: SQLite storage for conversations and leads
- `knowledge_base.md`: everything the agent knows about the Academy
