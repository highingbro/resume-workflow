# 来源：application-tracker 的 tests/test_match.py（job_refs 部分），commit ecc67de；其余两项是新加的。

from workflow.dedupe.normalize import job_refs, role_core, words


def test_job_refs_are_scoped_to_site():
    assert job_refs("https://boards.greenhouse.io/globex/jobs/4472154009?utm=1") == {"greenhouse.io:4472154009"}
    assert not job_refs("https://example.com/about")


def test_job_refs_cover_uuid_and_workday_ids():
    uuid = "0a1b2c3d-1111-2222-3333-444455556666"
    assert uuid in job_refs(f"https://jobs.ashbyhq.com/acme/{uuid}")
    assert "JR12345" in job_refs("https://acme.wd5.myworkdayjobs.com/Campus/job/Boston/Data-Intern_JR12345")
    assert "boards.greenhouse.io:4001234" not in job_refs("https://acme.com/careers?gh_jid=4001234")
    assert "acme.com:4001234" in job_refs("https://acme.com/careers?gh_jid=4001234")


def test_role_core_drops_season_year_and_ids():
    assert role_core("Data Engineer Intern (Summer 2027) - R12345") == ["data", "engineer", "intern"]
    assert words("AT&T’s C++ / C# Intern") == ["at", "and", "t", "c++", "c#", "intern"]
