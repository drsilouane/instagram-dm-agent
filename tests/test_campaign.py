import asyncio
import dataclasses
from datetime import date, datetime

import yaml

from app.campaign import ALGIERS
from app.instagram import IncomingComment, parse_comments
from app.knowledge import load_knowledge
from tests.test_agent import FakeBrain, FakeInstagram, decision, make_agent, msg

KNOWLEDGE = load_knowledge("knowledge")
CAMPAIGN = KNOWLEDGE.campaign
DURING = datetime(2026, 12, 30, 12, tzinfo=ALGIERS)
SOURCE = "tests/speak_medicine_source.yaml"  # the keywords as written in the academy's document


def always_on_knowledge():
    """The real keywords, with dates that cover any day the tests run."""
    campaign = dataclasses.replace(CAMPAIGN, start=date(2000, 1, 1), end=date(2100, 1, 1))
    return dataclasses.replace(KNOWLEDGE, campaign=campaign)


class CommentInstagram(FakeInstagram):
    def __init__(self):
        super().__init__()
        self.comment_replies: list[tuple[str, str]] = []
        self.private: list[tuple[str, str]] = []

    async def reply_to_comment(self, comment_id, text):
        self.comment_replies.append((comment_id, text))
        return "reply-1"

    async def private_reply(self, comment_id, text):
        self.private.append((comment_id, text))
        return f"pm-{len(self.private)}"


def agent_with_campaign(brain_decision=None):
    brain = FakeBrain(brain_decision)
    brain.knowledge = always_on_knowledge()
    agent = make_agent(brain)
    agent.instagram = CommentInstagram()
    return agent


def test_texts_are_exactly_the_documents():
    source = yaml.safe_load(open(SOURCE, encoding="utf-8"))
    assert set(source) <= set(CAMPAIGN.keywords)  # the Speak Medicine keywords, as written
    for name, expected in source.items():
        kw = CAMPAIGN.keywords[name]
        assert kw.dm_reply == expected["dm_reply"]
        assert kw.comment_reply == expected["comment_reply"]
        assert kw.link == expected["link"] and kw.link in kw.dm_reply


def test_dates():
    assert CAMPAIGN.start == date(2026, 12, 25) and CAMPAIGN.end == date(2027, 1, 21)
    assert CAMPAIGN.match("MED", DURING)
    assert not CAMPAIGN.match("MED", datetime(2026, 12, 24, 23, tzinfo=ALGIERS))
    assert CAMPAIGN.match("MED", datetime(2027, 1, 21, 23, tzinfo=ALGIERS))
    assert not CAMPAIGN.match("MED", datetime(2027, 1, 22, 0, 30, tzinfo=ALGIERS))


def names(text):
    return [k.name for k in CAMPAIGN.match(text, DURING)]


def test_matching_case_emoji_typos_and_extra_words():
    assert names("SYMPTOMS") == ["SYMPTOMS"]
    assert names("symptoms 🙏🙏") == ["SYMPTOMS"]
    assert names("SYMPTOM") == names("SYMTOMS") == ["SYMPTOMS"]
    assert names("pronounciation") == names("Pronunciation please") == ["PRONOUNCE"]
    assert names("Med") == names("MED please") == ["MED"]
    assert names("Salam nheb MED stp 💙") == ["MED"]  # longer message: keyword in capitals
    assert names("DENTAL PHARMA") == ["DENTAL", "PHARMA"]
    assert names("ENGLISH 🔥") == ["ENGLISH"]


def test_ordinary_words_are_not_keywords():
    assert names("I am a med student, how much is the course?") == []
    assert names("mental health") == []  # not DENTAL
    assert names("Speak Medicine 🔥") == []  # the series name
    assert names("great video thanks") == []
    assert names("برافو") == []


