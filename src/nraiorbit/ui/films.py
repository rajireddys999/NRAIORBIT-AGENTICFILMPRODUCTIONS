"""What the control room shows about a film, derived from the files the pipeline and the runner write.

Nothing here is a second copy of state: every status is read from the plan files, the stage folders, the reports
and the queue row, so the page can never disagree with what the runner sees.
"""

from __future__ import annotations

import datetime
import json
import re
from collections import Counter, defaultdict

import yaml

from .. import tools
from ..config import AUTO_COST, approves_itself
from ..service import queue
from ..post import reels as reels_mod
from .store import Store

STAGES = [
    ("story", "Story bible"), ("outline", "Outline"), ("scenes", "Scenes & dialogue"), ("cast", "Cast"),
    ("shots", "Shot lists"), ("cost", "Cost"), ("faces", "First frames"), ("render", "Picture, voices, music, lips"),
    ("assemble", "Film & trailer"), ("qa", "QA"), ("cards", "Title & end cards"), ("deliver", "Delivery"),
    ("publish", "YouTube"),
]
GATES = {"story": "story", "outline": "outline", "scenes": "scenes", "cast": "cast", "shots": "shots", "cost": "cost",
         "faces": "faces", "render": "render", "pacing": "assemble", "final_cut": "assemble", "trailer": "assemble",
         "cards": "cards", "publish": "publish"}
# the runner's phase names (pipeline stages and produce steps) -> the stage the page draws them on; restore, backup
# and the library phases have no stage and show in the headers only
PHASES = {"story_bible": "story", "outline": "outline", "scenes": "scenes", "cast": "cast", "shots": "shots",
          "music_plan": "render", "render": "render", "assemble": "assemble", "trailer": "assemble", "cost": "cost",
          "faces": "faces", "qa": "qa", "cards": "cards", "deliver": "deliver", "publish": "publish",
          "voices": "render", "reels": "assemble"}
# the steps Send back can name (service.produce.REWORK_STAGES has the same keys), and the step a waiting gate or a
# stop points at by default
REWORK_STEPS = [("story", "Story bible"), ("outline", "Outline"), ("scenes", "Scenes & dialogue"), ("cast", "Cast"),
                ("shots", "Shot lists"), ("render", "Picture, voices, music, lips"), ("assemble", "Film (the cut)"),
                ("trailer", "Trailer")]
REWORK_DEFAULT = {"story": "story", "outline": "outline", "scenes": "scenes", "cast": "cast", "shots": "shots",
                  "cost": "shots", "faces": "render", "render": "render", "pacing": "assemble",
                  "final_cut": "assemble", "trailer": "trailer", "cards": "assemble", "publish": "assemble",
                  "assemble": "assemble"}
# where Reject is offered (the film-cut and trailer reviews, the upload, and a finished film): the AI editor in the
# runner (service/triage) decides what to redo from the owner's note
REJECT_GATES = ("pacing", "final_cut", "trailer", "publish")
# each gate as the owner reads it at the top of the film page: what to approve, what it is for, where to look
GATE_HELP = {
    "story": ("Approve the story", "The characters, their world and the plot: everything after this is built on it.",
              "#story", "Read the story bible"),
    "outline": ("Approve the outline", "The scenes in order, and how long each one runs.", "#outline",
                "Read the outline"),
    "scenes": ("Approve the scenes and dialogue", "What every character says, scene by scene.", "#scenes",
               "Read the scenes"),
    "cast": ("Approve the cast", "Who plays each character: their look and their voice. Approve as it is, or first "
             "give a character your own picture, body build or notes below.", "#cast", "See the cast"),
    "shots": ("Approve the shot lists", "How every scene is filmed, shot by shot.", "#shots", "See the shot lists"),
    "cost": ("Approve the cost", "What the paid work (picture, voices, music, lip-sync) will cost, against your cap. "
             "Nothing is paid for before you approve.", "#money", "See the estimate"),
    "faces": ("Approve the first frames", "One still per shot, showing who is in it. The video is made from these, so "
              "check the faces and the framing.", "#faces", "See the first frames"),
    "render": ("Approve the picture and sound", "Every shot filmed and voiced, with music and lip-sync, before the "
               "film is cut.", "#render", "See what was made"),
    "pacing": ("Approve the film cut", "Watch the whole film: the cut, the sound, the title and end cards.",
               "#assemble", "Watch the film"),
    "final_cut": ("Approve the film cut", "Watch the whole film: the cut, the sound, the title and end cards.",
                  "#assemble", "Watch the film"),
    "trailer": ("Approve the trailer", "Watch the trailer. After this come the reels, the checks and the downloads.",
                "#assemble", "Watch the trailer"),
    "cards": ("Add the title and end cards", "Cards before and after the film: its name, the cast, a few words about "
              "the story, THE END. Say what they should show and press Make the cards; once made, watch the film with "
              "them and approve, or change the words. Or go on without cards.", "#cards", "Write the cards"),
    "publish": ("Approve the YouTube upload", "Uploads the film and the trailer to your channel. Watch them first.",
                "#assemble", "Watch the film and trailer"),
}
# what each runner phase is, in the owner's words: (while it runs, once it is done)
PHASE_WORDS = {
    "restore": ("Getting the film's saved work from storage", "Got the film's saved work from storage"),
    "setup": ("Getting the run ready", "Got the run ready"),
    "story_bible": ("Writing the story bible", "Wrote the story bible"),
    "outline": ("Writing the outline", "Wrote the outline"),
    "scenes": ("Writing the scenes and dialogue", "Wrote the scenes and dialogue"),
    "cast": ("Casting the characters", "Cast the characters"),
    "shots": ("Planning the shots", "Planned the shots"),
    "voices": ("Checking that everyone who speaks has a voice", "Checked the voices"),
    "cost": ("Working out the cost", "Worked out the cost"),
    "faces": ("Drawing the first frames", "Drew the first frames"),
    "music_plan": ("Planning the music", "Planned the music"),
    "render": ("Making the picture, voices, music and lip-sync (anything already paid for is reused free)",
               "Made the picture, voices, music and lip-sync"),
    "assemble": ("Cutting the film", "Cut the film"),
    "trailer": ("Cutting the trailer", "Cut the trailer"),
    "reels": ("Cutting the 5-second reels", "Cut the reels"),
    "qa": ("Checking the finished film", "Checked the finished film"),
    "cards": ("Making the title and end cards", "Made the title and end cards"),
    "deliver": ("Preparing the downloads", "Prepared the downloads"),
    "publish": ("At the YouTube step", "Passed the YouTube step"),
    "backup": ("Saving everything to storage", "Saved everything to storage"),
}
RUN_ENDED = {"done": "The last run finished", "awaiting": "The last run stopped to wait for you",
             "blocked": "The last run stopped on a problem", "failed": "The last run failed",
             "running": "The last run stopped without finishing"}


def shorts_mode(store: Store, slug: str, cfg: dict) -> str:
    """auto or ask: the owner's choice for this film (stories/<slug>.shorts-mode.json), else the film's config."""
    from ..service.shorts import MODE_SUFFIX, MODES
    chosen = (_json(store, f"stories/{slug}{MODE_SUFFIX}") or {}).get("mode")
    if chosen in MODES:
        return chosen
    default = ((cfg or {}).get("reels") or {}).get("shorts")
    return default if default in MODES else "auto"


def shorts_count(store: Store, slug: str, cfg: dict) -> int:
    """How many reels the film gets: the owner's number for this film (stories/<slug>.shorts-mode.json), else the
    film's config."""
    from ..post.reels import MAX_COUNT, REEL_COUNT
    from ..service.shorts import MODE_SUFFIX
    for n in ((_json(store, f"stories/{slug}{MODE_SUFFIX}") or {}).get("count"),
              ((cfg or {}).get("reels") or {}).get("count"), REEL_COUNT):
        try:
            return max(1, min(MAX_COUNT, int(n)))
        except (TypeError, ValueError):
            continue
    return REEL_COUNT


