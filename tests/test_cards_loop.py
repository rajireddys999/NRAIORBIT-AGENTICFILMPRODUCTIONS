"""The title cards and a fresh container. A tick on the cloud starts with the master from the bucket but without
10_edit, so the film is mastered again from the same clips, lines and music: the same cut in a file whose bytes
differ. The cards step used to take that for a new cut, make the cards again and drop the owner's approval, on
every run, for ever. The pipeline now notes which files are one cut (reports/cut.json), and the cards made for that
cut stay, with their approval. A cut that really changed still gets new cards and a new look."""

import copy
import json
import shutil
import subprocess

import pytest
import yaml
from test_titlecards import _ask, _pipeline

from nraiorbit.config import deep_merge, load_pipeline_config
from nraiorbit.demo import DEMO_CONFIG, DEMO_PLOT, demo_llm
from nraiorbit.pipeline import CUT, CUT_FILES, Pipeline
from nraiorbit.post import ffmpeg, titlecards as tc
from nraiorbit.post.reels import film_mark
from nraiorbit.service import produce


def _draws_text() -> bool:
    """Whether this machine's ffmpeg can make a whole film (the laptop's Homebrew build has no drawtext; CI's has)."""
    if not ffmpeg.available():
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    return " drawtext " in out


def _timeline(p, takes=None, line_s=2.0, music_gain=-4.0):
    """A cut as the render step leaves it: one shot, one line, one cue."""
    p.p.edit.mkdir(parents=True, exist_ok=True)
    (p.p.edit / "timeline.json").write_text(json.dumps({
        "takes": takes or {}, "crowd": {}, "film_seconds": 12,
        "shots": [{"shot_id": "sc001_s001", "scene_id": "sc001", "start_s": 0.0, "duration_s": 4.0, "clip": "a.mp4",
                   "real": True, "in_s": 0.0}],
        "dialogue": [{"path": "a.wav", "start_s": 0.5, "duration_s": line_s, "track": "dialogue", "gain_db": 0.0,
                      "ref_id": "sc001_b001"}],
        "music": [{"path": "m.wav", "start_s": 0.0, "duration_s": 12.0, "track": "music", "gain_db": music_gain,
                   "ref_id": "cue01"}]}), encoding="utf-8")


def _film(tmp_path):
    p = _pipeline(tmp_path)
    p.p.master.mkdir(parents=True)
    _timeline(p)
    return p, p.p.master / "movie.mp4"


def _cut(p) -> dict:
    return json.loads((p.p.reports / CUT).read_text(encoding="utf-8"))


def _again(p, movie, data: bytes) -> str:
    """A fresh container: the film as the bucket kept it is mastered again into a file with other bytes."""
    p._rebuilt_from = film_mark(movie)
    movie.write_bytes(data)
    p._write_edl()
    return film_mark(movie)


def _fake_make(made):
    def make(pipeline, req, mark, log=print):
        made.append(req["id"])
        folder = pipeline.p.master / tc.FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        rec = {"request_id": req["id"], "film": mark, "film_bytes": (pipeline.p.master / "movie.mp4").stat().st_size,
               "opening_s": 7.0, "closing_s": 8.0, "slides": [{"file": "a.png", "where": "before", "seconds": 7.0},
                                                             {"file": "b.png", "where": "after", "seconds": 8.0}]}
        (folder / tc.RECORD).write_text(json.dumps(rec))
        (pipeline.p.master / tc.RELEASE).write_bytes(b"the approved cut with its cards")
        return rec
    return make


# ---------------------------------------------------------------- which files are one cut

def test_a_film_mastered_again_from_the_same_cut_joins_that_cuts_files(tmp_path):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"first master")
    p._write_edl()
    first = film_mark(movie)
    assert _cut(p)["files"] == [{"mark": first, "bytes": 12}] and _cut(p)["plan"]
    plan = _cut(p)["plan"]
    second = _again(p, movie, b"the same cut, encoded again")
    assert [f["mark"] for f in _cut(p)["files"]] == [first, second] and _cut(p)["plan"] == plan
    assert tc.same_cut(p.p.root, first, second) and not tc.same_cut(p.p.root, first, "another")
    assert not tc.same_cut(p.p.root) and not tc.same_cut(p.p.root, None, second)
    before = (p.p.reports / CUT).read_text()
    p._write_edl()                                                   # this very file again: nothing to note
    assert (p.p.reports / CUT).read_text() == before
    assert "_rebuilt_from" not in p.__dict__                         # used once: never carried to a later cut


