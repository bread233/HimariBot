import ast
import math
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import SQLModel, Field, Session
from typing import Optional

ROOT = Path(__file__).parents[1]
DB = ROOT / "maibot_core/common/database"


def load(path, names, scope):
    nodes = [n for n in ast.parse(path.read_text(encoding="utf-8")).body
             if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
    return scope


@pytest.fixture
def store(tmp_path):
    scope = dict(datetime=datetime, timezone=timezone, Optional=Optional, SQLModel=SQLModel, Field=Field)
    # Isolate model metadata from other tests while exercising actual SQLModel fields.
    from sqlalchemy import MetaData
    class Base(SQLModel):
        metadata = MetaData()
    scope["SQLModel"] = Base
    load(DB / "database_model.py", {"HimariBotAffinity"}, scope)
    engine = create_engine("sqlite:///" + str(tmp_path / "affinity.db"))
    Base.metadata.create_all(engine)
    @contextmanager
    def session():
        with Session(engine) as s:
            yield s
            s.commit()
    scope.update(get_db_session=session, text=text, insert=insert)
    load(DB / "affinity_store.py", {"effective_score", "apply_score", "lock_affinity_write", "get_or_create_affinity", "change_affinity"}, scope)
    yield scope, engine
    engine.dispose()


@pytest.mark.parametrize("score,hours,expected", [(99,24,99),(100,24,100),(150,24,125),(150,48,112.5),(110,168,100),(150,-1,150)])
def test_decay(store, score, hours, expected):
    s,_ = store
    now = datetime.now(timezone.utc)
    r = s["HimariBotAffinity"](qq_id="1", affinity_score=score, affinity_decay_at=now)
    assert s["effective_score"](r, now+timedelta(hours=hours)) == pytest.approx(expected)


def test_persistent_read_and_concurrency(store):
    s,engine = store
    s["get_or_create_affinity"]("1")
    with engine.begin() as c:
        c.execute(text("UPDATE himaribot_affinity SET affinity_score=150, affinity_decay_at=:t WHERE qq_id='1'"), {"t":datetime.now(timezone.utc)-timedelta(days=1)})
    assert s["get_or_create_affinity"]("1").affinity_score == pytest.approx(125, abs=.001)
    with engine.connect() as c:
        assert c.execute(text("SELECT affinity_score FROM himaribot_affinity")).scalar() == 150
    s["change_affinity"]("1",-25)
    assert s["get_or_create_affinity"]("1").affinity_score == pytest.approx(100, abs=.001)
    s["get_or_create_affinity"]("2")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: s["change_affinity"]("2",1), range(20)))
    r=s["get_or_create_affinity"]("2")
    assert r.affinity_score == 30 and r.interaction_count == 20


@pytest.mark.parametrize("score,delta,expected", [(10,2,3.2),(100,5,.5),(120,2,.1),(150,5,0),(-5,2,10),(-5,-2,-3)])
def test_growth(score,delta,expected):
    f=load(ROOT/"affinity_evaluator.py", {"_affinity_adjustment"}, {"math":math})["_affinity_adjustment"]
    assert f(score,delta,1) == pytest.approx(expected)
    assert 100 < 99.9+f(99.9,5,1) < 100.5


def test_migration_preserves_rows(tmp_path):
    engine=create_engine("sqlite:///"+str(tmp_path/"old.db"))
    class Inspector:
        def table_exists(self,c,t):
            return bool(c.execute(text("SELECT 1 FROM sqlite_master WHERE name=:t"),{"t":t}).scalar())
        def get_table_schema(self,c,t):
            cols={r[1] for r in c.exec_driver_sql("PRAGMA table_info(himaribot_affinity)")}
            return SimpleNamespace(has_column=lambda name:name in cols)
    migrate=load(DB/"migrations/v16_to_v17.py", {"migrate_v16_to_v17"}, {"MigrationExecutionContext":object,"SQLiteSchemaInspector":Inspector})["migrate_v16_to_v17"]
    with engine.begin() as c:
        c.exec_driver_sql("CREATE TABLE himaribot_affinity (qq_id TEXT PRIMARY KEY, affinity_score REAL, interaction_count INTEGER)")
        c.exec_driver_sql("INSERT INTO himaribot_affinity VALUES ('1',100,138),('2',84.2161,69)")
        migrate(SimpleNamespace(connection=c))
        migrate(SimpleNamespace(connection=c))
        assert c.exec_driver_sql("SELECT * FROM himaribot_affinity ORDER BY qq_id").fetchall()==[("1",100,138,None),("2",84.2161,69,None)]
    engine.dispose()