def step_of(key: str | None, stages=None) -> tuple[int, str] | None:
    """(step number, label) of a stage key, as the pipeline below numbers them (`stages`: the page's own list when
    it is not every stage: a short's has no title cards)."""
    stages = STAGES if stages is None else stages
    keys = [k for k, _ in stages]
    return (keys.index(key) + 1, dict(stages)[key]) if key in keys else None


def gate_help(gate: str, short: bool = False) -> dict:
    """`short`: the words for a vertical short (one upload, no trailer) where the film's would mislead."""
    title, why, href, look = GATE_HELP.get(gate) or (f"Approve {gate.replace('_', ' ')}", "", "#flow", "See the step")
    if short and gate == "publish":
        why, look = "Uploads the short to your channel as a YouTube Short. Watch it first.", "Watch the short"
    elif short and gate in ("pacing", "final_cut"):
        title, why, look = "Approve the short", "Watch the whole short: the cut and the sound.", "Watch the short"
    step = step_of(GATES.get(gate), stages_for("short") if short else None)
    return {"gate": gate, "title": title, "why": why, "href": href, "look": look,
            "step": f"Step {step[0]} · {step[1]}" if step else ""}


def activity(record, live, tz=None) -> dict | None:
    """The run in words for the top of the page: what it is doing now (only while its execution runs) and the steps
    it finished, newest first (the record's history; an older runner's record has none), or how the last run ended."""
    if not isinstance(record, dict):
        return None
    history = record.get("history") if isinstance(record.get("history"), list) else []
    done = [{"text": PHASE_WORDS.get(h["phase"], ("", h["phase"].replace("_", " ").capitalize()))[1],
             "at": clock(h.get("done"), tz)}
            for h in reversed(history) if isinstance(h, dict) and isinstance(h.get("phase"), str) and h["phase"]][:6]
    now = None
    if live:
        phase = str(live.get("phase") or "")
        now = {"text": PHASE_WORDS.get(phase, (phase.replace("_", " ").capitalize() or "Starting", ""))[0],
               "since": live.get("since")}
    ended = None if live else {"text": RUN_ENDED.get(str(record.get("state")), "The last run ended"),
                               "at": record.get("updated") if when(record.get("updated")) else None}
    return {"now": now, "done": done, "ended": ended}
REJECTS_PER_DAY = 6
ROUTE_LABELS = {"reshoot_shots": "Remake shots", "trailer": "Cut the trailer again", "mix": "Mix the sound again",
                "music": "Plan the score again", "shots": "Shot lists again", "scenes": "Scenes & dialogue again",
                "cast": "Cast again", "outline": "Outline again", "story": "Story bible again"}
RUNNING = {"new", "approved", "retry", "producing"}       # row states in which the runner is, or is about to be, on it
SETTLED = {"done", "skipped", "held"}                     # statuses that let the next step count
REMADE = ("render", "assemble", "qa", "cards")          # what a run makes again after the step it is on
ADVISORY = {"qa"}                                         # steps that never stop the run: no later step waits on them
PLANNED = "planned (the template's choices; the first tick writes the film's own config)"


def run_config(cfg: dict, row: dict | None, overrides: dict | None = None) -> tuple[dict, bool]:
    """(the config the runner runs this film on, whether that is only planned). A queued film with no pipeline.yaml
    yet gets one from the template on its first tick; a film made by hand without one (`nraiorbit new --bare`)
    runs on the defaults as they are, which is no plan but the fact."""
    if not cfg and row is None:
        return tools.resolve(None, use_template=False)[0], False
    return tools.resolve(cfg, overrides=overrides, row=row)


def in_order(stage: dict) -> None:
    """A later step never counts as done while an earlier one is open: a cut that exists before every shot is filmed
    is from an earlier run (an animatic, a previous take) and is remade after the open step, so it shows as stale.
    QA is advisory, so a flagged or skipped check opens nothing: the delivery it sits before is real."""
    first_open = None
    for key, label in STAGES:
        st = stage[key]["status"]
        if first_open is None:
            if st not in SETTLED and key not in ADVISORY:     # an advisory step never holds the rest up
                first_open = label.lower()
        elif st in ("done", "blocked") or (key in ADVISORY and st in ("partial", "skipped")):
            stage[key] = {"status": "stale", "text": f"from an earlier run; redone after {first_open}"}
NOT_FILMS = {"queue", "library", "lipsync", "stories", "_template", "final"}


def when(iso) -> datetime.datetime | None:
    """A tz-aware moment from an ISO string; a naive one is UTC, as the runner and Cloud Run write them. None when
    the text is not a time, so a template never breaks on a half-written record."""
    if not isinstance(iso, str) or not iso:
        return None
    try:
        t = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def seconds_since(iso, now=None) -> float | None:
    """Never negative: a clock a little ahead on the runner must not read as "in the future"."""
    t = when(iso)
    if t is None:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return max(0.0, (now - t).total_seconds())


def ago(iso, now=None) -> str:
    """"40 s ago", "12 min ago", "3 h ago": how old a timestamp is, for telling fresh from stale at a glance."""
    secs = seconds_since(iso, now)
    if secs is None:
        return ""
    secs = int(secs)
    if secs < 60:
        return f"{secs} s ago"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 2 * 86400:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} d ago"


def clock(iso, tz=None) -> str:
    """"03:05 EDT" for an ISO time on the studio's clock (`tz`; UTC when none), "" when it cannot be read."""
    t = when(iso)
    if t is None:
        return ""
    t = t.astimezone(tz or datetime.timezone.utc)
    return f"{t.strftime('%H:%M')} {t.tzname() or ''}".strip()


def live_progress(record, running, tz=None) -> dict | None:
    """The progress record as the page shows it, only while its execution is still running: a finished record, or
    one left behind by a crash, must never mark a stage as under way. Adds the stage it lands on, the clock time its
    phase began and how long ago it last spoke."""
    if not isinstance(record, dict) or record.get("state") != "running" or record.get("execution") not in running:
        return None
    phase = str(record.get("phase") or "")
    key = PHASES.get(phase)
    return {**record, "stage_key": key, "stage_label": dict(STAGES).get(key) or phase.replace("_", " "),
            "since": clock(record.get("phase_started") or record.get("started"), tz), "ago": ago(record.get("updated"))}


def _json(store: Store, rel: str):
    text = store.read_text(rel)
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _yaml(store: Store, rel: str):
    text = store.read_text(rel)
    if not text:
        return None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def off_screen_ids(bible: dict, resolved: dict) -> set[str]:
    """The characters this film's video model never shows (characters.minors_off_screen, read from the story bible as
    the page has it): the cast step makes no picture of them, and their card says why."""
    from types import SimpleNamespace

    from ..characters import minors_off_screen
    people = [SimpleNamespace(id=c.get("id"), name_en=c.get("name_en") or c.get("id"),
                              physical=c.get("physical") if isinstance(c.get("physical"), dict) else {},
                              silent_animal=bool(c.get("silent_animal")))
              for c in bible.get("characters", []) if isinstance(c, dict) and c.get("id")]
    try:
        return set(minors_off_screen(people, resolved))
    except (AttributeError, TypeError):                   # a half-written config: the page still renders
        return set()


def _config(store: Store, slug: str) -> dict:
    """The film's own pipeline.yaml; {} when it is missing, not YAML, or not a mapping (a half-written upload), so the
    page still renders."""
    cfg = _yaml(store, f"{slug}/project/pipeline.yaml")
    return cfg if isinstance(cfg, dict) else {}


def film_format(cfg: dict, overrides: dict | None = None) -> str:
    """film | short: the project's own file says; before the first tick writes one, the story's overrides do (the
    New Shorts tab writes film.format: short there). Anything else is a film."""
    own = (cfg.get("film") or {}).get("format") if isinstance(cfg.get("film"), dict) else None
    if not own and isinstance(overrides, dict) and isinstance(overrides.get("film"), dict):
        own = overrides["film"].get("format")
    return "short" if own == "short" else "film"