@pytest.mark.parametrize("change", ["take", "line", "music", "mix", "cards"])
def test_a_cut_made_of_other_things_starts_the_record_afresh(tmp_path, change):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"first master")
    p._write_edl()
    first, plan = film_mark(movie), _cut(p)["plan"]
    if change == "take":
        _timeline(p, takes={"sc001_s001": 2})                        # a shot made again
    elif change == "line":
        _timeline(p, line_s=2.4)                                     # a line spoken again, longer
    elif change == "music":
        _timeline(p, music_gain=-7.0)
    elif change == "mix":
        (p.p.reports / "owner_mix.json").write_text(json.dumps({"music_gain_db": -3.0, "min_voice_over_music_db": 0}))
    else:
        p.cfg["cards"] = [] if p.cfg.get("cards") else "auto"        # other cards laid on the film
    new = _again(p, movie, b"another cut")
    assert _cut(p)["files"] == [{"mark": new, "bytes": 11}] and _cut(p)["plan"] != plan
    assert not tc.same_cut(p.p.root, first, new)


def test_a_file_that_was_not_rebuilt_from_the_kept_copy_is_a_cut_of_its_own(tmp_path):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"first master")
    p._write_edl()
    first = film_mark(movie)
    movie.write_bytes(b"replaced by hand")                           # no rebuild said so: never assumed the same
    p._write_edl()
    assert [f["mark"] for f in _cut(p)["files"]] == [film_mark(movie)] and not tc.same_cut(p.p.root, first, film_mark(movie))
    p._rebuilt_from = "0" * 20                                       # rebuilt from a file this cut never had
    movie.write_bytes(b"from somewhere else")
    p._write_edl()
    assert [f["mark"] for f in _cut(p)["files"]] == [film_mark(movie)]
    (p.p.edit / "timeline.json").unlink()                            # no timeline: nothing is written or claimed
    p._rebuilt_from = "anything"
    before = (p.p.reports / CUT).read_text()
    p._write_edl()
    assert (p.p.reports / CUT).read_text() == before


def test_the_record_remembers_a_bounded_number_of_files(tmp_path):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"master 0")
    p._write_edl()
    marks = [film_mark(movie)] + [_again(p, movie, f"master {n}".encode()) for n in range(1, CUT_FILES + 4)]
    kept = [f["mark"] for f in _cut(p)["files"]]
    assert kept == marks[-CUT_FILES:] and tc.same_cut(p.p.root, kept[0], kept[-1])


def test_a_cut_made_before_the_record_existed_counts_when_its_cut_list_is_unchanged(tmp_path):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"made by an earlier runner")
    p._write_edl()
    (p.p.reports / CUT).unlink()                                     # as the bucket has it today: a cut list, no record
    old = film_mark(movie)
    p._write_edl()                                                   # looked at again without a rebuild: its own file
    assert _cut(p)["files"] == [{"mark": old, "bytes": movie.stat().st_size}]
    (p.p.reports / CUT).unlink()
    new = _again(p, movie, b"the same cut, encoded again")
    assert [f["mark"] for f in _cut(p)["files"]] == [old, new] and tc.same_cut(p.p.root, old, new)

    (p.p.reports / CUT).unlink()
    _timeline(p, line_s=3.1)                                         # but not when the cut list changed since
    newer = _again(p, movie, b"a different cut")
    assert [f["mark"] for f in _cut(p)["files"]] == [newer]
    (p.p.reports / CUT).unlink()
    (p.p.reports / "edl.json").unlink()                              # nor when there is no earlier cut list at all
    last = _again(p, movie, b"yet another")
    assert [f["mark"] for f in _cut(p)["files"]] == [last]


# ---------------------------------------------------------------- the cards step

