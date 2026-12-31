"""「记住这一页」：记什么、不记什么，怎么写进 profile.yaml。资料是虚构的。"""

import numpy as np
import pytest
import yaml

from workflow.apply import private, remembered
from workflow.apply.profile import Profile, ProfileError
from workflow.rag import embed

PROFILE = """# 我写的说明
profile:
  first_name: Jordan      # 名
preset:
  work_auth: "Yes"
  custom: {}
"""


@pytest.fixture
def path(tmp_path):
    file = tmp_path / "profile.yaml"
    file.write_text(PROFILE, encoding="utf-8")
    return file


def f(label, kind="select", field_id="q--1"):
    return {"field_id": field_id, "label": label, "type": kind, "options": [], "multi": False, "required": True}


def save(path, *pairs, company="Acme"):
    fields = [f(label, *rest, field_id=f"q--{n}") for n, (label, _, *rest) in enumerate(pairs)]
    return remembered.save(fields, {f"q--{n}": value for n, (_, value, *_) in enumerate(pairs)}, company, path)


def items(path):
    return remembered.load(Profile.load(path))


def test_the_rest_of_the_file_stays_as_it_was(path):
    save(path, ("Can you juggle?", "Yes"))
    text = path.read_text(encoding="utf-8")
    assert text.startswith(PROFILE) and "# 在 Workday 页面上" in text
    assert items(path) == [{"question": "Can you juggle?", "answer": "Yes", "company": "Acme"}]

    path.write_text(text + "\n# 我加的一段\nmine:\n  - 1\n", encoding="utf-8")
    save(path, ("Can you juggle", "No"), ("Favorite: \"color\" #1?", "red # not a comment\nblue"), company="Globex")
    text = path.read_text(encoding="utf-8")
    assert text.startswith(PROFILE) and "# 我加的一段\nmine:\n  - 1" in text and text.count("remembered:") == 1
    assert [(i["question"], i["answer"]) for i in items(path)] == [("Can you juggle", "No"), ("Favorite: \"color\" #1?", "red # not a comment\nblue")]


def test_a_file_that_cannot_be_changed_safely_is_left_alone(path):
    broken = PROFILE + "remembered: [{question: a, answer: b}]\n  \n"
    path.write_text(broken, encoding="utf-8")
    save(path, ("Can you juggle?", "Yes"))
    assert len(items(path)) == 2
    path.write_text(PROFILE + '"remembered": []\n', encoding="utf-8")
    save(path, ("Can you juggle?", "Yes"))
    assert len(items(path)) == 1 and path.read_text(encoding="utf-8").startswith(PROFILE)
    whole = '{"profile": {"first_name": "Jordan"}, "preset": {}}\n'             # 整个写成一行的：接不上去，不硬改
    path.write_text(whole, encoding="utf-8")
    with pytest.raises(ProfileError):
        save(path, ("Can you juggle?", "Yes"))
    assert path.read_text(encoding="utf-8") == whole


@pytest.mark.parametrize("label, value, kind, reason", [
    ("Are you legally authorized to work in the US?", "Yes", "select", "资料里有"),
    ("I understand that any offers of employment may be conditioned upon a screening.", "Yes", "select", "要你自己确认"),
    ("By selecting Yes, I agree to the policy", "Yes", "select", "要你自己确认"), ("Yes, I have read the notice", "Yes", "radio", "要你自己确认"),
    ("Why do you want this job?", "Robots.", "textarea", "开放题"), ("Anything else?", "x" * 301, "textarea", "开放题"),
    ("Have you ever been employed by Acme?", "No", "select", "只适合这家公司"), ("Can you come to our office daily?", "Yes", "select", "只适合这家公司"),
    ("Do you know anyone at Acme? → If yes, who", "Nobody", "text", "只适合这家公司")])
def test_what_is_not_kept(path, label, value, kind, reason):
    assert save(path, (label, value, kind)) == ([], {label: reason})
    assert path.read_text(encoding="utf-8") == PROFILE


@pytest.mark.parametrize("label", ["Are you at least 18 years of age or older?", "Do you have a relative who works for the company for which you are applying?",
                                   "Have you completed your undergraduate or graduate degree?", "For the upcoming school year, which academic year will you be in?"])
def test_the_usual_questions_are_kept(path, label):
    assert save(path, (label, "Yes")) == ([label], {})
    assert remembered.exact(items(path), label + "*", "Globex") == "Yes"


def test_personal_answers_are_private_and_never_matched_by_likeness(path, monkeypatch):
    save(path, ("Are you at least 18 years of age?", "Surely-4471"), ("Shirt size", "Large-2290"))
    profile = Profile.load(path)
    assert private.contains("Surely-4471", profile) and not private.contains("Large-2290", profile)
    monkeypatch.setattr(embed, "embed", lambda texts: np.ones((len(texts), 4)) / 2)                                  # 全都一样像
    assert remembered.similar(items(path), ["Are you under 18?", "T-shirt size", "Size → If other"], "Acme") == ["Large-2290", "Large-2290", None]
    monkeypatch.setattr(embed, "embed", lambda texts: np.eye(4)[:len(texts)])                                          # 全都不像
    assert remembered.similar(items(path), ["T-shirt size"], "Acme") == [None]


def test_answers_edited_by_hand_are_used_and_broken_ones_ignored(path):
    path.write_text(PROFILE + yaml.safe_dump({"remembered": [{"question": "Shirt size?", "answer": "Small"}, {"question": "x"}, "y"]}), encoding="utf-8")
    assert remembered.exact(items(path), "Shirt size", "Acme") == "Small" and len(items(path)) == 1
    assert private.skipped(Profile.load(path)) == ["preset.work_auth"]