def short_seconds(cfg: dict, overrides: dict | None, fmt: str) -> int | None:
    """A short's length in seconds: the project's own file, or its overrides before the first tick writes one."""
    if fmt != "short":
        return None
    minutes = (cfg.get("film") or {}).get("runtime_minutes") if isinstance(cfg.get("film"), dict) else None
    if minutes is None and isinstance(overrides, dict) and isinstance(overrides.get("film"), dict):
        minutes = overrides["film"].get("runtime_minutes")
    try:
        return int(round(float(minutes) * 60)) if minutes is not None else None
    except (TypeError, ValueError):
        return None


def stages_for(fmt: str) -> list[tuple[str, str]]:
    """The steps the film page lists: a short has no title or end cards, and its cut is the whole piece."""
    if fmt != "short":
        return STAGES
    return [(k, "The short" if k == "assemble" else label) for k, label in STAGES if k != "cards"]


def _jsonl(store: Store, rel: str) -> list[dict]:
    text = store.read_text(rel) or ""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def triage_view(store: Store, slug: str) -> dict:
    """The owner's latest Reject as the page shows it: still being decided (saved, not yet applied by the runner),
    or what the editor decided and is redoing. Nothing once a later Send back has taken its place."""
    notes = [r for r in _jsonl(store, f"{slug}/reports/owner_notes.jsonl") if isinstance(r, dict)]
    ask = _json(store, f"stories/{slug}.rework.json")
    if isinstance(ask, dict) and ask.get("mode") == "triage" and ask.get("id") \
            and ask["id"] not in {r.get("id") for r in notes}:
        return {"pending": True, "gate": ask.get("gate"), "owner_notes": ask.get("notes"), "at": ask.get("at")}
    latest = notes[-1] if notes else None
    if not latest or latest.get("mode") != "triage":
        return {}
    direction = _json(store, f"{slug}/reports/trailer_direction.json")
    unmet = direction.get("unmet") if isinstance(direction, dict) and direction.get("rework_id") == latest.get("id") \
        else None
    return {**latest, "pending": False, "unmet": [str(u) for u in unmet or []],
            "actions": [{**a, "label": ROUTE_LABELS.get(a.get("route"), str(a.get("route")))}
                        for a in latest.get("actions") or [] if isinstance(a, dict)]}


def rejects_today(store: Store, slug: str) -> int:
    """Rejects the owner made today (UTC), applied or still waiting for the runner."""
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    ids = {r.get("id") for r in _jsonl(store, f"{slug}/reports/owner_notes.jsonl")
           if isinstance(r, dict) and r.get("mode") == "triage" and str(r.get("at") or "").startswith(today)}
    ask = _json(store, f"stories/{slug}.rework.json")
    if isinstance(ask, dict) and ask.get("mode") == "triage" and str(ask.get("at") or "").startswith(today):
        ids.add(ask.get("id"))
    return len(ids)


def film_slugs(store: Store, rows: list[dict]) -> list[str]:
    """Films in the queue first (in sheet order), then folders in the store that hold a plan but no row."""
    seen = [r["slug"] for r in rows if r.get("slug")]
    for name in store.dirs():
        if name not in seen and name not in NOT_FILMS and not name.startswith("."):
            if store.exists(f"{name}/project/pipeline.yaml") or store.exists(f"{name}/project/01_story_bible.json"):
                seen.append(name)
    return seen


def money(store: Store, slug: str, cfg: dict, row: dict | None, produce: dict | None) -> dict:
    costs = _jsonl(store, f"{slug}/reports/cost.jsonl")
    by = Counter()
    for c in costs:
        by[c.get("provider", "?")] += float(c.get("usd") or 0)
    spent = round(sum(by.values()), 2)
    cap = (cfg.get("budget") or {}).get("max_usd")
    try:
        cap = float(cap) if cap not in (None, "") else None           # a hand-edited "40" is still a cap
    except (TypeError, ValueError):
        cap = None
    if row and row.get("budget_usd"):
        try:
            cap = float(row["budget_usd"])
        except ValueError:
            pass
    est = ((produce or {}).get("steps") or {}).get("estimate") if produce else None
    return {"spent": spent, "cap": cap, "by_provider": sorted(by.items(), key=lambda t: -t[1]), "items": len(costs),
            "rows": costs,
            "estimate": est if isinstance(est, dict) else None,
            "left": round(float(cap) - spent, 2) if cap else None}


MAX_FILES = 12                 # pictures in one upload (a Cloud Run request carries at most 32 MB)


def gallery(store: Store, slug: str) -> dict[str, list[dict]]:
    """The film's character pictures (<slug>/characters/gallery.yaml): character id -> [{file, sha, source, ...}]."""
    from ..looks import GALLERY, film_folder
    data = _yaml(store, f"{film_folder(slug)}/{GALLERY}")
    if not isinstance(data, dict):
        return {}
    return {str(cid): [e for e in entries if isinstance(e, dict) and e.get("file")]
            for cid, entries in data.items() if isinstance(entries, list)}


def ai_faces(store: Store, slug: str, cid: str, asset_now: str | None, before: str | None,
             library_dirs: list[str]) -> list[dict]:
    """The faces the AI drew for this character in this film: [{aid, rel, made}]. Its casting (now, or before the
    owner's look) and every library character this film made for it; a look whose face is the owner's picture is
    the owner's, not the AI's, and is left out."""
    from ..identity import new_character_id
    base = new_character_id(cid, slug)
    cast = [aid for ref in (asset_now, before) if ref and not ref.endswith("@pending")
            and (aid := ref.rsplit("/", 1)[-1].split("@")[0])]
    ids = list(dict.fromkeys(cast + [d for d in library_dirs if d == base or d.startswith(base + "_")]))
    out = []
    for aid in ids:
        manifest = _yaml(store, f"library/characters/{aid}/manifest.yaml")
        manifest = manifest if isinstance(manifest, dict) else {}
        made = manifest.get("made_for") if isinstance(manifest.get("made_for"), dict) else {}
        if aid not in cast and (made.get("film") != slug or made.get("character") != cid):
            continue                                      # a name alike, of another film (or another character)
        rel = f"library/characters/{aid}/refs/face/01_front.png"
        if manifest.get("owner_picture") or not store.exists(rel):
            continue
        out.append({"aid": aid, "rel": rel, "made": "AI, from your build and notes" if manifest.get("owner_look")
                    else "AI"})
    return out


def looks_state(store: Store, slug: str, row: dict | None, cfg: dict, has_characters: bool) -> dict:
    """Whether the owner may give characters looks now (looks.py): once the story bible has them, while the cast
    waits for the owner and is not approved (nor being approved); else why not, in the owner's words."""
    from ..looks import cast_gate_waits
    marks = {n.rsplit("/", 1)[-1] for n in store.list(f"{slug}/reviews/")}
    approved = "cast.approved" in marks or ((row or {}).get("state") == "approved" and "cast.pending" in marks)
    auto = any(approves_itself(g) for g in ((row or {}).get("gates"), (cfg.get("policy") or {}).get("gates")))
    waits = cast_gate_waits(cfg) and not auto
    why = ("" if not has_characters else
           "Only films in the queue take looks: the runner brings them in." if row is None else
           "The cast is approved, so its looks are fixed. To change one, send the film back to Cast: its stills and "
           "clips are made again." if approved else
           "This film approves its steps by itself (gates: auto), so it takes no looks; set it to ask to give one."
           if not waits else "")
    return {"open": has_characters and row is not None and waits and not approved, "why_closed": why}


def pending_gates(store: Store, slug: str, produce: dict | None, row: dict | None) -> list[str]:
    """What waits on the owner. A film in the queue waits only when its row says so (awaiting:<gate>): while a run
    is on it the bucket still holds the previous stop's report and marker, and those must never offer a button. A
    film driven by hand has no row: its markers never approved are what wait (a marker with an .approved sibling is
    spent; the bucket mirror can bring one back)."""
    if row is not None:
        state = row.get("state") or ""
        return [state[len("awaiting:"):]] if state.startswith("awaiting:") else []
    names = {n.rsplit("/", 1)[-1] for n in store.list(f"{slug}/reviews/")}
    state = (produce or {}).get("state") or ""
    waiting = state[9:] if state.startswith("awaiting:") else None
    gates = [n[:-len(".pending")] for n in sorted(names) if n.endswith(".pending")
             and (n[:-len(".pending")] == waiting or f"{n[:-len('.pending')]}.approved" not in names)]
    if waiting and waiting not in gates:
        gates.append(waiting)
    if isinstance(((produce or {}).get("steps") or {}).get("publish"), dict):     # uploaded: that marker is spent
        gates = [g for g in gates if g != "publish"]
    return gates