def test_the_same_cut_encoded_again_keeps_its_cards_and_their_approval(tmp_path, monkeypatch):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"the cut")
    p._write_edl()
    made, said = [], []
    monkeypatch.setattr(tc, "make", _fake_make(made))
    pol = produce.policy_of(p.cfg)
    _ask(p.p.root, rid="r1")
    assert tc.step(p, pol) == ("awaiting", "awaiting:cards") and made == ["r1"]
    produce.approve(p, "cards")
    assert tc.step(p, pol)[0] == "kept"
    first = film_mark(movie)
    for n in range(3):                                               # three ticks, each on a fresh container
        mark = _again(p, movie, f"the same cut, encode {n}".encode())
        assert tc.step(p, pol, said.append) == ("kept", "2 cards: 7 s before the film, 8 s after")
        assert made == ["r1"] and (p.p.reviews / "cards.approved").exists()      # not made again, still approved
        assert not (p.p.reviews / "cards.pending").exists()
        rec = tc.record_of(p.p.root)
        assert rec["film"] == mark and rec["film_bytes"] == movie.stat().st_size and rec["joined_around"] == first
        out = tc.release(p.p.root)                                   # delivery and the upload take the approved film
        assert out["film"] == p.p.master / tc.RELEASE and out["film"].read_bytes() == b"the approved cut with its cards"
    assert said == ["  cards: kept; the film was encoded again from the same cut"] * 3


def test_the_look_is_still_asked_for_when_the_cards_were_not_approved_yet(tmp_path, monkeypatch):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"the cut")
    p._write_edl()
    made = []
    monkeypatch.setattr(tc, "make", _fake_make(made))
    pol = produce.policy_of(p.cfg)
    _ask(p.p.root, rid="r1")
    assert tc.step(p, pol)[0] == "awaiting"
    _again(p, movie, b"the same cut, encoded again")                 # the owner has not looked yet
    assert tc.step(p, pol) == ("awaiting", "awaiting:cards") and made == ["r1"]   # same cards, still waiting
    assert not (p.p.reviews / "cards.approved").exists()


def test_a_new_cut_new_words_or_a_lost_film_still_get_new_cards_and_a_new_look(tmp_path, monkeypatch):
    p, movie = _film(tmp_path)
    movie.write_bytes(b"the cut")
    p._write_edl()
    made = []
    monkeypatch.setattr(tc, "make", _fake_make(made))
    pol = produce.policy_of(p.cfg)
    _ask(p.p.root, rid="r1")
    tc.step(p, pol)
    produce.approve(p, "cards")
    _timeline(p, takes={"sc001_s001": 2})                            # a shot made again: another cut
    _again(p, movie, b"a new cut")
    assert tc.step(p, pol) == ("awaiting", "awaiting:cards") and made == ["r1", "r1"]
    assert not (p.p.reviews / "cards.approved").exists()             # the approval was for the other cut
    produce.approve(p, "cards")
    _again(p, movie, b"that cut, encoded again")
    _ask(p.p.root, brief="other words", rid="r2")                    # the same cut, but new words
    assert tc.step(p, pol)[0] == "awaiting" and made == ["r1", "r1", "r2"]
    produce.approve(p, "cards")
    _again(p, movie, b"once more")
    (p.p.master / tc.RELEASE).unlink()                               # the film with its cards is gone: made again
    assert tc.step(p, pol)[0] == "awaiting" and made == ["r1", "r1", "r2", "r2"]
    produce.approve(p, "cards")
    movie.write_bytes(b"swapped with no word from the pipeline")     # a change nothing vouches for: as before
    assert tc.step(p, pol)[0] == "awaiting" and made == ["r1", "r1", "r2", "r2", "r2"]
    assert tc.carry(p.p.root, None, {"id": "r2"}, "x") is None


