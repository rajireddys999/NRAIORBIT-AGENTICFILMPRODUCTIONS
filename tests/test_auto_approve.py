"""Auto-approve: one click on a film's page, in any state. From then on its reviews approve themselves, and its cost
check too while the estimate fits under the cap (the row's gates: auto_cost); what waits now is approved and the
run starts. The YouTube upload is never approved for the owner, the cap is never raised, and the two settings there
were before (ask, auto) behave exactly as they did."""

import pytest
import yaml
from test_gates import _fake_film
from test_ui import IAP, client, csv_text, fake_iap, root, rows  # noqa: F401  (the control room's test film)

from nraiorbit.config import AUTO_COST, GATE_POLICIES, approves_gate, approves_itself, load_pipeline_config
from nraiorbit.pipeline import GatePending
from nraiorbit.service import produce, queue
from nraiorbit.ui import films
from nraiorbit.ui.store import Store

quiet = dict(log=lambda *_: None)


# ---------------------------------------------------------------- the rule

def test_the_three_settings_and_what_each_approves_without_the_owner():
    assert GATE_POLICIES == ("ask", "auto", "auto_cost") and AUTO_COST == "auto_cost"
    reviews = [g for g in queue.GATES if g not in ("cost", "publish")]
    for setting, itself, cost in (("ask", False, False), ("auto", True, False), ("auto_cost", True, True),
                                  ("", False, False), (None, False, False), ("AUTO", False, False)):
        assert approves_itself(setting) is itself
        assert all(approves_gate(setting, g) is itself for g in reviews)
        assert approves_gate(setting, "cost") is cost
        assert approves_gate(setting, "publish") is False                       # the upload: never, under any setting
    assert produce.policy_of({"policy": {"gates": "auto_cost"}})["gates"] == "auto"   # the reviews as under auto
    assert produce.policy_of({"policy": {"gates": "auto_cost"}})["cost"] == "auto"
    assert produce.policy_of({}, gates="auto_cost")["cost"] == "auto"
    for setting in ("ask", "auto"):                                              # as they were: no word about the cost
        assert produce.policy_of({"policy": {"gates": setting}}) == {
            "gates": setting, "publish": "none", "deliver_days": 7, "tag": ""}
    assert produce.OWNER_GATES == ("cost", "publish")
    from nraiorbit import tools
    shown = {"policy": {"gates": "ask"}}
    tools._apply_row(shown, {"gates": "auto_cost"})                              # the page reads the row's setting too
    assert shown["policy"]["gates"] == "auto_cost"
    tools._apply_row(shown, {"gates": "whatever"})
    assert shown["policy"]["gates"] == "auto_cost"                               # not a setting: left as it was


# ---------------------------------------------------------------- the runner

def test_auto_cost_runs_through_the_reviews_and_the_cost_and_waits_only_for_the_upload(tmp_path, monkeypatch):
    pipeline, paths, uploads, _json = _fake_film(tmp_path, monkeypatch, "auto_cost")
    said = []
    report = produce.produce(pipeline, log=said.append)
    assert report["state"] == "awaiting:publish" and not uploads               # one run, one stop: the upload
    marker = (paths.reviews / "cost.approved").read_text()
    assert marker.startswith("approved by policy: the estimate fits under the cap\n")
    assert _json.loads(marker.splitlines()[1]) == {"total_usd": 12.5, "video_usd": 10.0, "tts_usd": 2.5, "spent_usd": 0.0}
    assert produce.approved_figure(pipeline, "cost") == 12.5                   # later growth is measured against it
    assert report["steps"]["cost"] == "approved" and "auto-approve setting" in report["steps"]["cost_approved_by"]
    assert any("cost: about $12.50 approved by the film's auto-approve setting" in line for line in said)
    assert all((paths.reviews / f"{g}.approved").exists() for g in ("story", "shots", "render", "pacing", "trailer"))
    assert not (paths.reviews / "cost.pending").exists() and not (paths.reviews / "faces.pending").exists()
    assert not (paths.reviews / "publish.approved").exists()                   # never approved for the owner
    assert (paths.reviews / "publish.pending").exists() and report["policy"]["cost"] == "auto"
    assert produce.produce(pipeline, **quiet)["state"] == "awaiting:publish" and not uploads   # still waiting
    produce.approve(pipeline, "publish", "approved in the control room\n")
    assert produce.produce(pipeline, **quiet)["state"] == "done" and uploads == ["private"]


