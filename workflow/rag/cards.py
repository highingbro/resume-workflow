"""经历库（§11）：事实卡片的读写。只在本机用，云端角色只能读 id、skills 和向量，读不到正文。

首次从 local/experience_cards.yaml 导入，之后以数据库为准，在界面的「经历库」页增删改：
    python -m workflow.rag.cards import               只加数据库里没有的卡片
    python -m workflow.rag.cards import --overwrite   用文件内容覆盖同编号的卡片

kind 为 skills 的卡片只列技能名（简历技能栏里有、但没有对应经历的）：参与技能匹配，
不算向量，免得一串技能名和什么 JD 都有点像。
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import psycopg
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from workflow import config
from workflow.extract.rules import load_taxonomy
from workflow.rag import embed

CARDS_PATH = config.LOCAL_DIR / "experience_cards.yaml"
KINDS = ("work", "project", "course", "research", "skills")
SKILLS_ONLY = "skills"


class Card(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=r"^[A-Z]\d{2,3}$")
    kind: str
    title: str = Field(min_length=1)
    org: str | None = None
    period: str | None = None
    statement: str = Field(min_length=1)
    skills: list[str] = []

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        if value not in KINDS:
            raise ValueError(f"kind 只能是 {'、'.join(KINDS)}")
        return value

    @field_validator("statement")
    @classmethod
    def _one_line(cls, value: str) -> str:
        return " ".join(value.split())

    @field_validator("skills")
    @classmethod
    def _known_skills(cls, value: list[str]) -> list[str]:
        """不用标准名，和 JD 里找出的技能就对不上。"""
        unknown = [s for s in value if s not in load_taxonomy().technical]
        if unknown:
            raise ValueError(f"词表里没有：{'、'.join(unknown)}")
        return list(dict.fromkeys(value))

    @property
    def embedding_text(self) -> str:
        return f"{self.title}. {self.statement}"

    @property
    def content_hash(self) -> str:
        """只看影响向量的内容和模型：改机构名、技能标签不用重算向量。"""
        kind = SKILLS_ONLY if self.kind == SKILLS_ONLY else ""
        return hashlib.sha256(f"{config.EMBED_MODEL}\n{kind}\n{self.embedding_text}".encode()).hexdigest()


def load_all(conn: psycopg.Connection) -> list[Card]:
    rows = conn.execute("select id, kind, title, org, period, statement, skills from experience_items order by id")
    return [Card.model_construct(**dict(zip(Card.model_fields, row))) for row in rows]


def save(conn: psycopg.Connection, cards: list[Card]) -> int:
    """新增或更新，返回重算了向量的张数。"""
    known = dict(conn.execute("select id, content_hash from experience_items").fetchall())
    changed = [c for c in cards if known.get(c.id) != c.content_hash]
    to_embed = [c for c in changed if c.kind != SKILLS_ONLY]
    vectors = dict(zip((c.id for c in to_embed), map(embed.to_pg, embed.embed([c.embedding_text for c in to_embed]))))
    changed_ids = {c.id for c in changed}
    with conn.transaction():
        for card in cards:
            conn.execute(
                "insert into experience_items (id, kind, title, org, period, statement, skills, embedding, content_hash) "
                "values (%(id)s, %(kind)s, %(title)s, %(org)s, %(period)s, %(statement)s, %(skills)s, %(vector)s, %(hash)s) "
                "on conflict (id) do update set kind = excluded.kind, title = excluded.title, org = excluded.org, "
                "period = excluded.period, statement = excluded.statement, skills = excluded.skills, "
                "embedding = case when %(changed)s then excluded.embedding else experience_items.embedding end, "
                "content_hash = excluded.content_hash, updated_at = now()",
                {**card.model_dump(), "vector": vectors.get(card.id), "hash": card.content_hash,
                 "changed": card.id in changed_ids})
    return len(to_embed)


def delete(conn: psycopg.Connection, card_id: str) -> None:
    conn.execute("delete from experience_items where id = %s", (card_id,))


def next_id(cards: list[Card]) -> str:
    numbers = [int(c.id[1:]) for c in cards if c.id.startswith("F")]
    return f"F{max(numbers, default=0) + 1:02d}"


def import_file(conn: psycopg.Connection, path: Path = CARDS_PATH, overwrite: bool = False) -> tuple[int, int]:
    """返回 (写入的张数, 因为已存在而跳过的张数)。"""
    cards = [Card.model_validate(item) for item in yaml.safe_load(path.read_text(encoding="utf-8"))]
    existing = {row[0] for row in conn.execute("select id from experience_items")}
    chosen = cards if overwrite else [c for c in cards if c.id not in existing]
    save(conn, chosen)
    return len(chosen), len(cards) - len(chosen)


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv

    from workflow import db

    if argv[1:2] != ["import"] or set(argv[2:]) - {"--overwrite"}:
        print(__doc__)
        return 1
    load_dotenv(config.BASE_DIR / ".env")
    with db.connect() as conn:
        written, skipped = import_file(conn, overwrite="--overwrite" in argv)
    print(f"写入 {written} 张卡片，跳过已有的 {skipped} 张")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