def needs_a_setting(note: str | None) -> bool:
    """A stop nothing in the control room can fix: the film's pipeline.yaml needs a setting (characters to build,
    voices to name), so a re-run before that change stops at the same place."""
    text = note or ""
    return "need identity packs" in text or text.startswith(("voices:", "blocked:voices:")) or "no ElevenLabs voice" in text


def explain_note(note: str | None) -> str | None:
    """A plain sentence for the runner's blocked notes that have one fix."""
    text = note or ""
    if "Could not resolve authentication method" in text or "ANTHROPIC_API_KEY" in text:
        return ("The runner has no Anthropic API key, so the story and screenplay agents cannot sign in to Claude. "
                "Store a key as the Secret Manager secret ANTHROPIC_API_KEY, attach it to the runner job, then Retry.")
    if "insufficient_credits" in text or "402" in text:
        return "A paid service answered 402: its prepaid credit is used up. Top it up, then Retry."
    if "need identity packs" in text:
        return ("Characters the library does not have need reference pictures before any video is paid. This film's "
                "settings do not let the runner make them (it was queued before it could): add cast.build_identity: "
                "true to its pipeline.yaml, then re-run. The runner then makes their pictures, a few cents each under "
                "the cap, and stops at the cast gate so you can look at the faces. Re-running before that stops here "
                "again and pays nothing.")
    if text.startswith("quota (") or "blocked:quota" in text:
        return ("Google's quota for this project was used up for a while. Nothing already made is lost or paid "
                "again: the runner goes on from there at its next tick (every 15 minutes), up to three times; after "
                "that, check the quotas in the Google Cloud console and press Retry.")
    if "is over the cap" in text or "budget.max_usd is not set" in text:
        return ("The paid stages cost more than this film's cap allows. Raise the cap on the Cost step (one click "
                "re-runs it): the run then stops at the cost gate with the estimate, and nothing is paid until you "
                "approve it there.")
    if text.startswith("voices:") or "no ElevenLabs voice" in text:
        return ("Speaking characters have no ElevenLabs voice. Add voice.cast.<character>: <ElevenLabs voice id> to "
                "the film's pipeline.yaml, then re-run. Nothing is paid for video before every speaker has a voice.")
    return None


def story_overrides(store: Store, row: dict | None) -> dict | None:
    """The story's .overrides.yaml (what the runner merges into a new project), read through the store only when it
    lives there; None when there is none or it cannot be read."""
    uri = (row or {}).get("story_uri") or ""
    if not uri:
        return None
    target = queue.overrides_uri(uri)
    for base in (store.root, store.uri("").rstrip("/")):
        rel = target[len(base) + 1:] if base and target.startswith(base + "/") else ""
        if rel and ".." not in rel.split("/"):                   # never a file outside the store
            try:
                data = yaml.safe_load(store.read_text(rel) or "")
            except Exception:
                return None
            return data if isinstance(data, dict) else None
    return None


def progress_record(store: Store, slug: str) -> dict | None:
    """The runner's progress record for the film as the bucket holds it: None when there is none or it is not JSON."""
    rec = _json(store, f"{slug}/reports/progress.json")
    return rec if isinstance(rec, dict) else None


def blocked_issue(state: str, note: str | None, progress: dict | None, stage: dict) -> dict | None:
    """Which step a blocked film failed on, for its card: the runner's own last phase when its progress record ended
    blocked or failed, else the first step still open. The text is the row's note (the error), or the reason."""
    if not str(state).startswith("blocked:"):
        return None
    key = None
    if isinstance(progress, dict) and progress.get("state") in ("blocked", "failed"):
        key = PHASES.get(str(progress.get("phase") or ""))
    if key is None:
        key = next((k for k, _ in STAGES if k not in ADVISORY and stage[k]["status"] not in SETTLED), "publish")
    reason = state[len("blocked:"):]
    text = (note or reason).strip()
    return {"stage": key, "label": dict(STAGES)[key], "reason": reason, "note": note or "",
            "text": text if len(text) <= 160 else text[:157] + "…", "hint": explain_note(note or state),
            "outside": needs_a_setting(note or state)}


def cost_lines(estimate: dict | None, cfg: dict, to_film: list, to_frame: list, scenes: list, cues: list) -> list[dict]:
    """The money analysis on the Cost step: what each paid part of the next run costs and why. The counts are what
    the estimate prices: shots still to film (clips in the inbox are reused), frames still to make, dialogue lines.
    Video carries the seconds Veo bills against the seconds on screen, since a shot is billed at the next clip
    length up (4, 6 or 8 s, as produce prices it): a film cut in 1.7-second shots pays for more than twice its length."""
    if not isinstance(estimate, dict):
        return []
    from .. import costing
    try:
        if not to_film:
            raise LookupError("nothing to film: the parts without the seconds")
        pricing = costing.load_pricing()
        google = cfg.get("google") or {}
        res = str(google.get("veo_resolution") or pricing["veo"].get("resolution") or "720p")
        mode = str(google.get("veo_mode") or "keyframe")
        shortest = min(costing.veo_durations(pricing, res))
        billed = sum(costing.veo_clip_seconds(float(sh.get("duration_s") or 0), pricing, res, mode,
                                              bool(sh.get("characters_in_frame"))) for sh in to_film)
    except Exception:                                     # a pricing file off this machine: the parts still show
        billed = None
    screen = sum(float(sh.get("duration_s") or 0) for sh in to_film)
    lines = sum(1 for sc in scenes for b in (sc.get("blocks") or []) if b.get("kind") == "dialogue")
    video_why = f"{len(to_film)} shots to film" if to_film else ""
    if billed is not None:
        video_why += f" · {billed:.0f} s billed for {screen:.0f} s on screen"
        if screen and billed > screen * 1.25:
            video_why += f" ({100 * (billed - screen) / billed:.0f}% of the video spend is trimmed away: shots " \
                         f"shorter than the {shortest} s clip)"
    parts = [("video", "video_usd", video_why),
             ("first frames", "keyframe_usd", f"{len(to_frame)} frames to make" if to_frame else ""),
             ("voices", "tts_usd", f"{lines} line{'s' if lines != 1 else ''}" if lines else ""),
             ("music", "music_usd", f"{len(cues)} cues" if cues else ""),
             ("lip sync", "lipsync_usd", "")]
    out = [{"name": name, "usd": float(estimate.get(k) or 0), "why": why}
           for name, k, why in parts if estimate.get(k) not in (None, 0, 0.0)]
    return out


def cap_suggestion(state: str, cash: dict) -> int | None:
    """When the estimate stopped the film (over the cap, or no cap at all): a cap that fits it, what is spent plus
    the estimate with a tenth to spare, in whole dollars. None otherwise."""
    if not str(state).startswith(("blocked:estimate", "blocked:no cap")):
        return None
    total = float(((cash or {}).get("estimate") or {}).get("total_usd") or 0)
    if total <= 0:
        return None
    import math
    return int(math.ceil((float(cash.get("spent") or 0) + total) * 1.1))


def rehearsal_view(found) -> dict | None:
    """The runner's last rehearsal (reports/rehearsal.json) as the page shows it: the stops, the waste and the notes,
    each with its fix; None when there is none or it failed (a failure is not news to the owner)."""
    if not isinstance(found, dict) or found.get("error"):
        return None
    view = {k: [f for f in (found.get(k) or []) if isinstance(f, dict) and f.get("what")] for k in ("stops", "waste", "notes")}
    view["checked"] = found.get("checked")
    return view if any(view[k] for k in ("stops", "waste", "notes")) else None