@pytest.mark.parametrize("block", [
    {"state": "blocked:estimate", "why": "estimate $62.00 + spent $1.00 is over the cap $40.00; raise the cap"},
    {"state": "blocked:no cap", "why": "the paid stages would cost about $12.50 and budget.max_usd is not set"}])
def test_auto_cost_never_approves_a_cost_over_the_cap_or_with_no_cap(tmp_path, monkeypatch, block):
    pipeline, paths, uploads, _json = _fake_film(tmp_path, monkeypatch, "auto_cost")
    monkeypatch.setattr(produce, "cost_gate", lambda p: (dict(block), {"total_usd": 62.0}))
    report = produce.produce(pipeline, **quiet)
    assert report["state"] == block["state"] and report["steps"]["render"] == block["why"]
    assert not (paths.reviews / "cost.approved").exists() and "cost_approved_by" not in report["steps"]
    assert not any(p.name.startswith(("render.", "pacing.")) for p in paths.reviews.iterdir())   # nothing paid for


def test_a_cost_that_grew_is_approved_again_only_while_it_still_fits(tmp_path, monkeypatch):
    pipeline, paths, uploads, _json = _fake_film(tmp_path, monkeypatch, "auto_cost")
    assert produce.produce(pipeline, **quiet)["state"] == "awaiting:publish"
    monkeypatch.setattr(produce, "cost_gate", lambda p: (None, {"total_usd": 30.0, "video_usd": 30.0}))
    assert produce.produce(pipeline, **quiet)["state"] == "awaiting:publish"   # grew, still under the cap: goes on
    assert produce.approved_figure(pipeline, "cost") == 30.0
    over = {"state": "blocked:estimate", "why": "estimate $90.00 + spent $0.00 is over the cap $40.00"}
    monkeypatch.setattr(produce, "cost_gate", lambda p: (over, {"total_usd": 90.0}))
    assert produce.produce(pipeline, **quiet)["state"] == "blocked:estimate"   # grew past the cap: stops
    assert produce.approved_figure(pipeline, "cost") == 30.0                   # and the approval is not stretched


def test_the_cost_asked_again_mid_run_follows_the_same_rule(tmp_path, monkeypatch):
    pipeline, paths, uploads, _json = _fake_film(tmp_path, monkeypatch, "ask")
    monkeypatch.setattr(produce, "cost_gate", lambda p: (None, {"total_usd": 9.0, "video_usd": 9.0}))
    paths.reviews.mkdir(parents=True, exist_ok=True)
    report = {"steps": {}}
    assert produce._cost_again(pipeline, report, "shots planned again") == "awaiting:cost"       # as it always was
    assert (paths.reviews / "cost.pending").exists() and not (paths.reviews / "cost.approved").exists()
    (paths.reviews / "cost.pending").unlink()
    assert produce._cost_again(pipeline, report, "shots planned again", True, lambda *_: None) is None
    assert (paths.reviews / "cost.approved").read_text().startswith(produce.BY_POLICY)
    over = {"state": "blocked:estimate", "why": "over the cap"}
    monkeypatch.setattr(produce, "cost_gate", lambda p: (over, {"total_usd": 99.0}))
    assert produce._cost_again(pipeline, report, "shots planned again", True, lambda *_: None) == "blocked:estimate"


def test_auto_cost_never_approves_the_upload_whatever_raises_it(tmp_path, monkeypatch):
    pipeline, paths, uploads, _json = _fake_film(tmp_path, monkeypatch, "auto_cost")

    def run(until=None):
        if not (paths.reviews / "publish.approved").exists():
            raise GatePending("publish", tmp_path)
    pipeline.run = run
    report = produce.produce(pipeline, **quiet)
    assert report["state"] == "awaiting:publish" and not (paths.reviews / "publish.approved").exists() and not uploads


def test_ask_and_auto_are_exactly_as_they_were(tmp_path, monkeypatch):
    pipeline, paths, uploads, _json = _fake_film(tmp_path / "a", monkeypatch, "auto")
    report = produce.produce(pipeline, **quiet)
    assert report["state"] == "awaiting:cost" and not (paths.reviews / "cost.approved").exists()   # the owner's
    assert "cost" not in report["policy"] and "cost_approved_by" not in report["steps"]
    pipeline, paths, uploads, _json = _fake_film(tmp_path / "b", monkeypatch, "ask")
    assert produce.produce(pipeline, **quiet)["state"] == "awaiting:story"


# ---------------------------------------------------------------- the sheet, the project and a run under way

