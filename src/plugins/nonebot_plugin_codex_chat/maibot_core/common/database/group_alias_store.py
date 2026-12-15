"""Confirmed group aliases. Callers must verify membership and confirmation."""
import unicodedata
from datetime import datetime, timezone

from sqlalchemy.dialects.sqlite import insert
from sqlmodel import select

from src.common.database.database import get_db_session
from src.common.database.database_model import PersonGroupAlias, PersonInfo


def _required(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Nonempty string required")
    return value.strip()


def _normalize(alias: str) -> str:
    return _required(unicodedata.normalize("NFKC", _required(alias)).casefold())


def _scope(platform, bot_self_id, group_id):
    return dict(platform=_required(platform), bot_self_id=_required(bot_self_id),
                group_id=_required(group_id))


def _query(scope, **filters):
    return select(PersonGroupAlias).filter_by(**scope, **filters)


def confirm_group_alias(platform, bot_self_id, group_id, alias, person_id, *,
                        source, confirmed_by, source_message_id):
    scope = _scope(platform, bot_self_id, group_id)
    key = dict(**scope, normalized_alias=_normalize(alias), person_id=_required(person_id))
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        person = session.exec(select(PersonInfo).where(PersonInfo.person_id == person_id)).first()
        if person is None or person.platform != scope["platform"]:
            raise ValueError("Unknown person or platform mismatch")
        values = dict(alias=_required(alias), source=_required(source),
                      confirmed_by=_required(confirmed_by),
                      source_message_id=_required(source_message_id), confirmed_at=now)
        stmt = insert(PersonGroupAlias).values(**key, **values, created_at=now)
        session.execute(stmt.on_conflict_do_update(index_elements=list(key), set_=values))


def confirm_member(platform, bot_self_id, group_id, member, aliases, *, source, confirmed_by, source_message_id):
    """Create a missing member identity and its confirmed aliases in one transaction."""
    from src.person_info.person_info import get_person_id

    scope = _scope(platform, bot_self_id, group_id)
    qq = _required(str(member["user_id"]))
    now = datetime.now(timezone.utc)
    with get_db_session() as session:
        people = session.exec(select(PersonInfo).filter_by(platform=platform, user_id=qq)).all()
        if len(people) > 1:
            raise ValueError("Ambiguous person identity")
        if people:
            person_id = people[0].person_id
        else:
            person_id = get_person_id(platform, qq)
            session.add(PersonInfo(person_id=person_id, platform=platform, user_id=qq,
                                   user_nickname=member.get("nickname") or qq))
            session.flush()
        for alias in dict.fromkeys(aliases):
            if not alias or not alias.strip():
                continue
            key = dict(**scope, normalized_alias=_normalize(alias), person_id=person_id)
            values = dict(alias=alias.strip(), source=_required(source), confirmed_by=_required(confirmed_by),
                          source_message_id=_required(source_message_id), confirmed_at=now)
            stmt = insert(PersonGroupAlias).values(**key, **values, created_at=now)
            if source in {"social_self", "social_explicit_at"}:
                session.execute(stmt.on_conflict_do_nothing(index_elements=list(key)))
            else:
                session.execute(stmt.on_conflict_do_update(index_elements=list(key), set_=values))
        return person_id


def resolve_group_alias(platform, bot_self_id, group_id, alias):
    scope = _scope(platform, bot_self_id, group_id)
    with get_db_session(auto_commit=False) as session:
        stmt = (_query(scope, normalized_alias=_normalize(alias))
                .join(PersonInfo, PersonInfo.person_id == PersonGroupAlias.person_id)
                .where(PersonInfo.platform == scope["platform"])
                .order_by(PersonGroupAlias.person_id))
        candidates = [dict(person_id=row.person_id, alias=row.alias,
                           user_id=person.user_id, user_nickname=person.user_nickname,
                           group_cardname=person.group_cardname)
                      for row, person in session.execute(stmt.add_columns(PersonInfo)).all()]
    return dict(status="unique" if len(candidates) == 1 else
                "ambiguous" if candidates else "not_found", candidates=candidates)


def touch_group_alias(platform, bot_self_id, group_id, alias, person_id):
    with get_db_session() as session:
        row = session.exec(_query(_scope(platform, bot_self_id, group_id),
                                  normalized_alias=_normalize(alias), person_id=person_id)).first()
        if row is None:
            return False
        row.last_used_at = datetime.now(timezone.utc)
        return True


def sender_aliases(platform, bot_self_id, group_id, user_id):
    """Only expose names belonging to the current sender in this group."""
    scope = _scope(platform, bot_self_id, group_id)
    with get_db_session(auto_commit=False) as session:
        stmt = (_query(scope).join(PersonInfo, PersonInfo.person_id == PersonGroupAlias.person_id)
                .where(PersonInfo.platform == platform, PersonInfo.user_id == user_id)
                .order_by(PersonGroupAlias.confirmed_at.desc(), PersonGroupAlias.id.desc()).limit(5))
        return [row.alias[:64] for row in session.exec(stmt).all()]


def list_person_aliases(platform, bot_self_id, group_id, person_id):
    with get_db_session(auto_commit=False) as session:
        rows = session.exec(_query(_scope(platform, bot_self_id, group_id),
                                   person_id=person_id).order_by(PersonGroupAlias.id)).all()
        return [row.model_dump() for row in rows]


def remove_group_alias(platform, bot_self_id, group_id, alias, person_id):
    with get_db_session() as session:
        row = session.exec(_query(_scope(platform, bot_self_id, group_id),
                                  normalized_alias=_normalize(alias), person_id=person_id)).first()
        if row is None:
            return False
        session.delete(row)
        return True
