import json
import sqlite3

from slavik_bot.db import _serialize_steps_json
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.tool_domains import archive_scan, toster_archive as ta
from slavik_bot.tool_domains.archive_find import find
from tests.test_v119_archive_find import _arch
from tests.test_v30_archive_everything import _ctx, _index, _LLM


def test_phrase_literal_repeats_cross_lines_and_speakers(tmp_path):
    arch = _arch(tmp_path/"test.db")
    d = sqlite3.connect(arch.path)
    for i, who, text in [(11,"Кими","сон тут сон тут сон"),(12,"Кими","тут сон"),(13,"Инимег","тут")]:
        d.execute("INSERT INTO utterances VALUES(?,?,?,?,?,?,?,?)",(i,"AAAAAAAAAAA",i+100,i+101,who,"bubble",.9,text))
    d.commit()
    d.close()
    res = find(arch,"сон тут",exact_only=True,show=1)
    assert res["exact_occurrences"]==3 and res["next_offset"]==1
    assert find(arch,"сон тут",exact_only=True,offset=1)["rows"][0]["across_lines"]
    assert find(arch,"Китай Китай",exact_only=True)["total_lines"]==0


async def test_related_without_network_and_two_groups(tmp_path):
    ctx = _ctx(tmp_path,None)
    data = await ta.exec_toster_archive(ctx,dict(action="related",video="https://youtube.com/shorts/AAAAAAAAAAA",t=10))
    assert data["ok"] and data["scanned"]>=2 and data["results"]
    ctx.chat_id = -1003931608844
    assert not (await ta.exec_toster_archive(ctx,dict(action="schema")))["ok"]


async def test_denominator_is_prior_to_role_filter(tmp_path):
    ctx = _ctx(tmp_path,None)
    _index(tmp_path)
    r = await ta.exec_toster_archive(ctx,dict(action="games",speaker="Кими",role="шериф"))
    assert r["found"]==0 and r["role_table"][0]["played"]==1
    assert r["role_table"][0]["black_pct_range"]==[100,100]


def test_scan_has_no_lost_tail():
    row = dict(video_id="v",speaker="Инимег",kind="прямо",fact="да")
    data = dict(games={},task="слова",videos={"v":dict(title="test",date="20261201")},coverage={},
                hits=[dict(row,t=i,quote=str(i)) for i in range(105)])
    off = 0
    hits = []
    while True:
        page = archive_scan.page(data,off)
        hits += [h["quote"] for b in page["results"] for h in b["hits"]]
        off = page.get("next_offset")
        if off is None:
            break
    assert hits == list(map(str,range(105)))


async def test_partial_judge_reports_real_count(tmp_path):
    class Some(_LLM):
        async def decision_evaluate(self, state, questions, **kwargs):
            if getattr(self,"called",False):
                return {"answers":{}}
            self.called=True
            return {"answers":{"d0":{"noul":0.95}}}
    r = await ta.exec_toster_archive(_ctx(tmp_path,Some()),{"action":"search","query":"эль"})
    assert r["checked"]["judged"]==1 < r["checked"]["candidates"]


def test_cut_window_and_replay():
    msgs = [dict(msg_id=i,ts=i+1,sender_id=33,text="ы"*1500+" финал") for i in range(1,22)]
    r = assemble_chat_messages(static_sys="test",dyn_ctx="",recent_msgs=msgs,sender_name="a",msg_id=21,
        trigger_text=msgs[-1]["text"],window_meta={"window_count":21,"first_msg_id":1,"last_msg_id":21})
    content = r.messages[-1]["content"]
    assert "Фактически" in content and "все 21" not in content and "финал" in content
    x=dict(tool="toster_archive",args_obj={"sql":"select 42"},args="{}",out="x"*3000)
    assert all(i["args_obj"]==x["args_obj"] for i in json.loads(_serialize_steps_json([x]*30)))

async def test_unassigned_short_separate_from_speaker_evidence(tmp_path):
    ctx=_ctx(tmp_path,None)
    (tmp_path/"pending.json").write_text(json.dumps({
        "C"*11:dict(title="Short",stage="detected",upload_date="20261202",words=[[1,"Кими"],[2,"дон"]]),
        "A"*11:dict(title="duplicate",stage="detected",upload_date="20261202",words=[[1,"Кими"]])}))
    data=await ta.exec_toster_archive(ctx,dict(action="pending",query="Кими"))
    assert len(data["catalog"])==data["matches"]==1
    assert "speaker" not in data["rows"][0] and data["rows"][0]["video"]=="C"*11