def test_assembly_on_a_fresh_container_no_longer_sends_the_cards_back_for_approval(tmp_path, monkeypatch):
    """The loop itself, through the real assemble step with the master stood in for: approve the cards, start on a
    fresh container (the master is there, 10_edit's cut is not), and the run must go on past the cards."""
    p, movie = _film(tmp_path)
    encodes, said = [], []

    def master(target):
        encodes.append(len(encodes))
        target.write_bytes(f"the film, encode {len(encodes)}".encode())
        (p.p.edit / "film_dialogue.mp4").write_bytes(b"the cut before music")
    monkeypatch.setattr(p, "_master", master)
    monkeypatch.setattr(p, "_place_cards", lambda target: None)
    monkeypatch.setattr(p, "_check_sync", lambda: None)
    monkeypatch.setattr(p, "gate", lambda name: None)
    monkeypatch.setattr(p, "log", said.append)
    made = []
    monkeypatch.setattr(tc, "make", _fake_make(made))
    pol = produce.policy_of(p.cfg)
    p._assemble()                                                    # the film's first master
    _ask(p.p.root, rid="r1")
    assert tc.step(p, pol)[0] == "awaiting"
    produce.approve(p, "cards")                                      # the owner approves the cards
    for tick in range(3):
        (p.p.edit / "film_dialogue.mp4").unlink()                    # a fresh container: 10_edit was never kept
        before = film_mark(movie)
        p._assemble()
        assert film_mark(movie) != before and len(encodes) == tick + 2          # mastered again, other bytes
        assert tc.step(p, pol)[0] == "kept" and made == ["r1"]                  # and the cards stand, approved
        assert (p.p.reviews / "cards.approved").exists()
    assert len(_cut(p)["files"]) == 4
    assert said.count("  assemble: the same cut, encoded again (its cards and reviews stand)") == 3
    p.invalidate("assemble")                                         # a Send back: the cut is really made again
    assert not (p.p.reviews / "cards.approved").exists() and tc.record_of(p.p.root) is None
    p._assemble()
    assert len(_cut(p)["files"]) == 1                                # a cut of its own
    assert tc.step(p, pol)[0] == "awaiting" and made == ["r1", "r1"]             # new cards, a new look


# ---------------------------------------------------------------- a whole film (needs a full ffmpeg: CI has one)

@pytest.mark.skipif(not _draws_text(), reason="this ffmpeg cannot master a film (no drawtext); CI runs this")
def test_a_whole_film_with_cards_reaches_the_upload_on_fresh_containers(tmp_path, monkeypatch):
    """The run the owner makes: words, cards, approval; then every tick starts without 10_edit and masters the film
    again into a file with other bytes. The film must reach the upload approval and go up with its cards, the cards
    written once."""
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    root = tmp_path / "demo"
    (root / "input").mkdir(parents=True)
    (root / "input" / "story.md").write_text(DEMO_PLOT, encoding="utf-8")
    cfg = deep_merge(copy.deepcopy(DEMO_CONFIG), {"review_gates": {"cards": {"enabled": True, "auto_approve": False}},
                                                  "policy": {"gates": "ask", "publish": "private"}})
    (root / "pipeline.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    llm, uploads, encodes = demo_llm(), [], []
    real_master = Pipeline._master

    def master(self, movie):                                         # the same cut, never the same bytes twice
        real_master(self, movie)
        encodes.append(len(encodes))
        tagged = movie.with_name("tagged.mp4")
        ffmpeg.run(["-i", str(movie), "-c", "copy", "-metadata", f"comment=encode {len(encodes)}", str(tagged)])
        tagged.replace(movie)
    monkeypatch.setattr(Pipeline, "_master", master)
    monkeypatch.setattr(produce, "publish_youtube",
                        lambda root, privacy, bucket=None: uploads.append(tc.release(root)["film"].name) or {"film": "x"})

    def tick(fresh=True):
        if fresh:
            shutil.rmtree(root / "10_edit", ignore_errors=True)      # as a new container has it
        return produce.produce(Pipeline(root, llm, cfg=load_pipeline_config(root), log=lambda *_: None),
                               log=lambda *_: None)
    assert tick(fresh=False)["state"] == "awaiting:cards"            # no words yet
    _ask(root, brief="the title, the cast, THE END")
    assert tick()["state"] == "awaiting:cards" and (root / "11_master" / tc.RELEASE).exists()
    approved_film = film_mark(root / "11_master" / tc.RELEASE)
    (root / "reviews" / "cards.pending").unlink()
    (root / "reviews" / "cards.approved").write_text("approved in the queue\n")
    report = tick()                                                  # used to come back here for ever
    assert report["state"] == "awaiting:publish" and report["steps"]["cards"].startswith("5 cards:")
    assert (root / "reviews" / "cards.approved").exists()
    (root / "reviews" / "publish.pending").unlink()
    (root / "reviews" / "publish.approved").write_text("approved in the queue\n")
    report = tick()
    assert uploads == [tc.RELEASE] and report["state"] == "done"
    assert film_mark(root / "11_master" / tc.RELEASE) == approved_film          # what the owner approved went up
    assert llm.calls.count(("card_writer", "CardDeck")) == 1 and len(encodes) >= 4
    assert len(json.loads((root / "reports" / CUT).read_text())["files"]) >= 3
