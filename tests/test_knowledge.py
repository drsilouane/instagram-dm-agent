import shutil

import pytest

from app.brain import Brain, decision_schema
from app.knowledge import KnowledgeError, load_knowledge


def test_real_knowledge_loads_with_the_academy_prices():
    k = load_knowledge("knowledge")
    prices = {c["id"]: c.get("price_da") for c in k.courses}
    assert prices["medical_english_mastery"] == 12000
    assert prices["dental_english_mastery"] == 9900
    assert prices["pharmaceutical_english_essentials"] == 8900
    assert prices["vip_coaching"] == 8900
    assert prices["healthcare_sign_language"] == "to_confirm"
    # Nothing is claimed as CPD-accredited until the team confirms it.
    assert all(c["cpd_status"] != "confirmed" for c in k.courses)
    assert k.promotions[0]["course"] == "medical_english_mastery" and "6,000 DA" in k.promotions[0]["offer"]
    assert k.academy["registration_link"] == "https://siha-academy.com"


def test_system_prompt_contains_every_file_and_is_stable():
    k = load_knowledge("knowledge")
    brain = Brain(client=None, model="m", effort="medium", knowledge=k)
    prompt = brain.system_prompt()
    for marker in ("12000", "learnwithsiha@gmail.com", "Darija", "بكل سرور", "Telegram"):
        assert marker in prompt
    assert prompt == Brain(client=None, model="m", effort="medium", knowledge=k).system_prompt()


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
