"""Chat-local inputs and evidence validation shared by the two background readers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .engine import VersionConflictError
from .dossiers import RELATION_STATUSES, RELATION_TYPES, make_entity_key, upsert_relation
from .relationships import record_episode_use


@dataclass
class BatchRegistry:
    people: dict[int, list[str]]
    stories: dict[int, dict]
    episodes: dict[int, dict]

    def render(self):
        return json.dumps(
            {
                "people": self.people,
                "stories": list(self.stories.values()),
                "episodes": list(self.episodes.values()),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


# These are extraction schemas for background jobs. No behavioural advice goes into System 1.
BATCH_FORMAT = """
Дополнительные поля JSON (пустой массив при отсутствии подтверждений):
"story_mutations": [{"action":"create|update|merge|resolve|supersede","target_ids":[1],
"expected_versions":{"1":2},"evidence_msg_ids":[123],"statement":"...","kind":"open_loop|storyline",
"subject_user_id":0,"participant_user_ids":[],"salience":7}],
"resolve_unresolved_notes":[{"event_id":1,"note_revision":2,"evidence_msg_ids":[123]}],
"relation_updates":[{"src_uid":1,"dst_uid":2,"rel_type":"friend","status":"mutual","msg_id":123,
"epistemic_stance":"peer_report|observed|self_confirmed|disputed","note":"..."}].
Источники — номера сообщений этого фрагмента. У создания нет целей, у слияния есть версия каждой цели.
Участники сюжета — подтверждённые участники, включая упомянутых в сообщениях.
Статус связи и происхождение сведений о ней независимы.
"""


async def load_registry(engine, cid, authors, *, include_episodes=False):
    bundle = await engine._load_eligible_bundle(cid)
    stories = {}
    for uid in sorted(authors):
        for iid in bundle.stories_by_user.get(uid, ()):
            row = bundle.items[iid]
            story = stories.setdefault(
                iid,
                dict(
                    id=iid, version=row["version_num"], kind=row["kind"], statement=row["statement"], users=[]
                ),
            )
            story["users"].append(uid)
    cur = await engine.ro_conn.execute(
        """SELECT id AS event_id,user_id,summary,note_revision,unresolved_note
        FROM relationship_events WHERE chat_id=? AND status='accepted' AND (unresolved_note!='' OR ?)
        AND user_id IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (cid, include_episodes, json.dumps(sorted(authors))),
    )
    episodes = {row["event_id"]: dict(row) for row in await cur.fetchall()}
    people = {u: [] for u in sorted(authors)}
    directory = await engine.ro_conn.execute(
        """SELECT user_id,display_name,username FROM chat_people_directory
        WHERE chat_id=? AND user_id>0 UNION ALL
        SELECT MIN(user_id),alias_norm,'' FROM entity_aliases WHERE chat_id=? AND user_id>0 AND valid_to IS NULL
        GROUP BY alias_norm HAVING COUNT(DISTINCT user_id)=1 ORDER BY 1,2""",
        (cid, cid),
    )
    for uid, name, username in await directory.fetchall():
        labels = people.setdefault(uid, [])
        for label in (name, username):
            if label and label not in labels:
                labels.append(label)
    return BatchRegistry(people, stories, episodes)


def _evidence(obj, valid):
    ids = obj.get("evidence_msg_ids", obj.get("evidence"))
    if not isinstance(ids, list) or not ids or not all(type(i) is int and i in valid for i in ids):
        raise ValueError("missing or invalid evidence")
    return ids