def _sheet(tmp_path, gates="ask", state="new"):
    st, rf = tmp_path / "stories.csv", tmp_path / "references.csv"
    queue.save(str(st), [{"slug": "rain", "story_uri": str(tmp_path / "rain.md"), "budget_usd": "40", "gates": gates,
                          "publish": "private", "state": state, "note": "", "updated": ""}], queue.STORY_COLUMNS)
    queue.save(str(rf), [], queue.REFERENCE_COLUMNS)
    (tmp_path / "rain.md").write_text("A ferryman and a flood.", encoding="utf-8")
    template = tmp_path / "projects" / "_template"
    template.mkdir(parents=True)
    (template / "pipeline.yaml").write_text("providers: {video: mock}\npolicy: {gates: ask}\n", encoding="utf-8")
    return str(st), str(rf), tmp_path / "projects"


def _set(st, **change):
    sheet = queue.load(st, queue.STORY_COLUMNS)
    sheet[0].update(change)
    queue.save(st, sheet, queue.STORY_COLUMNS)


def test_the_rows_setting_reaches_the_project_and_the_run(tmp_path):
    st, rf, projects = _sheet(tmp_path, gates="auto_cost")
    seen = {}

    def produce_fn(project, bucket):
        seen["policy"] = produce.policy_of(load_pipeline_config(project))
        seen["file"] = yaml.safe_load((project / "pipeline.yaml").read_text())["policy"]["gates"]
        return {"state": "awaiting:publish", "steps": {}}
    queue.tick(st, rf, projects, bucket=None, produce_fn=produce_fn, learn_fn=None, **quiet)
    assert seen["file"] == "auto_cost" and seen["policy"]["gates"] == "auto" and seen["policy"]["cost"] == "auto"
    assert queue.load(st, queue.STORY_COLUMNS)[0]["state"] == "awaiting:publish"      # the upload waits, as ever


@pytest.mark.parametrize("stops_at, switched_to, ends", [
    ("awaiting:scenes", "auto_cost", "approved"),        # a review: goes on at the next tick
    ("awaiting:cost", "auto_cost", "approved"),          # the cost check, under the setting that covers it
    ("awaiting:cost", "auto", "awaiting:cost"),          # the cost check under plain auto: the owner's
    ("awaiting:publish", "auto_cost", "awaiting:publish"),   # the upload: the owner's, always
    ("awaiting:scenes", "ask", "awaiting:scenes"),       # not switched: waits
    ("blocked:FFmpegError", "auto_cost", "blocked:FFmpegError"),   # an error is not an approval
    ("done", "auto_cost", "done")])
def test_a_film_switched_while_its_run_worked_goes_on_at_the_next_tick(tmp_path, stops_at, switched_to, ends):
    st, rf, projects = _sheet(tmp_path, gates="ask")
    said = []

    def produce_fn(project, bucket):
        _set(st, gates=switched_to)                       # the owner presses the button while the run works
        return {"state": stops_at, "steps": {}}
    queue.tick(st, rf, projects, bucket=None, produce_fn=produce_fn, learn_fn=None, log=said.append)
    row = queue.load(st, queue.STORY_COLUMNS)[0]
    assert row["state"] == ends and row["gates"] == switched_to
    if ends == "approved":
        gate = stops_at[9:]
        assert row["note"] == f"{gate} approved by the film's auto-approve setting ({switched_to})"
        assert any(f"{stops_at} approved by its auto-approve setting" in line for line in said)


def test_a_run_that_began_under_the_setting_is_never_approved_twice(tmp_path):
    st, rf, projects = _sheet(tmp_path, gates="auto_cost")
    for stop in ("awaiting:scenes", "awaiting:cost"):     # it already approved all it may: a stop of its own stands
        _set(st, state="new")
        queue.tick(st, rf, projects, bucket=None, learn_fn=None, **quiet,
                   produce_fn=lambda project, bucket, stop=stop: {"state": stop, "steps": {}})
        assert queue.load(st, queue.STORY_COLUMNS)[0]["state"] == stop
    assert queue.switched_to_auto(st, {"slug": "nobody", "gates": "ask"}, "awaiting:scenes") is None
    assert queue.switched_to_auto(str(tmp_path / "missing.csv"), {"slug": "rain", "gates": "ask"}, "awaiting:scenes") is None


# ---------------------------------------------------------------- the control room

def _state(root, **change):  # noqa: F811
    rs = rows(root)
    rs[0].update(change)
    (root / "queue" / "stories.csv").write_text(csv_text(rs, queue.STORY_COLUMNS))