def summary(store: Store, slug: str, row: dict | None) -> dict:
    """The board row: title, state, gates, money. Cheap: a handful of reads."""
    cfg = _config(store, slug)
    bible = _json(store, f"{slug}/project/01_story_bible.json")
    produce = _json(store, f"{slug}/reports/produce.json")
    master = store.list(f"{slug}/11_master/")
    gates = pending_gates(store, slug, produce, row)
    state = (row or {}).get("state") or (produce or {}).get("state") or ("made by hand" if bible else "new")
    resolved, planned = run_config(cfg, row)                    # no overrides read: the board stays cheap
    render = tools.phase_tools(tools.stage_tools(resolved, planned)["render"], "render")
    over = None if cfg else story_overrides(store, row)       # only a film with no project yet: is it a short?
    fmt = film_format(cfg, over)
    return {
        "slug": slug, "row": row, "title": (bible or {}).get("title_en") or slug, "title_te": (bible or {}).get("title_te"),
        "logline": (bible or {}).get("logline"), "state": state, "gates": gates,
        "runtime": (cfg.get("film") or {}).get("runtime_minutes"),
        "format": fmt, "seconds": short_seconds(cfg, over, fmt),
        "money": money(store, slug, cfg, row, produce),
        "has_film": any(n.endswith("/movie.mp4") for n in master),
        "has_trailer": any(n.endswith("/trailer.mp4") for n in master),
        "updated": (row or {}).get("updated") or (produce or {}).get("finished"),
        "note": (row or {}).get("note"), "produce": produce,
        "hint": explain_note((row or {}).get("note") or (row or {}).get("state")),
        "render_note": tools.render_note(resolved), "tools_line_render": tools.line(render), "tools_planned": planned,
        "quality": tools.quality_set(resolved),
    }


def cards_view(store: Store, slug: str, bible: dict, master: list[str], produce: dict | None,
               delivered: bool = False) -> dict:
    """The title and end cards as the page shows them: the owner's words (theirs, or a suggestion to start from),
    what was made (each card's picture, the film with them), and the stage's status, read from the last run's report
    (its cards step says none, awaiting, kept or what it made) so a film finished before the step existed never shows
    as waiting on it."""
    from ..post import titlecards as tc
    said = str(((produce or {}).get("steps") or {}).get("cards") or "")
    asked = _json(store, f"stories/{slug}{tc.SUFFIX}")
    asked = asked if isinstance(asked, dict) and asked.get("id") else None
    rec = _json(store, f"{slug}/11_master/{tc.FOLDER}/{tc.RECORD}")
    rec = rec if isinstance(rec, dict) and rec.get("request_id") else None
    film = f"{slug}/11_master/{tc.RELEASE}"
    same_cut = rec is None or rec.get("film_bytes") is None or \
        store.size(f"{slug}/11_master/movie.mp4") == rec.get("film_bytes")     # by size: the film is never downloaded
    made = rec is not None and film in master and same_cut and (asked is None or rec["request_id"] == asked["id"])
    pictures = [{"url": store.url(f"{slug}/11_master/{tc.FOLDER}/{c['file']}"), "where": c.get("where"),
                 "kind": c.get("kind"), "seconds": c.get("seconds"),
                 "text": " / ".join(t for ln in c.get("lines") or [] for t in (ln.get("text_te"), ln.get("text_en")) if t)}
                for c in (rec or {}).get("slides") or [] if isinstance(c, dict) and c.get("file")] if made else []
    none = bool(asked and asked.get("none"))
    if made:
        status, text = "done", tc.words(rec)
    elif asked and not none:
        status, text = "todo", "your words are saved; the cards are made on the next run"
    elif none or said.startswith("none"):
        status, text = "skipped", "no cards: the film goes out as cut"
    elif said.startswith("failed"):
        status, text = "blocked", said[:160]
    elif not said and delivered:                     # finished by a runner from before this step
        status, text = "skipped", "no cards: the film was made before this step existed"
    else:
        status, text = "todo", ""
    return {"status": status, "text": text, "made": made, "pictures": pictures, "none": none,
            "brief": (asked or {}).get("brief") or (rec or {}).get("brief") or tc.suggested_brief(bible, slug),
            "asked": asked, "record": rec if made else None, "film": store.url(film) if made else None,
            "stale": rec is not None and not made and not none,       # cards from earlier words or an earlier cut
            "why": (rec or {}).get("why") if made else None, "max": tc.BRIEF_MAX}