def test_dm_keyword_gets_exact_text_without_claude_then_link_again():
    async def run():
        agent = agent_with_campaign()
        agent.handle(msg("symptoms 🙏", "m1"))
        await agent.drain()
        agent.handle(msg("SYMPTOMS", "m2"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert agent.brain.calls == []
    first, second = agent.instagram.sent
    assert first == ("u1", CAMPAIGN.keywords["SYMPTOMS"].dm_reply)
    assert second == ("u1", f"هاهو الرابط مرة خرى 💙 {CAMPAIGN.keywords['SYMPTOMS'].link}")


def test_claude_can_pick_a_resource_described_in_words():
    d = decision(reply="", language="dz")
    d.campaign_keyword = "PRONOUNCE"

    async def run():
        agent = agent_with_campaign(d)
        agent.handle(msg("salam, rani nheb dak le guide ta3 la prononciation li f reel", "m1"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert len(agent.brain.calls) == 1
    assert agent.instagram.sent == [("u1", CAMPAIGN.keywords["PRONOUNCE"].dm_reply)]


def test_keyword_plus_question_sends_resource_and_answer():
    async def run():
        agent = agent_with_campaign(decision(reply="راح يجاوبك فريق SIHA في أقرب وقت", handoff=True,
                                             category="unknown", reason="price question"))
        agent.handle(msg("MED", "m1"))
        agent.handle(msg("w chhal prix ta3 course?", "m2"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    texts = [t for _, t in agent.instagram.sent]
    assert texts == [CAMPAIGN.keywords["MED"].dm_reply, "راح يجاوبك فريق SIHA في أقرب وقت"]
    assert agent.store.is_paused("u1")


def test_comment_gets_public_reply_then_dm_once():
    async def run():
        agent = agent_with_campaign()
        c = IncomingComment("c1", "u9", "doc", "WARD 👏", "media1")
        agent.handle_comment(c)
        agent.handle_comment(c)  # duplicate delivery
        await agent.drain()
        agent.handle_comment(IncomingComment("c2", "u9", "doc", "ward", "media1"))
        agent.handle_comment(IncomingComment("c3", "u7", "x", "nice video", "media1"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    ward = CAMPAIGN.keywords["WARD"]
    assert agent.instagram.comment_replies == [("c1", ward.comment_reply), ("c2", ward.comment_reply)]
    assert agent.instagram.private == [("c1", ward.dm_reply), ("c2", CAMPAIGN.again(ward))]
    assert agent.brain.calls == []
    assert agent.store.stats()["keywords_sent"] == {"WARD": 2}


def test_echo_of_keyword_dm_is_not_a_human():
    async def run():
        agent = agent_with_campaign()
        agent.handle(msg(CAMPAIGN.keywords["CASE"].dm_reply, "echo-1", user="u5", echo=True))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert not agent.store.is_paused("u5")


def test_parse_comments_skips_our_own_replies():
    payload = {
        "object": "instagram",
        "entry": [{
            "id": "17841465151310466",
            "changes": [
                {"field": "comments", "value": {"id": "c1", "text": "MED", "from": {"id": "u1", "username": "a"},
                                                "media": {"id": "m1"}}},
                {"field": "comments", "value": {"id": "c2", "text": "بعثنالك في الـ DM 💙 شوف الرسائل",
                                                "from": {"id": "17841465151310466", "username": "sihaacademy"},
                                                "media": {"id": "m1"}}},
                {"field": "mentions", "value": {"comment_id": "c3"}},
            ],
        }],
    }
    assert [c.comment_id for c in parse_comments(payload)] == ["c1"]


def test_prompt_and_schema_know_the_keywords():
    from app.brain import Brain
    brain = Brain(client=None, model="m", effort="medium", knowledge=KNOWLEDGE)
    assert brain._schema["properties"]["campaign_keyword"]["enum"][:3] == ["none", "SYMPTOMS", "PRONOUNCE"]
    prompt = brain.system_prompt()
    assert "خلاص" in prompt and "باطل" in prompt
    assert "راح يجاوبك فريق SIHA في أقرب وقت" in prompt


def test_stop_words_only_count_alone():
    from app.campaign import is_stop_request
    assert is_stop_request("STOP")
    assert is_stop_request("stop!")
    assert is_stop_request("arrête 🙏")
    assert is_stop_request("Non, merci 🙏")
    assert is_stop_request("لا شكراً")
    assert is_stop_request("no thank you!")
    assert not is_stop_request("merci")  # thanks, not a refusal
    assert not is_stop_request("non merci, mais combien coûte le cours ?")
    assert not is_stop_request("stop, combien coûte le cours ?")
    assert not is_stop_request("I want to stop my English course")


def test_stop_pauses_and_confirms_once_without_claude():
    async def run():
        agent = agent_with_campaign()
        agent.handle(msg("STOP", "s1", user="u8"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert agent.brain.calls == []
    assert agent.store.is_paused("u8")
    assert len(agent.instagram.sent) == 1 and agent.instagram.sent[0][0] == "u8"


def test_webinar_keyword_limits():
    from app.campaign import ALGIERS as TZ
    before = datetime(2027, 1, 1, 12, tzinfo=TZ)
    after = datetime(2027, 1, 3, 9, tzinfo=TZ)
    # DM works until the webinar, in any case, Arabic spelling too
    assert [k.name for k in CAMPAIGN.match("linkedin", before)] == ["LINKEDIN"]
    assert [k.name for k in CAMPAIGN.match("لينكدين", before)] == ["LINKEDIN"]
    assert CAMPAIGN.match("linkedin", after) == []
    # comments on the webinar keyword are off until the post is set
    assert CAMPAIGN.match("LinkedIn", before, media_id="any-post") == []
    # other keywords still work on any post
    assert [k.name for k in CAMPAIGN.match("MED", before, media_id="any-post")] == ["MED"]


def test_webinar_comments_on_listed_post_only():
    from dataclasses import replace
    from app.campaign import Campaign
    kw = replace(CAMPAIGN.keywords["LINKEDIN"], comments="listed", media_ids=("post-9",))
    campaign = replace(CAMPAIGN, keywords={**CAMPAIGN.keywords, "LINKEDIN": kw})
    before = datetime(2027, 1, 1, 12, tzinfo=ALGIERS)
    assert [k.name for k in campaign.match("linkedin", before, media_id="post-9")] == ["LINKEDIN"]
    assert campaign.match("linkedin", before, media_id="other") == []


class BackfillInstagram(CommentInstagram):
    def __init__(self, comments):
        super().__init__()
        self._comments = comments

    async def list_comments(self, media_id):
        return self._comments


def _comment(cid, user, text, days_ago=1):
    from datetime import timedelta
    stamp = (datetime.now(ALGIERS) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S%z")
    return {"id": cid, "text": text, "timestamp": stamp, "from": {"id": user, "username": "x"}}


def test_catch_up_dry_run_then_send_once():
    comments = [
        _comment("c1", "a1", "WARD please"),
        _comment("c2", "a2", "ward"),
        _comment("c3", "a3", "nice video"),  # not a keyword
        _comment("c4", "a4", "WARD", days_ago=9),  # too old for a private reply
    ]
    agent = agent_with_campaign()
    agent.instagram = BackfillInstagram(comments)
    async def run():
        dry = await agent.backfill_comments("post-x", dry_run=True)
        assert dry["would_message"] == 2 and dry["too_old"] == 1
        assert agent.instagram.private == []  # nothing sent on a dry run
        real = await agent.backfill_comments("post-x", dry_run=False)
        again = await agent.backfill_comments("post-x", dry_run=False)
        return real, again
    real, again = asyncio.run(run())
    assert real["messaged"] == 2
    assert [c for c, _ in agent.instagram.private] == ["c1", "c2"]
    assert agent.instagram.comment_replies[0][1] == CAMPAIGN.keywords["WARD"].comment_reply
    assert again["messaged"] == 0  # a second run sends nothing