def _press(client, on="1", slug="demo"):  # noqa: F811
    from urllib.parse import unquote
    r = client.post(f"/film/{slug}/auto-approve", data={"on": on}, follow_redirects=False)
    return r.status_code, unquote(r.headers.get("location", ""))


def test_one_click_turns_it_on_approves_what_waits_and_starts_the_run(client, root):  # noqa: F811
    html = client.get("/film/demo").text                                         # the test film waits at first frames
    assert ">Auto-approve from here</button>" in html and 'action="/film/demo/auto-approve"' in html
    assert "The YouTube upload still asks you, and the cap is never raised" in html and "Auto-approve is on" not in html
    status, said = _press(client)
    assert status == 303 and "Auto-approve is on; faces approved; a tick started" in said
    row = rows(root)[0]
    assert row["gates"] == "auto_cost" and row["state"] == "approved" and row["budget_usd"] == "40"   # cap untouched
    assert row["note"] == "faces approved in the control room by owner@example.com (auto-approve turned on)"
    assert client.started == ["nraiorbit-runner"]
    html = client.get("/film/demo").text
    assert "Auto-approve is on</span>" in html and ">Turn auto-approve off</button>" in html
    assert ">Auto-approve from here</button>" not in html and "($40.00)" in html
    status, said = _press(client, on="0")
    assert "Auto-approve is off: every step waits for you again." in said and rows(root)[0]["gates"] == "ask"
    assert rows(root)[0]["state"] == "approved"                                  # what was approved stays approved


def test_the_cost_shown_on_the_page_is_approved_by_the_owners_own_click(client, root):  # noqa: F811
    _state(root, state="awaiting:cost")
    status, said = _press(client)
    assert "cost approved" in said and rows(root)[0]["state"] == "approved" and rows(root)[0]["gates"] == "auto_cost"


@pytest.mark.parametrize("state, says, starts", [
    ("awaiting:publish", "The YouTube upload still waits for you", False),
    ("producing", "The run under way reads it at its next review", False),
    ("blocked:SyncSoError", "stopped by an error, not waiting for an approval", False),
    ("new", "Auto-approve is on; a tick started", True),
    ("retry", "Auto-approve is on; a tick started", True)])
def test_in_any_other_state_it_is_switched_on_and_nothing_is_approved(client, root, state, says, starts):  # noqa: F811
    _state(root, state=state, updated="2026-11-28T10:00:00+00:00", note="as it was")
    status, said = _press(client)
    row = rows(root)[0]
    assert status == 303 and says in said and row["gates"] == "auto_cost"
    assert (row["state"], row["updated"], row["note"]) == (state, "2026-11-28T10:00:00+00:00", "as it was")
    assert bool(client.started) is starts                                        # a claim, a stop, an upload: untouched


def test_a_finished_film_an_unknown_film_and_a_stranger_change_nothing(client, root):  # noqa: F811
    from fastapi.testclient import TestClient
    _state(root, state="done")
    before = (root / "queue" / "stories.csv").read_text()
    status, said = _press(client)
    assert "The film is finished" in said and (root / "queue" / "stories.csv").read_text() == before
    assert "auto-approve" not in client.get("/film/demo").text                   # no button on a finished film
    assert client.post("/film/nope/auto-approve", follow_redirects=False).status_code == 400   # not in the queue
    assert client.post("/film/..%2Fx/auto-approve", follow_redirects=False).status_code == 404
    anon = TestClient(client.app)
    assert anon.post("/film/demo/auto-approve").status_code == 403
    assert (root / "queue" / "stories.csv").read_text() == before


def test_the_money_cards_dropdown_carries_the_setting_too_and_the_looks_close_as_under_auto(client, root):  # noqa: F811
    html = client.get("/film/demo").text
    assert '<option value="auto_cost">auto + cost: waits only at YouTube (cost within the cap)</option>' in html
    client.post("/film/demo/row", data={"gates": "auto_cost"})
    assert rows(root)[0]["gates"] == "auto_cost"
    client.post("/film/demo/row", data={"gates": "everything"})                  # not a setting: ignored, as before
    assert rows(root)[0]["gates"] == "auto_cost"
    store = Store(str(root))
    for gates, takes_looks in (("ask", True), ("auto", False), ("auto_cost", False)):
        assert films.looks_state(store, "demo", {"gates": gates, "state": "awaiting:cast"},
                                 {"review_gates": {"cast": {"enabled": True}}}, True)["open"] is takes_looks
    client.post("/film/demo/row", data={"gates": "ask"})
    assert rows(root)[0]["gates"] == "ask"
