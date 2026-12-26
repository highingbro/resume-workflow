"""第 1 阶段元数据过滤（§8）。求职条件是虚构的。"""

import pytest

from workflow import filters
from workflow.settings import JobCriteria
from workflow.sources.base import Posting

CRITERIA = JobCriteria(terms_any=["Summer 2027"], terms_remote_only=["Winter 2027", "Spring 2027"],
                       graduation="2028-03", us_only=True)


def posting(**kw):
    base = dict(source="simplify", platform="greenhouse", external_id="1", company="Acme",
                title="Data Science Intern", url="https://job-boards.greenhouse.io/acme/jobs/1",
                locations=["San Diego, CA"], terms=["Summer 2027"], category="AI/ML/Data", degrees=["Master's"])
    base.update(kw)
    return Posting(**base)


@pytest.mark.parametrize("location, expected", [
    ("San Jose, CA", "us"), ("NYC", "us"), ("SF", "us"), ("United States", "us"), ("Remote in USA", "us"),
    ("Arlington County, Arlington, VA", "us"), ("California", "us"), ("Remote - US", "us"),
    ("Toronto, ON, Canada", "non_us"), ("Toronto, ON", "non_us"), ("London, UK", "non_us"),
    ("Remote in Canada", "non_us"), ("Dubai - United Arab Emirates", "non_us"), ("Singapore", "non_us"),
    ("Remote (Canada)", "non_us"), ("Remote", "unknown"), ("Hybrid", "unknown"),
    ("London", "non_us"), ("FI Tampere", "non_us"), ("Hybrid Paris", "non_us"), ("PL-Warsaw-Lixa C", "non_us"),
    ("Madrid, ESP", "non_us"), ("Auckland, NZ", "non_us"), ("Remote in Slovenia", "non_us"), ("Remote in Holy See (Vatican City State)", "non_us"), ("Europe", "non_us"),
    ("Paris, TX", "us"), ("Berlin, CT", "us"), ("Dublin, Ohio", "us"), ("Jersey City, NJ", "us"), ("Remote, New Jersey", "us"),
    ("Santa Clara", "unknown"), ("Los Angeles - Greater Area", "unknown"), ("London or US", "unknown"), ("Remote - PT", "unknown"),
])
def test_region(location, expected):
    assert filters.region(location) == expected


@pytest.mark.parametrize("kw, reason", [
    ({}, None),
    ({"category": "Hardware"}, "meta:category"),
    ({"category": "Software Engineering"}, None),                     # 同类别的另一种写法
    ({"category": "Data Science, AI & Machine Learning"}, None),
    ({"category": "Brand New Category"}, None),                       # 不认识的类别先保留
    ({"category": None}, None),                                       # 公司接口没有类别
    ({"degrees": ["PhD"]}, "meta:phd_only"),
    ({"degrees": ["Master's", "PhD"]}, None),
    ({"degrees": []}, None),
    ({"title": "Software Engineer, New Grad"}, "meta:not_internship"),
    ({"title": "Software Engineer Intern / New Grad"}, None),          # 两者都写了，信息不明，保留
    ({"title": "Research Scientist - Multiple Teams"}, None),         # 汇总表本身是实习列表
    ({"terms": ["Summer 2026"]}, "meta:term"),
    ({"terms": ["Fall 2027"]}, "meta:term"),
    ({"terms": ["N/A"]}, None),
    ({"terms": []}, None),
    ({"terms": ["Summer 2026", "Summer 2027"]}, None),
    ({"terms": ["Spring 2027"]}, "meta:term_not_remote"),
    ({"terms": ["Spring 2027"], "locations": ["Remote in USA"]}, None),
    ({"terms": ["Spring 2027"], "locations": ["Remote in Canada"]}, "meta:term_not_remote"),
    ({"locations": ["London, UK", "Toronto, ON, Canada"]}, "meta:outside_us"),
    ({"locations": ["London, UK", "NYC"]}, None),
    ({"locations": ["Berlin"]}, "meta:outside_us"),
    ({"locations": ["Berlin", "Austin"]}, None),                      # Austin 没写州，信息不明，保留
    ({"locations": []}, None),
])
def test_meta_reason(kw, reason):
    assert filters.meta_reason(posting(**kw), CRITERIA) == reason


def test_location_filter_can_be_turned_off():
    criteria = CRITERIA.model_copy(update={"us_only": False})
    assert filters.meta_reason(posting(locations=["London, UK"]), criteria) is None