async def apply_batch(engine, cid, data, registry, valid, epochs, delivered=()):
    counts = dict(story_mutations=0, resolved_open_loops=0, resolved_notes=0, used_episodes=0, rejected=0)
    for key in ("story_mutations", "resolve_open_loops", "resolve_unresolved_notes"):
        entries = data.get(key)
        for obj in entries if isinstance(entries, list) else ():
            try:
                if not isinstance(obj, dict):
                    raise ValueError("unversioned mutation")
                mids = _evidence(obj, valid)
                if key == "resolve_unresolved_notes":
                    eid, revision = obj["event_id"], obj["note_revision"]
                    note = registry.episodes[eid]
                    if not note["unresolved_note"] or note["note_revision"] != revision:
                        raise ValueError("unknown note revision")
                    if not await engine.resolve_relationship_unresolved_note(
                        chat_id=cid, event_id=eid, expected_note_revision=revision, resolved_by_msg_id=mids[0]
                    ):
                        raise ValueError("stale note")
                    counts["resolved_notes"] += 1
                    continue
                action = "resolve" if key == "resolve_open_loops" else obj["action"]
                ids = obj.get("target_ids", [obj.get("id", obj.get("item_id"))] if action != "create" else [])
                versions = obj.get("expected_versions")
                if versions is None:
                    versions = [obj.get("expected_version")] if ids else []
                if isinstance(versions, list):
                    versions = dict(zip(ids, versions, strict=True))
                if not isinstance(versions, dict) or not isinstance(ids, list):
                    raise ValueError("invalid versions")
                versions = {int(i): v for i, v in versions.items()}
                if any(registry.stories[i]["version"] != versions[i] for i in ids):
                    raise ValueError("unknown story version")
                participants = obj.get("participant_user_ids", [])
                subject = obj.get("subject_user_id", 0)
                if (
                    not isinstance(participants, list)
                    or not set(participants) <= registry.people.keys()
                    or (subject and subject not in registry.people)
                ):
                    raise ValueError("unknown participant")
                result = await engine.apply_story_mutation(
                    chat_id=cid,
                    action=action,
                    kind=obj.get("kind", "open_loop"),
                    target_ids=ids,
                    expected_versions=versions,
                    evidence_msg_ids=mids,
                    expected_epochs=epochs,
                    statement=obj.get("statement", ""),
                    participant_user_ids=participants,
                    subject_user_id=subject,
                    salience=obj.get("salience"),
                )
                if result.get("ok"):
                    counts["story_mutations"] += 1
                    counts["resolved_open_loops"] += int(action == "resolve")
            except (ValueError, TypeError, KeyError, PermissionError, VersionConflictError):
                counts["rejected"] += 1

    uses = data.get("used_episode_ids")
    for use in uses if isinstance(uses, list) else ():
        if isinstance(use, dict):
            eid, mid = use.get("event_id"), use.get("bot_msg_id")
        else:
            eid, mid = use, next(iter(delivered)) if len(delivered) == 1 else None
        if type(eid) is int and type(mid) is int and eid in registry.episodes and mid in delivered:
            counts["used_episodes"] += int(await record_episode_use(engine, cid, eid, mid))
    return counts


def verify_relations(data, known, valid_msg_ids, _msg_authors):
    verified = []
    dropped = 0

    def _to_int(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    if not isinstance(data.get("relation_updates"), list):
        return [], 0
    for ru in (data.get("relation_updates") or [])[:3]:
        if not isinstance(ru, dict):
            dropped += 1
            continue
        src_u = _to_int(ru.get("src_uid"))
        dst_u = _to_int(ru.get("dst_uid"))
        dst_l = re.sub(r"\s+", " ", str(ru.get("dst_label") or "")).strip()[:64]
        mid_r = _to_int(ru.get("msg_id"))
        rt_r = str(ru.get("rel_type") or "relation").strip().lower()
        st_r = str(ru.get("status") or "active").strip().lower()
        if rt_r not in RELATION_TYPES or st_r not in RELATION_STATUSES:
            dropped += 1
            continue
        if (
            src_u <= 0
            or src_u not in known
            or (dst_u <= 0 and not dst_l)
            or (dst_u > 0 and dst_u not in known)
            or mid_r <= 0
            or mid_r not in valid_msg_ids
        ):
            dropped += 1
            continue
        real_rel_author = int(_msg_authors.get(mid_r) or 0)
        stance = str(ru.get("epistemic_stance", "peer_report"))
        if (
            stance not in ("observed", "peer_report", "self_confirmed", "disputed")
            or (stance == "self_confirmed" and (not real_rel_author or real_rel_author not in (src_u, dst_u)))
            or (st_r == "vetoed_by_target" and (not real_rel_author or real_rel_author not in (src_u, dst_u)))
        ):
            dropped += 1
            continue
        verified.append(
            {
                "src_uid": src_u,
                "dst_uid": dst_u,
                "dst_label": dst_l,
                "rel_type": rt_r,
                "status": st_r,
                "actor_uid": real_rel_author,
                "epistemic_stance": stance,
                "ship_name": re.sub(r"\s+", " ", str(ru.get("ship_name") or "")).strip()[:64],
                "note": re.sub(r"\s+", " ", str(ru.get("note") or "")).strip()[:200],
                "msg_id": mid_r,
            }
        )

    return verified, dropped


async def save_relations(engine, cid, relations, timestamps, epochs, *, share_scope=""):
    applied = 0
    for rel in relations:
        if rel["msg_id"] not in timestamps:
            continue
        dst = f"u:{rel['dst_uid']}" if rel["dst_uid"] else make_entity_key("oc", name_or_slug=rel["dst_label"])
        result = await upsert_relation(
            engine,
            chat_id=cid,
            src_key=f"u:{rel['src_uid']}",
            dst_key=dst,
            dst_label=rel["dst_label"],
            rel_type=rel["rel_type"],
            status=rel["status"],
            epistemic_stance=rel["epistemic_stance"],
            ship_name=rel["ship_name"],
            note=rel["note"],
            actor_uid=rel["actor_uid"],
            source_msg_id=rel["msg_id"],
            source_ts=timestamps[rel["msg_id"]],
            expected_epochs=epochs,
            share_scope=share_scope,
        )
        applied += int(result.get("ok", False))
    return applied