def test_long_phrase_across_three_captions(tmp_path):
    arch = _arch(tmp_path / "word.db")
    d = sqlite3.connect(arch.path)
    for i, word in enumerate(("ты", "должен", "помнить", "меня"), 45):
        d.execute("INSERT INTO utterances VALUES(?,?,?,?,?,?,?,?)",
                  (i, "AAAAAAAAAAA", i + 100, i + 101, "Кими", "bubble", .9, word))
    d.commit()
    assert "word_counts(" not in arch.schema()["guide"]
    d.execute("CREATE TABLE word_counts(form,n,videos)")
    d.close()
    assert "word_counts(" in arch.schema()["guide"]
    r = find(arch, "ты должен помнить меня", exact_only=True)
    assert r["exact_occurrences"] == 1
    assert r["rows"][0]["line_ids"] == [45, 46, 47, 48]


async def test_pending_scope_does_not_mix_episodes(tmp_path):
    ctx = _ctx(tmp_path, None)
    (tmp_path / "pending.json").write_text(json.dumps({
        "C"*11: dict(title="Short", stage="detected", upload_date="20261202", words=[[1, "Кими"]])}))
    data = await ta.exec_toster_archive(ctx, dict(action="find", video="A"*11, query="Кими"))
    assert data["ok"] and not data.get("pending")


def test_localized_title_search_keeps_old_alias_and_scoping(tmp_path):
    arch = _arch(tmp_path / "localized.db")
    with sqlite3.connect(arch.path) as d:
        d.execute("CREATE TABLE video_titles(video_id,title)")
        d.execute("INSERT INTO video_titles VALUES ('AAAAAAAAAAA','Lord of Chaos')")
        d.execute("UPDATE videos SET title='Лорд Хаоса' WHERE video_id='AAAAAAAAAAA'")
        d.row_factory = sqlite3.Row
        videos = arch._videos(d)
    for q in ("Лорд Хаоса", "Lord of Chaos", "AAAAAAAAAAA"):
        assert arch._filter_videos(videos, q, "", "") == ["AAAAAAAAAAA"]
    assert not arch._filter_videos(videos, "Лорд Chaos", "", "")


def test_asr_joined_name_is_a_hint_only(tmp_path):
    arch = _arch(tmp_path / "joined.db")
    with sqlite3.connect(arch.path) as d:
        d.execute("INSERT INTO utterances VALUES(75,'AAAAAAAAAAA',102,103,'Гемини','bubble',.9,'Асекуран?')")
        d.execute("INSERT INTO utterances VALUES(76,'AAAAAAAAAAA',109,111,'Гемини','bubble',.9,'Ася Куран!')")
    r = find(arch, "Ася Куран")
    assert any(x["form"] == "асекуран" and x["kind"] == "glued" for x in r["forms_found"])
    assert not next(x for x in r["rows"] if x["id"] == 75)["exact"]
    assert all(x["id"] != 75 for x in find(arch, "Ася Куран", exact_only=True)["rows"])


async def test_catalogs_report_unused_text_without_guessing_filters(tmp_path):
    ctx = _ctx(tmp_path, None)
    _index(tmp_path)
    for action in ("games", "videos"):
        base = await ta.exec_toster_archive(ctx, dict(action=action))
        r = await ta.exec_toster_archive(ctx, dict(action=action, query="первый сезон", queries=["победы"]))
        assert r["ok"] and r["ignored"] == ["query", "queries"]
        assert r[action] == base[action] and r[action] and "ignored" not in base
        assert r["applied"]["date_from"] == r["applied"]["date_to"] == ""
    r = await ta.exec_toster_archive(ctx, dict(action="games", speaker=" Кими ", role="мафия", date_from="2020"))
    assert r["applied"]["speaker"] == "Кими" and r["applied"]["role"] == "мафия"
    assert r["applied"]["date_from"] == "2020" and r["found"] == 1
