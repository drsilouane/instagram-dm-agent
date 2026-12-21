import asyncio
import shutil
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.brain import ALGIERS, Brain, decision_schema, today_note
from app.knowledge import KnowledgeError, load_knowledge
from app.store import Message


def test_real_knowledge_loads_with_the_academy_prices():
    k = load_knowledge("knowledge")
    prices = {c["id"]: c.get("price_da") for c in k.courses}
    assert prices["medical_english_mastery"] == 12000
    assert prices["dental_english_mastery"] == 9900
    assert prices["pharmaceutical_english_essentials"] == 8900
    assert prices["vip_coaching"] == 8900
    assert prices["healthcare_sign_language"] == "to_confirm"
    # Only courses the team has confirmed are claimed as CPD-accredited.
    assert [c["id"] for c in k.courses if c["cpd_status"] == "confirmed"] == ["medical_english_mastery"]
    offers = {p["course"]: p["offer"] for p in k.promotions}
    assert set(offers) == {"medical_english_mastery", "dental_english_mastery", "pharmaceutical_english_essentials"}
    for course, offer in offers.items():  # each offer is really half of the regular price
        assert f"{prices[course] // 2:,} DA instead of {prices[course]:,} DA" in offer
    assert {p["valid_until"] for p in k.promotions} == {date(2026, 12, 31)}
    assert k.academy["registration_link"] == "https://siha-academy.com"


def test_system_prompt_contains_every_file_and_is_stable():
    k = load_knowledge("knowledge")
    brain = Brain(client=None, model="m", effort="medium", knowledge=k)
    prompt = brain.system_prompt()
    for marker in ("12000", "learnwithsiha@gmail.com", "Darija", "بكل سرور", "Telegram"):
        assert marker in prompt
    assert prompt == Brain(client=None, model="m", effort="medium", knowledge=k).system_prompt()


def test_agent_is_told_todays_date_so_promotions_can_end():
    assert "2027-01-01" in today_note(datetime(2027, 1, 1, tzinfo=ALGIERS))
    sent = {}

    async def create(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(stop_reason="refusal", content=[])

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    brain = Brain(client=client, model="m", effort="medium", knowledge=load_knowledge("knowledge"))
    asyncio.run(brain.decide([Message("user", "Chhal?", 0, "user")]))
    assert [b["text"] for b in sent["system"]] == [
        brain.system_prompt(), today_note(promotions=brain.knowledge.promotions)]
    assert "cache_control" in sent["system"][0]  # shared by all customers, keeps the cost low


def test_days_left_are_counted_for_the_agent():
    offers = load_knowledge("knowledge").promotions
    assert "11 days left" in today_note(datetime(2026, 12, 20, 23, tzinfo=ALGIERS), offers)
    assert "1 day left" in today_note(datetime(2026, 12, 30, tzinfo=ALGIERS), offers)
    assert "LAST day" in today_note(datetime(2026, 12, 31, 12, tzinfo=ALGIERS), offers)
    assert "left" not in today_note(datetime(2027, 1, 1, tzinfo=ALGIERS), offers)


def test_registration_and_payment_details_are_exact():
    text = load_knowledge("knowledge").reference_text()
    for exact in ("https://www.instagram.com/reel/Dg0Sj1vIA-2/", "https://www.instagram.com/reel/Dg4XQIjIFCG/",
                  "انقرونا للتسجيل", "00799999002489189374", "0024891893", "المفتاح: 74",
                  "004 00444 4000245783 38", "Lahreche Khadidja Silouane", "Payoneer"):
        assert exact in text


def test_schema_limits_recommendations_to_real_courses():
    schema = decision_schema(["a", "b"])
    assert schema["properties"]["recommended_courses"]["items"]["enum"] == ["a", "b"]


@pytest.mark.parametrize(
    "file,find,replace,error",
    [
        ("courses.yaml", "price_da: 12000", "price_da: twelve", "price_da"),
        ("courses.yaml", "cpd_status: to_confirm", "cpd_status: yes", "cpd_status"),
        ("recommendations.yaml", "[dental_english_mastery]", "[dental_course]", "unknown course"),
        ("quick_replies.yaml", '  dz: "مرحبا بيك', '  xx: "مرحبا بيك', "welcome"),
        ("courses.yaml", "  - course: medical_english_mastery\n    offer:", "  - course: nope\n    offer:", "unknown course"),
    ],
)
def test_mistakes_in_knowledge_files_give_clear_errors(tmp_path, file, find, replace, error):
    shutil.copytree("knowledge", tmp_path / "k")
    path = tmp_path / "k" / file
    text = path.read_text(encoding="utf-8")
    assert find in text
    path.write_text(text.replace(find, replace, 1), encoding="utf-8")
    with pytest.raises(KnowledgeError, match=error):
        load_knowledge(tmp_path / "k")


def test_each_course_has_its_own_link_and_vip_gives_whatsapp():
    k = load_knowledge("knowledge")
    links = {c["id"]: c["registration_link"] for c in k.courses}
    base = "https://app.siha-academy.com/lms/courses/"
    assert links["medical_english_mastery"] == base + "medical-english"
    assert links["dental_english_mastery"] == base + "dental-english-mastery-program"
    assert links["pharmaceutical_english_essentials"] == base + "medical-english-for-pharmacists"
    text = k.reference_text()
    assert "0774553336" in text and "Unit 10: Professional Pharmacy English" in text


def test_mastery_units_and_detailed_program_link_are_known():
    text = load_knowledge("knowledge").reference_text()
    assert "Unit 3, Talking About the Heart" in text
    assert "medical-english/learn/1-1?studentView=1" in text