def detail(store: Store, slug: str, row: dict | None, running=(), tz=None) -> dict:
    """Everything the film page shows. `running` is the set of execution names Cloud Run reports as running: the
    runner's progress record counts as live only while its execution is among them."""
    cfg = _config(store, slug)
    over = None if cfg else story_overrides(store, row)       # what the first tick will merge into the project
    fmt = film_format(cfg, over)
    bible = _json(store, f"{slug}/project/01_story_bible.json") or {}
    outline = _json(store, f"{slug}/project/02_outline.json") or {}
    cast = _yaml(store, f"{slug}/project/cast.lock.yaml") or {}
    produce = _json(store, f"{slug}/reports/produce.json")
    names = {c["id"]: c for c in bible.get("characters", [])}
    scenes_out = outline.get("scenes", [])

    scene_files = [n for n in store.list(f"{slug}/03_scenes/") if n.endswith(".json")]
    scenes = [s for s in (_json(store, n) for n in scene_files) if s]
    shot_files = [n for n in store.list(f"{slug}/04_shots/") if n.endswith(".json")]
    shot_lists = [s for s in (_json(store, n) for n in shot_files) if s]
    shots = [sh for sl in shot_lists for sh in sl.get("shots", [])]

    keyframes = defaultdict(list)
    for n in store.list(f"{slug}/06_keyframes/"):
        if n.endswith((".png", ".jpg")):
            keyframes[n.split("/")[2]].append(n)
    # each shot's current take (project/takes.yaml; a Send back moves a shot on to a fresh one): its still is the one
    # to look at, and it is filmed only when that take's clip (<id>.mp4, <id>_<take>.mp4) exists
    takes_raw = _yaml(store, f"{slug}/project/takes.yaml")
    takes = {str(k): int(v) for k, v in takes_raw.items() if str(v).isdigit()} if isinstance(takes_raw, dict) else {}
    clip_names = {n.split("/")[-1][:-4] for n in store.list(f"{slug}/inbox/video/") if n.endswith(".mp4")}
    clips = {base for name in clip_names if (m := re.match(r"sc\d{3}_s\d{3}", name)) and (base := m.group(0))
             and (base if takes.get(base, 1) == 1 else f"{base}_{takes[base]}") in clip_names}

    def still(sid: str) -> str:
        current = f"{slug}/06_keyframes/{sid}/take_{takes.get(sid, 1)}.png"
        return current if current in keyframes[sid] else keyframes[sid][0]
    music_files = [n for n in store.list(f"{slug}/08_music/") if n.endswith(".wav")]
    cue_sheet = _json(store, f"{slug}/08_music/cue_sheet.json") or {}
    master = store.list(f"{slug}/11_master/")
    lipsync = _jsonl(store, f"{slug}/reports/lipsync.jsonl")
    synced = {r["shot_id"] for r in lipsync if r.get("mode") and r["mode"] != "not synced"}
    review_queue = _jsonl(store, f"{slug}/reports/review_queue.jsonl")
    qa_film = _json(store, f"{slug}/reports/qa/film.json")
    qa_lip = _json(store, f"{slug}/reports/qa/lipsync/summary.json")
    qa_md = store.read_text(f"{slug}/reports/qa/lipsync/summary.md")
    strips = [n for n in store.list(f"{slug}/reports/qa/lipsync/") if n.endswith("_strip.jpg")]
    delivery = _json(store, f"{slug}/11_master/deliver/delivery.json")
    if isinstance(delivery, dict):                    # deliver() writes {"date", "files": [...]}; older ones a list
        delivery = delivery.get("files") if isinstance(delivery.get("files"), list) else None
    cards = cards_view(store, slug, bible, master, produce, delivered=bool(delivery))
    gates = pending_gates(store, slug, produce, row)
    steps = (produce or {}).get("steps") or {}
    cash = money(store, slug, cfg, row, produce)
    state = (row or {}).get("state") or (produce or {}).get("state") or ("made by hand" if bible else "new")
    # the raw file stays the source for money and policy; the tools are read from what the runner resolves
    resolved, planned = run_config(cfg, row, over)
    stage_tools = tools.stage_tools(resolved, planned, shots=shots)

    with_leads = [sh for sh in shots if sh.get("characters_in_frame")]
    speaking_needed = len(synced)
    stage: dict[str, dict] = {}

    def put(key, status, text=""):
        stage[key] = {"status": status, "text": text}

    put("story", "awaiting" if "story" in gates else ("done" if bible else "todo"),
        f"{len(bible.get('characters', []))} characters, {len(bible.get('acts', []))} acts" if bible else "")
    put("outline", "done" if scenes_out else "todo",
        f"{len(scenes_out)} scenes, {sum(s.get('target_seconds', 0) for s in scenes_out) / 60:.1f} min" if scenes_out else "")
    put("scenes", "done" if scenes and len(scenes) >= len(scenes_out) else ("partial" if scenes else "todo"),
        f"{len(scenes)} of {len(scenes_out)} written, "
        f"{sum(1 for s in scenes for b in s.get('blocks', []) if b.get('kind') == 'dialogue')} lines" if scenes else "")
    put("cast", "awaiting" if "cast" in gates else ("done" if cast.get("characters") else "todo"),
        f"{len(cast.get('characters', {}))} locked" if cast.get("characters") else "")
    put("shots", "done" if shot_lists and len(shot_lists) >= len(scenes_out) else ("partial" if shot_lists else "todo"),
        f"{len(shots)} shots, {sum(sh.get('duration_s', 0) for sh in shots) / 60:.1f} min" if shots else "")
    framed = sum(1 for sh in with_leads if sh.get("shot_id") in keyframes)
    filmed = sum(1 for sh in shots if sh.get("shot_id") in clips)
    all_filmed = bool(shots) and filmed >= len(shots)
    mock = tools.is_animatic(resolved)
    est = cash["estimate"]
    cost_step = str(steps.get("cost") or "")
    if mock:
        cost_status = "skipped"
    elif cost_step in ("approved", "not needed") or filmed or steps.get("render") == "done":
        cost_status = "done"
    elif str(steps.get("render", "")).startswith("estimate") or str(steps.get("render", "")).startswith("the paid"):
        cost_status = "blocked"
    else:
        cost_status = "todo"
    cost_text = ("nothing to pay: mock providers" if mock else
                 f"about ${est['total_usd']:,.2f} for the paid stages" if est and est.get("total_usd") else
                 ("nothing to pay" if cost_step == "not needed" else ""))
    if cash["cap"] and not mock:
        cost_text += f"{' · ' if cost_text else ''}cap ${cash['cap']:,.2f}, ${cash['spent']:,.2f} spent"
    put("cost", cost_status, cost_text)
    if "faces" in gates:
        faces_status = "awaiting"
    elif mock:
        faces_status = "skipped"                        # no video is bought, so no frame guards anything
    elif with_leads and framed >= len(with_leads):
        faces_status = "done"
    elif all_filmed or steps.get("render") == "done":
        faces_status = "done"                           # the film was shot; a frame no longer gates anything
    else:
        faces_status = "partial" if framed else "todo"
    faces_text = f"{framed} of {len(with_leads)} shots with a lead have a first frame" if with_leads else ""
    if faces_status == "done" and with_leads and framed < len(with_leads):
        faces_text = f"{framed} first frames; {len(with_leads) - framed} shots were filmed without one"
    if mock:
        faces_text = "no first frames: mock video"
    if faces_status == "awaiting":                     # held mid-video: name the new stills to look at
        held = store.read_text(f"{slug}/reviews/faces.pending") or ""
        if held.startswith("New first frames"):
            faces_text = held.strip()
    put("faces", faces_status, faces_text)
    cues = [c for c in cue_sheet.get("cues", []) if c.get("instruments")]
    cue_ids = {c.get("cue_id") for c in cues}
    cues_made = sum(1 for n in music_files if n.rsplit("/", 1)[-1][:-4] in cue_ids)
    render_bits = []
    if shots:
        render_bits.append(f"{filmed} of {len(shots)} shots filmed")
    if cues:
        render_bits.append(f"{cues_made} of {len(cues)} music cues")
    if lipsync:
        render_bits.append(f"{speaking_needed} shots lip-synced")
    render_status = "done" if steps.get("render") == "done" or (all_filmed and master) else (
        "partial" if filmed or music_files else "todo")
    if str(steps.get("render", "")).startswith("blocked") or str(steps.get("render", "")).startswith("estimate"):
        render_status = "blocked"
    has_film = any(n.endswith("/movie.mp4") for n in master)
    has_trailer = any(n.endswith("/trailer.mp4") for n in master)
    if mock and render_status != "blocked":             # placeholder clips are made on the fly and never backed up
        render_status = "done" if has_film or str(steps.get("render", "")) not in ("", "todo") else render_status
        render_bits = ["placeholder picture and voices (mock providers)"] + [b for b in render_bits if "music" in b]
    put("render", render_status, "; ".join(render_bits))
    cut = ", ".join(x for x, ok in (("short" if fmt == "short" else "film", has_film), ("trailer", has_trailer)) if ok)
    put("assemble", "awaiting" if any(g in gates for g in ("pacing", "final_cut", "trailer")) else
        ("done" if has_film else "todo"),
        (cut + (" (animatic)" if mock and has_film else "")
         + ("; the trailer is next" if has_film and not has_trailer and fmt != "short" else "")))
    qa_bits = []
    if qa_film is not None and qa_film.get("skipped"):
        qa_bits.append(f"skipped: {qa_film['skipped']}"[:120])
    elif qa_film is not None:
        qa_bits.append("film check " + ("ok" if qa_film.get("ok") else "needs a look"))
    if qa_lip and not (qa_film is not None and qa_film.get("skipped")):     # a skipped QA: no older lip-sync sheet
        rows = qa_lip if isinstance(qa_lip, list) else qa_lip.get("shots") or qa_lip.get("rows") or []
        flagged = sum(1 for r in rows if isinstance(r, dict) and r.get("flags"))
        qa_bits.append(f"lip-sync: {flagged} of {len(rows)} shots flagged")
    said, skipped = str(steps.get("qa_film") or ""), str(steps.get("qa") or "")
    if qa_film is not None and qa_film.get("skipped"):    # the file is the newest verdict: the runner writes it every
        qa_status = "skipped"                             # run (a skipped check too), a check by hand after it
    elif qa_film is not None or qa_lip:
        qa_status = "done" if qa_film is None or qa_film.get("ok") else "partial"
    elif said in ("ok", "look"):                          # no file: a film checked before the runner kept one
        qa_status = "done" if said == "ok" else "partial"
        qa_bits.append("film check " + ("ok" if said == "ok" else "needs a look"))
        if steps.get("qa_lipsync"):
            qa_bits.append(f"lip-sync: {steps['qa_lipsync']}")
    elif skipped.startswith("skipped"):
        qa_status = "skipped"
        qa_bits.append(skipped[:120])
    else:
        qa_status = "todo"
    put("qa", qa_status, "; ".join(qa_bits))                  # in_order marks it stale while an earlier step is open
    put("cards", cards["status"], cards["text"])
    put("deliver", "done" if delivery else "todo",
        f"{len(delivery)} files" if isinstance(delivery, list) else ("" if not delivery else "delivered"))
    pub = steps.get("publish")
    put("publish", "done" if isinstance(pub, dict) else ("held" if isinstance(pub, str) and pub.startswith("held")
                                                         else ("skipped" if isinstance(pub, str) and pub.startswith("skipped")
                                                               else "todo")),
        pub if isinstance(pub, str) and not pub.startswith("awaiting") else "")
    gate_for = {}                                             # stage key -> the gate waiting there
    for g in gates:
        key = GATES.get(g)
        if key in stage:
            stage[key]["status"] = "awaiting"
            gate_for[key] = g
    in_order(stage)
    if planned:                                               # nothing of the film's own yet: say whose choices these are
        for key, _ in STAGES:
            if stage[key]["status"] == "todo" and not stage[key]["text"]:
                stage[key]["text"] = PLANNED
    progress = progress_record(store, slug)
    issue = blocked_issue(state, (row or {}).get("note"), progress, stage)
    if issue:
        stage[issue["stage"]] = {"status": "blocked", "text": issue["text"]}
    # the step the runner is on (or about to pick up): the first unfinished stage while nothing waits on the owner
    next_stage = None
    if state.split(":")[0] in RUNNING and not gates:
        next_stage = next((k for k, _ in STAGES if stage[k]["status"] in ("todo", "partial", "stale")), None)
    # the runner's own word beats that inference: while its execution runs, the phase it reports is the one under way
    live = live_progress(progress, running, tz)
    if live and live["stage_key"]:
        text = f"{live['phase'].replace('_', ' ')} since {live['since']}"
        if live.get("last_line"):
            text += f" · last: {live['last_line']} ({live['ago']})"
        stage[live["stage_key"]] = {"status": "executing", "text": text}
        gate_for.pop(live["stage_key"], None)
        next_stage = live["stage_key"]
        keys = [k for k, _ in STAGES]
        at = keys.index(live["stage_key"]) if live["stage_key"] in keys else None
        for k in keys[:at] if at is not None else []:
            if stage[k]["status"] in ("blocked", "todo", "partial", "stale"):     # the last run's word: this run
                stage[k] = {"status": "done", "text": "passed in this run"}        # is past it
        for k in keys[at + 1:] if at is not None else []:
            if k in REMADE and stage[k]["status"] == "done":                       # an earlier cut: this run
                stage[k] = {"status": "stale", "text": f"from an earlier run; remade after {live['stage_label'].lower()}"}
    if live and live.get("stage_key") in stage_tools:          # the tools of the phase under way (music plan, trailer)
        live["tools_line"] = tools.line(tools.phase_tools(stage_tools[live["stage_key"]], live["phase"]))

    def img(rel):
        return store.url(rel)

    keyframe_cards = []
    for sh in shots:
        sid = sh.get("shot_id")
        if sid in keyframes:
            keyframe_cards.append({"shot_id": sid, "url": img(still(sid)), "characters": sh.get("characters_in_frame"),
                                   "filmed": sid in clips, "synced": sid in synced, "duration": sh.get("duration_s")})
    voice_cast = ((cfg.get("voice") or {}).get("cast") or {}) if isinstance(cfg.get("voice"), dict) else {}
    picked = _json(store, f"{slug}/reports/voices.json") or {}
    try:
        yours = yaml.safe_load(store.read_text(f"stories/{slug}.voices.yaml") or "") or {}
    except yaml.YAMLError:
        yours = {}

    def el_voice(cid):
        vid = (yours if isinstance(yours, dict) else {}).get(cid) or voice_cast.get(cid)
        if not vid:
            return None
        pick = picked.get(cid) if isinstance(picked, dict) and isinstance(picked.get(cid), dict) else {}
        same = pick.get("voice_id") == vid
        source = "your choice" if isinstance(yours, dict) and yours.get(cid) else \
            ("picked by the runner" if same else "set in pipeline.yaml")
        return {"voice_id": vid, "name": pick.get("name") if same else None, "why": pick.get("why") if same else None,
                "source": source, "shared": bool(pick.get("shared")) if same else False}
    from ..characters import animal_physical, marked_animal
    speakers = {b.get("character_id") for sc in scenes for b in sc.get("blocks", []) if b.get("kind") == "dialogue"}

    prov_all = resolved.get("providers") or {}                     # the film's config over the defaults
    vcfg = resolved.get("voice") if isinstance(resolved.get("voice"), dict) else {}
    to_elevenlabs = prov_all.get("tts") == "elevenlabs" or (prov_all.get("tts") == "inbox"
                                                            and vcfg.get("inbox_fallback") == "elevenlabs")

    def voice_note(cid, spec):
        if not to_elevenlabs or cid not in speakers or el_voice(cid):  # speech elsewhere (mock, Gemini): no note
            return None
        if marked_animal(spec) or animal_physical(spec.get("physical") or {}):
            return ("An animal with lines to speak gets no voice by itself: set one below if it talks (and list it "
                    "in voice.animals_speak), or rewrite its lines as sound.")
        return ("No voice yet: the runner picks one at the cast step, or set one below." if vcfg.get("auto_cast")
                else "No voice yet: set one below; the film stops before its cost gate until every speaker has one.")
    cast_cards = []
    unseen = off_screen_ids(bible, resolved)
    for cid, entry in (cast.get("characters") or {}).items():
        spec = names.get(cid, {})
        asset = entry.get("character_asset") if isinstance(entry, dict) else None
        aid = asset.rsplit("/", 1)[-1].split("@")[0] if asset else None    # "characters/x@v1" or a bare id
        refs = [n for n in store.list(f"library/characters/{aid}/") if n.endswith((".png", ".jpg"))] \
            if aid and not asset.endswith("@pending") else []
        locked = entry if isinstance(entry, dict) else {}
        cast_cards.append({"id": cid, "name": spec.get("name_en", cid), "name_te": spec.get("name_te"),
                           "role": spec.get("role"), "physical": spec.get("physical"),
                           "personality": spec.get("personality"), "arc": spec.get("arc"), "voice": spec.get("voice"),
                           "voice_asset": locked.get("voice_asset"), "costumes": locked.get("costumes"),
                           "images": [img(r) for r in refs[:4]], "el_voice": el_voice(cid),
                           "voice_note": voice_note(cid, spec), "_files": set(refs), "off_screen": cid in unseen})
    for cid, spec in names.items():                       # characters not locked yet still show from the bible
        if not any(c["id"] == cid for c in cast_cards):
            cast_cards.append({"id": cid, "name": spec.get("name_en", cid), "name_te": spec.get("name_te"),
                               "role": spec.get("role"), "physical": spec.get("physical"),
                               "personality": spec.get("personality"), "arc": spec.get("arc"), "voice": spec.get("voice"),
                               "voice_asset": None, "costumes": None, "images": [], "el_voice": el_voice(cid),
                               "voice_note": voice_note(cid, spec), "off_screen": cid in unseen})
    from ..looks import BUILDS, CHOICES, RIGHTS, film_folder, fingerprint, in_film, waiting
    from . import fixes                                   # the Fix dialog's side of the page (it reads this module)
    folder = film_folder(slug)
    given = _yaml(store, f"{folder}/{CHOICES}")
    given = given if isinstance(given, dict) else {}
    taken = _json(store, f"{slug}/reports/looks.json") or {}
    tried = _json(store, f"{slug}/reports/looks_waiting.json") or {}
    locked = cast.get("characters") if isinstance(cast.get("characters"), dict) else {}
    pictures = gallery(store, slug)
    state_now = looks_state(store, slug, row, cfg, bool(names))
    library_dirs = store.dirs("library/characters/") if cast_cards and state_now["open"] else []
    for card in cast_cards:                               # the owner's look for each character, and whether it is in
        cid = card["id"]
        look = given.get(cid) if isinstance(given.get(cid), dict) else None
        final = look.get("image") if look and not look.get("removed") else None
        if look and not look.get("removed"):
            stuck = tried.get(cid) if isinstance(tried.get(cid), dict) else {}
            card["look"] = {"build": BUILDS.get(look.get("build") or "", ("",))[0], "build_key": look.get("build") or "",
                            "notes": look.get("notes") or "",
                            "picture": img(f"{folder}/{cid}/{final}") if final else None,
                            "taken": in_film(look, taken.get(cid) or {}, (locked.get(cid) or {}).get("character_asset")),
                            "stuck": stuck.get("why") if stuck.get("fp") == fingerprint(look) else None}
        elif look and cid in taken:
            card["look"] = {"removing": True}
        # the gallery: every picture the owner gave, then the faces the AI drew (one already copied in shows once)
        theirs = pictures.get(cid, [])
        copied = {e.get("from") for e in theirs if e.get("from")}
        now = (locked.get(cid) or {}).get("character_asset") or ""
        closed = not state_now["open"]
        used = bool((card.get("look") or {}).get("taken")) and any(e["file"] == final for e in theirs)
        card["gallery"] = [{"pick": e["file"], "url": img(f"{folder}/{cid}/{e['file']}"),
                            "source": "AI face you kept" if e.get("source") == "ai" else "Yours",
                            "at": e.get("at"), "final": e["file"] == final and (used or not closed),
                            "removable": e["file"] != final}
                           for e in theirs] + [
            {"pick": f"ai:{f['aid']}", "url": img(f["rel"]), "source": f["made"], "at": None, "final": False,
             "current": (not look or bool(look.get("removed"))) and now.rsplit("/", 1)[-1].split("@")[0] == f["aid"],
             "removable": False}
            for f in (ai_faces(store, slug, cid, now, ((taken.get(cid) or {}).get("before") or {}).get(
                "character_asset"), library_dirs) if state_now["open"] else [])   # chosen only while looks are open
            if f["aid"] not in copied]
        if closed and not used and now and not now.endswith("@pending"):
            rel = f"library/characters/{now.rsplit('/', 1)[-1].split('@')[0]}/refs/face/01_front.png"
            if rel in card.get("_files", ()):              # faces are fixed: the face in the film, to look at
                card["gallery"].insert(0, {"pick": None, "url": img(rel), "source": "the face in the film",
                                           "at": None, "final": True, "removable": False})
        if state_now["open"] and "cast" in gates:         # the casting window: the face the pipeline chose and drew,
            before = ((taken.get(cid) or {}).get("before") or {}).get("character_asset") or ""   # to keep or replace
            chosen = before if card.get("look") and before else now    # under a look taken in: its casting before it
            rel = (f"library/characters/{chosen.rsplit('/', 1)[-1].split('@')[0]}/refs/face/01_front.png"
                   if chosen and not chosen.endswith("@pending") else "")
            card["default_face"] = img(rel) if rel and (rel in card.get("_files", ()) or store.exists(rel)) else None
    looks = {**state_now,
             "builds": [(k, label) for k, (label, _) in BUILDS.items()], "rights": list(RIGHTS.items()),
             "waiting": waiting(given, taken, set(names), locked, tried),
             "can_add": bool(names) and row is not None, "max_files": MAX_FILES,
             "any": bool(given) or any(pictures.values())}
    scene_views = []
    for sc in scenes:
        blocks = []
        for b in sc.get("blocks", []):
            who = names.get(b.get("character_id") or "", {})
            blocks.append({**b, "speaker": who.get("name_en") or b.get("character_id")})
        here = next((o for o in scenes_out if o.get("scene_id") == sc.get("scene_id")), {})
        scene_views.append({**sc, "blocks": blocks, "outline": here})
    shot_views = []
    for sl in shot_lists:
        shot_views.append({"scene_id": sl.get("scene_id"), "shots": [
            {**sh, "keyframe": img(still(sh["shot_id"])) if sh.get("shot_id") in keyframes else None,
             "filmed": sh.get("shot_id") in clips, "synced": sh.get("shot_id") in synced} for sh in sl.get("shots", [])]})
    media = {}
    for name in ("movie.mp4", "trailer.mp4"):
        rel = f"{slug}/11_master/{name}"
        if any(n == rel for n in master):
            media[name] = store.url(rel)
    reels = []                                            # upright whole moments (post/reels.py), to download
    made_reels = _json(store, f"{slug}/11_master/reels/reels.json") or {}
    for n, r in enumerate(made_reels.get("reels") or [], 1):
        rel = f"{slug}/11_master/reels/{r.get('file')}"
        if isinstance(r, dict) and rel in master:
            reels.append({**r, "n": n, "url": store.url(rel), "download": store.url(rel, filename=f"{slug}_reel_{n}.mp4")})
    from ..service import shorts as shorts_mod
    shorts = _json(store, f"{slug}/reports/youtube_shorts.json") or {}
    mine = shorts_mod.current(shorts, made_reels)
    shorts_up = [{"n": r["n"], "id": mine[r["n"]]["id"]} for r in reels if r["n"] in mine]
    asked = _json(store, f"stories/{slug}.shorts.json")
    shorts_waiting = asked is not None and not shorts_mod.due(asked if isinstance(asked, dict) else {})
    deliver_links = []
    if isinstance(delivery, list):
        for rec in delivery:
            rel = rec.get("gs", "") or ""
            name = rec.get("name") or rel.rsplit("/", 1)[-1]
            key = None
            if rel.startswith("gs://") and store.is_gs and rel[5:].startswith(store.bucket_name + "/"):
                key = rel[5 + len(store.bucket_name) + 1:]
            deliver_links.append({"name": name, "url": store.url(key, filename=name) if key else rec.get("url"),
                                  "mb": rec.get("mb")})
    return {
        "slug": slug, "row": row, "cfg": cfg, "bible": bible, "outline": scenes_out, "cast": cast_cards, "looks": looks,
        "scenes": scene_views, "shots": shot_views, "keyframes": keyframe_cards, "stages": stage, "gates": gates,
        "reject_gate": (next((g for g in gates if g in REJECT_GATES), None) or ("done" if state == "done" else None))
        if "movie.mp4" in media else None,
        "triage": triage_view(store, slug), "rejects_per_day": REJECTS_PER_DAY,
        "rework_steps": REWORK_STEPS, "rework_default": REWORK_DEFAULT.get(
            (gates[0] if gates else (issue or {}).get("stage")) or "", "render"),
        "gate_for": gate_for, "next_stage": next_stage, "live": live, "animatic": mock, "issue": issue,
        "needs": [gate_help(g, fmt == "short") for g in gates], "activity": activity(progress, live, tz),
        "issue_step": (lambda s: f"Step {s[0]} · {s[1]}" if s else "")(step_of((issue or {}).get("stage"), stages_for(fmt))),
        "cost_lines": cost_lines(cash["estimate"], cfg, [sh for sh in shots if sh.get("shot_id") not in clips],
                                 [sh for sh in with_leads if sh.get("shot_id") not in keyframes], scenes, cues)
        if not mock else [],
        "money": cash, "produce": produce, "steps": steps,
        "review_queue": review_queue[-30:], "qa_film": qa_film, "qa_md": qa_md,
        "strips": [{"shot_id": n.rsplit("/", 1)[-1].replace("_strip.jpg", ""), "url": img(n)} for n in strips],
        "media": media, "reels": reels, "shorts": shorts, "shorts_up": shorts_up,
        "shorts_asked": (asked is not None and not shorts_waiting) or shorts_mod.uploading(shorts),
        "shorts_waiting": shorts_waiting,
        "shorts_mode": shorts_mode(store, slug, resolved), "shorts_count": shorts_count(store, slug, resolved),
        "shorts_max": reels_mod.MAX_COUNT, "reels_asked": (made_reels.get("plan") or {}).get("count"),
        "delivery": deliver_links, "cards": cards,
        "title": bible.get("title_en") or slug, "title_te": bible.get("title_te"),
        "state": state,
        "hint": explain_note((row or {}).get("note") or (row or {}).get("state")),
        "policy": cfg.get("policy") or {}, "runtime": (cfg.get("film") or {}).get("runtime_minutes"),
        "format": fmt, "seconds": short_seconds(cfg, over, fmt),
        "story_text": store.read_text(f"{slug}/project/input/story.md") or "",
        "ahead": rehearsal_view(_json(store, f"{slug}/reports/rehearsal.json")),
        "cap_suggest": cap_suggestion(state, cash),
        "auto_approve": (row or {}).get("gates") == AUTO_COST,   # reviews and the cost check (within the cap) by themselves
        "fix": fixes.view(store, slug, row),
        "tools": stage_tools, "tools_line": {k: tools.line(v) for k, v in stage_tools.items()},
        "tools_planned": planned, "render_note": tools.render_note(resolved),
        "used": tools.used(_jsonl(store, f"{slug}/reports/llm_usage.jsonl"), cash["rows"], resolved),
        "quality": tools.quality_set(resolved), "quality_menu": tools.quality_menu(),
    }
